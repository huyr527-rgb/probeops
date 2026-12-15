import asyncio
from datetime import datetime, timezone
import time
import unittest
from unittest.mock import patch

from tests._env import TEST_API_KEY

import httpx
from sqlalchemy import func, select

from app.config import settings
from app.db import Base, SessionLocal, engine
from app.models import Check, Target
from app.worker import ProbeScheduler, run_once


class NonBlockingSchedulerTest(unittest.TestCase):
    def setUp(self):
        settings.api_key = TEST_API_KEY
        settings.allow_private_targets = False
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)

    def test_100_instant_targets_do_not_incur_linear_stagger_delay(self):
        db = SessionLocal()
        try:
            for i in range(100):
                db.add(
                    Target(
                        name=f"fast-{i}",
                        url=f"https://fast-{i}.example.test/health",
                        interval_sec=5,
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
                with (
                    patch("app.checker.validate_target_url"),
                    patch(
                        "app.worker.get_redis_master",
                        side_effect=RuntimeError("no redis"),
                    ),
                ):
                    started = time.perf_counter()
                    count = await run_once(
                        client=client,
                        now=datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc),
                    )
                    elapsed = time.perf_counter() - started
                    self.assertEqual(count, 100)
                    # Previously 100 targets took >= 9.9s due to i * 0.1s delay.
                    self.assertLess(elapsed, 4.0)

        asyncio.run(_exec())

        db = SessionLocal()
        try:
            total = db.execute(select(func.count()).select_from(Check)).scalar_one()
        finally:
            db.close()
        self.assertEqual(total, 100)

    def test_slow_in_flight_target_does_not_block_subsequent_ticks_or_duplicate(self):
        db = SessionLocal()
        try:
            slow = Target(
                name="slow-svc",
                url="https://slow.example.test/health",
                interval_sec=5,
                timeout_ms=10000,
                enabled=True,
            )
            fast = Target(
                name="fast-svc",
                url="https://fast.example.test/health",
                interval_sec=5,
                timeout_ms=2000,
                enabled=True,
            )
            db.add_all([slow, fast])
            db.commit()
            slow_id = slow.id
            fast_id = fast.id
        finally:
            db.close()

        slow_release = asyncio.Event()
        probe_calls: list[str] = []

        async def fake_probe(
            url: str, timeout_ms: int, client: httpx.AsyncClient | None = None
        ) -> dict:
            probe_calls.append(url)
            if "slow.example.test" in url:
                await slow_release.wait()
            return {"ok": True, "status_code": 200, "latency_ms": 12, "error": None}

        async def _exec():
            async with httpx.AsyncClient() as client:
                scheduler = ProbeScheduler(client=client, max_concurrency=10)
                with (
                    patch("app.worker.probe", side_effect=fake_probe),
                    patch(
                        "app.worker.get_redis_master",
                        side_effect=RuntimeError("no redis"),
                    ),
                ):
                    t0 = datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc)
                    # Tick 1: dispatches both slow and fast without waiting for slow to finish
                    tick_start = time.perf_counter()
                    dispatched_1 = await scheduler.tick(now=t0)
                    tick_elapsed = time.perf_counter() - tick_start
                    self.assertEqual(dispatched_1, 2)
                    self.assertLess(tick_elapsed, 1.0)

                    # Allow fast task to complete while slow task remains blocked
                    for _ in range(30):
                        if scheduler.in_flight_count == 1:
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(scheduler.in_flight_count, 1)

                    # Tick 2 (+1s): slow is still in flight (must NOT duplicate), fast is not yet due (1s < 5s)
                    dispatched_2 = await scheduler.tick(
                        now=datetime(2026, 6, 10, 12, 0, 1, tzinfo=timezone.utc)
                    )
                    self.assertEqual(dispatched_2, 0)

                    # Backdate fast target's first check to t0 so t0 + 6s makes fast due while slow is STILL in flight!
                    def _backdate_fast():
                        s = SessionLocal()
                        try:
                            chk = s.execute(
                                select(Check).where(Check.target_id == fast_id)
                            ).scalar_one()
                            chk.ts = t0
                            s.commit()
                        finally:
                            s.close()

                    await asyncio.to_thread(_backdate_fast)

                    # Tick 3 (+6s): fast is due and gets scheduled immediately even though slow is still hanging!
                    dispatched_3 = await scheduler.tick(
                        now=datetime(2026, 6, 10, 12, 0, 6, tzinfo=timezone.utc)
                    )
                    self.assertEqual(dispatched_3, 1)

                    # Unblock slow probe and drain all tasks cleanly
                    slow_release.set()
                    await scheduler.drain()
                    self.assertEqual(scheduler.in_flight_count, 0)

        asyncio.run(_exec())

        # Slow ran once (deduplicated while in flight), fast ran twice on schedule!
        self.assertEqual(probe_calls.count("https://slow.example.test/health"), 1)
        self.assertEqual(probe_calls.count("https://fast.example.test/health"), 2)

        db = SessionLocal()
        try:
            slow_checks = db.execute(
                select(func.count())
                .select_from(Check)
                .where(Check.target_id == slow_id)
            ).scalar_one()
            fast_checks = db.execute(
                select(func.count())
                .select_from(Check)
                .where(Check.target_id == fast_id)
            ).scalar_one()
        finally:
            db.close()
        self.assertEqual(slow_checks, 1)
        self.assertEqual(fast_checks, 2)


if __name__ == "__main__":
    unittest.main()
