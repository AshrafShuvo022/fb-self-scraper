# What we learned building a Facebook scraper (Dec 2026)

A learning log. `README.md` tells you how to *use* the tool; `MECHANISMS.md` explains
*how Facebook delivers data and how each technique works*; this file records *what we
tried, what happened, and what it means*. Everything below was observed first-hand on
2026-12-01 with Playwright + Chromium 159 against www.facebook.com.

---

## 1. Ground rules we worked under

* **Scope:** educational. Our own profile first, then a public creator profile, a hashtag
  feed and keyword searches. Read-only: the tool never likes, comments, posts or follows.
* **Terms of service:** automated access breaks Meta's ToS. The practical consequence is a
  *checkpoint* (forced verification) or lock on the account whose cookies are used, so use a
  secondary account for experiments. Meta has also sued commercial scrapers
  (Voyager Labs, BrandTotal, Bright Data).
* **Privacy:** everything beyond your own timeline is other people's data (names tied to
  opinions in comments, for example). It stays in git-ignored `output*/` folders and is not
  republished.
* **Official alternatives** for real work: *Download Your Information* (your own data),
  the Graph API (pages you manage), Meta Content Library + API (academic/non-profit research
  on public content; CrowdTangle's replacement).

## 2. The ways people scrape Facebook (and which one actually worked)

| # | Method | Idea | Status today |
|---|---|---|---|
| 1 | Plain HTTP + HTML parsing | `requests` + BeautifulSoup | Dead: pages are app shells rendered by JavaScript |
| 2 | `mbasic.facebook.com` | parse the old JS-free site | Shut down |
| 3 | Browser automation (Selenium / Playwright) | drive a real browser, read the rendered DOM | Works for *driving* the site; reading the DOM is fragile (see §3) |
| 4 | Cookie-based login | reuse your logged-in session cookies instead of a password | Works; what we use. The `c_user` + `xs` cookies are the session |
| 5 | **Internal GraphQL interception** | listen to the JSON the page itself fetches from `POST /api/graphql/` | **Works best** — exact, structured data; what the tool relies on |
| 6 | Mobile-app API reverse engineering | capture the app's traffic | Not attempted (certificate pinning, clearly against ToS) |
| 7 | Third-party services (e.g. "DataHive") | someone else runs 3–5 and sells the output | Legal risk outsourced; data quality unknown |

Playwright and Selenium are the same idea (an automation protocol controlling a browser);
Playwright is newer, faster, auto-waits and bundles its own browsers.

## 3. Timeline of what we tried

### 3.1 DOM scraping → 0 posts
First version looked for `div[role="article"]` (the hook that worked for years). On the
Dec-2026 profile layout there were only two such elements and no `role="feed"`; the
extractor found nothing even though the screenshot showed posts. **Lesson:** DOM scrapers on
an obfuscated site (random class names, layout churn) fail silently.

### 3.2 GraphQL interception → 17/17 posts, exact data
`--dump-graphql` had been capturing the page's own network calls. The six
`ProfileCometTimelineFeedRefetchQuery` responses contained every post with text, unix
timestamp, reaction/comment/share counts, attachments and permalink. We made this the primary
path and kept DOM only as a fallback. Headless mode behaves identically; it even received a
larger first batch (8 vs 2 posts) because there is no real viewport to fit.

### 3.3 Another profile (public creator) → engagement parsing confirmed
Five posts with up to 3,8xx reactions. The per-type breakdown (Like/Love/Care/Haha/Sad/Angry)
is in the JSON even though the UI only shows it on hover. Bengali text and emoji round-trip
cleanly; post text is complete (no "See more" truncation) because GraphQL carries all of it.

### 3.4 Media files
* Photos: direct `scontent…fbcdn.net` JPEG links are in the JSON, but the *same* photo appears
  as several dicts (a bare `{__typename,id}` stub, the full-size `photo_image`, a
  `viewer_image`…). Our first attempt grabbed the stub → no URL. Fix: merge every Photo/Video
  dict by `id`. That also solved multi-photo albums (4-photo and 2-photo posts, up to 2048 px).
* Videos: timeline responses use a "lightweight" renderer with no `browser_native_hd_url`.
  The MP4 is in `progressive_url` (HD + SD) alongside a DASH manifest. Opening the reel page
  triggers `FBUnifiedVideoContainerQuery` which has the same fields — fallback implemented.
* All media links are signed and expire (hours–days). Download right after scraping.
* Result: 2 JPEGs + 2 MP4s (580 KB and 4.9 MB), verified with `file`.

### 3.5 Comments
Three things our first version got wrong:
1. **The first ~10 comments are not fetched via GraphQL at all** — they're embedded in the
   permalink page's HTML inside `<script type="application/json">` blocks.
2. **Pagination is triggered by scrolling the post dialog's own scroll container**, not the
   window. Each scroll fires `CommentsListComponentsPaginationQuery` (20 per batch).
3. **Comment reactions are a display string** (`feedback.reactors.count_reduced` = `"1"`,
   `"1.2K"`), unlike posts.
Observed ceiling: 35 of 141 comments on the top post. Facebook's "Most relevant" ordering
stops serving after that, and no "All comments" switch is rendered in the dialog. Facebook's
displayed count includes replies, which we deliberately don't fetch. Reel comments use a
different panel and aren't supported.

### 3.6 Hashtag feed → works unchanged
`facebook.com/hashtag/জমিদখল` is a *search* under the hood: the responses are
`SearchCometResultsPaginatedResultsQuery`, with the same `Story` nodes. 10 posts, 1,421
reactions in total, mixed sources (groups, pages, personal profiles, reels).

### 3.7 Keyword search + local sorting
`search/posts/?q=জমি দখল` returned far more engagement than the hashtag page (38,639 vs
1,421 reactions across 10 posts) because most people don't tag. Facebook's rank ≠ engagement:
it listed a 968-reaction post first and a 29-reaction post second while the 14,156-reaction
post sat third. Hence `--sort reactions|comments|shares|newest|oldest`, keeping Facebook's
position in `facebook_rank`.

### 3.8 Date filter
The search UI only offers whole years, but the URL's `filters=` parameter (base64 JSON with a
`creation_time` filter) accepts exact `start_day`/`end_day`. Verified: an October-2026 window
returned 4 posts, all dated in October. The tool double-checks timestamps locally.

### 3.9 `--recent` vs ranked
`--recent` (the `recent_posts` filter) is a **firehose**: 20 posts for "last week" were all
from the last 7 hours, mostly property-sale ads, with duplicates from cross-posting, because
recent mode matches the words loosely. The ranked phrase search `"জমি দখল"` with the same week
returned 31 posts spread over the whole week, 2,639 reactions, almost all on-topic.
**Recipe for "what mattered last week":** ranked phrase search + date range + bigger
`--max-posts` + local sort. Use `--recent` for "what is being posted right now".
Facebook's phrase search is still not strict: the exact phrase appeared verbatim in 15 of 31
texts; the rest matched inflected forms, the hashtag form, or text inside images/videos.

## 4. Numbers from the runs (2026-12-01)

| Run | Posts | Reactions | Comments | Shares | Notes |
|---|---|---|---|---|---|
| Own timeline | 17 (5 saved) | 0 | 0 | 0 | 3 scrolls |
| Creator profile | 8 seen, 5 saved | 4,0xx | 160 | 12 | + 44 comments, 4 media files |
| `#জমিদখল` hashtag | 10 | 1,421 | 147 | 538 | 6 scrolls |
| search "জমি দখল" | 10 | 38,639 | 2,048 | 5,725 | sorted by reactions |
| search, Oct 2026 | 4 | 5,377 | 306 | 1,993 | date filter honoured |
| search, last week, `--recent` | 20 | 53 | 23 | 9 | all from one evening |
| search, last week, ranked phrase | 31 | 2,639 | 360 | 313 | whole week covered |

## 5. Limits and caveats to remember

* **Everything is Facebook's personalised, ranked selection** for the logged-in account —
  a sample, never a census. Vary the account/query/window if you need coverage.
* ~35 comments per post under "Most relevant"; replies not fetched; reel comments unsupported.
* Media URLs expire; `post_id`s and permalinks don't.
* Group-post permalinks only open if the account can view the group.
* Any Facebook front-end change can break the parsers. The tool walks the JSON looking for
  well-known keys rather than fixed paths, which survives small reshuffles, not big ones.
  When it breaks: `--dump-graphql`, open the files, find the new shape, adjust.
* Account risk scales with request volume: keep caps small, delays ≥ 2 s, don't loop runs.

## 6. Things we did *not* build (and how they'd work)

* **Direct HTTP replay without a browser** — copy `doc_id`, `fb_dtsg`, `lsd` and `variables`
  (with the pagination `cursor`) from one captured request and POST them with `requests`.
  Faster and lighter, but breaks whenever `doc_id`s rotate; see `MECHANISMS.md` §9.
* **"All comments" ordering** and **reply threads**.
* **Reel comments** (different panel/queries).
