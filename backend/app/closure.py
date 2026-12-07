"""结案补登共用的派发任务查询与回执归一化工具。

派发数据库可能暂时不可读。这里把“数据库不可用”和“任务不存在/未办结”
区分开，让监察单在派发查询暂时失败时仍然可以登记待核补登。
"""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import sqlite3
from typing import Any

COMPLETED_STATES = {
    "completed", "complete", "done", "finished", "success", "succeeded",
    "已办结", "已完成", "成功",
}
CLAIMED_STATES = {
    "claimed", "claim", "running", "in_progress", "processing", "executing",
    "领取中", "领取", "执行中", "处理中",
}
WITHDRAWN_STATES = {
    "withdrawn", "withdraw", "cancelled", "canceled", "revoked", "aborted",
    "已撤回", "撤回", "已取消", "取消",
}
PENDING_STATES = {"pending", "queued", "ready", "待领取", "待派发", "排队中"}


def dispatch_path() -> Path:
    return Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _iso(epoch: Any) -> str | None:
    try:
        value = float(epoch)
    except (TypeError, ValueError):
        return str(epoch) if epoch not in (None, "") else None
    if value <= 0:
        return None
    return datetime.fromtimestamp(value).isoformat()


def _state_for_tasks(row: dict[str, Any]) -> str:
    raw = str(row.get("status") or "").strip()
    lowered = raw.casefold()
    if lowered in WITHDRAWN_STATES:
        return "withdrawn"
    if lowered in COMPLETED_STATES:
        return "completed"
    # 办结时间已写入但状态没来得及刷新，也视为已有成功办结事实。
    if row.get("completed_at") and lowered not in CLAIMED_STATES | WITHDRAWN_STATES:
        return "completed"
    if lowered in CLAIMED_STATES or (
        row.get("worker") and not row.get("completed_at")
    ):
        return "claimed"
    if lowered in PENDING_STATES:
        return "pending"
    return "unknown"


def _state_for_deliveries(row: dict[str, Any]) -> str:
    raw = str(row.get("state") or row.get("status") or "").strip()
    lowered = raw.casefold()
    if lowered in WITHDRAWN_STATES:
        return "withdrawn"
    if lowered in COMPLETED_STATES or bool(row.get("done")):
        return "completed"
    expires = row.get("expires") or 0
    try:
        expires_value = float(expires)
    except (TypeError, ValueError):
        expires_value = 0.0
    if row.get("worker") or row.get("token"):
        return "claimed"
    if expires_value and expires_value <= datetime.now().timestamp():
        return "pending"
    if lowered in CLAIMED_STATES:
        return "claimed"
    return "pending"


def _normalise_task(row: dict[str, Any], source: str) -> dict[str, Any]:
    completed_at_epoch = row.get("completed_at")
    if source == "deliveries":
        state = _state_for_deliveries(row)
        task_id = f"{row.get('id')}"
        task_ref = row.get("reference") or ""
        result = row.get("result") or ""
        summary = row.get("summary") or ""
        worker = row.get("worker")
        token = row.get("token")
        message = row.get("message") or ""
        task_type = "投递"
        completed_at_epoch = row.get("completed_at")
    else:
        state = _state_for_tasks(row)
        task_id = str(row.get("task_id") or row.get("id") or "")
        task_ref = row.get("task_ref") or ""
        result = row.get("result") or ""
        summary = row.get("summary") or ""
        worker = row.get("worker")
        token = row.get("token")
        message = row.get("message") or ""
        task_type = row.get("task_type") or ""
    return {
        "source": source,
        "id": row.get("id"),
        "task_id": task_id,
        "task_ref": task_ref,
        "task_type": task_type,
        "message": message,
        "state": state,
        "status": row.get("status") or row.get("state") or state,
        "status_raw": row.get("status") or row.get("state") or "",
        "worker": worker,
        "token": token,
        "result": result,
        "summary": summary,
        "created_at": _iso(row.get("created_at")),
        "created_at_epoch": row.get("created_at"),
        "completed_at": _iso(completed_at_epoch),
        "completed_at_epoch": completed_at_epoch,
        "lease_until": _iso(row.get("lease_until") or row.get("expires")),
        "lease_until_epoch": row.get("lease_until") or row.get("expires"),
        "raw": _row_dict(row),
    }


def load_dispatch_tasks() -> dict[str, Any]:
    """以只读方式读取两个派发数据库的任务快照。

    返回 ``available`` 表示本次是否能读到派发库。数据库不存在、无法打开、
    表结构缺失或读取中途出错都归为不可用；只有成功读到表且没有目标任务
    才是“任务不存在”。
    """
    path = dispatch_path()
    if not path.exists():
        return {"available": False, "reason": "派发数据库暂时不可读", "tasks": []}
    try:
        uri = f"file:{path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
    except Exception as exc:  # noqa: BLE001 - 传播为业务上的“暂不可用”
        return {
            "available": False,
            "reason": f"派发数据库暂时不可读：{type(exc).__name__}",
            "tasks": [],
        }
    try:
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        tasks: list[dict[str, Any]] = []
        if "tasks" in tables:
            for row in conn.execute("SELECT * FROM tasks ORDER BY id"):
                tasks.append(_normalise_task(_row_dict(row), "tasks"))
        if "deliveries" in tables:
            for row in conn.execute("SELECT * FROM deliveries ORDER BY id"):
                tasks.append(_normalise_task(_row_dict(row), "deliveries"))
        if not tasks and not ({"tasks", "deliveries"} & tables):
            return {
                "available": False,
                "reason": "派发数据库尚未初始化",
                "tasks": [],
            }
        return {"available": True, "reason": "", "tasks": tasks}
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "reason": f"派发数据库暂时不可读：{type(exc).__name__}",
            "tasks": [],
        }
    finally:
        conn.close()


def find_task(snapshot: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    wanted = str(task_id or "").strip()
    if not wanted:
        return None
    for task in snapshot.get("tasks", []):
        if str(task.get("task_id")) == wanted:
            return task
    # 兼容 /api/dispatch/jobs 返回的数字 id 与业务编号。
    for task in snapshot.get("tasks", []):
        if wanted in {str(task.get("id")), str(task.get("task_ref"))}:
            return task
        raw = task.get("raw") or {}
        if wanted == str(raw.get("task_id")):
            return task
    return None


def task_is_completed(task: dict[str, Any]) -> bool:
    return bool(task) and task.get("state") == "completed"


def task_is_claimed(task: dict[str, Any]) -> bool:
    return bool(task) and task.get("state") == "claimed"


def task_is_withdrawn(task: dict[str, Any]) -> bool:
    return bool(task) and task.get("state") == "withdrawn"


def iso_now() -> str:
    return datetime.now().isoformat(timespec="seconds")
