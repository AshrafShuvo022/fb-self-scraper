#!/usr/bin/env python3
"""
fb_healthcheck.py — one command that tells you *which* thing is broken before a real run.

Two very different failures look identical from the outside ("0 posts"):

  * STALE COOKIES  — your exported session aged out. Facebook serves the "content isn't
                     available" page on gated profiles, so NO timeline GraphQL fires.
                     Signature: gated target → count 0 AND graphql_responses_seen 0,
                     while a PUBLIC page still works. Fix: re-export cookies.json.
  * PARSER DRIFT   — Facebook reshaped the JSON. The GraphQL responses DO arrive, but the
                     parser no longer recognises them and falls back to DOM.
                     Signature: count 0 BUT graphql_responses_seen > 0, source "dom".
                     Fix: update fb_scraper.STORY_KEYS (see tests/test_extract.py).

This runs three cheap probes and prints a plain verdict for each, plus one overall
recommendation:

  1. PARSER (offline)  — parse the frozen golden fixture via tests/test_extract.py. No network.
  2. SESSION (public)  — scrape a known PUBLIC profile (default: zuck). Proves login + parser
                         work at all.
  3. SESSION (gated)   — scrape a profile you KNOW you can see in your own browser. This is the
                         one that reveals stale cookies. Required for the stale-cookie verdict.

Usage:
    python fb_healthcheck.py --gated Mohammadsaifur.chowdhury
    python fb_healthcheck.py --gated 100012345678901 --public zuck --cookies cookies.json

Exit code: 0 if everything is HEALTHY, 1 otherwise (handy for cron / CI).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRAPER = ROOT / "fb_scraper.py"
PARSER_TEST = ROOT / "tests" / "test_extract.py"

GREEN, RED, YELL, DIM, BOLD, OFF = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[1m", "\033[0m"


def _mark(ok: bool | None) -> str:
    if ok is True:
        return f"{GREEN}PASS{OFF}"
    if ok is False:
        return f"{RED}FAIL{OFF}"
    return f"{YELL}????{OFF}"


def run_parser_test() -> bool:
    """Offline: does the parser still recognise the golden fixture?"""
    print(f"{BOLD}1. PARSER (offline fixture){OFF}")
    if not PARSER_TEST.exists():
        print(f"   {_mark(None)} no tests/test_extract.py — skipping offline parser check")
        return True
    p = subprocess.run([sys.executable, str(PARSER_TEST)], capture_output=True, text=True)
    ok = p.returncode == 0
    for line in (p.stdout or "").splitlines():
        print(f"   {DIM}{line}{OFF}")
    if not ok:
        print(f"   {_mark(False)} parser drift — the saved JSON shape no longer parses. "
              f"Update fb_scraper.STORY_KEYS.")
    return ok


def probe(label: str, target: str, cookies: str) -> dict:
    """Run one scrape into a temp dir and return its run_meta.json as a dict."""
    with tempfile.TemporaryDirectory(prefix="fbhc_") as tmp:
        cmd = [sys.executable, str(SCRAPER), "--profile", target,
               "--max-posts", "3", "--headless", "--cookies", cookies, "--out", tmp]
        p = subprocess.run(cmd, capture_output=True, text=True)
        meta_path = Path(tmp) / "run_meta.json"
        meta = {}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
            except json.JSONDecodeError:
                pass
        meta["_stdout_tail"] = "\n".join((p.stdout or "").splitlines()[-3:])
        meta["_returncode"] = p.returncode
        return meta


def classify(meta: dict) -> tuple[str, str]:
    """Map a run_meta to (status, explanation). status in HEALTHY/STALE/DRIFT/NOLOGIN/UNKNOWN."""
    count = meta.get("count")
    seen = meta.get("graphql_responses_seen")
    source = meta.get("source")
    if count and count > 0 and source == "graphql":
        return "HEALTHY", f"{count} post(s) via GraphQL"
    if count in (0, None):
        if seen and seen > 0:
            return "DRIFT", (f"{seen} GraphQL response(s) arrived but 0 posts parsed "
                             f"(source={source}) → parser drift")
        if seen == 0:
            return "NOLOGIN_OR_WALL", ("0 GraphQL responses — Facebook served no timeline "
                                       "(login wall / 'content unavailable' / stale session)")
    return "UNKNOWN", f"count={count} seen={seen} source={source}"


def main() -> int:
    ap = argparse.ArgumentParser(description="Pre-flight health check: tells stale cookies from parser drift.")
    ap.add_argument("--gated", help="a profile you KNOW you can see in your browser (reveals stale cookies)")
    ap.add_argument("--public", default="zuck", help="a known public profile (default: zuck)")
    ap.add_argument("--cookies", default="cookies.json", help="cookie export file (default cookies.json)")
    args = ap.parse_args()

    print(f"{BOLD}fb-self-scraper health check{OFF}\n" + "=" * 60)

    parser_ok = run_parser_test()

    print(f"\n{BOLD}2. SESSION — public control ({args.public}){OFF}")
    pub = probe("public", args.public, args.cookies)
    pub_status, pub_why = classify(pub)
    print(f"   {_mark(pub_status == 'HEALTHY')} {pub_why}")

    gated_status, gated_why = None, None
    if args.gated:
        print(f"\n{BOLD}3. SESSION — gated target ({args.gated}){OFF}")
        gat = probe("gated", args.gated, args.cookies)
        gated_status, gated_why = classify(gat)
        print(f"   {_mark(gated_status == 'HEALTHY')} {gated_why}")
    else:
        print(f"\n{BOLD}3. SESSION — gated target{OFF}\n   {_mark(None)} skipped "
              f"(pass --gated <profile you can see> to test for stale cookies)")

    # ---- overall verdict ----
    print("\n" + "=" * 60)
    print(f"{BOLD}VERDICT{OFF}")
    ok = True

    if not parser_ok:
        ok = False
        print(f"  {RED}● PARSER DRIFT{OFF} — fix fb_scraper.STORY_KEYS, then re-run "
              f"`python tests/test_extract.py`.")

    if pub_status == "DRIFT":
        ok = False
        print(f"  {RED}● PARSER DRIFT (live){OFF} — public page returned data the parser "
              f"couldn't read. Dump with --dump-graphql and update STORY_KEYS.")
    elif pub_status == "NOLOGIN_OR_WALL":
        ok = False
        print(f"  {RED}● SESSION DEAD{OFF} — even the public control got no timeline. "
              f"Cookies are invalid/expired, or you're not logged in. Re-export cookies.json.")

    if gated_status == "NOLOGIN_OR_WALL" and pub_status == "HEALTHY":
        ok = False
        print(f"  {RED}● STALE COOKIES{OFF} — public works but a profile you can see reads as "
              f"'unavailable'. Classic aged-session signature. {BOLD}Re-export cookies.json "
              f"from the browser where you can see it, then re-run.{OFF}")
    elif gated_status == "DRIFT":
        ok = False
        print(f"  {RED}● PARSER DRIFT{OFF} on the gated target — update STORY_KEYS.")

    if ok:
        print(f"  {GREEN}● HEALTHY{OFF} — parser recognises the current shape and the session "
              f"reaches {'public + gated content' if args.gated else 'public content'}. "
              f"Good to run.")
        if not args.gated:
            print(f"  {DIM}(Tip: add --gated <profile> to also prove the session isn't stale "
                  f"on gated content.){OFF}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
