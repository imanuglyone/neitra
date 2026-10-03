"""The framed sidecar routes protocol versions and enforces directional limits."""

from __future__ import annotations

from io import BytesIO
import json
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from neitra_engine import sidecar
from neitra_engine.sidecar import dispatch


class SidecarDispatchTests(unittest.TestCase):
    def test_v2_error_keeps_version(self) -> None:
        response = dispatch({"v": 2, "op": "unknown"})
        self.assertEqual(response["v"], 2)
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "UNKNOWN_OPERATION")

    def test_v1_still_rejects_v2_fields(self) -> None:
        response = dispatch({"v": 1, "op": "analyze", "path": "/tmp/example.txt", "manifest_digest": "x"})
        self.assertEqual(response["v"], 1)
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "INVALID_REQUEST")


class SidecarFrameLimitTests(unittest.TestCase):
    def run_once(self, framed_request: bytes, response: dict | None = None) -> dict:
        stdout = BytesIO()
        stdin = SimpleNamespace(buffer=BytesIO(framed_request))
        with patch("neitra_engine.sidecar.sys.stdin", stdin), patch(
            "neitra_engine.sidecar.sys.stdout", SimpleNamespace(buffer=stdout)
        ):
            if response is None:
                sidecar.run_once()
            else:
                with patch("neitra_engine.sidecar.dispatch", return_value=response):
                    sidecar.run_once()
        framed = stdout.getvalue()
        self.assertGreaterEqual(len(framed), 4)
        length = struct.unpack(">I", framed[:4])[0]
        self.assertEqual(len(framed), length + 4)
        return json.loads(framed[4:])

    def test_request_and_response_budgets_are_separate(self) -> None:
        self.assertEqual(sidecar.MAX_REQUEST_FRAME, 16 * 1024 * 1024)
        self.assertEqual(sidecar.MAX_RESPONSE_FRAME, 8 * 1024 * 1024)

    def test_oversized_request_frame_is_rejected_before_reading_body(self) -> None:
        response = self.run_once(struct.pack(">I", sidecar.MAX_REQUEST_FRAME + 1))
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "FRAME_TOO_LARGE")

    def test_request_larger_than_response_budget_is_still_dispatched(self) -> None:
        payload = json.dumps(
            {"v": 2, "padding": "x" * (sidecar.MAX_RESPONSE_FRAME + 1)},
            separators=(",", ":"),
        ).encode("utf-8")
        self.assertGreater(len(payload), sidecar.MAX_RESPONSE_FRAME)
        self.assertLessEqual(len(payload), sidecar.MAX_REQUEST_FRAME)
        response = self.run_once(
            struct.pack(">I", len(payload)) + payload,
            {"v": 2, "ok": True},
        )
        self.assertTrue(response["ok"])
        self.assertEqual(response["v"], 2)

    def test_oversized_response_is_replaced_with_bounded_error(self) -> None:
        payload = b'{"v":2,"op":"unknown"}'
        response = self.run_once(
            struct.pack(">I", len(payload)) + payload,
            {"v": 2, "ok": True, "padding": "x" * sidecar.MAX_RESPONSE_FRAME},
        )
        self.assertFalse(response["ok"])
        self.assertEqual(response["v"], 2)
        self.assertEqual(response["error"]["code"], "RESPONSE_TOO_LARGE")


if __name__ == "__main__":
    unittest.main()
