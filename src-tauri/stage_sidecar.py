"""Stage a Windows x64 PyInstaller onedir distribution for Tauri.

Usage from neitra/ after building the Python engine on Windows:
    python src-tauri/stage_sidecar.py engine/dist/neitra-engine

This script copies only the built executable and its complete `_internal`
directory. Tauri bundles the executable via `externalBin` and `_internal`
via `bundle.resources`. It does not build or execute the uploaded old app.
"""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path


def stage(distribution: Path) -> None:
    distribution = distribution.resolve(strict=True)
    executable = distribution / "neitra-engine.exe"
    runtime = distribution / "_internal"
    if not executable.is_file():
        raise SystemExit("PyInstaller output is missing neitra-engine.exe")
    if not runtime.is_dir() or not any(runtime.iterdir()):
        raise SystemExit("PyInstaller output is missing a nonempty _internal directory")
    with executable.open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise SystemExit("Expected a Windows PE executable (MZ header)")
        stream.seek(0x3C)
        pe_offset_bytes = stream.read(4)
        if len(pe_offset_bytes) != 4:
            raise SystemExit("Truncated Windows executable")
        stream.seek(int.from_bytes(pe_offset_bytes, "little"))
        if stream.read(4) != b"PE\0\0" or stream.read(2) != b"\x64\x86":
            raise SystemExit("Expected a Windows x64 executable")

    dest = Path(__file__).resolve().parent / "binaries"
    dest.mkdir(exist_ok=True)
    output_exe = dest / "neitra-engine-x86_64-pc-windows-msvc.exe"
    output_runtime = dest / "_internal"
    new_exe = dest / ".neitra-engine-staging.exe"
    new_runtime = dest / ".neitra-engine-internal-staging"
    if new_exe.exists():
        new_exe.unlink()
    if new_runtime.exists():
        shutil.rmtree(new_runtime)
    shutil.copy2(executable, new_exe)
    shutil.copytree(runtime, new_runtime)
    if output_exe.exists():
        output_exe.unlink()
    if output_runtime.exists():
        shutil.rmtree(output_runtime)
    os.replace(new_exe, output_exe)
    os.replace(new_runtime, output_runtime)
    print(f"Staged sidecar and runtime in {dest}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("distribution", type=Path, help="PyInstaller onedir directory")
    args = parser.parse_args()
    stage(args.distribution)


if __name__ == "__main__":
    main()

