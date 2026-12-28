#!/usr/bin/env python3
"""Host regression for the ShengNovatekTouch negative-drift self-healing patch.

The full scripts/check-touch-host.py also compiles the QcomGeniSpi model, which
is not available in this fork. This check targets the modified NVT core only.
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "drivers" / "ShengNovatekTouch"
cc = shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")
if not cc:
    raise SystemExit("FAIL: C compiler not found on PATH")

with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp) / ("touch-core.exe" if os.name == "nt" else "touch-core")
    cmd = [
        cc, "-std=c11", "-Wall", "-Wextra", "-Werror",
        "-O1", "-g", "-fsanitize=address,undefined",
        str(DRIVER / "Test" / "touch-core.c"),
        str(DRIVER / "NvtTouchCore.c"),
        "-o", str(exe),
    ]
    subprocess.run(cmd, check=True)
    result = subprocess.run([str(exe)], check=True, capture_output=True, text=True)
    lines = result.stdout.strip().splitlines()
    if not lines or not lines[-1].startswith("PASS: NvtTouchCore"):
        raise SystemExit("FAIL: NVT touch-core model did not report PASS")
    print(lines[-1])
    print("PASS: ShengNovatekTouch negative-drift self-healing host test")
