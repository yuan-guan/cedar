"""按工作区存储文本切片和向量，通过 RRF 融合向量与 BM25 排名。"""
import json
import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from backend.config import (
    EMBEDDING_API_KEY,
    EMBEDDING_BASE_URL,
    EMBEDDING_MODEL,
    KB_CHUNK_OVERLAP,
    KB_CHUNK_SIZE,
    KB_MAX_FILE_CHARS,
    KB_SKIP_DIRS,
    KB_TEXT_EXT,
    get_active_workspace, workspace_available,
)
from backend.storage import atomic_writer
from backend.kb_state import (
    index_dir,
    index_file,
    is_building,
    read_job,
)

# 每次 embedding 请求的批大小（DashScope 限制单次不超过 10）
_EMBED_BATCH = 10

# BM25 / 分词用的正则
_WORD_RE = re.compile(r"[a-zA-Z0-9_]+")
_CJK_RE = re.compile(r"[一-鿿]")


# --------------------------------------------------------------------------- #
# 分词：英文/数字按词，中文按单字（无 jieba 依赖的轻量方案）
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> List[str]:
    if not text:
        return []
    toks = list(_WORD_RE.findall(text.lower()))
    toks.extend(_CJK_RE.findall(text))
    return toks


# --------------------------------------------------------------------------- #
# 手写 Okapi BM25（纯 Python，无外部依赖）
# --------------------------------------------------------------------------- #
class _BM25:
    def __init__(self, docs: List[List[str]], k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.docs = docs
        self.N = len(docs)
        self.dl = [len(d) for d in docs]
        self.avgdl = (sum(self.dl) / self.N) if self.N else 0.0
        df: Dict[str, int] = defaultdict(int)
        for d in docs:
            for t in set(d):
                df[t] += 1
        self.idf = {
            t: math.log(1 + (self.N - n + 0.5) / (n + 0.5))
            for t, n in df.items()
        }

    def search(self, q_tokens: List[str]) -> List[float]:
        scores: List[float] = []
        for i, d in enumerate(self.docs):
            dl = self.dl[i]
            denom_dl = (1 - self.b + self.b * (dl / self.avgdl)) if self.avgdl else 1.0
            tf: Dict[str, int] = defaultdict(int)
            for t in d:
                tf[t] += 1
            score = 0.0
            for t in q_tokens:
                f = tf.get(t, 0)
                if f == 0:
                    continue
                idf = self.idf.get(t, 0.0)
                score += idf * (f * (self.k1 + 1)) / (f + self.k1 * denom_dl)
            scores.append(score)
        return scores


def _rrf(score_lists: List[List[float]], k: int = 60) -> np.ndarray:
    """Reciprocal Rank Fusion：把多路召回按排名融合，无需分数归一化。

    对每个召回源，按分数降序排名，文档得分 += 1/(k + rank)。
    """
    n = len(score_lists[0]) if score_lists else 0
    fused = np.zeros(n, dtype=np.float64)
    for scores in score_lists:
        order = np.argsort(-np.asarray(scores, dtype=float))
        for rank, idx in enumerate(order.tolist()):
            fused[idx] += 1.0 / (k + rank + 1)
    return fused


def _embed_once(batch: List[str]) -> List[List[float]]:
    """单次调用 embedding 接口（一批 ≤ _EMBED_BATCH 条），返回向量列表。"""
    from openai import OpenAI

    client = OpenAI(api_key=EMBEDDING_API_KEY, base_url=EMBEDDING_BASE_URL)
    resp = client.embeddings.create(model=EMBEDDING_MODEL, input=batch)
    return [d.embedding for d in resp.data]


def _embed_texts(texts: List[str]) -> List[List[float]]:
    """批量调用 embedding 接口，返回向量列表（顺序与输入一致）。"""
    if not texts:
        return []
    out: List[List[float]] = []
    for i in range(0, len(texts), _EMBED_BATCH):
        out.extend(_embed_once(texts[i : i + _EMBED_BATCH]))
    return out


def _chunk_text(text: str, size: int = KB_CHUNK_SIZE, overlap: int = KB_CHUNK_OVERLAP) -> List[str]:
    """把长文本切成带重叠的片段，空文本返回空列表。"""
    if not 0 <= overlap < size:
        raise ValueError("KB_CHUNK_OVERLAP 必须非负且小于 KB_CHUNK_SIZE")
    text = text or ""
    if len(text) <= size:
        return [text] if text.strip() else []
    chunks: List[str] = []
    start = 0
    while start < len(text):
        chunk = text[start : start + size]
        if chunk.strip():
            chunks.append(chunk)
        start += size - overlap
    return chunks


def _iter_text_files(workspace: Path):
    """生成工作区内需要索引的文本文件（跳过忽略目录/非文本/超大文件）。"""
    for p in workspace.rglob("*"):
        if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(workspace):
            continue
        rel_parts = p.relative_to(workspace).parts
        if any(part in KB_SKIP_DIRS for part in rel_parts):
            continue
        if p.suffix.lower() not in KB_TEXT_EXT:
            continue
        try:
            if p.stat().st_size > KB_MAX_FILE_CHARS:
                continue
        except OSError:
            continue
        yield p


def build_index(progress_cb: Optional[callable] = None, *, workspace=None) -> int:
    """遍历工作区、切片、embedding、BM25 分词，写入索引文件。返回片段数量。

    progress_cb(部分状态字典) 在关键节点被调用，供后台重建任务上报进度
    （文件扫描 / 切片 / 向量化逐批），前端可轮询展示；不传则静默构建。

    分三阶段以便精确反映进度：
      1) scanning：先快速收集候选文件清单（只 stat + 后缀判断，不读内容）
      2) indexing：逐个读取并切片、BM25 分词（按文件数推进）
      3) embedding：逐批调用 embedding 接口（按片段数推进）
    """
    workspace = Path(workspace) if workspace is not None else get_active_workspace()
    if not workspace_available(workspace):
        raise ValueError("工作目录不可用，请重新选择")
    index_dir(workspace).mkdir(parents=True, exist_ok=True)

    if progress_cb:
        progress_cb({"phase": "scanning", "files_done": 0, "current_file": ""})

    # 阶段 1：扫描候选文件（快，不读内容）
    files = list(_iter_text_files(workspace))
    if progress_cb:
        progress_cb({"phase": "indexing", "total_files": len(files)})

    # 阶段 2：读取 + 切片 + BM25 分词（按文件推进）
    texts: List[str] = []
    records: List[Dict] = []  # {"path", "chunk", "mtime"}
    tokens: List[List[str]] = []  # 与 records 一一对应，供 BM25 使用
    for i, p in enumerate(files, start=1):
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if not text.strip():
            continue
        rel = str(p.relative_to(workspace))
        mtime = p.stat().st_mtime
        for chunk in _chunk_text(text):
            texts.append(chunk)
            records.append({"path": rel, "chunk": chunk, "mtime": mtime})
            tokens.append(_tokenize(chunk))
        if progress_cb:
            progress_cb({"files_done": i, "current_file": rel})

    if not texts:
        # 空索引也要落盘，避免每次 search 都重建
        _save(workspace, {"records": [], "matrix": np.zeros((0, 0), dtype=np.float32), "tokens": []})
        return 0

    if progress_cb:
        progress_cb({"total_chunks": len(texts), "chunks_done": 0})

    # 阶段 3：逐批向量化（按片段推进）
    vecs: List[List[float]] = []
    done = 0
    for i in range(0, len(texts), _EMBED_BATCH):
        batch = texts[i : i + _EMBED_BATCH]
        vectors = _embed_once(batch)
        if len(vectors) != len(batch):
            raise ValueError("向量服务返回数量与文本片段数量不一致")
        vecs.extend(vectors)
        done += len(batch)
        if progress_cb:
            progress_cb({"chunks_done": done})

    matrix = np.asarray(vecs, dtype=np.float32)
    _save(workspace, {"records": records, "matrix": matrix, "tokens": tokens})
    return len(records)


def rebuild_knowledge() -> int:
    return build_index()


def _save(workspace: Path, data: Dict) -> None:
    # 整份索引构建成功后一次替换，失败时旧索引仍可用。
    metadata = json.dumps({
        "model": EMBEDDING_MODEL, "workspace": str(workspace),
        "records": data["records"], "tokens": data["tokens"],
    }, ensure_ascii=False)
    with atomic_writer(index_file(workspace)) as stream:
        np.savez(stream, metadata=np.frombuffer(metadata.encode(), dtype=np.uint8), matrix=data["matrix"])


def _load(workspace: Path) -> Dict:
    f = index_file(workspace)
    if not f.exists():
        return {"records": []}
    with np.load(f, allow_pickle=False) as archive:
        data = json.loads(archive["metadata"].tobytes())
        if data["model"] != EMBEDDING_MODEL or data["workspace"] != str(workspace):
            return {"records": []}
        data["matrix"] = archive["matrix"]
    return data


def _building_message(job: Dict) -> str:
    """构建进行中时，给检索端一个带进度的友好提示（避免阻塞请求）。"""
    tf = job.get("total_files")
    fd = job.get("files_done") or 0
    tc = job.get("total_chunks")
    cd = job.get("chunks_done") or 0
    parts = ["知识库正在后台重建中"]
    if tf:
        parts.append(f"文件 {fd}/{tf}")
    if tc:
        parts.append(f"片段 {cd}/{tc}")
    msg = "（" + "，".join(parts[1:]) + "）" if len(parts) > 1 else ""
    cur = job.get("current_file")
    if cur:
        msg += f"\n当前：{cur}"
    return "知识库正在后台重建中" + msg + "\n请稍后再检索，或在对话中让我『重建知识库』后稍候。"


def search_knowledge(query: str, top_k: int = 5) -> str:
    """混合检索工作区内容，返回 top_k 个最相关片段（含路径与命中方式标签）。

    召回 = 向量语义召回 + BM25 关键词召回，RRF 融合重排序。

    注意：为保证大目录不阻塞请求，这里**不再**自动同步建索引。
    索引缺失时，若后台正在重建则返回进度提示，否则引导用户显式触发重建
    （前端『重建知识库』按钮，或对话中让 Agent 调用 rebuild_knowledge）。
    """
    if not query or not query.strip():
        return "查询为空，请提供检索关键词或问题。"

    workspace = get_active_workspace()
    data = _load(workspace)
    if not data["records"]:
        if is_building(workspace):
            return _building_message(read_job(workspace))
        return (
            "知识库尚未建立索引。请点击侧边栏『重建知识库』按钮（后台异步构建，带进度提示）"
            "建立索引后再检索；或在对话中让我『重建知识库』。"
        )

    matrix = data["matrix"]
    tokens = data.get("tokens", [])
    if matrix.shape[0] == 0:
        return "知识库为空，请先调用 rebuild_knowledge 建立索引。"

    # ---- 向量语义召回 ----
    try:
        q = np.asarray(_embed_texts([query])[0], dtype=np.float32)
    except Exception as e:
        return f"Error: 查询向量化失败: {e}"
    if q.ndim != 1 or matrix.ndim != 2 or q.size != matrix.shape[1]:
        return "Error: 查询向量与索引维度不同，请重建知识库索引"
    qn = np.linalg.norm(q) + 1e-9
    mn = np.linalg.norm(matrix, axis=1)
    mn = np.where(mn == 0, 1.0, mn)
    sims = (matrix @ (q / qn)) / mn

    # ---- BM25 关键词召回 ----
    if tokens:
        bm = _BM25(tokens)
        bscores = np.asarray(bm.search(_tokenize(query)), dtype=float)
    else:
        bscores = np.zeros(len(data["records"]), dtype=float)

    # ---- RRF 融合重排序 ----
    fused = _rrf([sims.tolist(), bscores.tolist()], k=60)
    k = min(top_k, len(fused))
    top_idx = np.argsort(-fused)[:k]

    # 记录各召回源 top 集合，用于标注命中方式
    vec_top = set(np.argsort(-sims).tolist()[: max(k, 10)])
    bm_top = set(np.argsort(-bscores).tolist()[: max(k, 10)])

    parts: List[str] = []
    for i in top_idx.tolist():
        rec = data["records"][i]
        if i in vec_top and i in bm_top:
            tag = "语义+关键词"
        elif i in bm_top:
            tag = "关键词"
        else:
            tag = "语义"
        snippet = rec["chunk"].strip().replace("\n", "\n  ")
        parts.append(f"📄 {rec['path']}  [{tag}]\n  {snippet}")
    return "检索结果（混合检索：向量 + 关键词 BM25，RRF 融合）：\n\n" + "\n\n".join(parts)
