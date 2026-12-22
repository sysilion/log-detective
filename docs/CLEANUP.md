# Cleanup survey and plan (2026-12-02)

Goal: tidy the code with **no behaviour change**. No new features, no change to CLI flags, file formats
(`checkpoints.json`, `findings.jsonl`, `watch_state.json`, `vectors.json`, the SQLite schema) or the HTTP API.
Baseline: 3,535 lines in `logdet/` (17 modules), 1,335 lines of tests, **90 tests passing**, no CI.

## Module map

| module | lines | role |
|---|---|---|
| `config.py` | 134 | env-var settings (`Config`), auth file, "now" override, retention cutoff |
| `net.py` | 135 | JSON/streaming HTTP helpers, Sprites gateway discovery |
| `parse.py` | 182 | log line → `Event` (JSON lines, nginx, plain text), error signatures |
| `store.py` | 189 | SQLite events/chunks, time-window chunk builder |
| `embed.py` | 87 | hash / Pinecone Inference / Ollama embedders |
| `vector.py` | 191 | local JSON vector store, Pinecone REST store |
| `analyze.py` | 151 | window-vs-baseline statistics, anomaly, signatures, change events |
| `timeparse.py` | 123 | ko/en time-range parser |
| `llm.py` | 225 | Gemini and Ollama chat backends, backend selection |
| `agent.py` | 377 | `Detective`: ingest, prune, prepare/answer; prompt and rule-based report |
| `ingest.py` | 200 | checkpoints, incremental ingestor, file follow/tail, HTTP payload parser |
| `es.py` | 211 | Elasticsearch incremental pull |
| `watch.py` | 286 | watch config, deterministic gating, incidents, findings |
| `alerts.py` | 152 | Slack / Discord / generic webhook delivery |
| `web.py` | 354 | HTTP UI + API, quota guards |
| `keepawake.py` | 74 | Sprites Tasks API keep-awake |
| `cli.py` | 302 | `logdet` commands |
| `sample.py` | 160 | sample incident generator |

## Findings, ranked

Ranked by risk to correctness first, then by how much they slow down the next change.

### A. Bugs (each fixed in its own commit)
1. **`POST /api/ask?x=1` answers with the NDJSON stream.** `do_POST` routes on the parsed path but then picks
   JSON-vs-stream with the raw `self.path`, so any query string turns the JSON route into the stream route.
2. **A non-numeric `Retry-After` aborts alert delivery.** `alerts.post_json` calls `float()` on the header; an
   HTTP-date value raises `ValueError`, which skips the remaining retries (the caller logs a delivery error).
3. **`logdet alert-test` ignores `LOGDET_PUBLIC_URL`.** Real alerts link to `LOGDET_PUBLIC_URL` or
   `[alerts] ui_url`; the test alert only looks at the config file, so it can show a different link (or none).

### B. Test gaps around the riskiest code
4. `analyze()` (80-line function, the basis of every answer and every alert) has four synthetic tests but no
   full-output check. `Detective._evidence`, the LLM prompt and the rule-based report are only asserted loosely.
   → golden-file characterization test on the seeded sample incident before touching them.
5. `store.build_chunks` (chunk ids and text are what Pinecone holds) has no direct test.
6. `cli.py` is exercised by one test. → smoke tests for `ask --json`, `doctor`, `prune`, `watch --once`.
7. `net.request_json` / `stream_lines` request building, `LocalVectorStore`, `KeepAwake` beat/release: partly
   covered through the fake gateway; add direct tests where the refactor touches them.

### C. Duplication
8. "Current time" (`parse_now(cfg.now_override, cfg.tz) or datetime.now(cfg.tz)`) is spelled out in
   `agent.prune`, `agent.prepare`, `cli.cmd_sample` and `watch.now_ts`. → `Config.now()`.
9. Atomic JSON write (tmp + `os.replace`) in `ingest.Checkpoints.set` and `watch.Watcher._save_state`.
10. Request building (headers, JSON body, `HTTPError` mapping) twice in `net.py`.
11. Pinecone "gateway or direct key" resolution and headers in `embed.PineconeEmbedder` and `vector.PineconeStore`.
12. Auth-file reading in `config.auth_key` and `es._auth_entry`.
13. `OllamaChat` and `GeminiChat` share `__init__`/`name`; Ollama builds the same request body twice.
14. Embedding-dimension probe (`len(emb.embed(["dimension probe"])[0])`) in `agent.ingest`, `agent.prune`, `cli.doctor`.
15. `lambda m: print(m, flush=True)` five times (`cli.py`, `web.py`); `200 <= code < 300` three times.
16. `("WARN", "WARNING")` literals in `store.py` and `analyze.py` while `parse.WARN_LEVELS` sits unused;
    Korean detection regex twice in `agent.py`; `"findings.jsonl"` twice in `watch.py`.
17. The ES timestamp range filter and the quoted index URL are built twice in `es.pull_once`.

### D. Long functions / oversized files
18. `analyze.analyze` (80 lines, six concerns) → one helper per concern.
19. `es.pull_once` (77 lines) → PIT open/close, page request, page ingest.
20. `agent.py` (377 lines) mixes orchestration with prompt/report rendering → `report.py`.
21. `web.py` (354 lines): quota guards are independent of the handler → `guards.py`.
22. `watch.load_config` builds `Watch` objects inline → `Watch.from_dict`.

### E. Leaky abstractions and naming
23. `config._env` is private but imported by `alerts`, `watch` and `es`. → public `env`.
24. `ingest.follow_files` imports `agent._iter_files` lazily (import cycle, private name). It belongs to `ingest`.
25. `web.make_server` reads the ask quotas from `os.environ` directly; everything else goes through `Config`.
26. `cli.py`: `import time as _t`, `datetime as _dt`, a one-line `_now` wrapper, imports scattered mid-function.
27. `Detective.result(inv, "", None, None)` passes `None` where the signature says `str`.

### F. Stale comments and docs
28. `web.py` docstring says "There is no ingest/admin endpoint over HTTP" and lists four routes; there are eight.
29. `watch.evaluate` docstring lists a return key (`incident`) that does not exist.
30. `pyproject.toml` description and `scripts/sprite-deploy.sh` header still say "Pinecone + Ollama"; Gemini is the default LLM.
31. README: test count (89), and "pruning runs at the end of every `logdet ingest`" (it also runs in
    `--follow-state`, `tail` hourly and `pull-es`).
32. Version string in three places (`pyproject.toml`, `__init__.py`, the `log-detective/0.1` User-Agent).

### G. Dead code, unused deps and config
33. `parse.WARN_LEVELS` unused (see 16); `[embed][:10]` slice of a one-element list in `alerts.build_discord`;
    unused locals/imports left behind by earlier rounds.
34. Dependencies: none at runtime, `pytest` only for dev. `uv.lock` and `demo/package.json` (Playwright for the
    video) are both in use. Nothing to remove.
35. No CI. → add a GitHub Actions workflow that runs the suite.

## Plan (small commits, full suite after each)

1. Characterization tests (B4–B7).
2. Shared helpers: `Config.now()`, `env`, `auth_entry`, `write_json_atomic`, request builder, Pinecone endpoint (C8–C12, E23).
3. `llm.py`: common chat base, single Ollama body (C13).
4. `agent.py` → `report.py`; `iter_log_files` to `ingest`; `Detective.embed_dim()` (C14, D20, E24, E27).
5. `analyze.py` and `es.py`: split the long functions (D18, D19, C17).
6. `watch.py`, `alerts.py`, `web.py` → `guards.py`, `cli.py` tidy (C15, C16, D21, D22, E25, E26, G33).
7. Bug fixes A1–A3, one commit each, each with a test.
8. Docs and metadata (F28–F32), CI (G35), results appended below.

## Deliberately left alone

- **`sample.py`**: its output is pinned by the seed (the bundled dataset and the demo depend on it byte for byte).
- **`timeparse.py`, `parse.py` regexes**: dense but well tested and stable; restructuring them risks subtle changes.
- **`web.make_handler` closure**: splitting the handler class out would touch every route for little gain.
- **`static/index.html`, `demo/`**: UI and video build are out of scope for a no-behaviour-change pass.
- **`docs/IMPROVEMENTS.md`, `docs/SPRITES.md`, `docs/SUBMISSION.md`**: dated records of earlier rounds, kept as written.
- **File name as source id** (two same-named files overwrite each other): documented behaviour, changing it changes stored data. *(Changed in December 2026: parent directories are added on a clash; see the README.)*
- **Default auth-file path `~/proj/auth.json`**: odd default, but changing it is a config change. *(Changed in December 2026 to `~/.config/logdet/auth.json`.)*

## Results

All of the plan was carried out; every commit passed the full suite. Tests: **90 → 103** (100 after the
characterization commit, +3 regression tests for the bugs). CI: GitHub Actions, Python 3.10 and 3.13.

| module | before | after | what changed |
|---|---|---|---|
| `agent.py` | 377 | 275 | prompt/report moved to `report.py`; file discovery to `ingest`; SQL to `Store`; `embed_dim()` |
| `report.py` | – | 116 | new: system prompt, `build_prompt`, `heuristic_report`, `clean_answer` |
| `web.py` | 354 | 287 | guards moved to `guards.py`; docstring lists all routes; quotas via `Config` |
| `guards.py` | – | 77 | new: `AskGuard`, `MinuteLimiter`, `bearer_ok` |
| `util.py` | – | 23 | new: `write_json_atomic`, `is_success`, `say` |
| `analyze.py` | 151 | 183 | `analyze()` 80 → 11 lines; six documented helpers |
| `es.py` | 211 | 232 | `pull_once` 77 → 52 lines; PIT, search body and page ingest helpers |
| `cli.py` | 302 | 286 | module-level imports, no aliases, one log helper |
| `watch.py` | 286 | 301 | `Watch.from_dict`, `WatchConfig.ui_url`, file-name constants, docstrings |
| `llm.py` | 225 | 236 | `ChatBackend` base, one Ollama request body |
| `net.py` | 135 | 146 | one request builder, `pinecone_control`, `USER_AGENT` from `__version__` |
| `config.py` | 134 | 143 | `env`, `auth_entry`, `Config.now()`, ask quotas |
| `vector.py` / `embed.py` | 191 / 87 | 185 / 82 | shared Pinecone endpoint resolution |
| `store.py` | 189 | 201 | `event_by_id`, `event_at`, `slow_operations` |
| `alerts.py` / `ingest.py` / `keepawake.py` | 152 / 200 / 74 | 161 / 210 / 76 | shared helpers; `_retry_wait` (bug A2) |
| `parse.py`, `timeparse.py`, `sample.py` | 182 / 123 / 160 | unchanged | left alone on purpose |
| **total `logdet/`** | **3,535** | **3,687** | 17 → 20 modules; the growth is docstrings and type hints |

No file was removed. Nothing in the CLI, the file formats or the HTTP API changed, apart from the three bug
fixes (A1–A3). One wire-level detail did change: `logdet doctor` probes the embedder with the text
"dimension probe" (as ingest and prune already did) instead of "probe".

Found along the way:
- The TOML watch-config test failed on Python 3.10 (no `tomllib`). The code already reports this clearly and
  JSON configs work; the test is now skipped below 3.11.

Still open (not done in this pass):
- The version is still written in both `pyproject.toml` and `logdet/__init__.py`.
- `web.make_handler` (210 lines) and `cli.main` (71 lines of argparse wiring) are long but flat.
- `web.py` request logging uses unflushed `print`; watch/tail/pull-es use the flushed `say`.
