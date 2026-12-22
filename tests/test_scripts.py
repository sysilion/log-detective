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
