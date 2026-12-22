"""Incremental ingestion shared by every continuous mode.

- `Checkpoints`: per-source progress in LOGDET_HOME/checkpoints.json
  (files: inode + byte offset + line counter; Elasticsearch: last timestamp + ids seen at it).
- `IncrementalIngestor.add()`: store only the new events, then rebuild and re-upsert just the
  time windows they touched. Chunk ids are deterministic (source|window start), so a window that is
  still open is overwritten in place until it closes.
- `follow_files()`: read only lines appended since the last run; handles rotation and truncation.
- `parse_payload()`: NDJSON / JSON array / plain-text bodies (HTTP ingest, Fluent Bit, Vector).

Line numbers in follow modes are per-source sequence numbers (they keep counting across rotations),
so citations stay unique.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Iterable, Iterator

from .parse import Event, parse_line, parse_lines
from .store import Store, build_chunks
from .util import write_json_atomic

CHECKPOINT_FILE = "checkpoints.json"
LOG_SUFFIXES = {".log", ".jsonl", ".json", ".txt", ".ndjson", ""}


def iter_log_files(paths: list[str]) -> Iterator[Path]:
    """Expand files and directories (recursively; log-like suffixes, no dotfiles) in a stable order."""
    for p in map(Path, paths):
        if p.is_dir():
            yield from sorted(f for f in p.rglob("*") if f.is_file() and f.suffix in LOG_SUFFIXES
                              and not f.name.startswith("."))
        elif p.is_file():
            yield p
        else:
            raise FileNotFoundError(p)


class Checkpoints:
    """Small JSON key/value file; writes are atomic (tmp + rename)."""

    def __init__(self, home: Path):
        self.path = Path(home) / CHECKPOINT_FILE
        self.lock = threading.Lock()
        try:
            self.data: dict = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str) -> dict:
        return dict(self.data.get(key) or {})

    def set(self, key: str, value: dict) -> None:
        with self.lock:
            self.data[key] = value
            write_json_atomic(self.path, self.data)


class IncrementalIngestor:
    """Adds events for one source and refreshes only the windows they touch."""

    def __init__(self, det, store: Store | None = None):
        """`store` is a separate SQLite connection for the writes (default: the one of `det`).
        Threads that share an ingestor are serialized by `lock`."""
        self.det = det
        self.cfg = det.cfg
        self.store = store or det.store
        self.lock = threading.RLock()

    def add(self, source: str, events: list[Event], hashes: list[str] | None = None) -> dict:
        """Store events and upsert their windows atomically: if the vector upsert fails, nothing is kept,
        so a retried batch is processed again in full (and event hashes stop double counting)."""
        if not events:
            return {"events": 0, "chunks": 0}
        st = self.store
        try:
            st.add_events(events, commit=False, hashes=hashes)
            w = self.cfg.window_seconds
            buckets = sorted({int(e.ts // w) for e in events})
            chunks = []
            for b in buckets:
                chunks += build_chunks(st.events_for(source, b * w, (b + 1) * w), w)
            self.det.upsert_chunks(chunks)
            st.add_chunks(chunks, commit=False)
            st.db.commit()
        except Exception:
            st.db.rollback()
            raise
        return {"events": len(events), "chunks": len(chunks)}

    def add_new(self, source: str, events: list[Event], keep_repeats: bool = False) -> dict:
        """Idempotent add: drop events already stored (hash of source + ts + raw line) and in-batch
        duplicates, then renumber and add the rest.

        With `keep_repeats` the n-th identical line of a batch is an event of its own: a service that logs the
        same error 30 times within one second must count as 30. A retried batch repeats the same ordinals and
        is still dropped. Repeats split over two batches look like a retry and are kept once."""
        with self.lock:
            return self._add_new(source, events, keep_repeats)

    def _add_new(self, source: str, events: list[Event], keep_repeats: bool) -> dict:
        nth: Counter[str] = Counter()
        hashes = []
        for e in events:
            h = event_hash(e)
            nth[h] += 1
            hashes.append(event_hash(e, nth[h]) if keep_repeats else h)
        known = self.store.known_hashes(hashes)
        keep, keep_h, seen = [], [], set()
        for e, h in zip(events, hashes):
            if h in known or h in seen:
                continue
            seen.add(h)
            keep.append(e)
            keep_h.append(h)
        self.renumber(source, keep)
        res = self.add(source, keep, keep_h)
        res["duplicates"] = len(events) - len(keep)
        return res

    def renumber(self, source: str, events: list[Event]) -> list[Event]:
        """Give events per-source sequence numbers continuing after what is already stored."""
        base = self.store.max_lineno(source)
        for i, e in enumerate(events, 1):
            e.lineno = base + i
            e.source = source
        return events


def event_hash(e: Event, nth: int = 1) -> str:
    """Identity of a pushed or pulled event; `nth` tells identical lines of one batch apart (1 = plain hash)."""
    suffix = f"\0{nth}" if nth > 1 else ""
    return hashlib.sha1(f"{e.source}|{e.ts:.6f}|{e.raw}{suffix}".encode()).hexdigest()


def read_new_lines(path: Path, ck: dict) -> tuple[list[str], dict]:
    """Return complete lines appended since checkpoint `ck`, and the new checkpoint.

    Rotation (inode changed) and truncation (file smaller than the offset) restart from byte 0.
    A trailing partial line is left for the next read.
    """
    st = path.stat()
    offset = int(ck.get("offset", 0))
    if ck.get("inode") != st.st_ino or st.st_size < offset:
        offset = 0
    if st.st_size == offset:
        return [], {"inode": st.st_ino, "offset": offset}
    with open(path, "rb") as fh:
        fh.seek(offset)
        data = fh.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], {"inode": st.st_ino, "offset": offset}
    complete = data[:end + 1]
    lines = complete.decode("utf-8", errors="replace").splitlines(keepends=True)
    return lines, {"inode": st.st_ino, "offset": offset + len(complete)}


def follow_files(det, paths: list[str], ckpts: Checkpoints | None = None, log=print) -> dict:
    """One incremental pass over `paths` (files or directories)."""
    ckpts = ckpts or Checkpoints(det.cfg.home)
    ing = IncrementalIngestor(det)
    total = {"events": 0, "chunks": 0, "files": 0}
    for f in iter_log_files(paths):
        key = "file:" + str(f.resolve())
        lines, new_ck = read_new_lines(f, ckpts.get(key))
        if lines:
            source = det.store.file_source(f)
            events = ing.renumber(source, list(parse_lines(lines, source, det.cfg.tz)))
            res = ing.add(source, events)
            total["events"] += res["events"]
            total["chunks"] += res["chunks"]
            total["files"] += 1
            log(f"  {source}: +{res['events']} events, {res['chunks']} windows refreshed")
        ckpts.set(key, new_ck)
    return total


def tail(det, paths: list[str], flush_seconds: float, log=print, stop: threading.Event | None = None,
         max_cycles: int | None = None) -> None:
    """Poll files and flush new lines every `flush_seconds` (no dependencies). Ctrl-C/SIGTERM to stop."""
    ckpts = Checkpoints(det.cfg.home)
    last_prune, cycles = 0.0, 0
    while not (stop and stop.is_set()):
        try:
            res = follow_files(det, paths, ckpts, log=lambda *_: None)
            if res["events"]:
                log(f"[tail] +{res['events']} events from {res['files']} file(s), {res['chunks']} windows upserted")
        except Exception as e:  # keep tailing through transient errors (vector store hiccups etc.)
            log(f"[tail] error: {str(e)[:200]}")
        if det.cfg.retention_days and time.time() - last_prune > 3600:
            last_prune = time.time()
            try:
                det.prune()
            except Exception as e:
                log(f"[tail] prune error: {str(e)[:160]}")
        cycles += 1
        if max_cycles and cycles >= max_cycles:
            return
        if stop:
            stop.wait(flush_seconds)
        else:
            time.sleep(flush_seconds)


def parse_payload(body: bytes, source: str, tz) -> list[Event]:
    """Parse an HTTP ingest body: NDJSON, a JSON array of objects (Fluent Bit `format json`) or plain lines."""
    text = body.decode("utf-8", errors="replace")
    stripped = text.lstrip()
    lines: Iterable[str]
    if stripped.startswith("["):
        try:
            arr = json.loads(stripped)
            lines = [json.dumps(o) if isinstance(o, dict) else str(o) for o in arr]
        except ValueError:
            lines = text.splitlines()
    else:
        lines = text.splitlines()
    events, now = [], time.time()
    for i, line in enumerate(lines, 1):
        ev = parse_line(line, source, i, tz)
        if ev is None and line.strip():  # no timestamp: accept it as "now" rather than dropping it
            ev = Event(source, i, now, "INFO", line.strip()[:2000], line.strip()[:4000])
        if ev:
            events.append(ev)
    return events
