import asyncio
import unittest
from unittest.mock import patch

import httpx

from app.checker import probe


class ProbeHttpStatusSemanticsTest(unittest.TestCase):
    def _run_probe_for_responses(self, responses: list[httpx.Response]) -> dict:
        idx = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal idx
            resp = responses[idx]
            idx += 1
            return resp

        async def _exec() -> dict:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                with patch(
                    "app.security.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
                ):
                    return await probe(
                        "https://example.com/health",
                        timeout_ms=2000,
                        client=client,
                        allow_private=False,
                    )

        return asyncio.run(_exec())

    def test_2xx_statuses_are_marked_ok_without_error(self):
        for code in (200, 201, 204):
            res = self._run_probe_for_responses([httpx.Response(code, text="ok")])
            self.assertTrue(res["ok"], msg=f"Expected ok=True for HTTP {code}")
            self.assertEqual(res["status_code"], code)
            self.assertIsNone(res["error"])

    def test_4xx_and_5xx_statuses_are_marked_unavailable_with_http_error(self):
        for code in (400, 401, 403, 404, 429, 500, 502, 503):
            res = self._run_probe_for_responses([httpx.Response(code, text="fail")])
            self.assertFalse(res["ok"], msg=f"Expected ok=False for HTTP {code}")
            self.assertEqual(res["status_code"], code)
            self.assertEqual(res["error"], f"HTTP {code}")

    def test_3xx_redirect_to_200_succeeds_while_redirect_to_404_fails(self):
        ok_redirect = self._run_probe_for_responses(
            [
                httpx.Response(302, headers={"Location": "https://example.com/final"}),
                httpx.Response(200, text="ok"),
            ]
        )
        self.assertTrue(ok_redirect["ok"])
        self.assertEqual(ok_redirect["status_code"], 200)
        self.assertIsNone(ok_redirect["error"])

        not_found_redirect = self._run_probe_for_responses(
            [
                httpx.Response(302, headers={"Location": "https://example.com/missing"}),
                httpx.Response(404, text="not found"),
            ]
        )
        self.assertFalse(not_found_redirect["ok"])
        self.assertEqual(not_found_redirect["status_code"], 404)
        self.assertEqual(not_found_redirect["error"], "HTTP 404")


if __name__ == "__main__":
    unittest.main()
