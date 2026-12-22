"""Hermetic test environment: no settings leak in from the shell and nothing leaves the machine."""
import os
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Drop every setting of the calling shell: a shell that runs the real watcher exports webhook URLs, and tests
# that go through Watcher -> alerts.notify would page the real channel.
for k in list(os.environ):
    if k.startswith("LOGDET_") and k not in ("LOGDET_TZ", "LOGDET_UPDATE_GOLDEN"):
        del os.environ[k]
for k in ("PINECONE_API_KEY", "OLLAMA_API_KEY", "GEMINI_API_KEY", "OLLAMA_HOST"):
    os.environ.pop(k, None)
# no gateway discovery, no local ollama probing, no auth file
os.environ["LOGDET_DISCOVER"] = "0"
os.environ["LOGDET_AUTH_FILE"] = "/nonexistent/auth.json"
os.environ.setdefault("LOGDET_TZ", "Asia/Seoul")
os.environ["LOGDET_RETENTION_DAYS"] = "0"  # suites opt in to retention explicitly
os.environ["no_proxy"] = "*"  # a proxy on localhost would carry requests past the guard below

# Safety net: only loopback connections are allowed. This sits at the socket because alerts.notify and
# post_json bind their sender as default arguments, so patching those names would not stop a delivery.
_blocked: list[str] = []
_connect = socket.socket.connect


def _loopback_only(sock, address):
    host = address[0] if isinstance(address, tuple) else ""
    if host and host != "localhost" and host != "::1" and not host.startswith("127."):
        _blocked.append(host)
        raise ConnectionRefusedError("tests must not open connections to other hosts")
    return _connect(sock, address)


socket.socket.connect = _loopback_only


@pytest.fixture(autouse=True)
def hermetic(tmp_path, monkeypatch):
    """Run in an empty directory (watch config is also read from ./logdet.toml) and fail on blocked traffic."""
    monkeypatch.chdir(tmp_path)
    _blocked.clear()
    yield _blocked
    assert not _blocked, f"test tried to reach other hosts: {_blocked}"
