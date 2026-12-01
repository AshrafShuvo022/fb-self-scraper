#!/usr/bin/env python3
"""
fb_public_reader.py — a logged-out, no-browser reader for PUBLIC Facebook pages/profiles.

This is the clean "direct HTTP" path: one plain GET of a public page or creator profile,
parsing the posts Facebook already embeds as JSON in the public HTML. It uses NO cookies and
NO login, so it only ever sees what Facebook shows the anonymous public — exactly what a
logged-out visitor would see in a browser.

What it deliberately does NOT do:
  * no session cookies, no token harvesting, no authenticated request replay
  * no attempt to get past the "Log in to continue" wall
When a profile is private / friends-only / otherwise gated, Facebook serves a login stub and
this reader reports "walled" and moves on. That boundary is the point: public data only.

For your own timeline, friends-only content or comments, use fb_scraper.py (cookie session).

Usage:
    python fb_public_reader.py RealMadrid
    python fb_public_reader.py https://www.facebook.com/GDgauravdas1230 --out output_public
    python fb_public_reader.py RealMadrid GDgauravdas1230 somePage   # several at once
    python fb_public_reader.py --input pages.txt                     # one name/URL per line

Output (per run, in ./output_public by default):
    public_posts.json, public_posts.csv   (post_id, time, actor, text, reactions, comments,
                                            shares, attachments, url, source_profile, walled)
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# Reuse the battle-tested parsers from the main tool (the embedded-JSON story extractor,
# the attachment logic, URL normalisation). Nothing here touches cookies or the browser.
import fb_scraper as fb

FB = "https://www.facebook.com"

# A normal desktop Chrome request. The Sec-Fetch-* set matters: without it Facebook returns a
# 400 for the initial document, because a real navigation always sends these.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}


def public_url(name: str) -> str:
    name = name.strip().strip("/")
    if name.startswith("http"):
        return name
    if name.isdigit():
        return f"{FB}/profile.php?id={name}"
    return f"{FB}/{name}"


def looks_walled(html: str, stories: list) -> bool:
    """A public page embeds posts; a gated one serves a login stub with none.

    We treat it as walled only when there are no posts AND login markers are present, so a
    genuinely empty-but-public page isn't mislabelled.
    """
    if stories:
        return False
    markers = ("Log in to continue", "You must log in", 'id="login_form"', "login_form")
    return any(m in html for m in markers)


def read_public(session: requests.Session, name: str, max_posts: int, timeout: float) -> dict:
    """Fetch one public page/profile and parse the posts embedded in its HTML."""
    url = public_url(name)
    result: dict = {"source_profile": name, "url": url, "walled": False, "error": None, "posts": []}
    try:
        r = session.get(url, headers=HEADERS, allow_redirects=True, timeout=timeout)
    except requests.RequestException as e:
        result["error"] = f"request failed: {e}"
        return result
    result["http_status"] = r.status_code
    result["final_url"] = r.url
    if r.status_code != 200:
        result["error"] = f"HTTP {r.status_code}"
        return result

    html = r.text
    # The public HTML carries posts inside <script type="application/json"> blocks, the same
    # mechanism we found for the first batch of comments. extract_stories walks each block.
    seen: dict[str, dict] = {}
    for block in fb._EMBEDDED_JSON_RE.findall(html):
        if '"Story"' not in block:
            continue
        for st in fb.extract_stories(block):
            seen.setdefault(st["post_id"], {**st, "source_profile": name})

    posts = sorted(seen.values(), key=lambda p: -(p.get("timestamp") or 0))
    if looks_walled(html, posts):
        result["walled"] = True
    result["posts"] = posts[:max_posts]
    # a public page usually exposes its title (the display name) even when posts are gated
    import re
    m = re.search(r"<title>(.*?)</title>", html)
    result["title"] = m.group(1).strip() if m else None
    return result


CSV_FIELDS = [
    "source_profile", "post_id", "time", "actor", "text",
    "reactions", "comments", "shares", "attachments", "attachment_types", "url",
]


def save(results: list[dict], out_dir: Path) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    flat = [p for r in results for p in r["posts"]]
    meta = {
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": "logged-out public reader (no cookies, no browser)",
        "profiles": [
            {k: r.get(k) for k in ("source_profile", "title", "http_status", "walled", "error")}
            | {"posts": len(r["posts"])}
            for r in results
        ],
        "total_posts": len(flat),
    }
    (out_dir / "public_posts.json").write_text(
        json.dumps({**meta, "posts": flat}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with (out_dir / "public_posts.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for p in flat:
            w.writerow({**p, "url": fb.normalize_url(p["url"]) if p.get("url") else None})
    return meta["profiles"]


def main() -> None:
    ap = argparse.ArgumentParser(description="Logged-out reader for public Facebook pages/profiles (no cookies).")
    ap.add_argument("names", nargs="*", help="usernames, numeric ids or full URLs")
    ap.add_argument("--input", help="file with one name/URL per line")
    ap.add_argument("--max-posts", type=int, default=20, help="max posts per profile (default 20)")
    ap.add_argument("--out", default="output_public", help="output folder (default ./output_public)")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between profiles (default 1.0)")
    ap.add_argument("--timeout", type=float, default=30.0, help="per-request timeout seconds")
    args = ap.parse_args()

    names = list(args.names)
    if args.input:
        names += [ln.strip() for ln in Path(args.input).read_text(encoding="utf-8").splitlines()
                  if ln.strip() and not ln.strip().startswith("#")]
    if not names:
        ap.error("give at least one page/profile name, or --input FILE")

    print(f"Logged-out public reader — no cookies, no browser. {len(names)} profile(s).", flush=True)
    session = requests.Session()
    results: list[dict] = []
    for i, name in enumerate(names, 1):
        r = read_public(session, name, args.max_posts, args.timeout)
        results.append(r)
        if r["error"]:
            tag = f"ERROR {r['error']}"
        elif r["walled"]:
            tag = "WALLED (login required — gated, skipped)"
        elif not r["posts"]:
            tag = "no public posts found"
        else:
            tag = f"{len(r['posts'])} public post(s)"
        print(f"  [{i}/{len(names)}] {name}: {tag}" + (f"  — {r.get('title')}" if r.get("title") else ""), flush=True)
        if i < len(names):
            time.sleep(args.delay)

    profiles = save(results, Path(args.out))
    walled = sum(1 for p in profiles if p["walled"])
    got = sum(p["posts"] for p in profiles)
    print("\n" + "=" * 68)
    print(f"Done. {got} public post(s) from {len(names)} profile(s)"
          + (f", {walled} walled/gated" if walled else "")
          + f" → {Path(args.out) / 'public_posts.json'}")
    print("=" * 68)


if __name__ == "__main__":
    main()
