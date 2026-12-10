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
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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


# ──────────────────────────────────────────────────────────────────────────────────────
# Safe scaling (logged-out only): the ONLY thing Facebook can push back on when you have no
# cookies is your IP. So the safety model is: a global requests-per-second cap (not a
# per-worker delay), adaptive backoff that HALVES its own rate when throttled, and a circuit
# breaker that STOPS after sustained throttling instead of hammering a blocking IP. There is
# deliberately no proxy rotation — rotating IPs to dodge the limit is the brittle, boundary-
# crossing path this tool does not take (see SCALE_PROVIDERS.md §4).
# ──────────────────────────────────────────────────────────────────────────────────────

# Logged-out throttle / soft-block signatures. 200-with-captcha is the sneaky one.
THROTTLE_STATUSES = {429, 403, 500, 502, 503, 504}
THROTTLE_MARKERS = (
    "/checkpoint/", "captcha_", "/captcha/", "unusual activity", "temporarily blocked",
    "too many requests", "automated behaviour", "automated behavior",
)


def is_throttled(status: int, html: str) -> bool:
    if status in THROTTLE_STATUSES:
        return True
    head = html[:4000].lower()
    return any(m in head for m in THROTTLE_MARKERS)


class RateLimiter:
    """A global token spacer: caps requests/sec across ALL workers, and slows itself on
    throttling. `wait()` blocks until the next slot; `penalize()` halves the rate (doubles the
    gap) up to a floor; `relax()` nudges back toward the configured rate after clean responses."""

    def __init__(self, rps: float, min_rps: float = 0.2):
        self.base = 1.0 / rps
        self.interval = self.base
        self.cap = 1.0 / min_rps           # slowest we'll go before the breaker trips
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self, jitter: float = 0.0) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self.interval
        delay = slot - now + (random.uniform(0, jitter) if jitter else 0.0)
        if delay > 0:
            time.sleep(delay)

    def penalize(self) -> None:
        with self._lock:
            self.interval = min(self.interval * 2, self.cap)

    def relax(self) -> None:
        with self._lock:
            # ease back 10% toward the configured rate on each clean response
            self.interval = max(self.base, self.interval * 0.9)

    @property
    def current_rps(self) -> float:
        return 1.0 / self.interval


_thread_local = threading.local()

# One egress for the whole run, set in main() from --proxy. This is a SINGLE proxy (VPN /
# datacenter / static-ISP, or a Decodo *sticky* session that holds one IP) used to keep your own
# home IP out of the requests. It is deliberately NOT a rotating pool: every worker shares this
# one egress, so Facebook still sees a single client and the rate limiter + backoff still apply.
_PROXIES: "dict[str, str] | None" = None


def _session() -> requests.Session:
    """One pooled Session per worker thread (requests.Session isn't fully thread-safe)."""
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        if _PROXIES:
            s.proxies.update(_PROXIES)
        _thread_local.session = s
    return s


def egress_ip(proxies: "dict[str, str] | None", timeout: float = 10.0) -> str:
    """Return the public IP a request would exit from (through `proxies` if given). Used to
    confirm a proxy actually hides your real IP. Returns '?' if the check can't be reached."""
    try:
        r = requests.get("https://api.ipify.org", params={"format": "text"},
                         proxies=proxies, timeout=timeout)
        return r.text.strip() if r.status_code == 200 else f"? (HTTP {r.status_code})"
    except requests.RequestException as e:
        return f"? ({type(e).__name__})"


def read_public(session: requests.Session, name: str, max_posts: int, timeout: float,
                limiter: "RateLimiter | None" = None, retries: int = 3,
                jitter: float = 0.0) -> dict:
    """Fetch one public page/profile and parse the posts embedded in its HTML.

    With a `limiter`, obeys the global rate cap and retries throttle responses with exponential
    backoff, returning result['throttled']=True if it gave up. Without one, behaves as before.
    """
    url = public_url(name)
    result: dict = {"source_profile": name, "url": url, "walled": False, "error": None,
                    "posts": [], "throttled": False}
    html = ""
    status = 0
    for attempt in range(retries + 1):
        if limiter:
            limiter.wait(jitter)
        try:
            r = session.get(url, headers=HEADERS, allow_redirects=True, timeout=timeout)
        except requests.RequestException as e:
            if attempt < retries:
                time.sleep(min(2 ** attempt, 20) + random.uniform(0, 1))
                continue
            result["error"] = f"request failed: {e}"
            return result
        status, html = r.status_code, r.text
        result["http_status"] = status
        result["final_url"] = r.url
        if is_throttled(status, html):
            result["throttled"] = True
            if limiter:
                limiter.penalize()
            if attempt < retries:
                time.sleep(min(2 ** attempt, 20) + random.uniform(0, 1))
                continue
            result["error"] = f"throttled (HTTP {status})"
            return result
        break  # clean response
    if status != 200:
        result["error"] = f"HTTP {status}"
        return result
    result["throttled"] = False
    if limiter:
        limiter.relax()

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
    ap.add_argument("--delay", type=float, default=1.0,
                    help="(sequential mode only) seconds between profiles (default 1.0)")
    ap.add_argument("--timeout", type=float, default=30.0, help="per-request timeout seconds")
    # --- safe scaling knobs (logged-out, single IP) ---
    ap.add_argument("--workers", type=int, default=1,
                    help="concurrent fetches (default 1 = sequential). 4–8 is a sane ceiling from one IP.")
    ap.add_argument("--rps", type=float, default=2.0,
                    help="GLOBAL requests/sec cap across all workers (the real safety dial, default 2.0)")
    ap.add_argument("--jitter", type=float, default=0.3,
                    help="extra random 0..J seconds per request, so timing looks less robotic")
    ap.add_argument("--retries", type=int, default=3, help="retries per profile on throttle/5xx (default 3)")
    ap.add_argument("--max-throttles", type=int, default=8,
                    help="stop the whole run after this many throttle hits (circuit breaker, default 8)")
    # --- privacy: one egress to keep your OWN ip out of the requests (NOT a rotating pool) ---
    ap.add_argument("--proxy", metavar="URL",
                    help="route ALL requests through one proxy to hide your home IP, e.g. "
                         "http://user:pass@gate.example.com:7000 or socks5://127.0.0.1:1080 . "
                         "Use a VPN / datacenter / STATIC (sticky) proxy — one held IP. This is a "
                         "single egress, not IP rotation.")
    args = ap.parse_args()

    global _PROXIES
    if args.proxy:
        _PROXIES = {"http": args.proxy, "https": args.proxy}
        # Verify the proxy actually hides your real IP before sending anything to Facebook.
        real = egress_ip(None)
        via = egress_ip(_PROXIES)
        safe = via not in ("?",) and not via.startswith("?") and via != real
        print(f"Proxy egress check: direct IP {real}  →  via proxy {via}", flush=True)
        if via.startswith("?"):
            sys.exit(f"Proxy not reachable ({via}). Fix --proxy before running; refusing to fall "
                     f"back to your real IP silently.")
        if via == real:
            sys.exit("Proxy did NOT change your IP — your real IP would be exposed. Aborting. "
                     "Check the proxy URL/credentials.")
        print(f"  ✓ your home IP is hidden behind {via}. Rate limiting still applies to this egress.",
              flush=True)

    names = list(args.names)
    if args.input:
        names += [ln.strip() for ln in Path(args.input).read_text(encoding="utf-8").splitlines()
                  if ln.strip() and not ln.strip().startswith("#")]
    if not names:
        ap.error("give at least one page/profile name, or --input FILE")

    workers = max(1, args.workers)
    print(f"Logged-out public reader — no cookies, no browser. {len(names)} profile(s).", flush=True)
    if workers > 1:
        print(f"  concurrent: {workers} workers, global cap {args.rps:.1f} req/s, "
              f"jitter {args.jitter:.1f}s, breaker at {args.max_throttles} throttles.", flush=True)

    results: list[dict | None] = [None] * len(names)
    limiter = RateLimiter(args.rps) if workers > 1 else None
    stop = threading.Event()            # circuit breaker
    throttle_count = 0
    lock = threading.Lock()
    done = 0
    t0 = time.monotonic()

    def tag_of(r: dict) -> str:
        if r.get("throttled") and r.get("error"):
            return f"THROTTLED {r['error']}"
        if r["error"]:
            return f"ERROR {r['error']}"
        if r["walled"]:
            return "WALLED (login required — gated, skipped)"
        if not r["posts"]:
            return "no public posts found"
        return f"{len(r['posts'])} public post(s)"

    def work(idx: int, name: str) -> tuple[int, dict]:
        if stop.is_set():
            return idx, {"source_profile": name, "url": public_url(name), "walled": False,
                         "error": "skipped (circuit breaker tripped)", "posts": [], "throttled": False}
        sess = _session() if workers > 1 else results_session
        r = read_public(sess, name, args.max_posts, args.timeout,
                        limiter=limiter, retries=args.retries, jitter=args.jitter)
        return idx, r

    if workers == 1:
        # sequential path — unchanged behaviour, still gets retries/limiter=None
        results_session = requests.Session()
        if _PROXIES:
            results_session.proxies.update(_PROXIES)
        for i, name in enumerate(names):
            _, r = work(i, name)
            results[i] = r
            print(f"  [{i + 1}/{len(names)}] {name}: {tag_of(r)}"
                  + (f"  — {r.get('title')}" if r.get("title") else ""), flush=True)
            if i < len(names) - 1:
                time.sleep(args.delay)
    else:
        results_session = None
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(work, i, n): i for i, n in enumerate(names)}
            for fut in as_completed(futs):
                idx, r = fut.result()
                results[idx] = r
                with lock:
                    done += 1
                    if r.get("throttled"):
                        throttle_count += 1
                        if throttle_count >= args.max_throttles and not stop.is_set():
                            stop.set()
                            print(f"  !! circuit breaker: {throttle_count} throttle hits — "
                                  f"backing off, cancelling remaining profiles. Your IP is rate-limited; "
                                  f"lower --rps/--workers and try later.", flush=True)
                    rps_now = limiter.current_rps if limiter else 0.0
                    print(f"  [{done}/{len(names)}] {r['source_profile']}: {tag_of(r)}"
                          + (f"  — {r.get('title')}" if r.get("title") else "")
                          + f"   (~{rps_now:.1f} req/s)", flush=True)

    results = [r for r in results if r is not None]
    profiles = save(results, Path(args.out))
    walled = sum(1 for p in profiles if p["walled"])
    throttled = sum(1 for r in results if r.get("throttled"))
    got = sum(p["posts"] for p in profiles)
    elapsed = time.monotonic() - t0
    rate = len(results) / elapsed * 60 if elapsed > 0 else 0
    print("\n" + "=" * 68)
    print(f"Done. {got} public post(s) from {len(results)} profile(s)"
          + (f", {walled} walled/gated" if walled else "")
          + (f", {throttled} throttled" if throttled else "")
          + f" → {Path(args.out) / 'public_posts.json'}")
    print(f"Elapsed {elapsed:.1f}s  →  {rate:.0f} profiles/min effective.", flush=True)
    if stop.is_set():
        print("Run was cut short by the circuit breaker (IP throttling). Re-run the remainder "
              "later with a lower --rps.", flush=True)
    print("=" * 68)


if __name__ == "__main__":
    main()
