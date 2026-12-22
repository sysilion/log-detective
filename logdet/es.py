"""`logdet pull-es`: incremental pull from Elasticsearch (stdlib urllib only).

Paging: a point-in-time (PIT) + `search_after` scan, sorted by the timestamp field (ES adds the implicit
`_shard_doc` tiebreaker), so deep pages are consistent. Clusters without PIT (old ES, OpenSearch) fall back
to timestamp-range pages.

Checkpoint: the last timestamp seen (epoch ms). The next run starts *at* that timestamp (inclusive) and
documents seen twice at the boundary are dropped by the idempotent event hash, which includes the ES `_id`.

Configuration (env vars, or "elasticsearch" in the auth file for credentials):
  LOGDET_ES_URL, LOGDET_ES_INDEX (default logs-*), LOGDET_ES_TS_FIELD (@timestamp),
  LOGDET_ES_QUERY (query DSL JSON or a Lucene query string), LOGDET_ES_FIELDS (JSON field-name overrides),
  LOGDET_ES_LATENCY_UNIT (ms|s|us|ns), LOGDET_ES_BATCH (1000), LOGDET_ES_START (ISO start when no checkpoint),
  LOGDET_ES_API_KEY or LOGDET_ES_USER + LOGDET_ES_PASSWORD.
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote

from .config import auth_entry, env
from .ingest import Checkpoints, IncrementalIngestor
from .net import HTTPError, request_json
from .parse import ERROR_LEVELS, Event
from .store import Store

DEFAULT_FIELDS = {
    "message": ["message", "log", "msg", "event.original"],
    "level": ["log.level", "level", "severity", "loglevel"],
    "status": ["http.response.status_code", "status", "status_code"],
    "latency": ["latency_ms", "duration_ms", "event.duration", "response_time"],
    "service": ["service.name", "service", "app", "kubernetes.container.name"],
    "path": ["url.path", "path", "route", "http.request.path"],
}
UNIT_TO_MS = {"ms": 1.0, "s": 1000.0, "us": 0.001, "ns": 0.000001}


def _auth(field_name: str) -> str:
    """One field of the auth file's "elasticsearch" entry (key, user or password)."""
    return str(auth_entry("elasticsearch").get(field_name) or "")


@dataclass
class ESConfig:
    url: str = field(default_factory=lambda: env("LOGDET_ES_URL").rstrip("/"))
    index: str = field(default_factory=lambda: env("LOGDET_ES_INDEX", "logs-*"))
    ts_field: str = field(default_factory=lambda: env("LOGDET_ES_TS_FIELD", "@timestamp"))
    query: str = field(default_factory=lambda: env("LOGDET_ES_QUERY"))
    fields_json: str = field(default_factory=lambda: env("LOGDET_ES_FIELDS"))
    latency_unit: str = field(default_factory=lambda: env("LOGDET_ES_LATENCY_UNIT", "ms"))
    batch: int = field(default_factory=lambda: int(env("LOGDET_ES_BATCH", "1000")))
    start: str = field(default_factory=lambda: env("LOGDET_ES_START"))
    api_key: str = field(default_factory=lambda: env("LOGDET_ES_API_KEY") or _auth("key"))
    user: str = field(default_factory=lambda: env("LOGDET_ES_USER") or _auth("user"))
    password: str = field(default_factory=lambda: env("LOGDET_ES_PASSWORD") or _auth("password"))

    def headers(self) -> dict:
        if self.api_key:
            return {"Authorization": f"ApiKey {self.api_key}"}
        if self.user:
            tok = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            return {"Authorization": f"Basic {tok}"}
        return {}

    def field_map(self) -> dict:
        m = {k: list(v) for k, v in DEFAULT_FIELDS.items()}
        if self.fields_json:
            for k, v in json.loads(self.fields_json).items():
                m[k] = [v] if isinstance(v, str) else list(v)
        return m

    def user_query(self) -> dict | None:
        q = self.query.strip()
        if not q:
            return None
        if q.startswith("{"):
            return json.loads(q)
        return {"query_string": {"query": q}}


def _get(src: dict, path: str):
    """Read 'a.b.c' from nested _source, also accepting flat dotted keys."""
    if path in src:
        return src[path]
    cur = src
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _first(src: dict, paths: list[str]):
    for p in paths:
        v = _get(src, p)
        if v not in (None, ""):
            return v
    return None


def hit_to_event(hit: dict, ts_ms: float, fmap: dict, unit: str) -> Event:
    """Map one search hit to an Event. `raw` is a compact JSON line that includes the ES `_id`, so the
    idempotent event hash tells apart two documents with the same timestamp and message."""
    src = hit.get("_source") or {}
    msg = _first(src, fmap["message"])
    msg = msg if isinstance(msg, str) else json.dumps(msg) if msg is not None else ""
    status = _first(src, fmap["status"])
    status = int(status) if isinstance(status, (int, float)) or (isinstance(status, str) and status.isdigit()) else None
    lat = _first(src, fmap["latency"])
    lat = float(lat) * UNIT_TO_MS.get(unit, 1.0) if isinstance(lat, (int, float)) else None
    level = str(_first(src, fmap["level"]) or ("ERROR" if status and status >= 500 else "INFO")).upper()
    service = _first(src, fmap["service"])
    path = _first(src, fmap["path"])
    source = str(service or hit.get("_index") or "es")[:64].replace("/", "_")
    raw = json.dumps({"_id": hit.get("_id"), "@ts": datetime.fromtimestamp(ts_ms / 1000, timezone.utc)
                      .isoformat(timespec="milliseconds"), "level": level, "service": service,
                      "status": status, "latency_ms": lat, "path": path, "message": msg[:1500]},
                     ensure_ascii=False)
    if level not in ERROR_LEVELS and status and status >= 500:
        level = "ERROR"
    return Event(source, 0, ts_ms / 1000, level, msg[:2000], raw, status, lat,
                 str(path) if path else None, str(service) if service else None)


def _iso_to_ms(s: str) -> float:
    dt = datetime.fromisoformat(s)
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp() * 1000


def _index_url(es: ESConfig) -> str:
    return f"{es.url}/{quote(es.index, safe='*,')}"


def _search_body(es: ESConfig, lower_ms: float, extra_filters: list[dict]) -> dict:
    """One page, oldest first, of documents at or after `lower_ms` that match the user's query."""
    ts_range = {"range": {es.ts_field: {"gte": int(lower_ms), "format": "epoch_millis"}}}
    return {"size": es.batch, "query": {"bool": {"filter": [ts_range] + extra_filters}},
            "sort": [{es.ts_field: {"order": "asc"}}], "track_total_hits": False}


def _open_pit(es: ESConfig, headers: dict) -> str | None:
    """A point-in-time id, or None when the cluster has no PIT support (old ES, OpenSearch)."""
    try:
        return request_json("POST", f"{_index_url(es)}/_pit?keep_alive=2m", None, headers, timeout=30).get("id")
    except (HTTPError, AttributeError):
        return None


def _close_pit(es: ESConfig, headers: dict, pit: str) -> None:
    try:
        request_json("DELETE", f"{es.url}/_pit", {"id": pit}, headers, timeout=15)
    except Exception:  # best effort: an unclosed PIT expires after its keep_alive
        pass


def _hit_ts_ms(hit: dict, es: ESConfig) -> float:
    """Timestamp of a hit in epoch ms: the sort value, else the document's own timestamp field."""
    return float((hit.get("sort") or [None])[0] or _iso_to_ms(str(_get(hit["_source"], es.ts_field))))


def _ingest_page(ing: IncrementalIngestor, hits: list[dict], es: ESConfig, fmap: dict, stats: dict) -> float:
    """Ingest one page grouped by source, update `stats`, and return the newest timestamp (ms) on it."""
    by_source: dict[str, list[Event]] = {}
    newest = 0.0
    for h in hits:
        ts_ms = _hit_ts_ms(h, es)
        ev = hit_to_event(h, ts_ms, fmap, es.latency_unit)
        by_source.setdefault(ev.source, []).append(ev)
        newest = max(newest, ts_ms)
    for source, evs in by_source.items():
        r = ing.add_new(source, evs)
        stats["accepted"] += r["events"]
        stats["duplicates"] += r["duplicates"]
    stats["fetched"] += len(hits)
    return newest


def pull_once(det, es: ESConfig | None = None, log=print, store: Store | None = None) -> dict:
    """Fetch documents newer than the checkpoint and ingest them idempotently (into `store` when given)."""
    es = es or ESConfig()
    if not es.url:
        raise RuntimeError("LOGDET_ES_URL is not set")
    ckpts = Checkpoints(det.cfg.home)
    key = f"es:{es.url}|{es.index}|{es.ts_field}"
    lower = ckpts.get(key).get("ts") or (_iso_to_ms(es.start) if es.start else (time.time() - 86400) * 1000)
    hdr, fmap = es.headers(), es.field_map()
    uq = es.user_query()
    extra_filters = [uq] if uq else []

    pit = _open_pit(es, hdr)
    ing = IncrementalIngestor(det, store)
    stats = {"fetched": 0, "accepted": 0, "duplicates": 0, "pages": 0, "mode": "pit" if pit else "range"}
    max_ts, search_after, range_lower = lower, None, lower
    try:
        while True:
            if pit:  # consistent deep paging: same lower bound, advance with search_after
                body = _search_body(es, lower, extra_filters)
                body["pit"] = {"id": pit, "keep_alive": "2m"}
                if search_after:
                    body["search_after"] = search_after
                url = f"{es.url}/_search"
            else:  # no PIT: advance the lower bound to the last timestamp of the previous page
                body = _search_body(es, range_lower, extra_filters)
                url = f"{_index_url(es)}/_search"
            res = request_json("POST", url, body, hdr, timeout=60)
            if pit and res.get("pit_id"):
                pit = res["pit_id"]
            hits = (res.get("hits") or {}).get("hits") or []
            stats["pages"] += 1
            if not hits:
                break
            max_ts = max(max_ts, _ingest_page(ing, hits, es, fmap, stats))
            if len(hits) < es.batch:
                break
            if pit:
                search_after = hits[-1]["sort"]
            else:
                page_max = float(hits[-1]["sort"][0])
                if page_max <= range_lower:  # a full page with one timestamp: can't advance without PIT
                    log(f"[pull-es] warning: more than {es.batch} docs share timestamp {page_max}; "
                        "raise LOGDET_ES_BATCH or use a cluster with PIT")
                    break
                range_lower = page_max
    finally:
        if pit:
            _close_pit(es, hdr, pit)
    ckpts.set(key, {"ts": max_ts, "updated": time.time()})
    stats["checkpoint_ms"] = max_ts
    return stats
