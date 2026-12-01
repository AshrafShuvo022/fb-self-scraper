# Mechanisms & procedures: how the scraper gets data out of Facebook

Technical reference for `fb_scraper.py`. Read `KNOWLEDGE.md` for the story and the
caveats; this file is the "how it works / how to do it again" manual. Observed on
2026-12-01; Facebook changes constantly, so treat key names as *current*, not permanent.

---

## 1. Cookie-based login

**Why:** Facebook's login flow has bot detection, 2FA and captchas. Reusing a session the
browser already has sidesteps all of it and keeps the password out of the code.

**Which cookies matter** (all on domain `.facebook.com`):

| Cookie | Role |
|---|---|
| `c_user` | your numeric user id |
| `xs` | the session secret (HttpOnly). With `c_user` it *is* the login |
| `datr` | browser identifier, ~2-year lifetime; helps the session look like the same machine |
| `fr`, `sb`, `presence`, `ps_l`, `ps_n`, `wd` | ads/secondary/presence/window-size; harmless to include |

**Procedure**
1. Log in to facebook.com in Chrome.
2. Cookie-Editor extension → *Export → JSON* (lands on the clipboard; `pbpaste > cookies.json`),
   or "Get cookies.txt LOCALLY" → file. Both formats are accepted.
3. `load_cookies()` converts to Playwright's shape: `expirationDate` (float) → `expires`
   (int, `-1` for session cookies); `sameSite` `no_restriction|none|lax|strict|unspecified` →
   `None|Lax|Strict`; `SameSite=None` forces `secure=True`.
4. `context.add_cookies(cookies)` *before* the first navigation.
5. Login check after `goto`: a redirect to `/login` means expired/invalid cookies; a redirect to
   `/checkpoint` means the account was flagged — stop and verify in a normal browser.

Cookies expire when you log out or Facebook rotates them. Treat the file like a password.

## 2. Browser automation (Playwright)

* `sync_playwright().chromium.launch(headless=…, args=["--disable-blink-features=AutomationControlled"])`
  — the flag removes `navigator.webdriver`.
* Headless Chromium advertises `HeadlessChrome/…` in its user-agent; we substitute a normal
  Chrome UA with the real major version (`desktop_user_agent()`).
* Viewport 1280×900, locale `en-US` (button texts like "See more" / "View more comments" are
  matched in English).
* Scrolling: `page.mouse.wheel(0, 1500–3000)` with random 2–5 s pauses triggers the feed's
  infinite scroll. Facebook sizes batches to the viewport; headless gets bigger first batches.
* Playwright's `context.request` shares the context's cookies/UA — used for media downloads.

## 3. GraphQL interception (the main technique)

**What happens in the page:** the HTML is an app shell. The React front end then POSTs to
`https://www.facebook.com/api/graphql/` for everything: timeline batches, search results,
comments, notifications… Facebook uses *persisted queries*: the request body carries a
`doc_id` (an opaque number) and `variables`, never the query text. The human-readable query
name is in the request header **`x-fb-friendly-name`**.

**How we listen:**
```python
page.on("response", lambda r: pending.append(r) if "/api/graphql" in r.url and r.request.method == "POST" else None)
...
body = r.text()                       # read later, in the main loop
name = r.request.headers.get("x-fb-friendly-name")
```

**Response format:** *several JSON objects, one per line*. Line 1 is the main `{"data":…}`;
later lines are deferred fragments (`{"label":…, "path":[…], "data":…}`). Parse each line
separately (`_json_lines`).

**Parsing strategy:** don't hard-code paths. `_walk()` yields every dict in the tree;
`_find(obj, key)` returns the first value of a key anywhere below. Posts are dicts with
`"__typename": "Story"`, a `post_id` and a `comet_sections` block.

**Query names seen**

| `x-fb-friendly-name` | Fired by | Contains |
|---|---|---|
| `ProfileCometTimelineFeedRefetchQuery` | profile/page timeline scroll | `Story` nodes |
| `SearchCometResultsPaginatedResultsQuery` | hashtag page and post search scroll | `Story` nodes |
| `CommentsListComponentsPaginationQuery` | scrolling a post dialog's comments | `Comment` nodes (20/batch) |
| `FBUnifiedVideoContainerQuery` | opening a video/reel page | `progressive_url`, `dash_manifest` |
| `ProfileCometFeedComposerRootQuery`, `CometNotificationsDropdownQuery`, … | page chrome | ignore |

### 3.1 Where things live inside a `Story` node

```
story
├─ post_id, id, url?, actors[0].name
├─ comet_sections
│  ├─ content.story
│  │   ├─ message.text                         ← post text (full, untruncated)
│  │   └─ attachments[]                        ← see §4
│  ├─ context_layout.story.comet_sections.metadata[].story
│  │   ├─ creation_time                        ← unix seconds
│  │   └─ url                                  ← permalink (same dict as creation_time)
│  └─ feedback.story … comet_ufi_summary_and_actions_renderer.feedback
│      ├─ reaction_count.count
│      ├─ share_count.count
│      ├─ total_comment_count  (or comment_rendering_instance.comments.total_count)
│      └─ top_reactions.edges[].{reaction_count, node.localized_name}   ← Like/Love/…
```
Permalink forms differ (`/permalink.php?story_fbid=pfbid…&id=…`, `/<user>/posts/pfbid…`,
`/groups/<g>/posts/<id>`, `/reel/<id>/`); all are valid.

## 4. Attachments and media files

Each `attachments[]` entry is a `StoryAttachment` with `style_list` (`photo`, `album`,
`video_autoplay`, `share`, `cover_photo`, …) and **several copies of the same media**:
`attachment.media` (bare `{__typename, id}`), `styles.attachment.media` (rich),
`all_subattachments.nodes[].media` (stubs for albums), plus more under other renderers.

**Procedure (`media_by_id`)**: walk the attachment, collect every dict whose `__typename` is
`Photo` or `Video`, merge them by `id` (first non-null value wins per key). One record per id;
more than one id ⇒ album.

| Type | Direct file URL | Notes |
|---|---|---|
| Photo | `photo_image.uri` (largest), `viewer_image.uri`, `image.uri` | `scontent-….fbcdn.net/v/t39.30808-6/…jpg`, signed, expires |
| Video | `progressive_url` (choose the one followed by `"quality":"HD"`), else `browser_native_hd_url` / `_sd_url` / `playable_url` | `videoDeliveryLegacyFields` is `null` in feeds; `dash_manifest` also present |
| Video thumbnail | `preferred_thumbnail.image.uri` | |
| Link share (`GenericAttachmentMedia`) | none; `url` is the `l.facebook.com/l.php?u=…` redirector | |

If a video has no file URL in the feed, open its page: it embeds `progressive_urls` in the
HTML and fires `FBUnifiedVideoContainerQuery` (`resolve_video_url`). Download with
`context.request.get(url)`; pick the extension from `content-type`.

## 5. Comments

**Delivery**
1. The permalink opens the post in a **dialog** (`role="dialog"`). The first ~10 comments are
   **embedded in the HTML** as JSON inside `<script type="application/json" …>` blocks —
   extract with the same walker (`extract_comments_from_html`).
2. More comments load only when the **dialog's own scroll container** (an element with
   `overflow-y: auto` and `scrollHeight > clientHeight`) is scrolled to the bottom
   (`_JS_SCROLL_DIALOG`). Window scrolling does nothing. Each scroll fires
   `CommentsListComponentsPaginationQuery` with ~20 `Comment` nodes.
3. Under the default "Most relevant" ordering Facebook stops after ~35 comments and the dialog
   renders no sort switch; `_switch_to_all_comments` is best-effort and usually finds nothing.

**`Comment` node**
```
comment
├─ id (opaque), legacy_fbid (numeric)
├─ author.{name, id, url}
├─ body.text / preferred_body.text
├─ created_time (unix)
├─ depth                      0 = top-level, 1 = reply (replies previewed inline are skipped)
└─ feedback
   ├─ reactors.count_reduced  "1", "1.2K"  ← display string, parse K/M (_display_count)
   ├─ replies_fields.total_count
   └─ url                     ← comment permalink
```
Stub references (`{__typename:"Comment", id}` with no author/body) are skipped. Facebook's
displayed comment count includes replies.

## 6. Hashtag feeds and search

| Target | URL |
|---|---|
| Hashtag | `https://www.facebook.com/hashtag/<tag>` (URL-encoded; served by the *search* backend) |
| Post search | `https://www.facebook.com/search/posts/?q=<words>` — wrap in `"…"` for a phrase |
| Filtered search | `…&filters=<base64 JSON>` |

**Filter encoding** (`search_url()`): a JSON object whose *values are JSON strings*:
```json
{"rp_creation_time:0": "{\"name\":\"creation_time\",\"args\":\"{\\\"start_year\\\":\\\"2026\\\",\\\"start_month\\\":\\\"2026-10\\\",\\\"end_year\\\":\\\"2026\\\",\\\"end_month\\\":\\\"2026-10\\\",\\\"start_day\\\":\\\"2026-10-1\\\",\\\"end_day\\\":\\\"2026-10-31\\\"}\"}",
 "recent_posts:0":     "{\"name\":\"recent_posts\",\"args\":\"\"}"}
```
→ `base64` → URL-encode. The UI exposes only years; the args accept days. `recent_posts`
switches from relevance ranking to a newest-first stream (loose word matching, many ads).
Results are personalised to the logged-in account.

## 7. Deduplication, ordering, idle detection

* Posts keyed by `post_id`; comments by `legacy_fbid`/`id`; DOM fallback by normalised
  permalink or a hash of text+time.
* `index` = order Facebook served. `--sort` re-orders locally and stores the original in
  `facebook_rank`.
* Loop stops at `--max-posts` or after `--max-idle-scrolls` (default 6) cycles with no new
  posts; comments stop after 3 idle scroll cycles.

## 8. Step-by-step procedures

**A. First run on your own timeline**
`python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt && python -m playwright install chromium` →
export cookies (§1) → `python fb_scraper.py --max-posts 20 --headless`.

**B. A public profile/page with media and comments**
`python fb_scraper.py --profile <username|id|url> --max-posts 10 --headless --download-media --comments 50 --out output_<name>`

**C. Hashtag, top-N by engagement**
`python fb_scraper.py --hashtag "#tag" --max-posts 50 --sort reactions --headless --out output_tag`

**D. Keyword search in a date window, ranked**
`python fb_scraper.py --search '"phrase"' --since YYYY-MM-DD --until YYYY-MM-DD --max-posts 50 --sort reactions --headless`

**E. Monitoring what is posted right now**
`python fb_scraper.py --search "words" --recent --max-posts 100 --sort newest --headless`

**F. When the parser returns nothing / wrong fields**
1. Re-run with `--dump-graphql`; look at `output/graphql/NNN_<query>.json`.
2. `grep -c '"__typename":"Story"'` (or `"Comment"`) to find the right file.
3. Load a line with `json.loads`, walk it, locate the field, update `extract_stories()` /
   `extract_comments()` / `attachment_record()`.
4. For UI-driven steps (comments), take `page.screenshot()` and inspect roles/`aria-label`s;
   Facebook's class names are random but ARIA roles are stable-ish.

**G. Reading the network yourself (DevTools)**
F12 → Network → filter `graphql` → scroll the page → click a request → *Headers* shows
`x-fb-friendly-name`, *Payload* shows `doc_id` + `variables` (note the `cursor` for pagination),
*Response* shows the multi-line JSON.

## 9. Not implemented: direct HTTP replay (no browser)

Copy from one captured request: cookies, `fb_dtsg` (anti-CSRF token, in the HTML/`DTSGInitialData`),
`lsd` (header + body), `doc_id`, `variables` (set `count`, pass `cursor` from the previous
response's `page_info.end_cursor`), and headers `x-fb-friendly-name`, `x-fb-lsd`,
`content-type: application/x-www-form-urlencoded`. POST to `/api/graphql/` with `requests`.
Pros: milliseconds per call, no Chromium. Cons: `doc_id`s and variable shapes rotate often,
tokens are session-bound, and the missing browser fingerprint is easier to flag.
Pros use a hybrid: a browser once to harvest tokens/`doc_id`, then HTTP for bulk.

## 10. Politeness and account safety (built in)

Random 2–5 s between scrolls with a hard floor of 1 s; a post cap; read-only; one page per
post for comments; `--headless` by default for routine runs; stop immediately on `/checkpoint`.
