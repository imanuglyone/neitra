"""Smoke-test the frozen Windows sidecar with synthetic input only."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile


def request(executable: Path, payload: dict) -> dict:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    frame = struct.pack(">I", len(encoded)) + encoded
    completed = subprocess.run(
        [str(executable)], input=frame, capture_output=True, timeout=30, check=True
    )
    data = completed.stdout
    if len(data) < 4:
        raise AssertionError("Sidecar returned no framed response")
    length = struct.unpack(">I", data[:4])[0]
    if length == 0 or length > 8 * 1024 * 1024 or len(data) != length + 4:
        raise AssertionError("Sidecar returned an invalid frame")
    result = json.loads(data[4:])
    if result.get("v") != 1:
        raise AssertionError("Unsupported sidecar response")
    return result


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python ci/windows_sidecar_smoke.py PATH_TO_EXE")
    executable = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="neitra-ci-") as directory:
        folder = Path(directory)
        source = folder / "Договор.txt"
        original = "Почта: user@example.org; телефон +7 (999) 123-45-67."
        source.write_text(original, encoding="utf-8")
        analysis = request(executable, {"v": 1, "op": "analyze", "path": str(source)})
        if not analysis.get("ok"):
            raise AssertionError(f"Analyze failed: {analysis.get('error', {}).get('code')}")
        findings = analysis["findings"]
        if {item["category"] for item in findings} != {"email", "phone"}:
            raise AssertionError("Expected email and phone findings")
        exported = request(executable, {
            "v": 1,
            "op": "export",
            "path": str(source),
            "source_sha256": analysis["document"]["sha256"],
            "output_dir": str(folder),
            "decisions": [{"id": item["id"], "action": "redact"} for item in findings],
        })
        if not exported.get("ok") or exported["output"]["check"] != "passed":
            raise AssertionError(f"Export failed: {exported.get('error', {}).get('code')}")
        target = Path(exported["output"]["path"])
        if target.resolve() == source.resolve() or target.parent.resolve() != folder.resolve():
            raise AssertionError("Output path escaped the selected directory")
        if source.read_text(encoding="utf-8") != original:
            raise AssertionError("Original document was modified")
        output = target.read_text(encoding="utf-8")
        if "user@example.org" in output or "+7 (999) 123-45-67" in output:
            raise AssertionError("Selected values remained in output")
        if output.count("[СКРЫТО]") != 2:
            raise AssertionError("Unexpected output replacements")
    print("Frozen Windows sidecar: analyze/export/reopen smoke passed")


if __name__ == "__main__":
    main()
