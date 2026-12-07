"""监察单结案服务：凭已完成的派发任务补登未记账的结案。

核心约束：
- 只有派发侧已有成功办结事实（status=completed 或已完成）的任务能用于确认。
- 领取中、已撤回、不存在的任务不能混入。
- 补登保留原接收者、办结时刻和监察单号；同一派发任务重复恢复只保留一份有效结案。
- 派发数据库暂时不可读时，补登以“待核”结果持久保存并发出对账回执，
  值班员可凭该回执提交监察单，取得可接续的待核结果。
"""
from __future__ import annotations

from typing import Any

from app.closure import (
    find_task,
    iso_now,
    load_dispatch_tasks,
    task_is_claimed,
    task_is_completed,
    task_is_withdrawn,
)
from app.services.base import BaseModuleService
from app.store import store

CONFIRM = "提交监察单"
BACKFILL = "结案补登"
SUBMIT = "提交确认"
WITHDRAW = "撤回记录"

CLOSURES_MODULE = "_supervise_closures"
LEDGER_MODULE = "_supervise_backfill_ledger"

ACTIVE_STATES = {"待核", "已确认", "待确认", "补登待核", "待核对", "暂存待核"}
VOID_STATES = {"已撤回", "作废", "已作废"}


class SuperviseService(BaseModuleService):
    MODULE = "supervise"
    ENTITY = "监察单"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["任务编号", "监察对象", "监察内容", "监察人员", "监察日期", "监察结论", "整改要求"]
    REQUIRED_FIELDS = ["任务编号", "监察对象", "监察内容"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        SUBMIT: "待确认",
        CONFIRM: "已确认",
        BACKFILL: "待核",
        WITHDRAW: "已撤回",
    }
    NEGATIVE_ACTIONS = [WITHDRAW]

    # ------------------------------------------------------------------ helpers
    def _ledger(self) -> list[dict[str, Any]]:
        return store.rows(LEDGER_MODULE)

    def _closures(self) -> list[dict[str, Any]]:
        return store.rows(CLOSURES_MODULE)

    @staticmethod
    def _active(rows: list[dict[str, Any]], task_id: str) -> list[dict[str, Any]]:
        return [
            row for row in rows
            if str(row.get("task_id")) == str(task_id)
            and row.get("status") not in VOID_STATES
        ]

    @staticmethod
    def _receipt_token(entry_id, task_id: str, pending: bool, seq: int = 1) -> str:
        return f"SUP-RCPT-{entry_id}-{task_id}-{'PENDING' if pending else 'FINAL'}-{seq}"

    def _public_closure(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        return {
            key: row.get(key)
            for key in (
                "task_id", "supervision_id", "supervision_task_no", "task_ref",
                "worker", "completed_at", "result", "summary", "status",
                "pending", "basis", "receipt", "reconcile_token", "created_at",
                "confirmed_at", "reconciled_at", "dispatch_id", "dispatch_source",
                "recovered_from", "ledger_id",
            )
            if key in row
        }

    def _entry_public(self, entry: dict[str, Any]) -> dict[str, Any]:
        result = dict(entry)
        result["closure"] = self._public_closure(self._closure_for_entry(entry))
        result["backfills"] = self._ledger_for_entry(entry)
        return result

    def _closure_for_entry(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        for row in self._closures():
            if row.get("supervision_id") == entry.get("id") and row.get("status") == "已确认":
                return row
        for row in self._ledger():
            if row.get("supervision_id") == entry.get("id") and row.get("status") in ACTIVE_STATES:
                return row
        return None

    def _ledger_for_entry(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            self._public_closure(row)
            for row in self._ledger()
            if row.get("supervision_id") == entry.get("id")
        ]

    @staticmethod
    def _nested_payload(payload: dict[str, Any]) -> dict[str, Any]:
        """把现场复核等嵌套字典里的派发凭据提升到顶层视图。"""
        merged: dict[str, Any] = {}
        for key, value in payload.items():
            if isinstance(value, dict):
                if any(k in value for k in ("task_id", "任务编号", "派发任务号", "token", "领取令牌")):
                    merged.update({k: v for k, v in value.items() if k not in merged})
        merged.update({k: v for k, v in payload.items() if not isinstance(v, dict)})
        return merged

    def _resolve_receipt(self, payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        receipt = payload.get("receipt")
        if not isinstance(receipt, dict):
            receipt = {}
        merged = dict(payload)
        if not receipt:
            for value in payload.values():
                if isinstance(value, dict) and any(
                    key in value for key in (
                        "回执", "回执结果", "回执时间", "task_id", "任务编号",
                        "领取令牌", "派发任务号", "办结时刻",
                    )
                ):
                    receipt = value
                    break
        if not (merged.get("task_id") or merged.get("dispatch_task_id")):
            lifted = self._nested_payload(payload)
            if lifted.get("task_id"):
                merged.setdefault("task_id", lifted["task_id"])
            if lifted.get("token"):
                merged.setdefault("token", lifted["token"])
        return merged, receipt

    @staticmethod
    def _task_id_from(entry, payload, receipt) -> str:
        return str(
            payload.get("task_id")
            or payload.get("dispatch_task_id")
            or receipt.get("task_id")
            or receipt.get("任务编号")
            or receipt.get("派发任务号")
            or entry.get("派发任务号")
            or ""
        ).strip()

    @staticmethod
    def _token_from(payload, receipt) -> str:
        return str(
            payload.get("token")
            or receipt.get("token")
            or receipt.get("领取令牌")
            or ""
        ).strip()

    @staticmethod
    def _field(source: dict, *names, default=""):
        for name in names:
            value = source.get(name)
            if value not in (None, ""):
                return str(value)
        return default

    def _object_matches(self, entry, task, object_name: str | None) -> bool:
        """核对监察对象：显式给出的监察对象必须与原单一致；
        公开任务引用可与监察对象或监察单号对应。"""
        explicit = str(object_name or "").strip()
        entry_object = str(entry.get("监察对象") or "").strip()
        if explicit and entry_object and explicit != entry_object:
            return False
        task_ref = str(task.get("task_ref") or "").strip()
        if not task_ref:
            return True
        candidates = {
            value for value in (entry_object, str(entry.get("任务编号") or "").strip())
            if value
        }
        if explicit:
            candidates.add(explicit)
        if not candidates:
            return True
        return any(candidate == task_ref for candidate in candidates)

    # ------------------------------------------------------------------- reads
    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        return self._entry_public(entry) if entry else None

    def list_entries(
        self, *, filters=None, keyword=None, status=None, page=1, size=20
    ) -> tuple[list[dict[str, Any]], int]:
        items, total = super().list_entries(
            filters=filters, keyword=keyword, status=status, page=page, size=size
        )
        # 过滤发生在分页前，这里只装饰当前页，避免改变既有分页契约。
        return [self._entry_public(item) for item in items], total

    # ---------------------------------------------------------------- creation
    def _create_entry(self, values: dict[str, Any]):
        entry, missing = super()._create_entry(values)
        if entry is None:
            return entry, missing
        entry["派发任务号"] = ""
        entry["clo_snapshot"] = {}
        return entry, missing

    # ----------------------------------------------------------------- actions
    def run_action(
        self, entry_id: int, action: str, payload: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
        """执行动作并返回 (监察单, 消息, 附加结果)。"""
        payload = payload or {}
        if action == BACKFILL:
            return self._backfill(entry_id, payload)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档", {}
        if action == CONFIRM:
            return self._confirm(entry_id, payload)
        return self._plain_action(entry_id, action)

    def _plain_action(self, entry_id, action):
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围", {}
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档", {}
            entry["status"] = target
            entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        public_entry = self._entry_public(entry)
        return public_entry, f"{self.ENTITY}已{action}", {
            "closure": public_entry.get("closure"),
            "backfills": public_entry.get("backfills"),
        }

    # --------------------------------------------------------------- backfill
    def _backfill(self, entry_id: int, payload: dict[str, Any]):
        entry = store.find(self.MODULE, entry_id)
        payload, receipt = self._resolve_receipt(payload)
        task_id = self._task_id_from(entry or {}, payload, receipt)
        if not task_id:
            return None, "缺少派发任务号，无法补登结案依据", {}
        if not entry:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档", {}

        snapshot = load_dispatch_tasks()
        receipt_task = self._field(receipt, "task_id", "任务编号", "派发任务号")
        if receipt_task and receipt_task != task_id:
            return None, "业务回执与原派发任务号不一致", {}
        incoming_token = self._token_from(payload, receipt)

        # 幂等：同一派发任务已有有效补登，直接返回原记录，不再产生第二份。
        with store.edit(LEDGER_MODULE):
            ledger = store.rows(LEDGER_MODULE)
            for row in self._active(ledger, task_id):
                if row.get("supervision_id") not in (None, entry_id):
                    return None, "该派发任务的结案已登记在其他监察单", {}
                # 重复恢复时凭同一回执取回；若新回执另有任务号或令牌，先核对。
                if incoming_token and row.get("token") and incoming_token != row.get("token"):
                    return None, "领取令牌与原派发任务不一致，不能补登结案", {}
                snapshot_now = load_dispatch_tasks() if snapshot.get("available") else snapshot
                task_now = find_task(snapshot_now, task_id) if snapshot_now.get("available") else None
                if task_now is not None and incoming_token and task_now.get("token") \
                        and incoming_token != task_now.get("token"):
                    return None, "领取令牌与原派发任务不一致，不能补登结案", {}
                if task_now is not None and not task_is_completed(task_now):
                    return None, "派发任务当前没有成功办结事实，不能补登结案", {}
                return (
                    self._entry_public(entry),
                    "该派发任务的结案补登已存在，返回原记录",
                    self._backfill_extra(row, snapshot_now, entry),
                )

            task = find_task(snapshot, task_id) if snapshot.get("available") else None
            if snapshot.get("available"):
                if task is None:
                    return None, f"派发任务 {task_id} 不存在，不能补登结案", {}
                if task_is_claimed(task):
                    return None, "派发任务仍在领取中，尚不能补登结案", {}
                if task_is_withdrawn(task):
                    return None, "派发任务已经撤回，不能补登结案", {}
                if not task_is_completed(task):
                    return None, "派发任务没有成功办结事实，不能补登结案", {}
                if incoming_token and task.get("token") and incoming_token != task.get("token"):
                    return None, "领取令牌与原派发任务不一致，不能补登结案", {}
                if not self._object_matches(entry, task, payload.get("supervision_object")):
                    return None, "监察对象与原派发任务对不上，不能补登结案", {}
            else:
                # 派发库暂不可读时无法核对派发侧，只能用业务回执里的一手凭据。
                # 回执自带的任务号已在上方比对；接收者和办结时刻随回执保留。
                if not (receipt or payload.get("worker") or payload.get("completed_at")):
                    return None, "派发库暂不可读，需要业务回执或接收者、办结时刻作为凭据", {}

            row = self._record_backfill(entry, ledger, task_id, task, snapshot, payload, receipt)
            entry_updates = self._entry_updates(
                entry, row, row.get("entry_status") or "待核", bool(row.get("pending"))
            )
            # 幂等键：同一派发任务只保留一份有效补登，后到者直接取回原结案。
            row["task_key"] = task_id
            row["supervision_key"] = f"{entry.get('id')}:{task_id}"

        self._apply_entry(entry_id, entry_updates)
        entry = store.find(self.MODULE, entry_id) or entry
        return (
            self._entry_public(entry),
            "结案补登已登记，待核对" if row["pending"] else "结案补登已登记，已核对",
            self._backfill_extra(row, snapshot, entry),
        )

    def _record_backfill(self, entry, ledger, task_id, task, snapshot, payload, receipt):
        seq = 1 + max(
            (
                int(row.get("seq") or 0)
                for row in ledger
                if row.get("task_id") == task_id and row.get("supervision_id") == entry.get("id")
            ),
            default=0,
        )
        dispatched = task or {}
        worker = self._field(
            dispatched, "worker",
            default=self._field(payload, "worker", "接收者", "原接收者",
                                default=self._field(receipt, "worker", "接收者", "worker_name")),
        )
        completed_at = self._field(
            dispatched, "completed_at",
            default=self._field(payload, "completed_at", "办结时刻", "完成时间",
                                default=self._field(receipt, "completed_at", "办结时刻", "完成时间")),
        )
        if not completed_at:
            completed_at = iso_now()
        result_text = self._field(receipt, "result", "回执结果", default=self._field(payload, "result"))
        summary_text = self._field(receipt, "summary", "回执摘要", "详情摘要",
                                   default=self._field(payload, "summary"))
        token = self._token_from(payload, receipt)
        pending = not snapshot.get("available")
        reconcile_token = (
            self._field(payload, "reconcile_token", "补登对账回执", "对账回执")
            or self._field(receipt, "reconcile_token", "对账回执")
            or self._receipt_token(entry.get("id"), task_id, pending, seq)
        )
        basis = (
            "业务回执(派发库暂不可读)" if pending
            else "派发回执"
        )
        row = {
            "id": max((int(r.get("id", 0)) for r in ledger), default=0) + 1,
            "task_id": task_id,
            "supervision_id": entry.get("id"),
            "supervision_task_no": entry.get("任务编号") or "",
            "task_ref": dispatched.get("task_ref") or entry.get("监察对象") or "",
            "dispatch_source": dispatched.get("source") or "unavailable",
            "dispatch_id": dispatched.get("id"),
            "worker": worker,
            "token": token,
            "completed_at": completed_at,
            "result": result_text,
            "summary": summary_text,
            "status": "待核" if pending else "待确认",
            "pending": pending,
            "basis": basis,
            "recovered_from": "receipt" if pending else "dispatch",
            "receipt": receipt,
            "reconcile_token": reconcile_token,
            "created_at": iso_now(),
            "seq": seq,
            "entry_status": "待核" if pending else "待确认",
        }
        ledger.append(row)
        return row

    def _entry_updates(self, entry, row, status_after, pending_after):
        snapshot = dict(entry.get("clo_snapshot") or {})
        snapshot.update({
            "task_id": row.get("task_id"),
            "worker": row.get("worker"),
            "completed_at": row.get("completed_at"),
            "supervision_task_no": entry.get("任务编号"),
            "reconcile_token": row.get("reconcile_token"),
        })
        return {
            "派发任务号": row.get("task_id"),
            "clo_snapshot": snapshot,
            "status": status_after,
            "pending": pending_after,
        }

    def _apply_entry(self, entry_id, updates):
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return
            entry.update(updates)

    @staticmethod
    def _backfill_extra(row, snapshot, entry):
        pending = bool(row.get("pending"))
        return {
            "receipt": row.get("reconcile_token"),
            "closure": None,
            "backfill": {
                "task_id": row.get("task_id"),
                "supervision_id": row.get("supervision_id"),
                "supervision_task_no": row.get("supervision_task_no"),
                "worker": row.get("worker"),
                "completed_at": row.get("completed_at"),
                "status": row.get("status"),
                "pending": pending,
                "basis": row.get("basis"),
                "reconcile_token": row.get("reconcile_token"),
                "recovered_from": row.get("recovered_from"),
            },
            "verification": {
                "dispatch_db_available": bool(snapshot.get("available")),
                "dispatch_db_reason": snapshot.get("reason", ""),
            },
        }

    # ---------------------------------------------------------------- confirm
    def _confirm(self, entry_id: int, payload: dict[str, Any]):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档", {}
        payload, receipt = self._resolve_receipt(payload)
        task_id = self._task_id_from(entry, payload, receipt)
        if not task_id:
            return None, "缺少派发任务号，无法确认监察单", {}
        receipt_task = self._field(receipt, "task_id", "任务编号", "派发任务号")
        if receipt_task and receipt_task != task_id:
            return None, "业务回执与原派发任务号不一致", {}
        reconcile_token = self._field(
            payload, "reconcile_token", "补登对账回执", "对账回执",
            default=self._field(receipt, "reconcile_token", "对账回执"),
        )
        incoming_token = self._token_from(payload, receipt)

        with store.edit(LEDGER_MODULE):
            ledger = store.rows(LEDGER_MODULE)
            active = self._active(ledger, task_id)
            if not active:
                return None, "缺少结案补登，请先凭派发回执补登", {}
            row = active[0]
            if reconcile_token and str(row.get("reconcile_token")) != reconcile_token:
                return None, "补登对账回执不匹配", {}
            if row.get("supervision_id") not in (None, entry_id):
                return None, "该派发任务的结案已登记在其他监察单", {}

            snapshot = load_dispatch_tasks()
            task = find_task(snapshot, task_id) if snapshot.get("available") else None

            # 无论补登是否待核，提交确认都必须以派发侧成功办结为依据。
            if not snapshot.get("available"):
                # 派发库仍不可读：不能完成确认，但返回可接续的待核结果与对账回执，
                # 值班员恢复后可凭同一回执重新提交。
                return (
                    self._entry_public(entry),
                    "派发库仍不可读，无法核对结案依据，补登保持待核；"
                    "可凭对账回执重新提交",
                    self._backfill_extra(row, snapshot, entry),
                )
            if task is None:
                return None, f"派发任务 {task_id} 不存在，不能确认监察单", {}
            if task_is_claimed(task):
                return None, "派发任务仍在领取中，不能确认监察单", {}
            if task_is_withdrawn(task):
                return None, "派发任务已经撤回，不能确认监察单", {}
            if not task_is_completed(task):
                return None, "派发任务没有成功办结事实，不能确认监察单", {}
            if incoming_token and task.get("token") and incoming_token != task.get("token"):
                return None, "领取令牌与原派发任务不一致，不能确认监察单", {}
            if not self._object_matches(entry, task, payload.get("supervision_object")):
                return None, "监察对象与原派发任务对不上，不能确认监察单", {}
            self._reconcile_row(row, task)
            row["status"] = "已确认"
            row["pending"] = False
            row["reconciled_at"] = iso_now()

        closure = self._upsert_closure(entry, row)
        self._apply_entry(
            entry_id,
            self._entry_updates(entry, row, "已确认", False) | {"confirmed": True},
        )
        self._sync_dispatch_log(entry, row)
        entry = store.find(self.MODULE, entry_id) or entry
        public_entry = self._entry_public(entry)
        message = (
            "派发查询已恢复，监察单已确认"
            if snapshot.get("available")
            else "监察单已确认"
        )
        extra = {
            "receipt": row.get("reconcile_token"),
            "closure": self._public_closure(closure),
            "backfill": self._backfill_extra(row, snapshot, entry).get("backfill"),
            "verification": {
                "dispatch_db_available": bool(snapshot.get("available")),
                "dispatch_db_reason": snapshot.get("reason", ""),
                "dispatch_state": (task or {}).get("state"),
            },
        }
        return public_entry, message, extra

    @staticmethod
    def _reconcile_row(row, task):
        if not task:
            return
        row["worker"] = row.get("worker") or task.get("worker") or ""
        row["completed_at"] = task.get("completed_at") or row.get("completed_at")
        row["basis"] = "派发回执(已核对)"
        row["dispatch_source"] = task.get("source") or row.get("dispatch_source")
        row["dispatch_id"] = task.get("id") or row.get("dispatch_id")
        row["task_ref"] = task.get("task_ref") or row.get("task_ref")

    def _upsert_closure(self, entry, row):
        task_id = str(row.get("task_id"))
        with store.edit(CLOSURES_MODULE):
            closures = store.rows(CLOSURES_MODULE)
            existing = None
            for closure in closures:
                if str(closure.get("task_id")) == task_id and closure.get("status") in ACTIVE_STATES:
                    existing = closure
                    break
            if existing is None:
                # 未被确认的补登不占用“有效结案”，换号接续同一轮。
                for closure in closures:
                    if str(closure.get("task_id")) == task_id:
                        existing = closure
                        break
            if existing is None:
                existing = {
                    "id": max((int(c.get("id", 0)) for c in closures), default=0) + 1,
                    "task_id": task_id,
                    "supervision_id": entry.get("id"),
                    "supervision_task_no": entry.get("任务编号") or row.get("supervision_task_no"),
                    "task_ref": row.get("task_ref"),
                    "worker": row.get("worker"),
                    "completed_at": row.get("completed_at"),
                    "result": row.get("result"),
                    "summary": row.get("summary"),
                    "status": "已确认",
                    "pending": False,
                    "basis": row.get("basis"),
                    "receipt": row.get("receipt"),
                    "reconcile_token": row.get("reconcile_token"),
                    "created_at": row.get("created_at"),
                    "confirmed_at": iso_now(),
                    "dispatch_id": row.get("dispatch_id"),
                    "dispatch_source": row.get("dispatch_source"),
                    "recovered_from": row.get("recovered_from"),
                    "ledger_id": row.get("id"),
                }
                closures.append(existing)
            else:
                existing.update({
                    "supervision_id": entry.get("id"),
                    "supervision_task_no": entry.get("任务编号") or row.get("supervision_task_no"),
                    "task_ref": row.get("task_ref") or existing.get("task_ref"),
                    "worker": row.get("worker") or existing.get("worker"),
                    "completed_at": row.get("completed_at") or existing.get("completed_at"),
                    "result": row.get("result") or existing.get("result"),
                    "summary": row.get("summary") or existing.get("summary"),
                    "status": "已确认",
                    "pending": False,
                    "basis": row.get("basis"),
                    "reconcile_token": row.get("reconcile_token"),
                    "confirmed_at": iso_now(),
                    "dispatch_id": row.get("dispatch_id"),
                    "dispatch_source": row.get("dispatch_source"),
                    "recovered_from": row.get("recovered_from"),
                    "ledger_id": row.get("id"),
                })
        row["closure_id"] = existing.get("id")
        return existing

    def _sync_dispatch_log(self, entry, row):
        """把同一结案同步回派发日志的既有记录，不新建、不重新派发。"""
        task_id = str(row.get("task_id"))
        try:
            with store.edit("dispatch"):
                for dispatch_row in store.rows("dispatch"):
                    if str(dispatch_row.get("任务编号")) != task_id:
                        continue
                    dispatch_row["监察单号"] = entry.get("任务编号")
                    dispatch_row["回执状态"] = "已完成"
                    dispatch_row["办结时刻"] = row.get("completed_at")
                    dispatch_row["补登对账回执"] = row.get("reconcile_token")
        except Exception:  # noqa: BLE001 - 对账失败不阻断监察单确认
            pass
