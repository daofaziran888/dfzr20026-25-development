"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None
    # 结案补登会返回可接续的待核结果与对账回执。其余模块不填这些字段。
    status: str | None = None
    pending: bool | None = None
    receipt: str | None = None
    closure: dict[str, Any] | None = None
    backfill: dict[str, Any] | None = None
    backfills: list[dict[str, Any]] | None = None
    verification: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    """动作请求。

    除动作名外还接受结案补登凭据：派发任务号、领取令牌、业务回执以及
    补登对账回执。使用中文键或英文键都可以，未知字段会被服务层忽略，
    以免旧客户端因多传字段而失败。
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    action: str
    remark: str | None = None
    entry_id: int | None = Field(
        default=None,
        validation_alias=AliasChoices("entry_id", "监察单ID", "监察单id"),
        serialization_alias="entry_id",
    )
    task_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "task_id", "任务编号", "派发任务号", "dispatch_task_id", "task_no"
        ),
        serialization_alias="task_id",
    )
    token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("token", "领取令牌", "回执令牌", "lease_token"),
        serialization_alias="token",
    )
    reconcile_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "reconcile_token", "补登对账回执", "对账回执", "backfill_receipt"
        ),
        serialization_alias="reconcile_token",
    )
    receipt: dict[str, Any] | None = Field(
        default=None,
        validation_alias=AliasChoices("receipt", "业务回执", "回执", "dispatch_receipt"),
        serialization_alias="receipt",
    )
    supervision_object: str | None = Field(
        default=None,
        validation_alias=AliasChoices("supervision_object", "监察对象", "object"),
        serialization_alias="supervision_object",
    )
    worker: str | None = Field(
        default=None,
        validation_alias=AliasChoices("worker", "接收者", "原接收者"),
        serialization_alias="worker",
    )
    completed_at: str | None = Field(
        default=None,
        validation_alias=AliasChoices("completed_at", "办结时刻", "完成时间"),
        serialization_alias="completed_at",
    )
    result: str | None = Field(
        default=None,
        validation_alias=AliasChoices("result", "回执结果", "办结结果"),
        serialization_alias="result",
    )
    summary: str | None = Field(
        default=None,
        validation_alias=AliasChoices("summary", "回执摘要", "详情摘要"),
        serialization_alias="summary",
    )


class ClosureBackfillPayload(ActionPayload):
    """结案补登请求：动作名可省略。"""

    action: str = "结案补登"
    supervision_id: int | None = Field(
        default=None,
        validation_alias=AliasChoices("supervision_id", "监察单ID", "监察单id"),
        serialization_alias="supervision_id",
    )
