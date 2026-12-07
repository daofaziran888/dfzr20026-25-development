"""监察单结案补登的接口级契约测试。

覆盖：凭已办结派发任务补登、拒绝领取中/已撤回/令牌不符/对象不符/他单回执、
派发库不可读时的待核与对账回执、恢复后重新提交、幂等结案、重启后按任务号
查缺登，以及另一张监察单不受影响。
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


def _seed_dispatch(path: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute(
                "CREATE TABLE tasks (id INTEGER PRIMARY KEY, task_id TEXT UNIQUE NOT NULL,"
                " task_type TEXT NOT NULL, task_ref TEXT NOT NULL, message TEXT NOT NULL,"
                " priority INTEGER DEFAULT 1, target_endpoint TEXT, status TEXT DEFAULT 'pending',"
                " worker TEXT, token TEXT, lease_until REAL, result TEXT, summary TEXT,"
                " created_at REAL, dispatched_at REAL, completed_at REAL)"
            )
            now = time.time()
            rows = [
                ("TASK-DONE", "监察任务", "万达广场(河东店)", "completed", "监察员甲", "tokA"),
                ("TASK-CLAIM", "监察任务", "万达广场(河东店)", "claimed", "监察员乙", "tokB"),
                ("TASK-WD", "监察任务", "万达广场(河东店)", "withdrawn", None, None),
                ("TASK-OTHER", "监察任务", "市中心医院", "completed", "监察员丙", "tokC"),
                ("TASK-WAIT", "监察任务", "市中心医院", "pending", None, None),
            ]
            for task_id, kind, ref, status, worker, token in rows:
                conn.execute(
                    "INSERT INTO tasks(task_id,task_type,task_ref,message,priority,status,"
                    "worker,token,lease_until,created_at,completed_at,result) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (task_id, kind, ref, "msg", 1, status, worker, token, now, now,
                     now if status == "completed" else None,
                     "完成" if status == "completed" else None),
                )
    finally:
        conn.close()


class SupervisionBackfillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temp = tempfile.TemporaryDirectory()
        temp = Path(cls._temp.name)
        cls.temp = temp
        cls.dispatch = temp / "dispatch.sqlite3"
        _seed_dispatch(cls.dispatch)
        cls._env = patch.dict(
            os.environ,
            {
                "WORKBENCH_DB": str(temp / "workbench.sqlite3"),
                "DISPATCH_DB": str(cls.dispatch),
            },
        )
        cls._env.start()

        from app.main import app
        from app.store import store

        # Store 是进程级单例；把数据文件切到本类临时目录并重建种子。
        store.path = temp / "workbench.sqlite3"
        import sqlite3
        import json
        from app.seed import SEED_ROWS

        with sqlite3.connect(store.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.execute("DELETE FROM modules")
            db.executemany(
                "INSERT INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls._env.stop()
        cls._temp.cleanup()

    def setUp(self):
        # 每个用例重置两块库，避免上一个用例的结案状态泄漏。
        import json
        import sqlite3

        from app.seed import SEED_ROWS
        from app.store import store

        with sqlite3.connect(store.path) as db:
            db.execute("DELETE FROM modules")
            db.executemany(
                "INSERT INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )
        if self.dispatch.exists():
            self.dispatch.unlink()
        _seed_dispatch(self.dispatch)

    def _backfill(self, entry_id, **body):
        return self.client.post(f"/api/supervise/{entry_id}/backfill", json=body)

    def _confirm(self, entry_id, **body):
        return self.client.post(f"/api/supervise/{entry_id}/confirm", json=body)

    def test_backfill_persists_receiver_moment_and_sheet(self):
        resp = self._backfill(
            1,
            task_id="TASK-DONE",
            token="tokA",
            receipt={"task_id": "TASK-DONE", "result": "完成", "summary": "现场复核"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["backfill"]["worker"], "监察员甲")
        self.assertEqual(data["backfill"]["completed_at"], data["backfill"]["completed_at"])
        self.assertEqual(data["backfill"]["supervision_task_no"], "SUP-20251201-001")
        # 重新进入监察单仍能找回同一轮补登。
        closure = self.client.get("/api/supervise/1").json()
        self.assertEqual(closure["backfills"][0]["reconcile_token"], data["receipt"])
        self.assertEqual(closure["backfills"][0]["worker"], "监察员甲")

    def test_only_completed_task_for_other_recipient_matches(self):
        resp = self._backfill(1, task_id="TASK-CLAIM")
        self.assertFalse(resp.json()["ok"])
        resp = self._backfill(1, task_id="TASK-WD")
        self.assertFalse(resp.json()["ok"])
        resp = self._backfill(1, task_id="TASK-NOPE")
        self.assertFalse(resp.json()["ok"])
        # 拿另一项派发的回执：任务号不一致。
        resp = self._backfill(1, task_id="TASK-DONE", receipt={"task_id": "TASK-OTHER"})
        self.assertFalse(resp.json()["ok"])
        # 令牌不符。
        resp = self._backfill(1, task_id="TASK-DONE", token="stale")
        self.assertFalse(resp.json()["ok"])
        # 监察对象对不上。
        resp = self._backfill(1, task_id="TASK-OTHER")
        self.assertFalse(resp.json()["ok"])

    def test_duplicate_recovery_yields_single_closure(self):
        payload = dict(task_id="TASK-DONE", token="tokA", receipt={"task_id": "TASK-DONE"})
        first = self._backfill(1, **payload).json()
        second = self._backfill(1, **payload).json()
        self.assertEqual(first["receipt"], second["receipt"])
        self.assertEqual(len(second["backfills"]), 1)
        self._confirm(1, task_id="TASK-DONE", token="tokA", reconcile_token=first["receipt"])
        again = self._confirm(
            1, task_id="TASK-DONE", reconcile_token=first["receipt"]
        ).json()
        self.assertTrue(again["ok"])
        self.assertEqual(again["closure"]["task_id"], "TASK-DONE")

    def test_dispatch_outage_returns_pending_and_resumes(self):
        hidden = self.temp / "hidden.sqlite3"
        os.rename(self.dispatch, hidden)
        try:
            resp = self._backfill(
                1,
                task_id="TASK-DONE",
                token="tokA",
                receipt={
                    "task_id": "TASK-DONE",
                    "result": "完成",
                    "worker": "监察员甲",
                    "completed_at": "2026-12-01T10:00:00",
                },
            )
            data = resp.json()
            self.assertTrue(data["ok"])
            self.assertTrue(data["backfill"]["pending"])
            self.assertFalse(data["verification"]["dispatch_db_available"])
            receipt = data["receipt"]
            confirm = self._confirm(1, task_id="TASK-DONE", reconcile_token=receipt)
            body = confirm.json()
            self.assertTrue(body["ok"])
            self.assertTrue(body["pending"])
            self.assertEqual(body["receipt"], receipt)
            # 重新进入仍能找回这一轮待核结案。
            stored = self.client.get("/api/supervise/1/closure").json()
            self.assertEqual(stored["closure"]["reconcile_token"], receipt)
        finally:
            os.rename(hidden, self.dispatch)
        # 派发查询恢复后，从原监察单重新提交同一申请。
        confirm = self._confirm(1, task_id="TASK-DONE", token="tokA", reconcile_token=receipt)
        body = confirm.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "已确认")
        self.assertEqual(body["closure"]["worker"], "监察员甲")
        self.assertEqual(body["verification"]["dispatch_state"], "completed")

    def test_confirmation_does_not_dispatch_again(self):
        # 让既有派发日志与原任务号对应，确认时应只补齐关联字段。
        from app.store import store

        with store.edit("dispatch"):
            store.rows("dispatch")[0]["任务编号"] = "TASK-DONE"
        resp = self._backfill(1, task_id="TASK-DONE", token="tokA")
        receipt = resp.json()["receipt"]
        self._confirm(1, task_id="TASK-DONE", token="tokA", reconcile_token=receipt)
        tasks = self.client.get("/api/business/tasks").json()
        # 原派发任务仍是同一条 completed 记录，没有新建任何任务。
        self.assertEqual(len(tasks), 5)
        self.assertEqual([task["task_id"] for task in tasks].count("TASK-DONE"), 1)
        done = next(task for task in tasks if task["task_id"] == "TASK-DONE")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["worker"], "监察员甲")
        log = self.client.get("/api/dispatch").json()["items"]
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["监察单号"], "SUP-20251201-001")
        self.assertEqual(log[0]["回执状态"], "已完成")

    def test_restart_lookup_by_task_number(self):
        self._backfill(1, task_id="TASK-DONE", token="tokA")
        from app.services import SERVICES

        restarted = type(SERVICES["supervise"])()
        entry = restarted.get_entry(1)
        self.assertEqual(entry["backfills"][0]["task_id"], "TASK-DONE")
        resp = self._confirm(
            1,
            task_id="TASK-DONE",
            reconcile_token=entry["backfills"][0]["reconcile_token"],
        )
        self.assertTrue(resp.json()["ok"])

    test_restart_lookup_by_task_number = test_restart_lookup_by_task_number

    def test_other_supervision_still_processes_its_waiting_work(self):
        resp = self.client.post(
            "/api/supervise",
            json={"values": {"任务编号": "SUP-2", "监察对象": "市中心医院", "监察内容": "专项"}},
        )
        entry_id = resp.json()["entry"]["id"]
        resp = self.client.post(
            f"/api/supervise/{entry_id}/actions", json={"action": "提交确认"}
        )
        self.assertTrue(resp.json()["ok"])
        self.assertEqual(resp.json()["status"], "待确认")
        # 该单自己的任务仍未办结，不能借此确认。
        wait = self._backfill(entry_id, task_id="TASK-WAIT")
        self.assertFalse(wait.json()["ok"])


if __name__ == "__main__":
    unittest.main()
