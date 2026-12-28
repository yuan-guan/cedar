"""解析模型回复中的 JSON 信封、文本工具调用和分片标签。"""
import json
import re
import uuid

from .tool_calls import known_tool_names

_TEXT_TOOL_TAG_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def unwrap_reply_envelope(text: str) -> tuple:
    """把模型误输出的整段回复信封 JSON（{"message":...}/{"response":...}/{"error":...}）还原成自然语言。

    返回 (clean_text, was_envelope)。工具调用 JSON 与普通非 JSON 文本原样返回。
    """
    raw = text or ""
    s = raw.strip()
    cand = s
    m_fence = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", s, re.I)
    if m_fence:
        cand = m_fence.group(1).strip()
    if not (cand.startswith("{") and cand.endswith("}")):
        return raw, False
    try:
        obj = json.loads(cand)
    except Exception:
        return raw, False
    if not isinstance(obj, dict):
        return raw, False
    if "name" in obj and ("arguments" in obj or "parameters" in obj):
        return raw, False
    for key in ("message", "response", "answer", "reply"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip(), True
    if isinstance(obj.get("error"), str) and obj["error"].strip():
        msg = obj["error"].strip()
        return (msg if msg.startswith(("操作", "任务")) else f"操作未能完成：{msg}"), True
    return raw, False


def strip_broken_json_tail(text: str) -> str:
    """清理模型截断残留的半截 JSON 骨架（如 {\n"name）或闭合不全的未执行工具块，保证回复可读。"""
    s, _ = unwrap_reply_envelope(text or "")
    s = re.sub(r"<tool_call>[\s\S]*$", "", s).rstrip()
    last_open = s.rfind("{")
    if last_open != -1 and s.count("{") > s.count("}"):
        tail = s[last_open:]
        # 尾部存在未闭合的花括号块：若是 JSON 残片或短骨架则截掉
        if len(tail) < 400 or re.search(r'"\w+"', tail):
            s = s[:last_open].rstrip()
    # 去掉末尾孤零零的半截键名行（如单独一行 "name）
    s = re.sub(r'\n\s*"\w{0,20}$', "", s).rstrip()
    return s


def _coerce_call(obj):
    """把 {'name':..,'arguments':..} 或 {'function':{...}} 归一成 (name, args_dict)。"""
    if not isinstance(obj, dict):
        return None
    fn = obj.get("function") if isinstance(obj.get("function"), dict) else obj
    name = fn.get("name") or obj.get("name")
    args = fn.get("arguments", obj.get("arguments", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except json.JSONDecodeError:
            return None
    if not isinstance(name, str) or not isinstance(args, dict):
        return None
    return name, args


def _find_balanced_json_end(text: str, start: int) -> int:
    """从 text[start]=='{' 起找匹配右花括号后的半开位置（忽略字符串内部括号与转义），失败返回 -1。"""
    depth = 0
    in_str = False
    escape = False
    limit = min(len(text), start + 400000)
    for i in range(start, limit):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    return i + 1
    return -1


def extract_text_tool_calls(content: str):
    """把文本形式的工具调用还原成 OpenAI tool_calls。

    支持三种模型常见写法：
      1. <tool_call>{...}</tool_call>
      2. 独立成段或包在 ```json 代码块里的 JSON
      3. 混在中文开场白/解释正文中间的裸 JSON（{"name": ..., "arguments": {...}}，支持一次多个）

    只接受当前 MCP 工具清单中的 name，或带 arguments 参数对象且名字像工具标识符的「尝试调用」
    （后者会被交给 call_tools 返回「工具不存在」错误反馈给模型自我修正，而不是静默丢弃）。
    普通业务 JSON（如 {"name": "Alice", "age": 20}）一律保留为正常文本。
    返回 (calls, 去掉工具调用片段后的干净正文)。
    """
    text = content or ""
    known = known_tool_names()
    found = []

    def _accept_tool_obj(obj) -> bool:
        c = _coerce_call(obj) if isinstance(obj, dict) else None
        if not c:
            return False
        name, _ = c
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,63}", name):
            return False
        if name in known:
            return True
        # 未知工具名：必须显式带 arguments/parameters 字段才视为工具调用尝试（排除 {"name": "Alice"}）
        fn_dict = obj.get("function") if isinstance(obj.get("function"), dict) else obj
        has_args_key = "arguments" in fn_dict or "arguments" in obj or "parameters" in fn_dict
        return has_args_key

    for m in _TEXT_TOOL_TAG_RE.finditer(text):
        try:
            obj = json.loads(m.group(1))
            if _accept_tool_obj(obj):
                found.append(obj)
        except json.JSONDecodeError:
            continue
    rest = _TEXT_TOOL_TAG_RE.sub("", text)

    spans = []
    i = 0
    n = len(rest)
    scanned = 0
    while i < n and scanned < 500:
        idx = rest.find("{", i)
        if idx == -1:
            break
        scanned += 1
        end = _find_balanced_json_end(rest, idx)
        if end == -1:
            break
        try:
            obj = json.loads(rest[idx:end])
        except json.JSONDecodeError:
            obj = None
            i = idx + 1
            continue
        if _accept_tool_obj(obj):
            s_pos, e_pos = idx, end
            fm = re.search(r"```(?:json)?\s*$", rest[:s_pos])
            if fm:
                s_pos = fm.start()
            cm = re.match(r"\s*```", rest[e_pos:])
            if cm:
                e_pos += cm.end()
            spans.append((s_pos, e_pos))
            found.append(obj)
            i = end
        else:
            i = end

    if spans:
        out = rest
        for s_pos, e_pos in sorted(spans, reverse=True):
            left, right = out[:s_pos], out[e_pos:]
            if left.strip() and right.strip():
                out = left.rstrip() + "\n\n" + right.lstrip()
            else:
                out = left.rstrip() + right.lstrip()
        rest = re.sub(r"\n{3,}", "\n\n", out).strip()

    # 清理模型偶发输出的空占位骨架（{"name": "", "arguments": {}}，不含有效工具名）
    rest = re.sub(
        r"```(?:json)?\s*\{\s*\"name\"\s*:\s*\"\"\s*,\s*\"arguments\"\s*:\s*\{\s*\}\s*\}\s*```",
        "", rest, flags=re.S,
    )
    rest = re.sub(r'\{\s*"name"\s*:\s*""\s*,\s*"arguments"\s*:\s*\{\s*\}\s*\}', "", rest).strip()

    calls = []
    for i, obj in enumerate(found):
        coerced = _coerce_call(obj)
        if not coerced:
            continue
        name, args = coerced
        if not isinstance(args, dict):
            args = {}
        calls.append(
            {
                "id": f"call_local_{i}_{uuid.uuid4().hex[:6]}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
        )
    return calls, rest


def merge_tool_calls(native: list, text_calls: list) -> list:
    """合并「模型原生 tool_calls」与「正文里夹带解析出的 tool_calls」，按 (name, args) 去重避免重复执行。"""
    merged = []
    seen = set()

    def _key(tc):
        fn = tc.get("function", {})
        try:
            norm = json.dumps(json.loads(fn.get("arguments") or "{}"), sort_keys=True, ensure_ascii=False)
        except Exception:
            norm = fn.get("arguments") or "{}"
        return (fn.get("name"), norm)

    for tc in list(native or []) + list(text_calls or []):
        k = _key(tc)
        if k in seen:
            continue
        seen.add(k)
        merged.append(tc)
    return merged


class ThinkSplitter:
    """把流式正文里的 <think>...</think> 拆成 (正文, 思考)，并保留跨 chunk 的半截标签。"""

    def __init__(self):
        self.in_think = False
        self.buf = ""

    @staticmethod
    def _cut_partial(s: str, tag: str) -> str:
        for k in range(min(len(tag) - 1, len(s)), 0, -1):
            if s.endswith(tag[:k]):
                return s[:-k]
        return s

    def feed(self, chunk: str):
        s = (self.buf or "") + (chunk or "")
        self.buf = ""
        vis, thk = [], []
        while s:
            tag = "</think>" if self.in_think else "<think>"
            idx = s.find(tag)
            if idx == -1:
                safe = self._cut_partial(s, tag)
                (thk if self.in_think else vis).append(safe)
                self.buf = s[len(safe):]
                break
            (thk if self.in_think else vis).append(s[:idx])
            s = s[idx + len(tag):]
            self.in_think = not self.in_think
        return "".join(vis), "".join(thk)

    def flush(self):
        s, self.buf = self.buf or "", ""
        return ("", s) if self.in_think else (s, "")


def safe_stream_prefix(text: str) -> str:
    """实时正文中可安全立即展示的前缀。

    遇到 <tool_call 或疑似工具调用裸 JSON（{"name": ...} / {"function": ...}）时先截流缓存，
    不在气泡里闪烁原始工具 JSON；回合结束后由 extract_text_tool_calls 精确判定：
    真是工具调用则进入工具执行并把前言归入思考流，普通非工具 JSON 则由最终 answer 事件完整还原正文。
    """
    s = text or ""
    cut = s.find("<tool_call")
    if cut != -1:
        s = s[:cut]
    else:
        for k in range(min(10, len(s)), 0, -1):
            if "<tool_call".startswith(s[-k:]):
                s = s[:-k]
                break
    known = known_tool_names()
    for m in re.finditer(r'\{\s*"(name|function)"\s*:', s):
        # 若紧随其后的工具名完整可见且不在已知工具集中，则不是工具调用，无需截流
        name_m = re.match(r'\{\s*"name"\s*:\s*"([^"\\]+)"', s[m.start():])
        if name_m and name_m.group(1) not in known:
            continue
        # {"function": {"name": ...}} 包装形式：就近查找内部 name
        if m.group(1) == 'function':
            win = s[m.end():m.end() + 120]
            inner = re.search(r'"name"\s*:\s*"([^"\\]+)"', win)
            if inner and inner.group(1) not in known:
                continue
            cut_at = m.start()
            break
        # name 值尚未完整读到（字符串未闭合）时保守截流
        cut_at = m.start()
        break
    else:
        cut_at = -1

    # 整段回复疑似 JSON 信封（{"message":...} / {"error":...}）时先截流，回合末由 answer 还原自然语言
    for em in re.finditer(r'\{\s*"(message|response|error)"\s*:', s):
        head = s[:em.start()].strip().strip("`").strip()
        if not head:
            cut_at = em.start() if cut_at == -1 else min(cut_at, em.start())
            break

    if cut_at != -1:
        fm = re.search(r"```(?:json)?\s*$", s[:cut_at])
        if fm:
            cut_at = fm.start()
        s = s[:cut_at]
    return s


def extract_reply(messages: list) -> str:
    for m in reversed(messages):
        if m.get("role") == "assistant" and m.get("content"):
            cleaned = strip_broken_json_tail(m["content"])
            if cleaned:
                return cleaned
    return "已达到最大工具调用轮次，模型未能给出最终答复。"
