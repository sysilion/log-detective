"""Characterization (golden-file) tests: pin today's observable output before and during refactors.

The seeded sample incident is ingested offline (hash embeddings, local vectors, no LLM). For a few questions
the full statistics, evidence, retrieval ranking, LLM prompt and rule-based report are compared with
tests/golden/*.json. Chunk ids/text and the watch replay findings are pinned the same way.

Regenerate after an *intended* change with: LOGDET_UPDATE_GOLDEN=1 pytest tests/test_characterization.py
"""
import hashlib
import json
import os
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from logdet.agent import Detective
from logdet.alerts import build_discord, build_slack
from logdet.config import Config
from logdet.net import HTTPError, request_json, stream_lines
from logdet.parse import Event
from logdet.sample import generate
from logdet.store import build_chunks
from logdet.vector import LocalVectorStore
from logdet.watch import Watch, WatchConfig, Watcher

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=KST)
GOLDEN = Path(__file__).parent / "golden"
QUESTIONS = {
    "incident_ko": "어제 새벽 3시에 왜 느려졌어?",
    "quiet_en": "What happened around 1:30am yesterday?",
    "default_window_en": "Why was checkout slow?",
}


def check_golden(name: str, actual) -> None:
    """Compare `actual` (JSON-serializable) with tests/golden/<name>.json; rewrite it when asked to."""
    path = GOLDEN / f"{name}.json"
    actual = json.loads(json.dumps(actual, ensure_ascii=False, default=str))
    if os.environ.get("LOGDET_UPDATE_GOLDEN") == "1":
        GOLDEN.mkdir(exist_ok=True)
        path.write_text(json.dumps(actual, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    expected = json.loads(path.read_text(encoding="utf-8"))
    assert actual == expected, f"output differs from {path.name}"


@pytest.fixture(scope="module")
def det(tmp_path_factory):
    root = tmp_path_factory.mktemp("golden")
    generate(root / "logs", datetime(2026, 11, 23), KST)
    cfg = Config()
    cfg.home, cfg.tz, cfg.vector, cfg.embed, cfg.llm = root / "home", KST, "local", "hash", "none"
    d = Detective(cfg)
    d.ingest([str(root / "logs")], reset=True, log=lambda *_: None)
    return d


class RecordingLLM:
    """Stands in for a chat backend and keeps the exact prompts it was given."""
    name = "recording"

    def __init__(self):
        self.calls = []

    def chat(self, system, user):
        self.calls.append((system, user))
        return "ok [E1] [change events]"


@pytest.mark.parametrize("name", sorted(QUESTIONS))
def test_investigation_matches_golden(det, name, monkeypatch):
    question = QUESTIONS[name]
    inv = det.prepare(question, now=NOW)
    llm = RecordingLLM()
    monkeypatch.setattr("logdet.agent.get_llm", lambda cfg: llm)
    with_llm = det.answer(inv, use_llm=True)
    rule_based = det.answer(inv, use_llm=False)
    assert with_llm["llm"] == "recording" and with_llm["answer"] == "ok [E1]"
    system, user = llm.calls[0]
    for res in (with_llm, rule_based):
        res.pop("elapsed_ms")
    check_golden(name, {
        "system_prompt_sha256": hashlib.sha256(system.encode()).hexdigest(),
        "prompt": user.splitlines(),
        "rule_based": {**rule_based, "answer": rule_based["answer"].splitlines()},
        "retrieved_scores": [round(h["score"], 6) for h in inv.hits],
    })


def test_stored_chunks_match_golden(det):
    """Chunk ids and text are what the vector store holds: any drift orphans or rewrites every vector."""
    rows = det.store.db.execute("SELECT * FROM chunks ORDER BY source, ts_start").fetchall()
    digest = hashlib.sha256()
    for r in rows:
        digest.update(json.dumps([r["id"], r["source"], r["ts_start"], r["ts_end"], r["n_lines"], r["n_errors"],
                                  r["text"]], ensure_ascii=False).encode())
    events, chunks = det.store.counts()
    first = dict(rows[0])
    check_golden("chunks", {"events": events, "chunks": chunks, "sha256": digest.hexdigest(),
                            "first": {**first, "text": first["text"].splitlines()[:4]}})


def test_build_chunks_keeps_interesting_lines_and_header():
    evs = [Event("app.log", i, 1000.0 + i, "INFO", f"ok {i}", f"1970 INFO ok {i}", 200, 10.0 * i) for i in range(1, 60)]
    evs.append(Event("app.log", 60, 1061.0, "ERROR", "boom", "1970 ERROR boom\n  at stack"))
    evs.append(Event("app.log", 61, 1125.0, "WARN", "next window", "1970 WARN next window"))
    a, b = build_chunks(evs, 120)
    assert (a.ts_start, a.ts_end, a.n_lines, a.n_errors) == (960.0, 1080.0, 60, 1)
    assert a.id == hashlib.sha1(b"app.log|960").hexdigest()[:24]
    lines = a.text.splitlines()
    assert lines[0] == "source=app.log lines=60 errors=1 p95_ms=560"
    assert len(lines) == 41 and lines[-1] == "[app.log:60] 1970 ERROR boom"  # 40 lines kept, error first-class
    assert (b.ts_start, b.n_lines, b.text) == (1080.0, 1, "source=app.log lines=1 errors=0\n[app.log:61] 1970 WARN next window")


def test_watch_replay_findings_match_golden(det, tmp_path):
    sent = []
    cfg = Config()
    cfg.home, cfg.tz, cfg.vector, cfg.embed, cfg.llm = tmp_path, KST, "local", "hash", "none"
    wdet = Detective.__new__(Detective)  # same store and vectors as `det`, findings in a scratch home
    wdet.__dict__.update(det.__dict__)
    wdet.cfg = cfg
    wcfg = WatchConfig([Watch(name="checkout-health", interval=60, lookback=900)], {"ui_url": "https://ui.example"})
    w = Watcher(wdet, wcfg, log=lambda *_: None, notify_fn=lambda f, *a, **k: sent.append(f))
    start = datetime(2026, 11, 23, 2, 30, tzinfo=KST).timestamp()
    end = datetime(2026, 11, 23, 4, 0, tzinfo=KST).timestamp()
    found = w.replay(start, end)
    assert sent == []  # replays never page anyone unless LOGDET_ALERT_REPLAY=1
    assert [f["type"] for f in found] == ["alert", "resolved"]
    stable = [{k: v for k, v in f.items() if k not in ("id", "created")} for f in found]
    for f in stable:
        f["summary"] = f["summary"].splitlines()
    fixed = [{**f, "created": 1795370400.0} for f in found]
    check_golden("watch_replay", {
        "findings": stable,
        "stored": [json.loads(line)["type"] for line in (tmp_path / "findings.jsonl").read_text().splitlines()],
        "open_incidents": json.loads((tmp_path / "watch_state.json").read_text()),
        "slack": [build_slack(f, KST, "https://ui.example") for f in fixed],
        "discord": [build_discord(f, KST, "https://ui.example") for f in fixed],
    })


# ---------------------------------------------------------------- small units the refactor touches
def test_local_vector_store_roundtrip(tmp_path):
    vs = LocalVectorStore(tmp_path / "v.json")
    vs.upsert([{"id": "a", "values": [1.0, 0.0], "metadata": {"ts_start": 0, "ts_end": 100}},
               {"id": "b", "values": [0.6, 0.8], "metadata": {"ts_start": 100, "ts_end": 200}},
               {"id": "odd-dim", "values": [1.0], "metadata": {"ts_start": 0, "ts_end": 100}}])
    again = LocalVectorStore(tmp_path / "v.json")  # persisted
    hits = again.query([1.0, 0.0], top_k=5)
    assert [(h["id"], round(h["score"], 6)) for h in hits] == [("a", 1.0), ("b", 0.6)]
    assert [h["id"] for h in again.query([1.0, 0.0], 5, start=100, end=150)] == ["b"]  # time-overlap filter
    assert again.prune(150, dim=2, dry_run=True) == 2 and len(again.items) == 3
    assert again.prune(150, dim=2) == 2 and list(LocalVectorStore(tmp_path / "v.json").items) == ["b"]


@pytest.fixture()
def echo():
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _handle(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen.append((self.command, self.path, dict(self.headers), self.rfile.read(n)))
            code = 418 if self.path == "/teapot" else 200
            body = (b"plain text" if self.path == "/text" else b"" if self.path == "/empty" else
                    b'data: {"a": 1}\n\n\r\ndata: [DONE]\n' if self.path == "/sse" else b'{"ok": true}')
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_DELETE = _handle

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    srv.shutdown()


def test_request_json_wire_format(echo):
    base, seen = echo
    assert request_json("POST", base + "/x", {"k": "v"}, {"Api-Key": "s3"}) == {"ok": True}
    method, path, headers, body = seen[-1]
    assert (method, path, json.loads(body)) == ("POST", "/x", {"k": "v"})
    assert headers["Content-Type"] == "application/json" and headers["Accept"] == "application/json"
    assert headers["User-Agent"] == "log-detective/0.1" and headers["Api-Key"] == "s3"
    assert request_json("GET", base + "/x") == {"ok": True}
    assert "Content-Type" not in seen[-1][2] and seen[-1][3] == b""
    assert request_json("GET", base + "/text") == "plain text"  # non-JSON bodies come back raw
    assert request_json("GET", base + "/empty") is None
    with pytest.raises(HTTPError) as e:
        request_json("DELETE", base + "/teapot", {"id": 1})
    assert e.value.status == 418 and "HTTP 418 from" in str(e.value) and e.value.body == '{"ok": true}'


def test_stream_lines_wire_format(echo):
    base, seen = echo
    assert list(stream_lines("POST", base + "/sse", {"q": 1}, {"X-K": "1"})) == ['data: {"a": 1}', "data: [DONE]"]
    headers = seen[-1][2]
    assert headers["Accept"] == "*/*" and headers["Content-Type"] == "application/json" and headers["X-K"] == "1"
    assert headers["User-Agent"] == "log-detective/0.1"
    with pytest.raises(HTTPError) as e:
        list(stream_lines("POST", base + "/teapot", {}))
    assert e.value.status == 418


def test_cli_ask_doctor_prune_smoke(det, tmp_path, monkeypatch, capsys):
    """The CLI wiring (argument names, output shape) on an already ingested home."""
    from logdet.cli import main
    for k, v in {"LOGDET_HOME": str(det.cfg.home), "LOGDET_VECTOR": "local", "LOGDET_LLM": "none",
                 "LOGDET_TZ": "Asia/Seoul", "LOGDET_NOW": "2026-11-24T10:00"}.items():
        monkeypatch.setenv(k, v)
    main(["ask", "어제 새벽 3시에 왜 느려졌어?", "--json"])
    res = json.loads(capsys.readouterr().out)
    assert res["llm"] == "rule-based (no LLM)" and res["stats"]["anomaly"] and res["evidence"][0]["cite"] == "E1"

    main(["ask", "Why did checkout slow down at 3am yesterday?", "--no-llm", "-e"])
    out = capsys.readouterr().out
    assert "🔎 window: 2026-11-23 03:00" in out and "vector=local embed=hash llm=rule-based (no LLM)" in out
    assert "p95/min " in out and "evidence:\n  [E1] " in out

    main(["doctor"])
    out = capsys.readouterr().out
    for line in ("in_sprite        : False", "gateway discovery: (none)", "vector store     : local",
                 "embedder         : hash dim=384", "llm              : none (rule-based reports)"):
        assert line in out
    assert "local store      : " in out and " events, " in out

    main(["prune", "--dry-run", "--days", "0"])
    assert capsys.readouterr().out == "retention is 0 days (keep forever): nothing to prune\n"
    main(["prune", "--dry-run", "--days", "0.5"])
    out = capsys.readouterr().out
    assert out.startswith("retention 0.5 days, cutoff 2026-11-23T22:00:00+09:00: would delete ") and " vectors" in out
    assert det.store.counts()[0] > 20000  # dry run deleted nothing

    main(["sample", "--out", str(tmp_path / "s"), "--date", "2026-11-23", "--seed", "7"])
    out = capsys.readouterr().out
    assert out.startswith("sample incident dataset for 2026-11-23 (Asia/Seoul):")
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["checkout-service.jsonl", "nginx_access.log", "postgres.log"]
