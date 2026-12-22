"""LocalVectorStore: crashes, damaged files and several users of one file."""
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from logdet import vector
from logdet.vector import LocalVectorStore

ROOT = Path(__file__).resolve().parents[1]


def vec(i, end=100):
    return {"id": i, "values": [1.0, 0.0], "metadata": {"ts_start": 0, "ts_end": end}}


@pytest.fixture()
def path(tmp_path):
    return tmp_path / "vectors.json"


def test_failed_save_keeps_the_old_file_and_memory(path, monkeypatch):
    """Regression: the file was overwritten in place, so a crash or a full disk left it cut off."""
    vs = LocalVectorStore(path)
    vs.upsert([vec("a")])

    def full_disk(p, data, **kw):
        p.with_suffix(".tmp").write_text(json.dumps(data)[:20])
        raise OSError("no space left on device")
    monkeypatch.setattr(vector, "write_json_atomic", full_disk)
    with pytest.raises(OSError):
        vs.upsert([vec("b")])
    assert list(vs.items) == ["a"] and list(LocalVectorStore(path).items) == ["a"]


@pytest.mark.parametrize("content", ['{"a": {"values": [1.0', "[]", ""])
def test_damaged_file_starts_empty_and_is_set_aside(path, content, capsys):
    """Regression: a damaged file made every command fail at start."""
    path.write_text(content)
    vs = LocalVectorStore(path)
    assert vs.query([1.0, 0.0], 5) == [] and "damaged" in capsys.readouterr().err
    assert path.read_text() == content  # reading alone changes nothing
    vs.upsert([vec("b")])
    assert list(LocalVectorStore(path).items) == ["b"]
    assert path.with_suffix(".damaged").read_text() == content


def test_two_users_of_one_file_see_and_keep_each_others_vectors(path):
    """Regression: each process rewrote the file from its own copy and dropped the other one's vectors."""
    a, b = LocalVectorStore(path), LocalVectorStore(path)
    a.upsert([vec("a")])
    b.upsert([vec("b", end=300)])
    a.upsert([vec("c")])
    assert set(LocalVectorStore(path).items) == {"a", "b", "c"}
    assert {h["id"] for h in b.query([1.0, 0.0], 5)} == {"a", "b", "c"}
    assert a.prune(200, dim=2) == 2 and {h["id"] for h in b.query([1.0, 0.0], 5)} == {"b"}
    b.reset()
    assert a.query([1.0, 0.0], 5) == []


def test_parallel_processes_lose_nothing(path):
    code = ("import sys; from pathlib import Path; from logdet.vector import LocalVectorStore as S\n"
            "s = S(Path(sys.argv[1]))\n"
            "for i in range(25): s.upsert([{'id': f'{sys.argv[2]}-{i}', 'values': [1.0], 'metadata': {}}])")
    ps = [subprocess.Popen([sys.executable, "-c", code, str(path), n], cwd=ROOT) for n in "xyz"]
    assert [p.wait(30) for p in ps] == [0, 0, 0]
    assert len(LocalVectorStore(path).items) == 75


def test_search_while_another_thread_writes(path):
    vs = LocalVectorStore(path)
    vs.upsert([vec(f"s{i}") for i in range(300)])
    errors, stop = [], threading.Event()

    def search():
        while not stop.is_set():
            try:
                vs.query([1.0, 0.0], 5)
            except Exception as e:
                errors.append(e)
                return
    th = threading.Thread(target=search)
    th.start()
    for i in range(40):
        vs.upsert([vec(f"n{i}")])
    stop.set()
    th.join(10)
    assert errors == [] and len(vs.items) == 340
