"""Opt-in live acceptance: real Taobao, real login state. Never runs by default.

    SHOPLENS_LIVE_SMOKE=1 SHOPLENS_LIVE_QUERY=保温杯 uv run pytest -m live -s
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("SHOPLENS_LIVE_SMOKE") != "1", reason="live smoke is opt-in"),
]


def test_live_search_then_matching_detail():
    exe = shutil.which("shoplens-mcp", path=str(Path(sys.executable).parent))
    query = os.environ.get("SHOPLENS_LIVE_QUERY", "保温杯")
    proc = subprocess.run([exe, "smoke", "--query", query, "--limit", "5"], capture_output=True, text=True, timeout=300)
    report = json.loads(proc.stdout)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    assert report["passed"] is True, report
    assert report["id_match"] is True and report["verified"] is True
