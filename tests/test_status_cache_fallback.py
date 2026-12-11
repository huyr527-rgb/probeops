import asyncio
import atexit
from datetime import datetime, timedelta, timezone
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

TEST_TMP_DIR = tempfile.mkdtemp(prefix="uptime-monitor-step1-")
DB_FILE = os.path.join(TEST_TMP_DIR, "uptime-step1.sqlite3")

os.environ["DATABASE_URL"] = f"sqlite:///{DB_FILE}"
os.environ["REDIS_SENTINEL_HOSTS"] = "10.255.255.1:26379"
os.environ["REDIS_MASTER_NAME"] = "mymaster"

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import func, select

from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Check, Target
from app.worker import load_due_targets, run_once


def _cleanup() -> None:
    try:
        engine.dispose()
    except Exception:
        pass
    shutil.rmtree(TEST_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)


class StepOneCompletionTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        try:
            target = Target(
                name="google",
                url="https://google.com/",
                interval_sec=30,
                timeout_ms=3000,
                enabled=True,
            )
            db.add(target)
            db.flush()
            db.add(
                Check(
                    target_id=target.id,
                    ts=datetime(2026, 5, 19, 11, 0, tzinfo=timezone.utc),
                    ok=True,
                    status_code=200,
                    latency_ms=123,
                    error=None,
                )
            )
            db.commit()
        finally:
            db.close()
        self.client = TestClient(app, raise_server_exceptions=False)

    def test_status_one_falls_back_to_db_when_cache_errors(self):
        with patch("app.main.cache_get_last", side_effect=RuntimeError("redis down")):
            response = self.client.get("/status/1")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["target_id"], 1)
        self.assertEqual(response.json()["status_code"], 200)
        self.assertTrue(response.json()["ok"])

    def test_status_falls_back_when_get_redis_master_raises(self):
        with patch("app.main.get_redis_master", side_effect=RuntimeError("sentinel down")):
            one = self.client.get("/status/1")
            many = self.client.get("/status")

        self.assertEqual(one.status_code, 200)
        self.assertEqual(many.status_code, 200)
        self.assertEqual(len(many.json()), 1)
        self.assertEqual(many.json()[0]["target_id"], 1)

    def test_update_and_delete_target_evict_redis_cache(self):
        fake_redis = MagicMock()
        with (
            patch("app.main.get_redis_master", return_value=fake_redis),
            patch("app.main.cache_evict_target") as evict_mock,
        ):
            r_patch = self.client.patch("/targets/1", json={"enabled": False})
            self.assertEqual(r_patch.status_code, 200)
            evict_mock.assert_called_once_with(fake_redis, 1)

            evict_mock.reset_mock()
            r_del = self.client.delete("/targets/1")
            self.assertEqual(r_del.status_code, 200)
            evict_mock.assert_called_once_with(fake_redis, 1)

    def test_worker_respects_target_interval_sec(self):
        base_ts = datetime(2026, 5, 19, 11, 0, tzinfo=timezone.utc)
        # 10s after check (< 30s interval_sec): should NOT be due
        not_due = load_due_targets(now=base_ts + timedelta(seconds=10))
        self.assertEqual(not_due, [])

        # 31s after check (>= 30s interval_sec): MUST be due
        due = load_due_targets(now=base_ts + timedelta(seconds=31))
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].id, 1)

    def test_worker_concurrent_run_once_isolated_sessions(self):
        db = SessionLocal()
        try:
            for i in range(8):
                db.add(
                    Target(
                        name=f"svc-{i}",
                        url=f"https://svc-{i}.example.test/",
                        interval_sec=30,
                        timeout_ms=2000,
                        enabled=True,
                    )
                )
            db.commit()
        finally:
            db.close()

        transport = httpx.MockTransport(lambda req: httpx.Response(200, text="ok"))

        async def _exec():
            async with httpx.AsyncClient(transport=transport) as client:
                with patch("app.worker.get_redis_master", side_effect=RuntimeError("no redis")):
                    # 8 brand-new targets (no checks yet) + 1 existing target due now => 9 due targets
                    count = await run_once(
                        client=client,
                        now=datetime(2026, 5, 19, 12, 0, tzinfo=timezone.utc),
                    )
                    self.assertEqual(count, 9)

        asyncio.run(_exec())

        db = SessionLocal()
        try:
            total_checks = db.execute(select(func.count()).select_from(Check)).scalar_one()
        finally:
            db.close()
        # 1 seeded check + 9 newly persisted concurrent checks = 10
        self.assertEqual(total_checks, 10)


if __name__ == "__main__":
    unittest.main()
