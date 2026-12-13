import asyncio
import unittest
from unittest.mock import patch

from tests._env import TEST_API_KEY

from fastapi.testclient import TestClient
import httpx

from app.checker import probe
from app.config import settings
from app.db import Base, engine
from app.main import app


class AuthAndSsrfProtectionTest(unittest.TestCase):
    def setUp(self):
        settings.api_key = TEST_API_KEY
        settings.allow_private_targets = False
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.client = TestClient(app, raise_server_exceptions=False)
        self.headers = {"X-API-Key": TEST_API_KEY}

    def test_management_endpoints_require_api_key_and_fail_closed(self):
        # Missing credentials -> 401
        self.assertEqual(self.client.get("/targets").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/targets",
                json={"name": "t", "url": "https://example.com/"},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.patch("/targets/1", json={"enabled": False}).status_code,
            401,
        )
        self.assertEqual(self.client.delete("/targets/1").status_code, 401)

        # Wrong credentials -> 403
        self.assertEqual(
            self.client.get("/targets", headers={"X-API-Key": "wrong-key"}).status_code,
            403,
        )

        # Unset server API_KEY -> 503 (Fail-Closed)
        settings.api_key = None
        self.assertEqual(
            self.client.get("/targets", headers=self.headers).status_code,
            503,
        )

        # Public read endpoints remain accessible without API key
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/metrics").status_code, 200)

        # Valid Bearer token also succeeds
        settings.api_key = TEST_API_KEY
        with patch("app.main.validate_target_url"):
            created = self.client.post(
                "/targets",
                json={"name": "ok", "url": "https://example.com/"},
                headers={"Authorization": f"Bearer {TEST_API_KEY}"},
            )
        self.assertEqual(created.status_code, 200)
        listed = self.client.get("/targets", headers=self.headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()), 1)

    def test_ssrf_blocks_internal_private_and_metadata_destinations(self):
        restricted_urls = [
            "http://127.0.0.1:8000/metrics",
            "http://localhost:9090/",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.100.100.200/latest/meta-data/",
            "http://10.0.0.5/internal",
            "http://192.168.1.1/admin",
            "http://[::1]:8000/",
            "http://[::ffff:127.0.0.1]:8000/",
            "http://kubernetes.default.svc.cluster.local/",
        ]
        for bad_url in restricted_urls:
            resp = self.client.post(
                "/targets",
                json={"name": "ssrf", "url": bad_url},
                headers=self.headers,
            )
            self.assertEqual(resp.status_code, 400, msg=f"Expected 400 for {bad_url}")

        # Also block PATCH updating an existing safe target to an internal URL
        with patch("app.main.validate_target_url"):
            created = self.client.post(
                "/targets",
                json={"name": "safe", "url": "https://example.com/"},
                headers=self.headers,
            )
            tid = created.json()["id"]

        patched_bad = self.client.patch(
            f"/targets/{tid}",
            json={"url": "http://169.254.169.254/latest/meta-data/"},
            headers=self.headers,
        )
        self.assertEqual(patched_bad.status_code, 400)

    def test_probe_blocks_redirect_to_internal_metadata_ip(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )

        async def _run():
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                with patch(
                    "app.security.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
                ):
                    res = await probe(
                        "https://public-redirect.example.com/",
                        timeout_ms=2000,
                        client=client,
                        allow_private=False,
                    )
                self.assertFalse(res["ok"])
                self.assertIsNone(res["status_code"])
                self.assertIn("UnsafeTargetUrlError", res["error"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
