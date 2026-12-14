from datetime import datetime, timezone
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tests._env import TEST_API_KEY

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.config import settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Check, Target
from app.worker import DueTarget, load_due_targets, persist_check_result


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TargetConfigVersionIsolationTest(unittest.TestCase):
    def setUp(self):
        settings.api_key = TEST_API_KEY
        settings.allow_private_targets = False
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)

        db = SessionLocal()
        try:
            t = Target(
                name="primary-site",
                url="https://old.example.com/",
                interval_sec=60,
                timeout_ms=3000,
                enabled=True,
                config_version=1,
            )
            db.add(t)
            db.flush()
            db.add(
                Check(
                    target_id=t.id,
                    config_version=1,
                    ts=datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc),
                    ok=True,
                    status_code=200,
                    latency_ms=80,
                    error=None,
                )
            )
            db.commit()
        finally:
            db.close()

        self.client = TestClient(app, raise_server_exceptions=False)
        self.headers = {"X-API-Key": TEST_API_KEY}

    def test_editing_url_excludes_obsolete_db_and_cache_results_until_new_probe(self):
        with (
            patch("app.main.validate_target_url"),
            patch("app.main.get_redis_master", side_effect=RuntimeError("no redis")),
        ):
            # Before URL edit: DB fallback returns old URL's check (200)
            before = self.client.get("/status/1")
            self.assertEqual(before.status_code, 200)

            # Edit non-URL field (name): config_version unchanged, status preserved
            renamed = self.client.patch(
                "/targets/1",
                json={"name": "renamed-site"},
                headers=self.headers,
            )
            self.assertEqual(renamed.status_code, 200)
            self.assertEqual(self.client.get("/status/1").status_code, 200)

            # Edit URL: increments config_version and excludes old URL's check from current status!
            edited = self.client.patch(
                "/targets/1",
                json={"url": "https://new.example.com/"},
                headers=self.headers,
            )
            self.assertEqual(edited.status_code, 200)

            after_one = self.client.get("/status/1")
            after_list = self.client.get("/status")
            self.assertEqual(after_one.status_code, 404)
            self.assertEqual(after_one.json()["detail"], "no checks yet")
            self.assertEqual(after_list.status_code, 200)
            self.assertEqual(after_list.json(), [])

        # Even if stale version=1 payload remained in Redis, it is rejected!
        fake_redis = MagicMock()
        stale_cached = {
            "target_id": 1,
            "config_version": 1,
            "ts": "2026-06-01T10:00:00+00:00",
            "ok": True,
            "status_code": 200,
            "latency_ms": 80,
            "error": None,
        }
        with (
            patch("app.main.get_redis_master", return_value=fake_redis),
            patch("app.main.cache_get_last", return_value=stale_cached),
        ):
            self.assertEqual(self.client.get("/status/1").status_code, 404)
            self.assertEqual(self.client.get("/status").json(), [])

    def test_in_flight_old_probe_cannot_pollute_edited_target_status(self):
        # 1. Worker loads due target at config_version=1 before edit
        in_flight_due = DueTarget(
            id=1,
            url="https://old.example.com/",
            config_version=1,
            interval_sec=60,
            timeout_ms=3000,
        )

        # 2. While probe is in flight, user edits Target 1 URL -> config_version becomes 2
        with (
            patch("app.main.validate_target_url"),
            patch("app.main.get_redis_master", side_effect=RuntimeError("no redis")),
        ):
            resp = self.client.patch(
                "/targets/1",
                json={"url": "https://new.example.com/"},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 200)

        # 3. Edited target is immediately due for probing even within old 60s interval!
        due_after_edit = load_due_targets(
            now=datetime(2026, 6, 1, 10, 0, 5, tzinfo=timezone.utc)
        )
        self.assertEqual(len(due_after_edit), 1)
        self.assertEqual(due_after_edit[0].config_version, 2)
        self.assertEqual(due_after_edit[0].url, "https://new.example.com/")

        # 4. Old in-flight probe (version=1) finishes late: must NOT update Redis or appear in /status!
        with patch("app.worker.cache_set_last") as cache_set_mock:
            persist_check_result(
                in_flight_due,
                {"ok": False, "status_code": 502, "latency_ms": 500, "error": "HTTP 502"},
            )
            cache_set_mock.assert_not_called()

        with patch("app.main.get_redis_master", side_effect=RuntimeError("no redis")):
            self.assertEqual(self.client.get("/status/1").status_code, 404)
            self.assertEqual(self.client.get("/status").json(), [])

        # 5. New probe (version=2) finishes: now /status reflects new URL's result (204)
        fake_redis = MagicMock()
        with (
            patch("app.worker.get_redis_master", return_value=fake_redis),
            patch("app.worker.cache_set_last") as cache_set_mock,
        ):
            persist_check_result(
                due_after_edit[0],
                {"ok": True, "status_code": 204, "latency_ms": 35, "error": None},
            )
            cache_set_mock.assert_called_once()
            written_payload = cache_set_mock.call_args[0][2]
            self.assertEqual(written_payload["config_version"], 2)

        with patch("app.main.get_redis_master", side_effect=RuntimeError("no redis")):
            current_one = self.client.get("/status/1")
            self.assertEqual(current_one.status_code, 200)
            self.assertEqual(current_one.json()["status_code"], 204)

    def test_alembic_config_version_migration_upgrade_and_downgrade(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mig_db = os.path.join(tmpdir, "mig_v2.sqlite3")
            cfg = Config(os.path.join(REPO_ROOT, "alembic.ini"))
            cfg.set_main_option("script_location", os.path.join(REPO_ROOT, "migrations"))
            with patch.object(settings, "database_url", f"sqlite:///{mig_db}"):
                command.upgrade(cfg, "head")
                command.downgrade(cfg, "base")
                command.upgrade(cfg, "head")


if __name__ == "__main__":
    unittest.main()
