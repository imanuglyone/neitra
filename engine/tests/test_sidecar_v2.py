"""The framed sidecar routes protocol versions without weakening TXT v1."""

import unittest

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


if __name__ == "__main__":
    unittest.main()
