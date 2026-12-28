"""Opt-in live HTTP e2e checks for the scripts (skipped unless PIS_E2E=1)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def test_e2e_scripts_parse():
    for name in (
        "e2e_smoke.sh",
        "webhook_lifecycle.py",
        "replay_simulator.py",
        "shift_close.py",
        "edge_adapter.py",
    ):
        assert (SCRIPTS / name).is_file(), name
    if shutil.which("bash"):
        subprocess.run(["bash", "-n", str(SCRIPTS / "e2e_smoke.sh")], check=True)
    for name in ("webhook_lifecycle.py", "replay_simulator.py", "shift_close.py", "edge_adapter.py"):
        path = SCRIPTS / name
        compile(path.read_text(encoding="utf-8"), str(path), "exec")


live = pytest.mark.skipif(
    os.environ.get("PIS_E2E") != "1",
    reason="set PIS_E2E=1 with the PIS stack up to run live HTTP e2e checks",
)


@live
def test_smoke_script():
    subprocess.run(["bash", str(SCRIPTS / "e2e_smoke.sh")], check=True)


@live
def test_webhook_lifecycle_script():
    subprocess.run([sys.executable, str(SCRIPTS / "webhook_lifecycle.py")], check=True)


@live
def test_replay_simulator():
    subprocess.run([sys.executable, str(SCRIPTS / "replay_simulator.py")], check=True)


@live
def test_shift_close_dry_run():
    subprocess.run([
        sys.executable,
        str(SCRIPTS / "shift_close.py"),
        "--since", "2026-12-21T13:55:00+00:00",
        "--until", "2026-12-21T14:05:00+00:00",
        "--dry-run",
    ], check=True)
