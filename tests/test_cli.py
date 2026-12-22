"""CLI loops and defaults that do not need real data."""
from types import SimpleNamespace

import pytest

from logdet import cli


class Stop(Exception):
    pass


def test_pull_es_loop_survives_a_prune_error(monkeypatch, capsys):
    """Regression: one failing prune (Pinecone hiccup, locked SQLite) ended `pull-es --loop` with a traceback."""
    pulls = []
    monkeypatch.setattr(cli, "pull_once", lambda det, log: pulls.append(1) or {
        "mode": "pit", "fetched": 0, "accepted": 0, "duplicates": 0, "pages": 1})

    def sleep(_):
        if len(pulls) == 2:
            raise Stop

    def prune():
        raise RuntimeError("pinecone down")
    monkeypatch.setattr(cli.time, "sleep", sleep)
    with pytest.raises(Stop):
        cli._pull_loop(SimpleNamespace(loop=True, interval=1), SimpleNamespace(retention_days=30),
                       SimpleNamespace(prune=prune))
    assert len(pulls) == 2 and capsys.readouterr().out.count("prune error: pinecone down") == 2
    with pytest.raises(SystemExit) as e:  # a single pass still reports the failure to cron
        cli._pull_loop(SimpleNamespace(loop=False, interval=1), SimpleNamespace(retention_days=30),
                       SimpleNamespace(prune=prune))
    assert e.value.code == 1


def test_serve_listens_on_loopback_unless_asked(monkeypatch):
    """Regression: the UI has no login but was bound to every interface by default."""
    seen = []
    monkeypatch.setattr(cli, "serve", lambda cfg, host, port: seen.append((host, port)))
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    cli.main(["serve"])
    cli.main(["serve", "--host", "0.0.0.0", "--port", "9000"])
    assert seen == [("127.0.0.1", 8080), ("0.0.0.0", 9000)]


def test_key_sources_name_the_origin_but_never_the_key(tmp_path, monkeypatch, capsys):
    f = tmp_path / "keys.json"
    f.write_text('{"google": {"key": "SECRET-A"}, "ollama": {"key": "SECRET-B"}, "slack": {"key": "SECRET-D"}}')
    monkeypatch.setattr(cli, "serve", lambda *a: None)
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    cli.main(["serve"])
    assert "credentials: none (no auth file at /nonexistent/auth.json)" in capsys.readouterr().out
    monkeypatch.setenv("LOGDET_AUTH_FILE", str(f))
    monkeypatch.setenv("OLLAMA_API_KEY", "SECRET-C")
    cli.main(["serve"])
    out = capsys.readouterr().out
    assert "credentials: gemini from auth file, ollama from OLLAMA_API_KEY, slack from auth file\n" in out and "SECRET" not in out


def test_default_auth_file_is_not_a_personal_path(monkeypatch):
    from logdet.config import auth_file_path
    monkeypatch.setenv("HOME", "/home/x")
    monkeypatch.delenv("LOGDET_AUTH_FILE")
    assert auth_file_path() == "/home/x/.config/logdet/auth.json"
