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


def test_serve_listens_on_loopback_unless_asked(monkeypatch):
    """Regression: the UI has no login but was bound to every interface by default."""
    seen = []
    monkeypatch.setattr(cli, "serve", lambda cfg, host, port: seen.append((host, port)))
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    cli.main(["serve"])
    cli.main(["serve", "--host", "0.0.0.0", "--port", "9000"])
    assert seen == [("127.0.0.1", 8080), ("0.0.0.0", 9000)]
