"""Source ids of files that share a name, and the vectors of a file that is ingested again."""
import json
import os
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from logdet.agent import Detective
from logdet.config import Config
from logdet.ingest import IncrementalIngestor, follow_files, parse_payload

KST = ZoneInfo("Asia/Seoul")
quiet = {"log": lambda *_: None}


def line(h, m, msg, level="INFO"):
    return f"2026-11-23 {h:02d}:{m:02d}:00.000 +09:00 [1] {level}:  {msg}\n"


def make_det(home):
    cfg = Config()
    cfg.home, cfg.tz, cfg.vector, cfg.embed, cfg.llm, cfg.retention_days = home, KST, "local", "hash", "none", 0
    return Detective(cfg)


@pytest.fixture()
def det(tmp_path):
    return make_det(tmp_path / "home")


@pytest.fixture()
def apps(tmp_path):
    for name in ("app1", "app2"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "app.log").write_text(line(3, 0, f"hello from {name}"))
    return tmp_path / "app1", tmp_path / "app2"


def stored(det):
    return {r["source"]: r["msg"] for r in det.store.db.execute("SELECT source, msg FROM events")}


BOTH = {"app.log": "hello from app1", "app2/app.log": "hello from app2"}


def test_same_file_name_in_two_directories_keeps_both(det, apps):
    """Regression: the second app.log deleted the events of the first one."""
    det.ingest([str(p) for p in apps], **quiet)
    assert stored(det) == BOTH
    texts = [it["metadata"]["text"] for it in det.vs.items.values()]
    assert len(texts) == 2 and any("[app2/app.log:1]" in t for t in texts)


def test_source_ids_do_not_depend_on_the_run(det, apps):
    det.ingest([str(apps[0])], **quiet)
    det.ingest([str(apps[1])], **quiet)  # separate runs collide as well
    assert stored(det) == BOTH
    again = make_det(det.cfg.home)
    again.ingest([str(apps[1]), str(apps[0])], **quiet)  # other order, new process
    assert stored(again) == BOTH and again.store.counts()[0] == 2


def test_follow_mode_uses_the_same_source_ids(det, apps):
    follow_files(det, [str(p) for p in apps], **quiet)
    assert stored(det) == BOTH
    assert {det.store.max_lineno(s) for s in BOTH} == {1}


def test_symlinked_current_log_stays_one_source(det, tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    link = logs / "current.log"
    for day in ("a", "b"):
        (tmp_path / f"{day}.log").write_text(line(3, 0, day))
        if link.is_symlink():
            link.unlink()
        os.symlink(tmp_path / f"{day}.log", link)
        assert det.store.file_source(link) == "current.log"


def test_reingest_removes_vectors_of_vanished_windows(det, tmp_path):
    """Regression: old vectors stayed and their citations pointed at other lines of the new file."""
    f = tmp_path / "app.log"
    f.write_text(line(3, 0, "old window", "ERROR") + line(4, 0, "kept window"))
    det.ingest([str(f)], **quiet)
    assert len(det.vs.items) == 2
    f.write_text(line(4, 0, "kept window"))
    det.ingest([str(f)], **quiet)
    on_disk = json.loads((det.cfg.home / "vectors.json").read_text())
    assert len(on_disk) == 1 and set(on_disk) == det.store.chunk_ids("app.log")


def test_failed_vector_delete_keeps_the_stored_events(det, tmp_path, monkeypatch):
    f = tmp_path / "app.log"
    f.write_text(line(3, 0, "old"))
    det.ingest([str(f)], **quiet)
    f.write_text(line(5, 0, "new"))

    def down(ids):
        raise RuntimeError("pinecone down")
    monkeypatch.setattr(det.vs, "delete_ids", down)
    with pytest.raises(RuntimeError):
        det.ingest([str(f)], **quiet)
    assert stored(det) == {"app.log": "old"}  # a retry still knows which vectors to delete


def test_two_paths_to_one_file_are_one_source(det, tmp_path, monkeypatch):
    (tmp_path / "releases").mkdir()
    f = tmp_path / "releases" / "app.log"
    f.write_text(line(3, 0, "x"))
    os.symlink(tmp_path / "releases", tmp_path / "current")
    det.ingest([str(tmp_path / "current")], **quiet)
    det.ingest([str(f)], **quiet)
    monkeypatch.chdir(tmp_path / "current")
    det.ingest(["app.log"], **quiet)
    assert stored(det) == {"app.log": "x"} and det.store.counts()[0] == 1


def test_file_does_not_replace_a_pushed_source_of_the_same_name(det, tmp_path):
    pushed = parse_payload(line(2, 0, "pushed").encode(), "app.log", KST)
    IncrementalIngestor(det).add_new("app.log", pushed)
    f = tmp_path / "x" / "app.log"
    f.parent.mkdir()
    f.write_text(line(3, 0, "from file"))
    logs = []
    det.ingest([str(f)], log=logs.append)
    assert stored(det) == {"app.log": "pushed", "x/app.log": "from file"}
    assert "'app.log' is another file or a pushed source" in logs[0]


def test_failed_prune_releases_the_database(det, tmp_path):
    """The loops go on after a prune error; the transaction must not stay open and lock other writers out."""
    f = tmp_path / "app.log"
    f.write_text(line(3, 0, "x"))
    det.ingest([str(f)], **quiet)
    det.store.db.execute("PRAGMA busy_timeout=50")
    reader = sqlite3.connect(det.cfg.db_path)
    cur = reader.execute("SELECT * FROM events UNION ALL SELECT * FROM events")
    cur.fetchone()  # an unfinished read blocks the commit
    with pytest.raises(sqlite3.OperationalError):
        det.store.prune(4e9)
    assert not det.store.db.in_transaction
    cur.close()
    assert det.store.prune(4e9) == (1, 1)
