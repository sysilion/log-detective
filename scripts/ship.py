#!/usr/bin/env python3
"""Minimal log shipper for log-detective's POST /api/ingest (stdlib only).

  LOGDET_INGEST_TOKEN=... python3 scripts/ship.py https://<sprite>.sprites.app nginx < access.log
  tail -F app.log | python3 scripts/ship.py https://<sprite>.sprites.app app --batch 200

Retries 5xx, 429 and network errors with exponential backoff (honouring Retry-After) so a push survives a
cold Sprite wake; never retries other 4xx. Each batch carries an Idempotency-Key, so a retried batch is
never double counted. A partial batch is sent after --flush seconds even when no further line arrives.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Iterable, Iterator


def batches(lines: Iterable[str], size: int, flush: float) -> Iterator[list[str]]:
    """Group lines into lists of up to `size`; a partial batch is yielded `flush` seconds after its first line.

    A thread does the blocking reads, so the deadline is kept while the input is silent.
    """
    q: queue.Queue = queue.Queue(maxsize=max(size, 1))  # bounded: a slow server must not fill the memory
    end = object()

    def read() -> None:
        error = None
        try:
            for line in lines:
                q.put(line)
        except Exception as e:  # e.g. undecodable input: re-raised in the main thread
            error = e
        q.put((end, error))

    threading.Thread(target=read, daemon=True).start()
    buf: list[str] = []
    deadline = 0.0
    while True:
        try:
            item = q.get(timeout=max(deadline - time.monotonic(), 0) if buf else None)
        except queue.Empty:
            yield buf
            buf = []
            continue
        if isinstance(item, tuple):
            if buf:
                yield buf
            if item[1]:
                raise item[1]
            return
        if not buf:
            deadline = time.monotonic() + flush
        buf.append(item)
        if len(buf) >= size:
            yield buf
            buf = []


def send(url: str, token: str, body: bytes, max_wait: float = 300.0, seq: int = 0) -> dict | None:
    """POST one batch, retrying transient errors. `seq` numbers the batches of a run: two batches with the
    same text are different log lines, while every retry of one batch keeps its key."""
    key = hashlib.sha1(b"%d|" % seq + body).hexdigest()
    delay, waited = 1.0, 0.0
    while True:
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": f"Bearer {token}", "Content-Type": "text/plain; charset=utf-8",
            "Idempotency-Key": key})
        try:
            with urllib.request.urlopen(req, timeout=35) as r:  # >= 30 s: a cold wake can be slow
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                print(f"giving up on batch: HTTP {e.code} {e.read()[:200]!r}", file=sys.stderr)
                return None
            try:
                retry_after = float(e.headers.get("Retry-After") or 0)
            except ValueError:  # an HTTP date: fall back to our own backoff
                retry_after = 0.0
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            retry_after = 0.0
            print(f"network error ({e}), retrying", file=sys.stderr)
        wait = max(retry_after, delay) + random.uniform(0, 0.5)
        if waited + wait > max_wait:
            print("giving up on batch after retries", file=sys.stderr)
            return None
        time.sleep(wait)
        waited += wait
        delay = min(delay * 2, 30.0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("base_url")
    ap.add_argument("source")
    ap.add_argument("--batch", type=int, default=500, help="lines per request")
    ap.add_argument("--flush", type=float, default=5.0, help="max seconds to hold a partial batch")
    a = ap.parse_args()
    token = os.environ.get("LOGDET_INGEST_TOKEN") or sys.exit("set LOGDET_INGEST_TOKEN")
    url = f"{a.base_url.rstrip('/')}/api/ingest?source={a.source}"
    for seq, batch in enumerate(batches(sys.stdin, a.batch, a.flush)):
        print(send(url, token, "".join(batch).encode(), seq=seq), file=sys.stderr)


if __name__ == "__main__":
    main()
