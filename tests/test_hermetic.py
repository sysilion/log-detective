"""The suite itself: shell settings and real alert channels stay out of reach (see conftest.py)."""
import os
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from logdet.alerts import notify, post_json, targets

ROOT = Path(__file__).resolve().parents[1]


def test_no_alert_targets_and_no_external_connections(hermetic, monkeypatch):
    assert targets() == {}
    monkeypatch.setenv("LOGDET_ALERT_WEBHOOK", "http://192.0.2.1/hook")  # TEST-NET address, never routed
    assert notify({"id": "x"}, ZoneInfo("UTC"), log=lambda *_: None,
                  post=lambda url, body: post_json(url, body, attempts=1, sleep=lambda s: None)) == {"webhook": 0}
    assert set(hermetic) == {"192.0.2.1"}
    hermetic.clear()


def test_conftest_drops_webhooks_exported_by_the_shell():
    """Regression: webhook URLs of the calling shell survived into the test process."""
    env = {**os.environ, "LOGDET_SLACK_WEBHOOK": "http://127.0.0.1:9/s", "LOGDET_WATCH_CONFIG": "/x.toml"}
    code = "import conftest, os; print([k for k in os.environ if k.startswith('LOGDET_') and ('WEBHOOK' in k or 'WATCH' in k)])"
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "tests", env=env, capture_output=True, text=True)
    assert out.stdout.strip() == "[]", out.stderr
