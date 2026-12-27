import json
from functools import wraps

from fastmcp.exceptions import ToolError

from .storage.backend import ConnectorOffline, DatabaseChanged, WriteUnconfirmed

BLOCKED = {
    "LOGIN_REQUIRED",
    "VERIFICATION_REQUIRED",
    "RATE_LIMITED",
    "LOGIN_BLOCKED",
    "ROLE_MISMATCH",
    "HUMAN_TAKEOVER_REQUIRED",
}
CONTACT = {
    "boss_greet_by_index",
    "boss_send_greeting",
    "boss_seeker_greet_job",
    "boss_seeker_reply_chat",
}
CODES = {
    "risk_control": "VERIFICATION_REQUIRED",
    "login_required": "LOGIN_REQUIRED",
    "rate_limit": "RATE_LIMITED",
    "blocked_about_blank": "LOGIN_BLOCKED",
    "timeout": "LOGIN_TIMEOUT",
    "unknown": "CONTACT_UNCONFIRMED",
    "role_mismatch": "ROLE_MISMATCH",
    "human_takeover_required": "HUMAN_TAKEOVER_REQUIRED",
}
DEFAULTS = {
    "boss_login": "LOGIN_FAILED",
    "boss_search_candidates": "SEARCH_FAILED",
    "boss_multi_search": "SEARCH_FAILED",
    "boss_view_candidate": "VIEW_FAILED",
    "boss_view_by_index": "VIEW_FAILED",
    "boss_view_by_expect_id": "VIEW_FAILED",
    "boss_greet_by_index": "CONTACT_FAILED",
    "boss_send_greeting": "CONTACT_FAILED",
    "boss_reload": "RELOAD_FAILED",
    "boss_seeker_login": "LOGIN_FAILED",
    "boss_seeker_search_jobs": "SEARCH_FAILED",
    "boss_seeker_recommend_jobs": "SEARCH_FAILED",
    "boss_seeker_view_job": "VIEW_FAILED",
    "boss_seeker_sync_chats": "SYNC_FAILED",
    "boss_seeker_read_chat": "VIEW_FAILED",
    "boss_seeker_greet_job": "CONTACT_FAILED",
    "boss_seeker_reply_chat": "CONTACT_FAILED",
    "boss_seeker_reload": "RELOAD_FAILED",
}


def problem(code, message, **extra):
    status = "blocked" if code in BLOCKED else "error"
    if code in {"CONTACT_UNCONFIRMED", "WRITE_UNCONFIRMED"}:
        status = "unknown"
    return {
        "status": status,
        "error_code": code,
        "retryable": code == "READ_BUSY",
        "requires_user_action": code
        not in {"INVALID_ARGUMENT", "NOT_FOUND", "READ_BUSY"},
        "message": message,
        **extra,
    }


def _normalize(name, result):
    if name not in DEFAULTS:
        return result
    head = result[0] if isinstance(result, list) and result else result
    if not isinstance(head, dict) or "error_code" in head:
        return result
    status = head.get("status")
    error = head.get("error")
    if head.get("needs_verification"):
        code = "VERIFICATION_REQUIRED"
    elif error or status in ("error", "timeout", "unknown", "blocked_about_blank"):
        code = CODES.get(error) or CODES.get(status) or DEFAULTS[name]
    else:
        return result
    message = (
        head.get("message")
        or (error if error not in CODES else None)
        or "操作未完成，请核对当前页面及权限。"
    )
    issue = {**head, **problem(code, message)}
    if status and status != issue["status"]:
        issue["original_status"] = status
    return [issue, *result[1:]] if isinstance(result, list) else issue


def storage_failure(exc):
    if isinstance(exc, WriteUnconfirmed):
        return problem(
            "WRITE_UNCONFIRMED",
            "写入结果未知，请人工查询实际记录，禁止自动重试。",
            operation_id=exc.operation_id,
        )
    if isinstance(exc, ConnectorOffline):
        return problem("CONNECTOR_OFFLINE", "连接器离线，请检查已配对设备和网络。")
    return problem("STORAGE_ERROR", "数据不可用，请检查存储连接、权限和磁盘空间。")


def _failure(name, exc):
    if isinstance(exc, (WriteUnconfirmed, ConnectorOffline)):
        return storage_failure(exc)
    if isinstance(exc, DatabaseChanged):
        return problem("DATA_CONFLICT", "数据库已变化，请重新读取记录，核对后再操作。")
    if isinstance(exc, ToolError):
        return problem("INVALID_ARGUMENT", str(exc))
    if name in CONTACT:
        return problem(
            "CONTACT_UNCONFIRMED", "结果无法核实，请人工检查会话，不要重复发送。"
        )
    if isinstance(exc, BlockingIOError) and name in (
        "boss_query_db",
        "boss_pipeline_status",
        "boss_seeker_query_jobs",
        "boss_seeker_query_chats",
        "boss_seeker_status",
    ):
        return problem("READ_BUSY", "本地读取暂不可用，请稍后重试一次。")
    if isinstance(exc, (TimeoutError, RuntimeError)):
        return problem(
            "BROWSER_UNAVAILABLE", "浏览器操作未完成，请检查连接及页面状态。"
        )
    return storage_failure(exc)


def guarded(fn):
    @wraps(fn)
    async def invoke(*args, **kwargs):
        try:
            result = await fn(*args, **kwargs)
        except (
            ToolError,
            DatabaseChanged,
            OSError,
            json.JSONDecodeError,
            RuntimeError,
        ) as exc:
            issue = _failure(fn.__name__, exc)
            if fn.__name__ in CONTACT:
                return issue
            raise ToolError(json.dumps(issue, ensure_ascii=False)) from exc
        return _normalize(fn.__name__, result)

    return invoke
