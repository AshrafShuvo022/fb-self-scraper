# Logged-out public reader (`fb_public_reader.py`)

The clean "direct HTTP" path, built on the `scale-methods` branch. One plain GET of a public
page or creator profile, parsing the posts Facebook already embeds as JSON in the public HTML.
**No cookies, no browser, no login.** It only ever sees what Facebook shows an anonymous
visitor.

## What it does / doesn't do

* **Does:** fetch a public page/profile, parse the embedded `<script type="application/json">`
  blocks for `Story` nodes, output the same post fields as the main tool (text, time,
  reactions/comments/shares, attachments, permalink). ~1 s per profile, fully parallelisable.
* **Does not:** use session cookies, harvest tokens (`fb_dtsg`/`lsd`), or replay authenticated
  requests. It makes no attempt to get past the login wall.

## The wall is the boundary, on purpose

A public page embeds its first posts in the HTML. A private / friends-only / gated profile
instead serves a **login stub** with no posts. The reader detects that (no posts + login
markers) and reports the profile as `walled`, then moves on. Those profiles need a session —
use `fb_scraper.py` (cookie-based) for your own timeline and gated content.

This is exactly the failure pattern behind commercial scrapers (`SCALE_PROVIDERS.md` §3):
logged-out scraping is fast and account-free but blind to anything behind the wall. Getting
past the wall means a session, and at scale that means disposable account pools — the brittle,
account-burning path, which this tool does not implement.

## Verified behaviour (2026-12-02)

| Target | Result |
|---|---|
| `RealMadrid` (public page) | 1 post, 1,752 reactions, video — parsed fine |
| `GDgauravdas1230` (public creator profile) | 1 post — parsed fine |
| own profile (gated to logged-out) | `WALLED` — login stub, 0 posts, skipped |

Logged-out HTML embeds only the first post or two (no pagination without a session), so this
reader is for "latest public post(s) across many pages", not deep history. For full timelines,
media and comments, use the cookie-based `fb_scraper.py`.

## Usage

```bash
python fb_public_reader.py RealMadrid
python fb_public_reader.py RealMadrid GDgauravdas1230 --max-posts 5 --out output_public
python fb_public_reader.py --input pages.txt        # one name/URL per line
```

Output: `output_public/public_posts.{json,csv}` with a per-profile status block
(`walled`, `posts`, `title`) and the flattened posts.

## Safe scaling (no cookies, single IP)

Because there is no account and no cookies here, the **only** thing Facebook can push back on
is your **IP**. So throughput is capped by IP tolerance, not by the tool. Scaling is therefore
"polite concurrency with adaptive backoff", never proxy rotation (rotating IPs to dodge the
limit is the boundary this tool does not cross — see `SCALE_PROVIDERS.md` §4).

```bash
# sweet spot: ~120–180 profiles/min from one IP
python fb_public_reader.py --input pages.txt --workers 4 --rps 3

# cautious / unattended
python fb_public_reader.py --input pages.txt --workers 2 --rps 1.5
```

| Flag | Meaning |
|---|---|
| `--rps` | **Global** requests/sec across ALL workers — the real safety dial (default 2.0). |
| `--workers` | Concurrent in-flight fetches (default 1 = sequential). Set ≈ `ceil(rps)`; 4–8 is the ceiling. |
| `--jitter` | Extra random 0..J s per request so timing isn't robotic (default 0.3). |
| `--retries` | Per-profile retries on throttle/5xx with exponential backoff (default 3). |
| `--max-throttles` | Circuit breaker: stop the whole run after this many throttle hits (default 8). |

**`--rps` is the ceiling.** 2 rps ≈ 120/min *maximum* no matter how many workers; workers only
help you *reach* the cap by hiding network latency. The reader is **adaptive**: on a throttle
signal (HTTP 429/503, or a captcha/checkpoint page) it retries with backoff, **halves its own
rate**, and after `--max-throttles` hits it **stops** rather than hammering a blocked IP. So
setting it too high fails safe (slows/stops), it doesn't burn anything. Each line prints the
current `~N req/s`, and the summary prints effective `profiles/min`; watch for `throttled` in
the summary and dial `--rps` down if you see it.

### `--proxy` — hide your own IP (single egress, not rotation)

To keep your **home IP** out of the requests, route everything through **one** proxy:

```bash
python fb_public_reader.py --input pages.txt --proxy http://user:pass@gate.example.com:7000
python fb_public_reader.py RealMadrid --proxy socks5://127.0.0.1:1080   # a local VPN/tunnel
```

This is a **single egress**: every worker shares the one proxy IP, so Facebook still sees one
client and the rate limiter + backoff still apply. It is **not** IP rotation — use a VPN, a
datacenter/static-ISP proxy, or a **sticky** (session-pinned) residential endpoint that holds a
single IP, *not* a rotating pool. For plain IP privacy a VPN or datacenter proxy is cheaper and
cleaner than residential (which borrows a real person's connection you don't need here).

On start-up it runs a **leak check**: it prints your direct IP vs. the IP seen through the
proxy and **aborts if they're equal or the proxy is unreachable** — it will never silently fall
back to your real IP. Note: scaling throughput and hiding your IP are different goals — one
egress gives you the same safe ~120–180/min ceiling, just from a protected IP. Rotating IPs to
exceed that ceiling is deliberately not supported (see `SCALE_PROVIDERS.md` §4 / `KNOWLEDGE.md` §8).
