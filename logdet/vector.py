"""Vector stores: Pinecone (Sprites connector or direct API key) and a local JSON fallback."""
from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import Config
from .net import HTTPError, pinecone_control, pinecone_gateway, request_json
from .util import write_json_atomic

try:
    import fcntl
except ImportError:  # Windows: no lock between processes
    fcntl = None


def time_overlap_filter(start: float | None, end: float | None) -> dict | None:
    if start is None or end is None:
        return None
    return {"$and": [{"ts_start": {"$lt": end}}, {"ts_end": {"$gt": start}}]}


class LocalVectorStore:
    """Brute-force cosine search over a JSON file. Good for tests and offline demos.

    Several processes may share the file (`serve` with push ingest next to `tail`): every change happens
    under a file lock on top of the current file, and searches reload a file that changed. `items` is never
    modified in place, so a search can run in one thread while another one writes.
    """
    name = "local"

    def __init__(self, path: Path):
        self.path = path
        self.items: dict[str, dict] = {}
        self._seen: tuple | None = None  # identity of the file version held in `items`
        self._damaged = False
        self._lock = threading.RLock()
        self._refresh()

    def _refresh(self) -> None:
        """Load the file if it is not the version already in memory."""
        with self._lock:
            try:
                st = self.path.stat()
                version = (st.st_ino, st.st_mtime_ns, st.st_size)
                if version == self._seen:
                    return
                raw = self.path.read_bytes()
            except FileNotFoundError:
                self.items, self._seen, self._damaged = {}, None, False
                return
            try:
                items, self._damaged = json.loads(raw), False
                if not isinstance(items, dict):
                    raise ValueError("not a JSON object")
            except ValueError:  # e.g. cut off by a crash of a version that wrote in place
                items, self._damaged = {}, True
                print(f"warning: {self.path} is damaged, starting with an empty vector store; "
                      "ingest the logs again to rebuild it", file=sys.stderr)
            self.items, self._seen = items, version

    @contextmanager
    def _changing(self) -> Iterator[dict[str, dict]]:
        """A copy of the current items to modify; it is saved, and only then used, when the block ends."""
        with self._lock, open(self.path.with_suffix(".lock"), "w") as lock:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file is closed
            self._refresh()
            items = dict(self.items)
            yield items
            if self._damaged:
                os.replace(self.path, self.path.with_suffix(".damaged"))
            write_json_atomic(self.path, items, indent=None)
            st = self.path.stat()
            self.items, self._seen, self._damaged = items, (st.st_ino, st.st_mtime_ns, st.st_size), False

    def reset(self) -> None:
        with self._changing() as items:
            items.clear()

    def upsert(self, vectors: list[dict]) -> None:
        with self._changing() as items:
            for v in vectors:
                items[v["id"]] = {"values": v["values"], "metadata": v["metadata"]}

    def delete_ids(self, ids: list[str]) -> None:
        with self._changing() as items:
            for i in ids:
                items.pop(i, None)

    def prune(self, cutoff: float, dim: int, dry_run: bool = False) -> int:
        self._refresh()
        old = [k for k, it in self.items.items() if it["metadata"].get("ts_end", cutoff) < cutoff]
        if old and not dry_run:
            self.delete_ids(old)
        return len(old)

    def query(self, vector: list[float], top_k: int, start: float | None = None,
              end: float | None = None) -> list[dict]:
        self._refresh()
        nq = math.sqrt(sum(x * x for x in vector)) or 1.0
        scored = []
        for vid, it in self.items.items():
            md = it["metadata"]
            if start is not None and end is not None and not (md["ts_start"] < end and md["ts_end"] > start):
                continue
            vals = it["values"]
            if len(vals) != len(vector):
                continue
            nv = math.sqrt(sum(x * x for x in vals)) or 1.0
            scored.append((sum(a * b for a, b in zip(vector, vals)) / (nq * nv), vid, md))
        scored.sort(key=lambda s: -s[0])
        return [{"id": vid, "score": s, "metadata": md} for s, vid, md in scored[:top_k]]


class PineconeStore:
    """Pinecone data plane over REST.

    On a Sprite the calls go through the Sprites API gateway
    (`https://api.sprites.dev/v1/gateway/<provider>/<conn>/indexes/<index>/...`): the
    Sprite never holds the Pinecone key. Locally, PINECONE_API_KEY is used directly.
    """
    name = "pinecone"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ns = cfg.pinecone_namespace
        endpoint = pinecone_control(cfg)
        if endpoint is None:
            raise RuntimeError("Pinecone needs the Sprites Pinecone connector or PINECONE_API_KEY")
        self.control, self.headers, via_gateway = endpoint
        self.via = "gateway" if via_gateway else "direct"
        # the gateway resolves the index host; in direct mode it is looked up lazily (describe_index)
        self.base = f"{self.control}/indexes/{cfg.pinecone_index}" if via_gateway else ""

    def _host(self) -> str:
        if not self.base:
            info = request_json("GET", f"{self.control}/indexes/{self.cfg.pinecone_index}", headers=self.headers)
            self.base = "https://" + info["host"]
        return self.base

    def ensure_index(self, dim: int) -> str:
        """Create a serverless index if it does not exist (direct mode; best effort via gateway)."""
        try:
            info = request_json("GET", f"{self.control}/indexes/{self.cfg.pinecone_index}", headers=self.headers)
            have = info.get("dimension") if isinstance(info, dict) else None
            if have and have != dim:
                raise RuntimeError(f"Pinecone index '{self.cfg.pinecone_index}' has dimension {have}, "
                                   f"but the embedder produces {dim}. Recreate it or change LOGDET_EMBED.")
            return "exists"
        except HTTPError as e:
            if e.status != 404:
                return f"unchecked ({e.status})"
        request_json("POST", f"{self.control}/indexes", {
            "name": self.cfg.pinecone_index, "dimension": dim, "metric": "cosine",
            "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}},
        }, self.headers)
        return "created"

    def count(self) -> int:
        res = request_json("POST", self._host() + "/describe_index_stats", {}, self.headers)
        return int(((res.get("namespaces") or {}).get(self.ns) or {}).get("vectorCount", 0))

    def wait_until(self, expected: int, timeout: float = 30.0) -> int:
        """Pinecone serverless is eventually consistent: wait until the namespace shows the upserts."""
        deadline, n = time.time() + timeout, 0
        while time.time() < deadline:
            n = self.count()
            if n >= expected:
                break
            time.sleep(1.5)
        return n

    def reset(self) -> None:
        self._delete({"deleteAll": True})

    def _delete(self, what: dict) -> None:
        try:
            request_json("POST", self._host() + "/vectors/delete", {**what, "namespace": self.ns}, self.headers)
        except HTTPError as e:
            if e.status != 404:  # namespace not found is fine
                raise

    def expired_ids(self, cutoff: float, dim: int, limit: int = 10000) -> list[str]:
        """IDs of vectors whose window ended before `cutoff` (metadata filter on a query; any probe vector)."""
        probe = [1.0] + [0.0] * (dim - 1)
        res = request_json("POST", self._host() + "/query", {
            "vector": probe, "topK": limit, "includeMetadata": False, "includeValues": False,
            "namespace": self.ns, "filter": {"ts_end": {"$lt": cutoff}}}, self.headers)
        return [m["id"] for m in res.get("matches", [])]

    def delete_ids(self, ids: list[str], batch: int = 1000) -> None:
        for i in range(0, len(ids), batch):
            self._delete({"ids": ids[i:i + batch]})

    def prune(self, cutoff: float, dim: int, dry_run: bool = False, max_rounds: int = 20) -> int:
        """Delete expired vectors: query IDs by metadata filter, then delete by ID in batches.

        Delete-by-ID works on serverless and pod indexes and through the Sprites gateway, and the ID list
        gives exact counts for --dry-run. Rounds repeat while new IDs appear (>10k expired vectors).
        """
        seen: set[str] = set()
        for _ in range(max_rounds):
            new = [i for i in self.expired_ids(cutoff, dim) if i not in seen]
            if not new:
                break
            seen.update(new)
            if dry_run:
                break
            self.delete_ids(new)
        return len(seen)

    def upsert(self, vectors: list[dict]) -> None:
        for i in range(0, len(vectors), 100):
            request_json("POST", self._host() + "/vectors/upsert",
                         {"vectors": vectors[i:i + 100], "namespace": self.ns}, self.headers)

    def query(self, vector: list[float], top_k: int, start: float | None = None,
              end: float | None = None) -> list[dict]:
        body = {"vector": vector, "topK": top_k, "includeMetadata": True, "namespace": self.ns}
        flt = time_overlap_filter(start, end)
        if flt:
            body["filter"] = flt
        res = request_json("POST", self._host() + "/query", body, self.headers)
        return [{"id": m["id"], "score": m.get("score", 0.0), "metadata": m.get("metadata", {})}
                for m in res.get("matches", [])]


def get_vector_store(cfg: Config):
    mode = cfg.vector
    if mode == "auto":
        mode = "pinecone" if (pinecone_gateway(cfg) or cfg.pinecone_api_key) else "local"
    if mode == "pinecone":
        return PineconeStore(cfg)
    cfg.ensure_home()
    return LocalVectorStore(cfg.home / "vectors.json")
