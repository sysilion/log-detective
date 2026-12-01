"""Deterministic statistics: latency/error spikes and new error signatures vs a baseline."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from .parse import WARN_LEVELS
from .store import Store

CHANGE_RE = re.compile(
    r"\b(deploy(?:ed|ing|ment)?|release[d]?|rollout|rolled|restart(?:ed|ing)?|start(?:ed|ing)|"
    r"migrat\w*|config(?:uration)? (?:change|reload)\w*|scal(?:ed|ing)|cron|batch|job|"
    r"failover|promot\w*|oom\w*|killed|upgrade\w*|feature flag)\b", re.I)


_PATH_ID_RE = re.compile(r"/\d+")


def pct(vals: list[float], p: float) -> float | None:
    """Nearest-rank percentile (p in 0..1); None for no values."""
    if not vals:
        return None
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(round(p * (len(vals) - 1))))]


@dataclass
class Window:
    start: float
    end: float
    lines: int = 0
    requests: int = 0
    errors: int = 0
    error_rate: float = 0.0
    p50: float | None = None
    p95: float | None = None
    p99: float | None = None


@dataclass
class Stats:
    window: Window
    baseline: Window
    timeline: list[dict] = field(default_factory=list)
    anomaly: dict | None = None
    signatures: list[dict] = field(default_factory=list)
    paths: list[dict] = field(default_factory=list)
    changes: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _requests(rows) -> list:
    reqs = [r for r in rows if r["status"] is not None]
    nginx = [r for r in reqs if r["service"] == "nginx"]
    return nginx or reqs


def _window(rows, start: float, end: float) -> Window:
    reqs = _requests(rows)
    lat = [r["latency_ms"] for r in (reqs or rows) if r["latency_ms"] is not None]
    w = Window(start, end, lines=len(rows), requests=len(reqs))
    w.errors = sum(1 for r in reqs if r["status"] >= 500) if reqs else sum(r["is_error"] for r in rows)
    denom = len(reqs) or len(rows)
    w.error_rate = w.errors / denom if denom else 0.0
    w.p50, w.p95, w.p99 = pct(lat, .5), pct(lat, .95), pct(lat, .99)
    return w


def _is_problem(r) -> bool:
    if r["service"] == "nginx":
        return r["status"] is not None and r["status"] >= 500
    return bool(r["is_error"]) or r["level"] in WARN_LEVELS


def _baseline(store: Store, start: float, end: float) -> tuple[list, float, float]:
    """Baseline rows, where they start and how many seconds they cover.

    Normally the period right before the window (same length, at least 30 min). With too little history
    there, everything outside the window is used instead."""
    span = max(end - start, 1800.0)
    rows, b_start, covered = store.events(start - span, start), start - span, span
    if len(rows) < 20:
        rng = store.time_range()
        if rng:
            rows = store.events(rng[0], start) + store.events(end, rng[1] + 1)
            b_start = min(rng[0], start)
            covered = max(start - rng[0], 0) + max(rng[1] + 1 - end, 0)
    return rows, b_start, covered


def _timeline(rows) -> list[dict]:
    """Per-minute request count, error count and p95."""
    buckets: dict[int, list] = {}
    for r in _requests(rows) or rows:
        buckets.setdefault(int(r["ts"] // 60) * 60, []).append(r)
    out = []
    for t in sorted(buckets):
        rs = buckets[t]
        lat = [r["latency_ms"] for r in rs if r["latency_ms"] is not None]
        err = sum(1 for r in rs if (r["status"] or 0) >= 500 or (r["status"] is None and r["is_error"]))
        out.append({"t": t, "n": len(rs), "err": err, "p95": pct(lat, .95)})
    return out


def _anomaly(timeline: list[dict], window: Window, baseline: Window) -> dict | None:
    """The span of minutes clearly worse than baseline (p95 > 2.5x and +200 ms, or 5xx rate +5 points)."""
    bp95 = baseline.p95 or (window.p50 or 0)
    bad = []
    for m in timeline:
        slow = m["p95"] is not None and bp95 and m["p95"] > max(2.5 * bp95, bp95 + 200)
        erry = m["n"] >= 5 and m["err"] / m["n"] > baseline.error_rate + 0.05
        if slow or erry:
            bad.append(m)
    if not bad:
        return None
    peak = max(bad, key=lambda m: (m["p95"] or 0))
    return {"start": bad[0]["t"], "end": bad[-1]["t"] + 60, "peak": peak["t"],
            "peak_p95": peak["p95"], "bad_minutes": len(bad),
            "peak_error_rate": max(m["err"] / m["n"] for m in bad if m["n"])}


def _signatures(rows, base_rows, win_len: float, base_len: float) -> list[dict]:
    """Top problem signatures in the window, flagged new or rate-compared with the baseline."""
    win_len, base_len = max(win_len, 1), max(base_len, 1)
    base_sig: dict[str, int] = {}
    for r in base_rows:
        if _is_problem(r):
            base_sig[r["sig"]] = base_sig.get(r["sig"], 0) + 1
    sigs: dict[str, dict] = {}
    for r in rows:
        if not _is_problem(r):
            continue
        s = sigs.setdefault(r["sig"], {"sig": r["sig"], "count": 0, "first_ts": r["ts"], "level": r["level"],
                                       "source": r["source"], "first_event_id": r["id"]})
        s["count"] += 1
    for s in sigs.values():
        bc = base_sig.get(s["sig"], 0)
        s["base_count"] = bc
        s["new"] = bc == 0
        s["ratio"] = (s["count"] / win_len) / (bc / base_len) if bc else None
    return sorted(sigs.values(), key=lambda s: (not s["new"] and (s["ratio"] or 0) < 3, -s["count"]))[:10]


def _latency_by_path(rows) -> dict[str, list[float]]:
    by_path: dict[str, list[float]] = {}
    for r in _requests(rows):
        if r["path"] and r["latency_ms"] is not None:
            by_path.setdefault(_PATH_ID_RE.sub("/:id", r["path"]), []).append(r["latency_ms"])
    return by_path


def _slow_paths(rows, base_rows) -> list[dict]:
    """Endpoints (>= 5 requests) ordered by how much their p95 grew against the baseline."""
    win, base = _latency_by_path(rows), _latency_by_path(base_rows)
    return sorted(
        ({"path": p, "n": len(v), "p95": pct(v, .95), "base_p95": pct(base.get(p, []), .95)}
         for p, v in win.items() if len(v) >= 5),
        key=lambda d: -((d["p95"] or 0) / (d["base_p95"] or d["p95"] or 1)))[:5]


def _changes(store: Store, start: float, end: float) -> list[dict]:
    """Deploy/job/restart-like events from 30 min before the window to its end (first 15)."""
    out = []
    for r in store.events(start - 1800, end):
        if r["service"] != "nginx" and CHANGE_RE.search(r["msg"] or ""):
            out.append({"ts": r["ts"], "source": r["source"], "lineno": r["lineno"],
                        "msg": r["msg"][:200], "id": r["id"]})
    return out[:15]


def analyze(store: Store, start: float, end: float) -> Stats:
    """Statistics for [start, end) against a baseline: timeline, anomaly, signatures, slow paths, changes."""
    rows = store.events(start, end)
    base_rows, b_start, base_len = _baseline(store, start, end)
    st = Stats(_window(rows, start, end), _window(base_rows, b_start, start))
    st.timeline = _timeline(rows)
    st.anomaly = _anomaly(st.timeline, st.window, st.baseline)
    st.signatures = _signatures(rows, base_rows, end - start, base_len)
    st.paths = _slow_paths(rows, base_rows)
    st.changes = _changes(store, start, end)
    return st
