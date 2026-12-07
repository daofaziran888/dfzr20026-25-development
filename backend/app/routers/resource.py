"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import (
    ActionPayload,
    ActionResult,
    ClosureBackfillPayload,
    EntryPayload,
    PageResult,
)
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


def _dispatch_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    # 监察单服务支持带结案凭据的动作；其余服务沿用两参数动作契约。
    runner = getattr(service, "run_action", None)
    try:
        returned = runner(entry_id, payload.action.strip(), payload.model_dump())
    except TypeError:
        returned = runner(entry_id, payload.action.strip())
    if isinstance(returned, tuple) and len(returned) == 3:
        entry, message, extra = returned
        extra = extra or {}
        # 将服务层的“补登待核”结果与对账回执直接放在动作响应顶层，
        # 便于值班员凭回执接续；entry 内仍保留完整结案记录。
        if entry is not None:
            if entry.get("closure") is not None:
                extra.setdefault("closure", entry["closure"])
            if entry.get("backfills") is not None:
                extra.setdefault("backfills", entry["backfills"])
    else:
        entry, message = returned
        extra = {}
    if entry is None:
        return ActionResult(ok=False, message=message, **extra)
    return ActionResult(
        ok=True,
        message=message,
        entry=entry,
        status=entry.get("status"),
        pending=entry.get("pending"),
        **extra,
    )


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("﻿")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    return _dispatch_action(module, entry_id, payload)


@router.post("/supervise/{entry_id}/backfill", response_model=ActionResult)
def backfill_supervision(
    entry_id: int, payload: ClosureBackfillPayload
) -> ActionResult:
    """按已完成的派发任务为监察单补登结案依据。

    监察员凭业务回执确认原单；补登结果持久保存，重新进入监察单时可找回
    同一轮结案。派发库暂不可读时返回待核结果与补登对账回执。
    """
    return _dispatch_action("supervise", entry_id, payload)


@router.post("/supervise/backfill", response_model=ActionResult)
def backfill_supervision_by_task(payload: ClosureBackfillPayload) -> ActionResult:
    """重启后按原任务号查缺登：只接续有成功办结事实的派发任务。"""
    entry_id = payload.supervision_id or payload.entry_id
    if entry_id is None:
        raise HTTPException(400, detail="缺少监察单ID")
    return _dispatch_action("supervise", entry_id, payload)


@router.post("/supervise/{entry_id}/confirm", response_model=ActionResult)
def confirm_supervision(entry_id: int, payload: ClosureBackfillPayload) -> ActionResult:
    """凭补登对账回执提交监察单确认。"""
    payload.action = "提交监察单"
    return _dispatch_action("supervise", entry_id, payload)


@router.get("/supervise/{entry_id}/closure", response_model=dict)
def supervision_closure(entry_id: int) -> dict[str, Any]:
    """重新进入监察单时找回同一轮结案及采用的办结依据。"""
    service = require_service("supervise")
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"监察单 {entry_id} 不存在或已归档")
    return {
        "id": entry.get("id"),
        "status": entry.get("status"),
        "pending": entry.get("pending"),
        "任务编号": entry.get("任务编号"),
        "派发任务号": entry.get("派发任务号"),
        "closure": entry.get("closure"),
        "backfills": entry.get("backfills", []),
    }
