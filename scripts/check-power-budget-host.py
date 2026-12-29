#!/usr/bin/env python3
"""Host checks for the bounded user-space CPU/GPU compute budget."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "kits/sheng" if (ROOT / "kits/sheng").is_dir() else ROOT / "package"
cc = shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")
if not cc:
    raise SystemExit("FAIL: C compiler not found on PATH")

diag = (PACKAGE / "BootDiagExport.c").read_text()
if "OID_AUTO, unixnu_compute_budget_pct, CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_LOCKED" not in diag:
    raise SystemExit("FAIL: missing root-only kern.unixnu_compute_budget_pct")
if "sheng_power_compute_budget_valid((uint32_t)value)" not in diag:
    raise SystemExit("FAIL: compute budget sysctl must validate its range")
cpu = (PACKAGE / "CpuFreqProbe.cpp").read_text()
gpu = (PACKAGE / "GpuPowerProbe.cpp").read_text()
if "sheng_compute_budget_cap_khz" not in cpu:
    raise SystemExit("FAIL: CPU governor does not consume the budget")
if "sheng_gpu_dcvs_apply_budget_pct(&cfg, sheng_power_read_compute_budget_pct())" not in gpu:
    raise SystemExit("FAIL: GPU DCVS does not consume the budget")

with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp) / ("power-budget-host.exe" if os.name == "nt" else "power-budget-host")
    subprocess.run([
        cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O1", "-g",
        "-I", str(PACKAGE), str(PACKAGE / "tests/power_budget_host.c"),
        "-o", str(exe),
    ], check=True)
    print(subprocess.run([str(exe)], check=True, capture_output=True, text=True).stdout.strip())
