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
