"""核对内置文件操作的实际结果。调用超时或返回成功都不能替代磁盘检查。"""
import asyncio
import hashlib
import json
from pathlib import Path

from backend.tools import delete
from backend.tools.file_state import expected_write, fingerprint, target_path
from .mcp_client import MCP_CLIENT
from .tool_calls import is_tool_error_result

MAX_WRITE_RETRIES = 2


def _prepare(tool: str, args: dict) -> dict:
    path = target_path(args["src"] if tool == "move_file" else args["path"])
    before = fingerprint(path)
    check = {"path": str(path), "before": before}
    if tool == "write_file" and before != "directory":
        check["expected"] = expected_write(path, args["content"], args.get("append", False))
    elif tool == "replace_in_file" and path.is_file():
        original = path.read_bytes().decode("utf-8")
        old = args["old_text"]
        count = original.count(old)
        if old and (count == 1 or (count and args.get("replace_all"))):
            updated = original.replace(old, args["new_text"])
            check["expected"] = hashlib.sha256(updated.encode("utf-8")).hexdigest()
    elif tool == "move_file":
        check["dst"] = str(target_path(args["dst"]))
    return check


def _backup_matches(result: str, original: str) -> str:
    try:
        data = json.loads(result)
    except ValueError:
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("backup_path"), str):
        return ""
    backup = Path(data["backup_path"]).resolve()
    if not backup.is_relative_to(delete.TRASH_DIR.resolve()) or not backup.is_file():
        return ""
    if fingerprint(backup) != original:
        return ""
    return str(backup)


def _verify_change(item: dict, check: dict, result: str, uncertain: bool) -> None:
    """区分已核实、确定失败和结果未知。未知结果不会自动变成可重试的失败。"""
    tool = item["tool"]
    path = target_path(check["path"])
    before = check["before"]
    after = fingerprint(path)
    evidence = ""
    if tool in ("write_file", "replace_in_file"):
        if after == check.get("expected"):
            evidence = f"已回读 {path.stat().st_size} 字节，完整内容一致"
    elif tool == "create_directory" and after == "directory":
        evidence = "已确认目录存在"
    elif tool == "move_file" and after == "missing" and before != "missing":
        dst = target_path(check["dst"])
        if fingerprint(dst) == before:
            evidence = "原路径已移除，目标目录存在" if before == "directory" else "原路径已移除，目标文件内容一致"
    elif tool == "delete_file" and after == "missing" and before != "missing":
        backup = _backup_matches(result, before)
        if backup:
            evidence = f"原文件已移除，已核实备份内容一致。备份位置 {backup}"

    error = is_tool_error_result(result)
    uncertain = uncertain or any(t in result.lower() for t in ("timeout", "timed out", "超时"))
    if evidence and (not error or before != after):
        item.update(status="succeeded", evidence=evidence)
    elif error and not uncertain and before == after:
        item.update(status="failed", evidence="工具报告失败，操作前后的目标状态一致")
    else:
        item.update(status="pending_verification", evidence="磁盘状态未能确认本次变更，已停止重试")


async def execute_change(tc: dict, item: dict, args: dict) -> str:
    """用受审批的参数执行一次内置变更，在工具结果进入模型历史之前核实结果。"""
    name = item["tool"]
    previous = item.pop("_retry", None)
    item["retryable"] = False
    try:
        check = await asyncio.to_thread(_prepare, name, args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        item.update(status="failed", evidence="无法确认工作区路径、原文件或操作参数，未执行")
        return "Error: " + item["evidence"]
    if previous and check != previous["check"]:
        item.update(status="pending_verification", evidence="文件已变化，未重复执行写入")
        return "Error: " + item["evidence"]

    item["attempts"] += 1
    uncertain = False
    try:
        if previous:
            result = await MCP_CLIENT.call_tool(name, args, guard=previous["check"])
        else:
            result = await MCP_CLIENT.call_tool(name, args)
    except Exception as error:
        uncertain = True
        result = f"Error executing {name}: {error}"
    try:
        await asyncio.to_thread(_verify_change, item, check, result, uncertain)
    except (OSError, ValueError, RuntimeError):
        item.update(status="pending_verification", evidence="无法读取变更后的文件或备份")

    # 有可计算的目标内容、已确认未写入并仍有重试额度时，才保留重试参数。
    if (item["status"] == "failed" and "expected" in check and
            item["attempts"] <= MAX_WRITE_RETRIES and check["before"] != check["expected"]):
        item.update(retryable=True, _retry={"call": tc, "check": check})
    if item["status"] == "succeeded" and is_tool_error_result(result):
        return item["evidence"]
    if item["status"] == "pending_verification":
        return "Error: " + item["evidence"]
    return result
