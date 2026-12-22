"""`logdet` command line interface."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime, timedelta

from .agent import Detective
from .alerts import notify, targets
from .config import Config, auth_file_path, in_sprite, key_sources, parse_now
from .es import pull_once
from .ingest import follow_files, tail
from .keepawake import KeepAwake
from .llm import get_llm
from .net import discover_gateways, gemini_gateway, ollama_gateway, pinecone_gateway
from .sample import generate
from .util import is_success, say
from .watch import Watcher, default_replay_range, load_config
from .web import serve


def _keys_line() -> str:
    """One start-up line telling which credentials are in use and from where (names only)."""
    found = ", ".join(f"{k} from {v}" for k, v in key_sources().items())
    missing = "" if os.path.isfile(auth_file_path()) else f" (no auth file at {auth_file_path()})"
    return f"credentials: {found or 'none'}{missing}"


def cmd_ingest(args, cfg):
    if args.follow_state:
        det = Detective(cfg)
        res = follow_files(det, args.paths)
        pruned = det.prune() if cfg.retention_days else None
        print(f"incremental: +{res['events']} new events from {res['files']} file(s), "
              f"{res['chunks']} windows upserted" + (f"; pruned {pruned['events']} old events" if pruned and
                                                       pruned["events"] else ""))
        return
    print(f"ingesting {', '.join(args.paths)} ...")
    res = Detective(cfg).ingest(args.paths, reset=args.reset)
    print(f"done: {res['events']} events, {res['chunks']} chunks -> vector={res['vector']} "
          f"embed={res['embed']} ({res['seconds']}s)")


def cmd_ask(args, cfg):
    res = Detective(cfg).ask(args.question, now=parse_now(args.now, cfg.tz), use_llm=not args.no_llm)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        return
    st = res["stats"]
    print(f"\n🔎 window: {res['range']['label']}  ({res['range']['start']} → {res['range']['end']})")
    print(f"   vector={res['vector']} embed={res['embed']} llm={res['llm']} · {res['elapsed_ms']} ms")
    if res.get("llm_error"):
        print(f"   (LLM failed, used heuristic: {res['llm_error']})")
    if st["timeline"]:
        print("   p95/min " + _spark([m["p95"] or 0 for m in st["timeline"]]))
    print("\n" + res["answer"] + "\n")
    if args.evidence:
        print("evidence:")
        for e in res["evidence"]:
            print(f"  [{e['cite']}] {e['source']}:{e['lineno']} ({e['why']})\n       {e['line'][:200]}")


def _spark(vals: list[float], width: int = 60) -> str:
    """Unicode sparkline, downsampled (max per bucket) to about `width` characters."""
    if not vals:
        return ""
    step = max(1, len(vals) // width)
    vals = [max(vals[i:i + step]) for i in range(0, len(vals), step)]
    hi = max(vals) or 1
    return "".join("▁▂▃▄▅▆▇█"[min(7, int(v / hi * 7.99))] for v in vals)


def cmd_sample(args, cfg):
    date = datetime.fromisoformat(args.date) if args.date else cfg.now() - timedelta(days=1)
    files = generate(args.out, date, cfg.tz, seed=args.seed)
    print(f"sample incident dataset for {date:%Y-%m-%d} ({cfg.tz.key}):")
    for f in files:
        print(f"  {f}")


def cmd_demo(args, cfg):
    args.date, args.seed = getattr(args, "date", None), 7
    cmd_sample(args, cfg)
    args.paths, args.reset, args.follow_state = [args.out], True, False
    cmd_ingest(args, cfg)
    print('\nnow try:  logdet ask "어제 새벽 3시에 왜 느려졌어?"')


def cmd_tail(args, cfg):
    say(f"tailing {', '.join(args.paths)} (flush every {cfg.flush_seconds:g}s, Ctrl-C to stop)")
    with KeepAwake("tail", log=say):
        tail(Detective(cfg), args.paths, cfg.flush_seconds, log=say)


def cmd_pull_es(args, cfg):
    det = Detective(cfg)
    with KeepAwake("pull-es", enabled=None if args.loop else False, log=say):
        _pull_loop(args, cfg, det)


def _pull_loop(args, cfg, det):
    """One pull (errors exit 1), or with --loop pull every --interval seconds and keep going after errors."""
    while True:
        try:
            r = pull_once(det, log=say)
            say(f"[pull-es] {r['mode']}: fetched {r['fetched']}, new {r['accepted']}, "
                f"duplicates {r['duplicates']}, pages {r['pages']}")
        except Exception as e:
            say(f"[pull-es] error: {str(e)[:200]}")
            if not args.loop:
                raise SystemExit(1)
        if cfg.retention_days:
            try:
                det.prune()
            except Exception as e:  # retention must never stop the loop
                say(f"[pull-es] prune error: {str(e)[:160]}")
                if not args.loop:
                    raise SystemExit(1)
        if not args.loop:
            return
        time.sleep(args.interval)


def cmd_watch(args, cfg):
    w = Watcher(Detective(cfg), log=say)
    say(f"watches: {', '.join(f'{x.name} (every {x.interval:g}s, lookback {x.lookback:g}s)' for x in w.wcfg.watches)}"
        + (f" from {w.wcfg.path}" if w.wcfg.path else " (default config)"))
    if args.reset:
        w.reset()
    if args.replay:
        lb = max(x.lookback for x in w.wcfg.watches)
        start, end = default_replay_range(w.det.store, lb)
        if args.start:
            start = parse_now(args.start, cfg.tz).timestamp()
        if args.end:
            end = parse_now(args.end, cfg.tz).timestamp()
        say(f"replaying {datetime.fromtimestamp(start, cfg.tz):%Y-%m-%d %H:%M} -> "
            f"{datetime.fromtimestamp(end, cfg.tz):%H:%M} "
            f"on a simulated clock (speed {args.speed:g}x)")
        found = w.replay(start, end, speed=args.speed)
        say(f"replay done: {len(found)} finding(s)")
        return
    if args.once:
        found = w.run_once()
        say(f"{len(found)} new finding(s)" + "".join(f"\n  [{f['severity']}] {f['watch']}: {'; '.join(f['reasons'])}"
                                                   for f in found))
        return
    with KeepAwake("watch", log=say):
        w.run_forever()


def cmd_alert_test(args, cfg):
    wcfg = load_config(cfg.home)
    kinds = list(targets(wcfg.alerts))
    if not kinds:
        print("no alert targets configured (LOGDET_SLACK_WEBHOOK / LOGDET_DISCORD_WEBHOOK / LOGDET_ALERT_WEBHOOK)")
        raise SystemExit(1)
    now = time.time()
    sample = {"id": "test", "type": "alert", "watch": "alert-test", "severity": "warning", "created": now,
              "window": [now - 900, now], "reasons": ["this is a test alert from 'logdet alert-test'"],
              "summary": "**Test** alert from log-detective. If you can read this, delivery works.",
              "llm": "none", "evidence": [{"cite": "E1", "source": "app.log", "lineno": 42,
                                           "line": "2026-11-23 02:57:03 INFO scheduler: job nightly_sales_report started"}]}
    res = notify(sample, cfg.tz, wcfg.alerts, wcfg.ui_url())
    for k in kinds:
        code = res.get(k, 0)
        print(f"{k:8}: {'ok' if is_success(code) else 'FAILED'} (HTTP {code})")
    if not all(is_success(res.get(k, 0)) for k in kinds):
        raise SystemExit(1)


def cmd_prune(args, cfg):
    res = Detective(cfg).prune(days=args.days, dry_run=args.dry_run)
    if res["cutoff"] is None:
        print("retention is 0 days (keep forever): nothing to prune")
        return
    verb = "would delete" if args.dry_run else "deleted"
    print(f"retention {res['days']:g} days, cutoff {res['cutoff_iso']}: {verb} {res['events']} events, "
          f"{res['chunks']} chunks, {res['vectors']} vectors")


def cmd_serve(args, cfg):
    serve(cfg, args.host, args.port)


def cmd_doctor(args, cfg):
    print(f"in_sprite        : {in_sprite()}")
    print(f"home / tz        : {cfg.home} / {cfg.tz.key}")
    gws = discover_gateways(cfg)
    print(f"gateway discovery: {gws or '(none)'}")
    print(f"pinecone         : gateway={pinecone_gateway(cfg) or '-'} api_key={'set' if cfg.pinecone_api_key else '-'}"
          f" index={cfg.pinecone_index} ns={cfg.pinecone_namespace}")
    print(f"auth file        : {auth_file_path()} ({'found' if os.path.isfile(auth_file_path()) else 'missing'})")
    print(f"gemini           : gateway={gemini_gateway(cfg) or '-'} api_key={'set' if cfg.gemini_api_key else '-'}")
    print(f"ollama           : gateway={ollama_gateway(cfg) or '-'} api_key={'set' if cfg.ollama_api_key else '-'}"
          f" local={cfg.ollama_host}")
    print(f"key sources      : {', '.join(f'{k}={v}' for k, v in key_sources().items()) or '-'}")
    d = Detective(cfg)

    def llm_name() -> str:
        llm = get_llm(cfg)
        return llm.name if llm else "none (rule-based reports)"

    probes = (("vector store", lambda: d.vs.name + (f" via {d.vs.via}" if hasattr(d.vs, "via") else "")),
              ("embedder", lambda: f"{d.emb.name} dim={d.embed_dim()}"),
              ("llm", llm_name))
    for label, fn in probes:
        try:
            print(f"{label:<17}: {fn()}")
        except Exception as e:
            print(f"{label:<17}: ERROR {e}")
    if getattr(d.vs, "name", "") == "pinecone":
        try:
            print(f"pinecone vectors : {d.vs.count()} in namespace '{cfg.pinecone_namespace}'")
        except Exception as e:
            print(f"pinecone vectors : ERROR {str(e)[:160]}")
    ev, ch = d.store.counts()
    print(f"local store      : {ev} events, {ch} chunks")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="logdet", description="Ask your logs why things broke.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("ingest", help="parse, chunk, embed and index log files/dirs")
    p.add_argument("paths", nargs="+")
    p.add_argument("--reset", action="store_true", help="clear local store and vector namespace first")
    p.add_argument("--follow-state", action="store_true",
                   help="incremental: read only lines appended since the last run (checkpoints in LOGDET_HOME)")
    p.set_defaults(fn=cmd_ingest)

    p = sub.add_parser("tail", help="watch files and ingest new lines every LOGDET_FLUSH_SECONDS (Sprite service)")
    p.add_argument("paths", nargs="+")
    p.set_defaults(fn=cmd_tail)

    p = sub.add_parser("ask", help="ask a question in natural language")
    p.add_argument("question")
    p.add_argument("--now", help="pretend current time (ISO 8601), for relative phrases like 'yesterday'")
    p.add_argument("--no-llm", action="store_true", help="skip the LLM, use the heuristic report")
    p.add_argument("--json", action="store_true")
    p.add_argument("-e", "--evidence", action="store_true", help="print cited evidence lines")
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("sample", help="generate the sample incident dataset")
    p.add_argument("--out", default="data/sample")
    p.add_argument("--date", help="YYYY-MM-DD (default: yesterday)")
    p.add_argument("--seed", type=int, default=7)
    p.set_defaults(fn=cmd_sample)

    p = sub.add_parser("demo", help="generate sample data for yesterday and ingest it (resets the index)")
    p.add_argument("--out", default="data/sample")
    p.set_defaults(fn=cmd_demo)

    p = sub.add_parser("pull-es", help="pull new documents from Elasticsearch since the last checkpoint")
    p.add_argument("--loop", action="store_true", help="keep pulling every --interval seconds (Sprite service)")
    p.add_argument("--interval", type=float, default=60)
    p.set_defaults(fn=cmd_pull_es)

    p = sub.add_parser("watch", help="scheduled anomaly checks with alerts (loop, --once or --replay)")
    p.add_argument("--once", action="store_true", help="run every watch once and exit (cron-friendly)")
    p.add_argument("--replay", action="store_true", help="replay the stored data on a simulated clock")
    p.add_argument("--speed", type=float, default=0, help="replay speed in simulated seconds per second (0 = max)")
    p.add_argument("--start", help="replay start (ISO, default: first data + lookback)")
    p.add_argument("--end", help="replay end (ISO, default: last data)")
    p.add_argument("--reset", action="store_true", help="clear stored findings and open incidents first")
    p.set_defaults(fn=cmd_watch)

    p = sub.add_parser("alert-test", help="send a sample alert to every configured Slack/Discord/webhook target")
    p.set_defaults(fn=cmd_alert_test)

    p = sub.add_parser("prune", help="delete data older than the retention period (LOGDET_RETENTION_DAYS)")
    p.add_argument("--dry-run", action="store_true", help="only count what would be deleted")
    p.add_argument("--days", type=float, help="override LOGDET_RETENTION_DAYS for this run (0 = keep forever)")
    p.set_defaults(fn=cmd_prune)

    p = sub.add_parser("serve", help="serve the web UI + JSON API")
    p.add_argument("--host", default="127.0.0.1",
                   help="bind address (default: this machine only; 0.0.0.0 opens the UI, which has no login, to the network)")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("doctor", help="show which connectors/backends are active")
    p.set_defaults(fn=cmd_doctor)

    args = ap.parse_args(argv)
    if args.cmd in ("tail", "watch", "pull-es", "serve"):
        # services are stopped with SIGTERM: exit normally so keep-awake tasks are released
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        say(_keys_line())
    try:
        args.fn(args, Config())
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
