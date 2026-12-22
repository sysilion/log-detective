"""Ingest + ask orchestration: parse -> chunk -> embed -> vector store; question -> stats + retrieval -> LLM."""
from __future__ import annotations

import re
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator

from .analyze import Stats, analyze
from .config import Config, retention_cutoff
from .embed import HashEmbedder, get_embedder
from .ingest import iter_log_files
from .llm import ChatBackend, get_llm
from .parse import parse_lines
from .report import RULE_BASED, SYSTEM_PROMPT, build_prompt, clean_answer, heuristic_report
from .store import Chunk, Store, build_chunks
from .timeparse import TimeRange, parse_time_range
from .vector import get_vector_store

_CITE_LINE_RE = re.compile(r"^\[([^\]:]+):(\d+)\] (.*)$")
_INTERESTING_RE = re.compile(r"ERROR|FATAL|WARN|timeout|timed out|exhaust|refused|duration: \d{4,}|\" 5\d\d ", re.I)
_DIM_PROBE = "dimension probe"

@dataclass
class Investigation:
    """Everything computed locally for one question, before the LLM is involved."""
    question: str
    tr: TimeRange
    stats: Stats
    evidence: list[dict]
    hits: list[dict]
    retrieval_error: str | None
    t0: float


class Detective:
    """Owns the local store, the vector store and the embedder; runs ingest, retention and investigations."""

    def __init__(self, cfg: Config | None = None):
        self.cfg = cfg or Config()
        self.cfg.ensure_home()
        self.store = Store(self.cfg.db_path)
        self._vs = self._emb = None
        self._init_lock = threading.RLock()  # requests may be the first users of vs / emb at the same time

    @property
    def vs(self):
        with self._init_lock:
            if self._vs is None:
                self._vs = get_vector_store(self.cfg)
            return self._vs

    @property
    def emb(self):
        with self._init_lock:
            if self._emb is None:
                self._emb = get_embedder(self.cfg)
            return self._emb

    def embed_dim(self) -> int:
        """Vector size of the active embedder (one probe call; Pinecone needs it for index checks)."""
        return len(self.emb.embed([_DIM_PROBE])[0])

    # ------------------------------------------------------------ ingest
    def ingest(self, paths: list[str], reset: bool = False, log=print) -> dict:
        t0 = time.time()
        if reset:
            self.store.reset()
            self.vs.reset()
        if self.vs.name == "pinecone":
            log(f"pinecone index '{self.cfg.pinecone_index}': {self.vs.ensure_index(self.embed_dim())} "
                f"(via {self.vs.via})")
        total_ev = total_ch = 0
        for f in iter_log_files(paths):
            source = self.store.file_source(f)
            with open(f, encoding="utf-8", errors="replace") as fh:
                events = list(parse_lines(fh, source, self.cfg.tz))
            chunks = build_chunks(events, self.cfg.window_seconds)
            # vectors of windows the file no longer has would be cited with line numbers that moved
            stale = self.store.chunk_ids(source) - {c.id for c in chunks}
            if stale:
                self.vs.delete_ids(sorted(stale))
            self.store.remove_source(source)
            self.store.add_events(events)
            self.store.add_chunks(chunks)
            self.upsert_chunks(chunks)
            total_ev += len(events)
            total_ch += len(chunks)
            log(f"  {source}: {len(events)} events -> {len(chunks)} chunks"
                + (f" ('{f.name}' is another file or a pushed source)" if source != f.name else ""))
        if self.vs.name == "pinecone" and total_ch:
            try:
                log(f"pinecone namespace '{self.cfg.pinecone_namespace}': {self.vs.wait_until(total_ch)} vectors")
            except Exception as e:  # stats are informational only
                log(f"pinecone stats unavailable: {str(e)[:120]}")
        pruned = None
        if self.cfg.retention_days:
            try:
                pruned = self.prune()
                if any(pruned[k] for k in ("events", "chunks", "vectors")):
                    log(f"retention {self.cfg.retention_days:g}d: pruned {pruned['events']} events, "
                        f"{pruned['chunks']} chunks, {pruned['vectors']} vectors older than {pruned['cutoff_iso']}")
            except Exception as e:  # retention must never break ingest
                log(f"retention prune failed: {str(e)[:160]}")
        return {"events": total_ev, "chunks": total_ch, "vector": self.vs.name, "embed": self.emb.name,
                "seconds": round(time.time() - t0, 2), "pruned": pruned}

    def upsert_chunks(self, chunks: list[Chunk]) -> None:
        """Embed chunk texts in batches and upsert them (deterministic ids overwrite open windows)."""
        vectors = []
        for i in range(0, len(chunks), 96):
            batch = chunks[i:i + 96]
            for c, v in zip(batch, self.emb.embed([c.text for c in batch], "passage")):
                vectors.append({"id": c.id, "values": v, "metadata": {
                    "source": c.source, "ts_start": c.ts_start, "ts_end": c.ts_end,
                    "n_errors": c.n_errors, "text": c.text[:3500]}})
        if vectors:
            self.vs.upsert(vectors)

    # ------------------------------------------------------------ retention
    def prune(self, days: float | None = None, dry_run: bool = False, now: datetime | None = None) -> dict:
        """Delete data whose time window ended more than `days` (default LOGDET_RETENTION_DAYS) before now.

        "now" honours LOGDET_NOW, so a demo pinned in the past never prunes its own dataset.
        """
        days = self.cfg.retention_days if days is None else days
        now = now or self.cfg.now()
        cutoff = retention_cutoff(now.timestamp(), days)
        out = {"days": days, "dry_run": dry_run, "cutoff": cutoff, "events": 0, "chunks": 0, "vectors": 0,
               "cutoff_iso": datetime.fromtimestamp(cutoff, self.cfg.tz).isoformat() if cutoff else None}
        if cutoff is None:
            return out
        out["events"], out["chunks"] = self.store.prune(cutoff, dry_run)
        out["vectors"] = self.vs.prune(cutoff, self.embed_dim(), dry_run)
        return out

    # ------------------------------------------------------------ ask
    def prepare(self, question: str, now: datetime | None = None, tr: TimeRange | None = None,
                db_lock=None) -> Investigation:
        """Phase 1 (fast): time range, baseline stats, retrieval and evidence.

        `tr` overrides the range parsed from the question (watch mode passes its lookback window).
        `db_lock` guards a shared SQLite connection. It is held for the SQLite steps only, not while the
        embedder and the vector store are queried, which can be network calls. Callers must not hold it."""
        t0 = time.time()
        db_lock = db_lock or nullcontext()
        now = now or self.cfg.now()
        with db_lock:
            tr = tr or parse_time_range(question, now, self.cfg.tz, self.store.time_range())
            stats = analyze(self.store, tr.start_ts, tr.end_ts)

        query = question + "\n" + "\n".join(s["sig"] for s in stats.signatures[:5])
        lo, hi = tr.start_ts - 1800, tr.end_ts
        retrieval_error = None
        try:
            qv = self.emb.embed([query], "query")[0]
            hits = self.vs.query(qv, top_k=8, start=lo, end=hi)
        except Exception as e:  # embedder or vector store unreachable: rank this window's chunks locally
            retrieval_error = f"{self.vs.name}/{self.emb.name}: {str(e)[:200]}"
            with db_lock:
                chunks = self.store.chunks_between(lo, hi)
            hits = local_rerank(chunks, query, top_k=8)
        with db_lock:
            evidence = self._evidence(stats, hits)
        return Investigation(question, tr, stats, evidence, hits, retrieval_error, t0)

    def _prompt(self, inv: Investigation) -> str:
        return build_prompt(inv.question, inv.tr, inv.stats, inv.evidence, self.cfg.tz)

    def _report(self, inv: Investigation) -> str:
        return heuristic_report(inv.question, inv.stats, inv.evidence, self.cfg.tz)

    def _llm(self, use_llm: bool) -> tuple[ChatBackend | None, str | None]:
        """(backend or None, configuration error or None)."""
        try:
            return (get_llm(self.cfg) if use_llm else None), None
        except Exception as e:  # misconfigured backend: still answer with the rule-based report
            return None, str(e)[:300]

    def answer(self, inv: Investigation, use_llm: bool = True) -> dict:
        """Phase 2 (network, slow): ask the LLM; fall back to the rule-based report. No SQLite access."""
        llm, err = self._llm(use_llm)
        if llm is not None:
            try:
                text = llm.chat(SYSTEM_PROMPT, self._prompt(inv))
                if text:
                    return self.result(inv, text, llm.name, None)
            except Exception as e:  # keep the demo alive if the model is unreachable
                err = str(e)[:300]
        return self.result(inv, self._report(inv), RULE_BASED, err)

    def answer_stream(self, inv: Investigation, use_llm: bool = True) -> Iterator[tuple[str, object]]:
        """Like answer(), but yields ("delta", text) chunks as the LLM streams, then ("done", result)."""
        llm, err = self._llm(use_llm)
        parts: list[str] = []
        if llm is not None:
            try:
                for chunk in llm.stream(SYSTEM_PROMPT, self._prompt(inv)):
                    parts.append(chunk)
                    yield "delta", chunk
            except Exception as e:
                err = str(e)[:300]
            if parts and err:  # stream broke mid-answer: fetch the full answer once, non-streaming
                try:
                    full = llm.chat(SYSTEM_PROMPT, self._prompt(inv))
                    if full:
                        yield "done", self.result(inv, full, llm.name, None)
                        return
                except Exception as e2:
                    err = f"{err}; recovery failed: {str(e2)[:150]}"
            if parts:  # a partial answer (flagged via llm_error, so it is never cached)
                yield "done", self.result(inv, "".join(parts).strip(), llm.name, err)
                return
        text = self._report(inv)
        yield "delta", text
        yield "done", self.result(inv, text, RULE_BASED, err)

    def result(self, inv: Investigation, answer: str, llm_name: str | None, llm_error: str | None) -> dict:
        """The response dict shared by the CLI and the HTTP API (`llm_name` is None for stream metadata)."""
        tr = inv.tr
        return {
            "question": inv.question,
            "range": {"start": tr.start.isoformat(), "end": tr.end.isoformat(), "label": tr.label,
                      "explicit": tr.explicit},
            "answer": clean_answer(answer), "llm": llm_name, "llm_error": llm_error, "retrieval_error": inv.retrieval_error,
            "vector": self.vs.name, "embed": self.emb.name,
            "stats": inv.stats.to_dict(), "evidence": inv.evidence,
            "retrieved": [{"id": h["id"], "score": round(h["score"], 3), "source": h["metadata"].get("source"),
                           "ts_start": h["metadata"].get("ts_start")} for h in inv.hits],
            "elapsed_ms": int((time.time() - inv.t0) * 1000),
        }

    def ask(self, question: str, now: datetime | None = None, use_llm: bool = True) -> dict:
        """One-shot investigation: prepare() + answer()."""
        return self.answer(self.prepare(question, now), use_llm)

    def _evidence(self, stats: Stats, hits: list[dict], limit: int = 14) -> list[dict]:
        """Pick up to `limit` citable log lines: first occurrences of the top error signatures, the change
        events nearest the anomaly, slow non-HTTP operations, then interesting lines of retrieved chunks."""
        seen, ev = set(), []

        def add(source, lineno, ts, line, why):
            key = (source, int(lineno))
            if key in seen or len(ev) >= limit:
                return
            seen.add(key)
            ev.append({"source": source, "lineno": int(lineno), "ts": ts, "line": line[:400], "why": why})

        st = self.store
        for s in stats.signatures[:4]:
            r = st.event_by_id(s["first_event_id"])
            if r:
                add(r["source"], r["lineno"], r["ts"], r["raw"].splitlines()[0],
                    "first occurrence of " + ("new " if s["new"] else "") + "error signature")
        anchor = stats.anomaly["start"] if stats.anomaly else stats.window.start
        near = sorted((c for c in stats.changes if anchor - 1200 <= c["ts"] <= anchor + 120),
                      key=lambda c: anchor - c["ts"])[:3]
        for c in near:
            r = st.event_by_id(c["id"])
            add(c["source"], c["lineno"], c["ts"], r["raw"].splitlines()[0] if r else c["msg"],
                "change event before anomaly")
        for r in st.slow_operations(stats.window.start, stats.window.end, min_ms=5000, limit=2):
            add(r["source"], r["lineno"], r["ts"], r["raw"].splitlines()[0], "slow operation (>5s)")
        for h in hits:
            md = h["metadata"]
            picked = 0
            for line in (md.get("text") or "").splitlines()[1:]:
                m = _CITE_LINE_RE.match(line)
                if not m or picked >= 3:
                    continue
                if _INTERESTING_RE.search(m.group(3)):
                    r = st.event_at(m.group(1), int(m.group(2)))
                    add(m.group(1), m.group(2), r["ts"] if r else md.get("ts_start"),
                        r["raw"].splitlines()[0] if r else m.group(3), f"retrieved chunk (score {h['score']:.2f})")
                    picked += 1
        ev.sort(key=lambda e: e["ts"] or 0)
        for i, e in enumerate(ev, 1):
            e["cite"] = f"E{i}"
        return ev


def local_rerank(chunks: list[Chunk], query: str, top_k: int = 8) -> list[dict]:
    """Fallback retrieval: hash-embed the window's chunks on the fly and rank by cosine."""
    if not chunks:
        return []
    emb = HashEmbedder()
    q = emb.embed([query])[0]
    vecs = emb.embed([c.text for c in chunks])
    scored = sorted(((sum(a * b for a, b in zip(q, v)), c) for v, c in zip(vecs, chunks)), key=lambda x: -x[0])
    return [{"id": c.id, "score": sc, "metadata": {"source": c.source, "ts_start": c.ts_start, "ts_end": c.ts_end,
                                                   "n_errors": c.n_errors, "text": c.text}} for sc, c in scored[:top_k]]
