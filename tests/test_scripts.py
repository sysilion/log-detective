"""scripts/: the log shipper against a local receiver, the deploy scripts against fake Sprite commands."""
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def receiver():
    got = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append((body.decode(), self.headers["Idempotency-Key"]))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", got
    srv.shutdown()


def ship(url, *args):
    return subprocess.Popen([sys.executable, str(ROOT / "scripts" / "ship.py"), url, "app", *args], text=True,
                            stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                            env={**os.environ, "LOGDET_INGEST_TOKEN": "t"})


def wait_for(cond, seconds=15.0):
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    return cond()


def test_ship_flushes_a_partial_batch_while_the_input_is_silent(receiver):
    """Regression: --flush was only checked when another line arrived, so the last lines waited for it."""
    url, got = receiver
    p = ship(url, "--flush", "0.2")
    try:
        p.stdin.write("same line\n")
        p.stdin.flush()
        assert wait_for(lambda: len(got) == 1)  # stdin is still open and silent
        p.stdin.write("same line\n")
        p.stdin.flush()
        assert wait_for(lambda: len(got) == 2)
    finally:
        p.communicate(timeout=15)
    assert [b for b, _ in got] == ["same line\n"] * 2
    assert got[0][1] != got[1][1]  # equal text in a later batch is not a retry


def test_ship_batches_by_size_and_sends_the_rest_at_eof(receiver):
    url, got = receiver
    p = ship(url, "--batch", "2", "--flush", "60")
    p.communicate("".join(f"l{i}\n" for i in range(5)), timeout=15)
    assert p.returncode == 0 and [b for b, _ in got] == ["l0\nl1\n", "l2\nl3\n", "l4\n"]


def fake_bin(tmp_path, **scripts):
    """A PATH where the Sprite tools are recorders: no script under test can reach a real Sprite."""
    d = tmp_path / "bin"
    d.mkdir()
    for name, body in scripts.items():
        f = d / name.replace("_", "-")
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)
    os.symlink(sys.executable, d / "python3")
    return f"{d}:/usr/bin:/bin"


def test_sprite_setup_binds_the_service_to_every_interface(tmp_path):
    """`serve` defaults to loopback; the Sprite proxy needs the service on 0.0.0.0."""
    calls = tmp_path / "calls"
    env = {"HOME": str(tmp_path), "LOGDET_SKIP_DEMO": "1", "LOGDET_DISCOVER": "0", "LOGDET_VECTOR": "local",
           "LOGDET_LLM": "none", "LOGDET_AUTH_FILE": "/nonexistent/auth.json",
           "PATH": fake_bin(tmp_path, curl="echo '{}'", sprite_env=f'echo "$@" >> "{calls}"; echo "[]"')}
    os.symlink(ROOT, tmp_path / "log-detective")
    p = subprocess.run(["sh", str(ROOT / "scripts" / "sprite-setup.sh")], env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert "--args -m,logdet.cli,serve,--host,0.0.0.0,--port,8080" in calls.read_text()


def test_sprite_deploy_stops_on_uncommitted_changes(tmp_path):
    """Regression: only git HEAD is uploaded, so local changes were silently missing from the deployment."""
    calls = tmp_path / "calls"
    env = {"HOME": str(tmp_path), "PATH": fake_bin(tmp_path, sprite=f'echo "$@" >> "{calls}"; cat >/dev/null'),
           "GIT_CONFIG_GLOBAL": os.devnull}
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    script = repo / "scripts" / "sprite-deploy.sh"
    script.write_bytes((ROOT / "scripts" / "sprite-deploy.sh").read_bytes())

    def git(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=repo, env=env,
                       check=True, capture_output=True)

    def deploy(**extra):
        calls.write_text("")
        p = subprocess.run(["sh", str(script)], env={**env, **extra}, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL)
        return p, calls.read_text()
    git("init")
    git("add", "-A")
    git("commit", "-m", "x")
    p, used = deploy()
    assert p.returncode == 0 and "exec -s log-detective --stdin" in used
    (repo / "new.py").write_text("x = 1\n")
    p, used = deploy()
    assert p.returncode == 1 and "new.py" in p.stderr and used == ""  # nothing touched
    p, used = deploy(ALLOW_DIRTY="1")
    assert p.returncode == 0 and "--stdin" in used
