# fb-self-scraper

> **Docs:** this README = how to use it · [`MECHANISMS.md`](MECHANISMS.md) = how Facebook
> delivers data and how every technique works · [`KNOWLEDGE.md`](KNOWLEDGE.md) = what we
> tried, what happened, and the caveats · [`SCALE_PROVIDERS.md`](SCALE_PROVIDERS.md) = how
> commercial scrapers reach 100+ profiles/minute and why they fail on login-gated profiles.

A small, **read-only**, cookie-based scraper for **your own** Facebook profile timeline.
Built as a learning project to see how "browser view", Selenium-style automation, and
cookie-based login actually fit together, and (optionally) to peek at the internal
GraphQL API Facebook's own website uses.

> **Read this first**
>
> * Automated access breaks Meta's Terms of Service. The usual consequence is a
>   **checkpoint** (forced password reset / ID check) or a temporary lock on the account
>   whose cookies you use. Prefer a secondary account for experiments.
> * If you only want your data, Facebook's official export is more complete and risk-free:
>   **Settings → Your information → Download your information**.
> * Use this on your own profile (or public pages you are allowed to view). Do not point it
>   at other people's accounts or sell/redistribute what it collects.
> * `cookies.json` is equivalent to your password. It is git-ignored. Never share it.

---

## 1. Setup (once)

```bash
cd ~/Downloads/fb-self-scraper
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
```

## 2. Export your cookies

The script needs the cookies Chrome already has for `facebook.com`. Any cookie-export
extension works; two common ones:

**Option A — "Cookie-Editor" extension**
1. Log in to <https://www.facebook.com> in Chrome.
2. Click the Cookie-Editor icon → **Export** → **JSON**. It's copied to your clipboard.
3. Save it as `cookies.json` in this folder.

**Option B — "Get cookies.txt LOCALLY" extension**
1. On facebook.com, click the extension → **Export** (JSON or the classic cookies.txt).
2. Save as `cookies.json` (or `cookies.txt` and pass `--cookies cookies.txt`).

The two cookies that matter are `c_user` (your user id) and `xs` (the session).
See `cookies.example.json` for the expected shape. Cookies expire; re-export if the
script reports "Not logged in".

## 3. Run

```bash
source .venv/bin/activate
python fb_scraper.py                   # 30 posts from your own timeline, browser visible
python fb_scraper.py --max-posts 100   # more posts
python fb_scraper.py --headless        # no window
python fb_scraper.py --dump-graphql    # also save raw GraphQL responses (see §5)
python fb_scraper.py --download-media  # also save photos/videos to output/media/
python fb_scraper.py --comments 50     # also open each post and collect up to 50 top-level comments
python fb_scraper.py --profile zuck    # a public profile/page you can view
python fb_scraper.py --hashtag "#জমিদখল" --max-posts 10            # hashtag feed (Facebook's ranking)
python fb_scraper.py --search "জমি দখল" --max-posts 30 --sort reactions   # post search, re-sorted locally
python fb_scraper.py --search "জমি দখল" --since 2026-10-01 --until 2026-10-31   # date range (search only)
python fb_scraper.py --search "জমি দখল" --recent --max-posts 20              # newest first, not "top"
```

`--since` / `--until` use Facebook's own `creation_time` search filter (encoded in the URL's
`filters=` parameter) and are double-checked locally against each post's timestamp.
`--recent` asks for newest-first instead of relevance ranking. Both are search-only.

`--sort` accepts `facebook` (default: the order Facebook served), `reactions`, `comments`,
`shares`, `newest`, `oldest`. When re-sorted, each post keeps its original position in
`facebook_rank`. Hashtag and search feeds are personalised and ranked by Facebook, so they are
*a* sample, not a complete or neutral set of everything matching the term; collect more
(`--max-posts 50`) and sort locally when you want "top by engagement".

A Chromium window opens, already logged in via your cookies, lands on your profile and
scrolls slowly (random 2–5 s pauses). While it scrolls, the script **listens to the
GraphQL responses** Facebook's own page requests and parses the posts out of that JSON.
Press `Ctrl+C` any time; whatever was collected is still saved.

## 4. Output (`./output/`)

| File | What it is |
|---|---|
| `posts.json` | Full data per post: `post_id`, exact `time`/`timestamp`, `actor`, `text`, `reactions` (+ `reaction_breakdown` by type), `comments`, `shares`, `attachments` (count, types and a list with URLs), permalink `url`, and `source` (`graphql` or `dom`). |
| `posts.csv` | Same, flattened, opens in Excel/Numbers. |
| `run_meta.json` | When/what was scraped and which source produced the data. |
| `last_view.png` | Screenshot of the final browser state (useful when something looks wrong). |
| `login_problem.png` | Only on failure: what the browser saw when login didn't work. |
| `graphql/*.json` | Only with `--dump-graphql`: the raw internal-API responses, named after the query (`…_ProfileCometTimelineFeedRefetchQuery.json` are the ones with posts). |
| `comments.json` / `comments.csv` | Only with `--comments N`: top-level comments per post (`post_id`, `comment_id`, author name/id/url, exact time, text, reactions, reply count, permalink). Replies are not fetched. Facebook's "Most relevant" sort hides some comments; the scraper tries to switch to "All comments" first. |
| `media/` | Only with `--download-media`: `<post_id>_<n>.jpg` / `.mp4` for each photo/video. Each attachment in `posts.json` records `media_url` (the signed CDN link, expires), `thumbnail_url`, size, and `local_file`. |

GraphQL data is exact (it's the same JSON Facebook renders from). Only if no GraphQL
posts are seen at all does the script fall back to DOM scraping, where counts are
best-effort and `raw_text` keeps whatever a human could see.

## 5. What you are actually learning here

| Concept | Where it is in the code |
|---|---|
| **Cookie-based login** — reuse an existing session instead of typing a password | `load_cookies()` converts Chrome's export to Playwright's cookie format; `context.add_cookies()` injects them before the first request |
| **Browser automation ("browser view")** — drive a real browser so Facebook's own JavaScript does the work | `sync_playwright()`, `page.goto`, `page.mouse.wheel` |
| **Internal API interception** (the main technique) — the page fetches JSON from `POST /api/graphql/`; we listen with `page.on("response")` and parse it | `drain_graphql()` + `extract_stories()`. The query name is in the request header `x-fb-friendly-name`. Responses are *multiple JSON objects, one per line* (deferred fragments). Posts are nodes with `"__typename": "Story"`; we walk the whole tree (`_walk`, `_find`) instead of hard-coding paths because the nesting changes |
| **Persisted queries** — note the request body has a `doc_id` instead of query text: Facebook stores the real query server-side, you can only replay IDs you've seen | look at the request in DevTools → Network → `graphql` |
| **DOM extraction on an obfuscated site** (fallback) — class names are random, so hook into ARIA roles, `data-*` attributes and URL patterns | `JS_EXTRACT`: `div[role="article"]`, `[data-ad-comet-preview="message"]`, `a[href*="/posts/"]`. On the Dec-2026 profile layout this finds almost nothing — a live example of why DOM scrapers break |
| **Infinite scroll & deduplication** — the same post can appear in several responses/scroll cycles | `post_id` keying in `drain_graphql()`, `make_key()`/`merge()` for DOM, the `idle` counter |
| **Being a polite client** | Random delays, hard floor of 1 s between scrolls, a post cap, read-only — no clicks except *See more* |

Playwright vs Selenium: same idea (a program controlling a browser through an automation
protocol). Playwright is newer, faster, has auto-waiting and bundles its own browsers.
Everything here would look almost identical in Selenium.

## 6. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `Not logged in: redirected to the login page` | Cookies expired or exported from another browser session. Log in again in Chrome, re-export. |
| `CHECKPOINT` | Facebook flagged the account. **Stop.** Finish the verification in your normal browser. Lower `--max-posts`, raise `--min-delay`, don't run repeatedly. |
| `0 posts` but `last_view.png` shows your timeline | Run with `--dump-graphql`, open the `…TimelineFeed…json` files and check whether posts still appear as `"__typename": "Story"` with `post_id` and `comet_sections`; adjust `extract_stories()` to the new shape. |
| `source: dom` in the summary | No posts were found in GraphQL; DOM fallback was used and counts are best-effort. Check the GraphQL dump as above. |
| Many `null` reactions (DOM fallback only) | Expected for some layouts. Look in `raw_text` for the numbers and extend the regexes. |
| Chromium didn't open / "Executable doesn't exist" | Run `python -m playwright install chromium` inside the venv. |

## 7. Legitimate alternatives for real projects

* **Download Your Information** — complete export of your own data, no risk.
* **Meta Graph API** — official API for Pages/Instagram accounts you manage.
* **Meta Content Library & API** — for academic/non-profit research on public content.
* Practice the same techniques on a site you host yourself or on APIs that allow it
  (GitHub GraphQL API, public demo GraphQL APIs).
