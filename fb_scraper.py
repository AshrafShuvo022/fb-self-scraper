#!/usr/bin/env python3
"""
fb_scraper.py — a read-only, cookie-based scraper for YOUR OWN Facebook profile.

Learning project. It demonstrates the techniques discussed:
  * cookie-based login       (your exported session cookies are injected, no password in code)
  * browser automation       (Playwright drives a real Chromium and scrolls your timeline)
  * internal-API interception (PRIMARY source: we listen to the GraphQL responses Facebook's
                               own front end receives while scrolling, and parse the posts
                               out of that JSON — exact timestamps, counts and permalinks)
  * DOM scraping             (FALLBACK only: Facebook's markup is obfuscated and changes often)

It only READS. It never likes, comments, posts, follows, or messages.
It only talks to facebook.com. Your cookies never leave this machine.

Usage:
    python fb_scraper.py                     # your own timeline, 30 posts, visible browser
    python fb_scraper.py --max-posts 5
    python fb_scraper.py --headless
    python fb_scraper.py --dump-graphql      # also save the raw GraphQL JSON to output/graphql/
    python fb_scraper.py --profile some.username   # another profile/page you can view

Outputs (in ./output by default):
    posts.json, posts.csv, run_meta.json, last_view.png, (graphql/*.json)
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import random
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlunparse

try:
    from playwright.sync_api import Browser, Page, sync_playwright
except ImportError:  # pragma: no cover
    sys.exit(
        "Playwright is not installed.\n"
        "  pip install -r requirements.txt\n"
        "  python -m playwright install chromium"
    )

FB = "https://www.facebook.com"

# --------------------------------------------------------------------------------------
# Cookies
# --------------------------------------------------------------------------------------

# Browser cookie-export extensions use their own sameSite spellings; Playwright wants these three.
_SAMESITE = {
    "no_restriction": "None",
    "none": "None",
    "lax": "Lax",
    "strict": "Strict",
    "unspecified": "Lax",
    "": "Lax",
}


def _from_json_cookie(c: dict) -> dict | None:
    """Convert one cookie object from a Chrome-extension JSON export to Playwright's shape."""
    name, value = c.get("name"), c.get("value")
    if not name or value is None:
        return None
    exp = c.get("expirationDate", c.get("expires", c.get("expiry")))
    try:
        expires = int(float(exp)) if exp not in (None, "", 0, "0") else -1
    except (TypeError, ValueError):
        expires = -1
    same_site = _SAMESITE.get(str(c.get("sameSite", "")).lower(), "Lax")
    secure = bool(c.get("secure", True)) or same_site == "None"  # SameSite=None requires Secure
    return {
        "name": name,
        "value": str(value),
        "domain": c.get("domain") or ".facebook.com",
        "path": c.get("path") or "/",
        "expires": expires,
        "httpOnly": bool(c.get("httpOnly", False)),
        "secure": secure,
        "sameSite": same_site,
    }


def _from_netscape(text: str) -> list[dict]:
    """Parse the classic cookies.txt (Netscape) format."""
    out: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        http_only = line.startswith("#HttpOnly_")
        if http_only:
            line = line[len("#HttpOnly_"):]
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, path, secure, expiry, name, value = parts[:7]
        try:
            expires = int(expiry) or -1
        except ValueError:
            expires = -1
        out.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path or "/",
                "expires": expires,
                "httpOnly": http_only,
                "secure": secure.upper() == "TRUE",
                "sameSite": "Lax",
            }
        )
    return out


def load_cookies(path: Path) -> list[dict]:
    if not path.exists():
        sys.exit(
            f"Cookie file not found: {path}\n"
            "Export your facebook.com cookies from Chrome (see README, step 2) and save them there."
        )
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        sys.exit(f"Cookie file is empty: {path}")

    if raw[0] in "[{":
        data = json.loads(raw)
        if isinstance(data, dict):  # some exporters wrap the list: {"cookies": [...]}
            data = data.get("cookies", [])
        cookies = [c for c in (_from_json_cookie(x) for x in data) if c]
    else:
        cookies = _from_netscape(raw)

    cookies = [c for c in cookies if "facebook.com" in c["domain"]]
    if not cookies:
        sys.exit("No facebook.com cookies found in the file. Make sure you exported them while on facebook.com.")

    names = {c["name"] for c in cookies}
    missing = {"c_user", "xs"} - names
    if missing:
        print(f"WARNING: cookies look incomplete, missing {sorted(missing)}. Login will probably fail.", flush=True)
    return cookies


def own_user_id(cookies: list[dict]) -> str | None:
    return next((c["value"] for c in cookies if c["name"] == "c_user"), None)


# --------------------------------------------------------------------------------------
# PRIMARY: GraphQL response parsing (internal-API interception)
# --------------------------------------------------------------------------------------
#
# While you scroll, Facebook's front end POSTs to /api/graphql/ (query name in the request header
# x-fb-friendly-name, e.g. "ProfileCometTimelineFeedRefetchQuery"). The response body is one or
# more JSON objects, one per line (later lines are "deferred" fragments). Somewhere inside each is
# a list of nodes with "__typename": "Story" — those are the posts. The exact nesting changes, so
# instead of hard-coding paths we walk the whole tree and look for well-known keys.


def _json_lines(body: str) -> Iterator[Any]:
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def _walk(o: Any) -> Iterator[dict]:
    """Yield every dict in a nested JSON structure, depth-first."""
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _find(o: Any, key: str) -> Any:
    """First value of `key` found anywhere under `o`."""
    for d in _walk(o):
        if key in d:
            return d[key]
    return None


def _count(x: Any) -> int | None:
    if isinstance(x, dict):
        x = x.get("count", x.get("total_count"))
    return x if isinstance(x, int) else None


def _uri(x: Any) -> str | None:
    return x.get("uri") if isinstance(x, dict) and isinstance(x.get("uri"), str) else None


def _int(x: Any) -> int | None:
    try:
        return int(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


def media_by_id(node: dict) -> dict[str, dict]:
    """Merge every Photo/Video dict under an attachment by media id.

    Facebook repeats the same photo in several places (a bare {__typename, id} in
    `all_subattachments.nodes`, the full-size `photo_image` under `styles.attachment.media`,
    a `viewer_image` under another renderer …). Merging by id gives one complete dict each.
    """
    merged: dict[str, dict] = {}
    anon = 0
    for m in _walk(node):
        if m.get("__typename") not in ("Photo", "Video"):
            continue
        mid = str(m.get("id") or "")
        if not mid:
            anon += 1
            mid = f"anon{anon}"
        bucket = merged.setdefault(mid, {})
        for k, v in m.items():
            if v is not None and k not in bucket:
                bucket[k] = v
    return merged


def attachment_record(node: dict, media: dict) -> dict:
    """One attachment → type, page url, and the DIRECT media file url when the JSON carries it.

    Photo dicts carry `photo_image.uri` / `image.uri` / `viewer_image.uri` (a signed
    scontent…fbcdn.net JPEG). Timeline responses do NOT carry video file urls (lightweight
    renderer) — see resolve_video_url() for that. These links expire after a while.
    """
    kind = media.get("__typename")
    if not kind:
        sl = node.get("style_list") or (_find(node, "style_list") or [])
        kind = sl[0] if sl else "unknown"
    kind = str(kind)

    media_url = thumb = None
    width = height = None
    if kind == "Photo":
        best = None
        for key in ("photo_image", "viewer_image", "image"):
            img = media.get(key)
            if _uri(img) and (best is None or (_int(img.get("width")) or 0) > (_int(best.get("width")) or 0)):
                best = img
        if best:
            media_url, width, height = _uri(best), _int(best.get("width")), _int(best.get("height"))
    elif kind == "Video":
        for key in ("browser_native_hd_url", "browser_native_sd_url", "playable_url", "progressive_url"):
            v = media.get(key) or _find(media, key)
            if isinstance(v, str) and v.startswith("http"):
                media_url = v
                break
        width, height = _int(media.get("width")), _int(media.get("height"))
        pt = media.get("preferred_thumbnail")
        thumb = _uri(pt.get("image")) if isinstance(pt, dict) else None
    if thumb is None:
        thumb = _uri(media.get("image")) or _uri(_find(node, "image"))

    url = media.get("url") or media.get("permalink_url") or node.get("url") or _find(node, "url")
    return {
        "type": kind,
        "url": url,
        "media_id": media.get("id"),
        "media_url": media_url,
        "thumbnail_url": thumb if thumb != media_url else None,
        "width": width,
        "height": height,
        "local_file": None,
    }


# ──────────────────────────────────────────────────────────────────────────────────────
# PARSER-DRIFT CONTROL PANEL
# ──────────────────────────────────────────────────────────────────────────────────────
# Facebook reshapes the timeline GraphQL JSON every few months. When it does, the scraper
# silently returns 0 posts via GraphQL and falls back to DOM. These are the key names most
# prone to being renamed — the gate that identifies a post, and the engagement block. If
# `tests/test_extract.py` goes red (or a run shows `source: dom` on a profile you can see),
# dump the new JSON (`--dump-graphql`), find a `"__typename":"Story"` node, and update the
# ONE renamed value below. Nesting changes don't matter — `_walk`/`_find` handle those; only
# these string *names* do. (Text, timestamp and attachment paths use multi-key fallbacks and
# rarely need touching, so they're not centralised here.)
STORY_KEYS = {
    "typename": "Story",                                     # d["__typename"] marking a post
    "post_id": "post_id",                                    # d[...] — the post's id
    "sections": "comet_sections",                            # d[...] — the per-post render tree
    "content": "content",                                    # comet_sections[...] — body section
    "story": "story",                                        # content[...] — the story object
    "feedback_renderer": "comet_ufi_summary_and_actions_renderer",  # wraps reaction/comment/share counts
}


def extract_stories(body: str) -> list[dict]:
    """Pull post records out of one GraphQL response body."""
    out: list[dict] = []
    seen: set[str] = set()
    for obj in _json_lines(body):
        for d in _walk(obj):
            if (d.get("__typename") != STORY_KEYS["typename"]
                    or not d.get(STORY_KEYS["post_id"])
                    or STORY_KEYS["sections"] not in d):
                continue
            pid = str(d[STORY_KEYS["post_id"]])
            if pid in seen:
                continue
            seen.add(pid)

            cs = d.get(STORY_KEYS["sections"]) or {}
            content = (cs.get(STORY_KEYS["content"]) or {}).get(STORY_KEYS["story"]) or {}

            # text
            msg = content.get("message")
            if not isinstance(msg, dict):
                msg = _find(content, "message")
            text = msg.get("text") if isinstance(msg, dict) else None

            # timestamp + permalink live together in the header ("context_layout") metadata
            ts, url = None, None
            for m in _walk(cs.get("context_layout") or {}):
                if "creation_time" in m:
                    ts = m["creation_time"]
                    url = m.get("url") or url
                    if url:
                        break
            if ts is None:
                ts = _find(d, "creation_time")
            url = url or d.get("url") or f"{FB}/{pid}"

            # engagement
            fb_block = _find(cs.get("feedback") or d, STORY_KEYS["feedback_renderer"])
            fbk = fb_block.get("feedback") if isinstance(fb_block, dict) else None
            fbk = fbk if isinstance(fbk, dict) else {}
            reactions = _count(fbk.get("reaction_count"))
            if reactions is None:
                reactions = _count(_find(d, "reaction_count"))
            shares = _count(fbk.get("share_count"))
            if shares is None:
                shares = _count(_find(d, "share_count"))
            comments = _find(fbk or d, "total_comment_count")
            if not isinstance(comments, int):
                cri = _find(fbk or d, "comment_rendering_instance")
                comments = _count(_find(cri, "comments")) if cri else None
            breakdown: dict[str, int] = {}
            top = _find(fbk, "top_reactions") if fbk else None
            for e in (top or {}).get("edges", []) if isinstance(top, dict) else []:
                name = _find(e.get("node"), "localized_name") or _find(e.get("node"), "reaction_type")
                if name and isinstance(e.get("reaction_count"), int):
                    breakdown[str(name)] = e["reaction_count"]

            # attachments (photos, videos, shared links) — including multi-photo albums
            atts: list[dict] = []
            for a in content.get("attachments") or []:
                medias = media_by_id(a)
                if len(medias) > 1:  # album / multi-photo post: one record per photo or video
                    atts.extend(attachment_record(a, m) for m in medias.values())
                else:
                    atts.append(attachment_record(a, next(iter(medias.values()), {})))

            actors = d.get("actors") or []
            actor = actors[0].get("name") if actors and isinstance(actors[0], dict) else None

            out.append(
                {
                    "post_id": pid,
                    "time": datetime.fromtimestamp(ts).isoformat(timespec="minutes") if isinstance(ts, int) else None,
                    "timestamp": ts if isinstance(ts, int) else None,
                    "actor": actor,
                    "text": text or "",
                    "reactions": reactions,
                    "reaction_breakdown": breakdown,
                    "comments": comments,
                    "shares": shares,
                    "attachments": len(atts),
                    "attachment_types": ",".join(sorted({x["type"] for x in atts})),
                    "attachment_list": atts,
                    "url": url,
                    "source": "graphql",
                }
            )
    return out


# --------------------------------------------------------------------------------------
# Comments (opened per post; Facebook loads them via their own GraphQL calls)
# --------------------------------------------------------------------------------------


def extract_comments(body: str, post_id: str | None) -> list[dict]:
    """Pull Comment nodes out of a GraphQL response body (CommentListComponentsRootQuery,
    CommentsListComponentsPaginationQuery, …). Stub references without author/body are skipped."""
    out: list[dict] = []
    for obj in _json_lines(body):
        for d in _walk(obj):
            if d.get("__typename") != "Comment" or not d.get("id"):
                continue
            b = d.get("preferred_body") or d.get("body")
            text = b.get("text") if isinstance(b, dict) else None
            author = d.get("author")
            if text is None and not isinstance(author, dict):
                continue  # just a reference to a comment, not the comment itself
            author = author if isinstance(author, dict) else {}
            fb = d.get("feedback") if isinstance(d.get("feedback"), dict) else {}
            # comment reactions come as feedback.reactors.count_reduced, a display string ("1", "1.2K")
            reactors = fb.get("reactors") if isinstance(fb.get("reactors"), dict) else {}
            reactions = _count(reactors)
            if reactions is None:
                reactions = _display_count(reactors.get("count_reduced"))
            if reactions is None:
                reactions = _count(fb.get("reaction_count"))
            replies = fb.get("total_comment_count")
            if not isinstance(replies, int):
                rf = fb.get("replies_fields")
                replies = _count(rf) if isinstance(rf, dict) else None
            ts = d.get("created_time")
            out.append(
                {
                    "post_id": post_id,
                    "comment_id": str(d.get("legacy_fbid") or d["id"]),
                    "author": author.get("name"),
                    "author_id": author.get("id"),
                    "author_url": author.get("url"),
                    "time": datetime.fromtimestamp(ts).isoformat(timespec="minutes") if isinstance(ts, int) else None,
                    "timestamp": ts if isinstance(ts, int) else None,
                    "text": text or "",
                    "reactions": reactions,
                    "replies": replies,
                    "depth": d.get("depth") if isinstance(d.get("depth"), int) else 0,
                    "url": d.get("url") or fb.get("url"),
                }
            )
    return out


def _display_count(x: Any) -> int | None:
    """'1' → 1, '1.2K' → 1200, '3M' → 3000000."""
    if isinstance(x, int):
        return x
    if not isinstance(x, str):
        return None
    m = re.fullmatch(r"\s*([\d.,]+)\s*([KkMm]?)\s*", x)
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return round(n * {"k": 1e3, "m": 1e6}.get(m.group(2).lower(), 1))


_EMBEDDED_JSON_RE = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.S)


def extract_comments_from_html(html: str, post_id: str | None) -> list[dict]:
    """The first batch of comments is embedded in the permalink page's HTML (in JSON <script>
    blocks), not fetched via GraphQL — so parse those blocks with the same extractor."""
    out: list[dict] = []
    for blk in _EMBEDDED_JSON_RE.findall(html):
        if '"Comment"' in blk:
            out.extend(extract_comments(blk, post_id))
    return out


# Scroll the post dialog's own scroll container (window scrolling does not paginate comments).
_JS_SCROLL_DIALOG = r"""
() => {
  let best = null;
  for (const d of document.querySelectorAll('[role="dialog"]')) {
    for (const e of d.querySelectorAll('*')) {
      const cs = getComputedStyle(e);
      if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') && e.scrollHeight > e.clientHeight + 50
          && (!best || e.scrollHeight > best.scrollHeight)) best = e;
    }
  }
  if (!best) { window.scrollBy(0, 2500); return 'window'; }
  best.scrollTop = best.scrollHeight;
  return 'dialog';
}
"""


_MORE_COMMENTS_RE = re.compile(r"(view|load|see)\s+(\d[\d,.]*\s*[KkMm]?\s+)?more\s+comments", re.I)


def _click_more_comments(page: Page) -> bool:
    try:
        btn = page.get_by_role("button", name=_MORE_COMMENTS_RE)
        if btn.count() == 0:
            return False
        btn.first.scroll_into_view_if_needed(timeout=3000)
        btn.first.click(timeout=3000)
        return True
    except Exception:
        return False


def _switch_to_all_comments(page: Page) -> bool:
    """Facebook defaults to 'Most relevant', which hides some comments. Best-effort switch."""
    try:
        sort_btn = page.get_by_role("button", name=re.compile(r"^(Most relevant|Top comments|Newest)$", re.I))
        if sort_btn.count() == 0:
            sort_btn = page.get_by_text(re.compile(r"^Most relevant$"))
        if sort_btn.count() == 0:
            return False
        sort_btn.first.click(timeout=3000)
        time.sleep(random.uniform(1.0, 2.0))
        item = page.get_by_role("menuitem", name=re.compile(r"All comments", re.I))
        if item.count() == 0:
            page.keyboard.press("Escape")
            return False
        item.first.click(timeout=3000)
        return True
    except Exception:
        return False


def scrape_comments(page: Page, post: dict, limit: int, min_delay: float, max_delay: float) -> list[dict]:
    """Open one post and collect up to `limit` top-level comments."""
    bodies: list = []
    handler = lambda r: bodies.append(r) if "/api/graphql" in r.url and r.request.method == "POST" else None  # noqa: E731
    found: dict[str, dict] = {}

    def harvest() -> int:
        new = 0
        while bodies:
            r = bodies.pop(0)
            try:
                body = r.text()
            except Exception:
                continue
            for c in extract_comments(body, post.get("post_id")):
                if c["comment_id"] not in found:
                    found[c["comment_id"]] = c
                    new += 1
        return new

    def top_level() -> list[dict]:
        return [c for c in found.values() if c["depth"] == 0]

    page.on("response", handler)
    try:
        page.goto(post["url"], wait_until="domcontentloaded", timeout=60_000)
        time.sleep(random.uniform(4, 6))
        if _switch_to_all_comments(page):
            time.sleep(random.uniform(2.5, 4))
        for c in extract_comments_from_html(page.content(), post.get("post_id")):  # first batch
            found.setdefault(c["comment_id"], c)
        harvest()
        idle = 0
        while len(top_level()) < limit and idle < 3:
            page.evaluate(_JS_SCROLL_DIALOG)   # scrolling the dialog triggers CommentsListComponentsPaginationQuery
            _click_more_comments(page)          # some layouts use a button instead
            time.sleep(random.uniform(min_delay, max_delay))
            idle = 0 if harvest() else idle + 1
    finally:
        page.remove_listener("response", handler)

    top = sorted(top_level(), key=lambda c: c["timestamp"] or 0)
    return top[:limit]


COMMENT_CSV_FIELDS = ["post_id", "comment_id", "author", "time", "text", "reactions", "replies", "url"]


def save_comments(comments: list[dict], out_dir: Path) -> None:
    (out_dir / "comments.json").write_text(
        json.dumps({"count": len(comments), "comments": comments}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with (out_dir / "comments.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COMMENT_CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for c in comments:
            w.writerow(c)


# --------------------------------------------------------------------------------------
# FALLBACK: DOM extraction (runs inside the page)
# --------------------------------------------------------------------------------------

# Facebook's class names are obfuscated and change constantly, so we lean on the few stable
# hooks: ARIA roles, data-* attributes, and URL patterns. Best-effort; `raw_text` keeps whatever
# was on screen even if a selector misses. As of Dec 2026 profile posts often carry no
# role="article" at all, which is why GraphQL is the primary source.
JS_EXTRACT = r"""
() => {
  const isTopLevel = (el) => !(el.parentElement && el.parentElement.closest('[role="article"]'));
  const toNum = (s) => {
    if (!s) return null;
    s = String(s).replace(/,/g, '').trim();
    const m = s.match(/^([\d.]+)\s*([KkMm]?)$/);
    if (!m) return null;
    let n = parseFloat(m[1]);
    if (/k/i.test(m[2])) n *= 1e3;
    if (/m/i.test(m[2])) n *= 1e6;
    return Math.round(n);
  };
  const firstMatch = (text, re) => { const m = text.match(re); return m ? toNum(m[1]) : null; };

  const articles = Array.from(document.querySelectorAll('div[role="article"]'))
    .filter(isTopLevel)
    .filter(a => !((a.getAttribute('aria-label') || '').toLowerCase().startsWith('comment')));

  const LINK_SEL = [
    'a[href*="/posts/"]', 'a[href*="/permalink/"]', 'a[href*="story_fbid="]',
    'a[href*="/videos/"]', 'a[href*="/photo"]', 'a[href*="/reel/"]', 'a[href*="fbid="]'
  ].join(', ');

  return articles.map((a) => {
    const msgEl = a.querySelector('[data-ad-comet-preview="message"], [data-ad-preview="message"]');
    let text = msgEl ? (msgEl.innerText || '').trim() : '';
    if (!text) {
      let best = '';
      for (const d of a.querySelectorAll('div[dir="auto"]')) {
        const t = (d.innerText || '').trim();
        if (t.length > best.length) best = t;
      }
      text = best;
    }
    const link = a.querySelector(LINK_SEL);
    const href = link ? link.href : null;
    const timeText = link ? ((link.getAttribute('aria-label') || link.innerText || '').trim()) : '';
    const full = (a.innerText || '').trim();

    let reactions = firstMatch(full, /All reactions:\s*([\d.,]+\s*[KkMm]?)/i);
    if (reactions === null) {
      for (const el of a.querySelectorAll('[aria-label]')) {
        const lab = el.getAttribute('aria-label') || '';
        const m = lab.match(/^(\d[\d.,]*\s*[KkMm]?)\s*(reactions?|people|person)/i)
               || lab.match(/^(?:Like|Love|Care|Haha|Wow|Sad|Angry):\s*(\d[\d.,]*\s*[KkMm]?)/i);
        if (m) { reactions = toNum(m[1]); break; }
      }
    }
    // (?![a-z]) instead of \b: counts are often rendered back-to-back ("45 comments3 shares").
    const comments = firstMatch(full, /(\d[\d.,]*\s*[KkMm]?)\s+comments?(?![a-z])/i);
    const shares   = firstMatch(full, /(\d[\d.,]*\s*[KkMm]?)\s+shares?(?![a-z])/i);

    const images = Array.from(a.querySelectorAll('img')).filter(i => (i.naturalWidth || i.width) > 150).length;
    const videos = a.querySelectorAll('video').length;

    return { text, href, time_text: timeText, reactions, comments, shares, images, videos,
             raw_text: full.slice(0, 4000) };
  });
}
"""

_KEEP_PARAMS = {"story_fbid", "id", "fbid", "set", "v"}


def normalize_url(u: str) -> str:
    """Strip Facebook's tracking params (__cft__, __tn__, …) so the same post has one URL."""
    p = urlparse(u)
    q = {k: v[0] for k, v in parse_qs(p.query).items() if k in _KEEP_PARAMS}
    return urlunparse((p.scheme, p.netloc, p.path.rstrip("/"), "", urlencode(q), ""))


def make_key(p: dict) -> str | None:
    if p.get("href"):
        return normalize_url(p["href"])
    base = (p.get("text") or "")[:200] + "|" + (p.get("time_text") or "") + "|" + (p.get("raw_text") or "")[:200]
    if base.strip("|") == "":
        return None  # nothing useful rendered yet
    return "txt:" + hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]


def merge(old: dict, new: dict) -> dict:
    """Keep the most complete version of a post seen across scroll cycles."""
    for k, v in new.items():
        ov = old.get(k)
        if k in ("text", "raw_text"):
            if isinstance(v, str) and len(v) > len(ov or ""):
                old[k] = v
        elif ov in (None, "", 0) and v not in (None, ""):
            old[k] = v
    return old


def dom_to_record(p: dict) -> dict:
    """Shape a DOM-extracted post like a GraphQL one so both share the same output schema."""
    kinds = []
    if p.get("images"):
        kinds.append("Photo")
    if p.get("videos"):
        kinds.append("Video")
    return {
        "post_id": None,
        "time": p.get("time_text") or None,
        "timestamp": None,
        "actor": None,
        "text": p.get("text") or "",
        "reactions": p.get("reactions"),
        "reaction_breakdown": {},
        "comments": p.get("comments"),
        "shares": p.get("shares"),
        "attachments": (p.get("images") or 0) + (p.get("videos") or 0),
        "attachment_types": ",".join(kinds),
        "attachment_list": [],
        "url": normalize_url(p["href"]) if p.get("href") else None,
        "raw_text": p.get("raw_text"),
        "source": "dom",
    }


def expand_see_more(page: Page, limit: int = 8) -> int:
    """Click 'See more' on truncated posts so the DOM fallback captures full text."""
    clicked = 0
    btns = page.locator('div[role="article"] div[role="button"]', has_text=re.compile(r"^\s*See more\s*$"))
    try:
        candidates = btns.all()[:limit]
    except Exception:
        return 0
    for b in candidates:
        try:
            if b.is_visible():
                b.click(timeout=2000)
                clicked += 1
                time.sleep(random.uniform(0.3, 0.8))
        except Exception:
            pass
    return clicked


# --------------------------------------------------------------------------------------
# Browser / session
# --------------------------------------------------------------------------------------


def profile_url(profile: str) -> str:
    profile = profile.strip().strip("/")
    if profile.startswith("http"):
        return profile
    if profile.isdigit():
        return f"{FB}/profile.php?id={profile}"
    return f"{FB}/{profile}"


def search_url(query: str, since: date | None = None, until: date | None = None, recent: bool = False) -> str:
    """Facebook post search URL with optional filters.

    The search page encodes its filters as `filters=<base64 JSON>` where each entry is itself
    a JSON string: {"rp_creation_time:0": "{\"name\":\"creation_time\",\"args\":\"{...}\"}"}.
    The UI only offers whole years, but the `creation_time` args accept exact days.
    `recent_posts` switches from relevance ranking to newest-first.
    """
    filters: dict[str, str] = {}
    if since or until:
        s = since or date(2004, 2, 4)  # Facebook's launch day
        u = until or date.today()
        args = {
            "start_year": str(s.year), "start_month": f"{s.year}-{s.month}",
            "end_year": str(u.year), "end_month": f"{u.year}-{u.month}",
            "start_day": f"{s.year}-{s.month}-{s.day}", "end_day": f"{u.year}-{u.month}-{u.day}",
        }
        filters["rp_creation_time:0"] = json.dumps({"name": "creation_time", "args": json.dumps(args)})
    if recent:
        filters["recent_posts:0"] = json.dumps({"name": "recent_posts", "args": ""})
    url = f"{FB}/search/posts/?q={quote(query)}"
    if filters:
        url += "&filters=" + quote(base64.b64encode(json.dumps(filters).encode("utf-8")).decode("ascii"))
    return url


def _parse_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        sys.exit(f"Bad date {s!r}: use YYYY-MM-DD")


def desktop_user_agent(browser: Browser) -> str:
    """Headless Chromium advertises 'HeadlessChrome'. Use a normal UA with the real major version."""
    major = browser.version.split(".")[0]
    return (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


def ensure_logged_in(page: Page, url: str, out_dir: Path) -> str:
    page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    time.sleep(random.uniform(3, 5))
    try:
        page.keyboard.press("Escape")  # dismiss notification / cookie prompts if any
    except Exception:
        pass

    current = page.url
    if "checkpoint" in current:
        page.screenshot(path=str(out_dir / "login_problem.png"))
        sys.exit(
            "Facebook sent the session to a CHECKPOINT (account flagged / needs verification).\n"
            "Stop here. Open facebook.com in your normal browser, complete the check, then re-export cookies.\n"
            f"Screenshot: {out_dir / 'login_problem.png'}"
        )
    if "/login" in current or "login.php" in current:
        page.screenshot(path=str(out_dir / "login_problem.png"))
        sys.exit(
            "Not logged in: Facebook redirected to the login page. Your cookies are missing, expired, or\n"
            "were exported from a different session. Log in to facebook.com in Chrome, re-export, retry.\n"
            f"Screenshot: {out_dir / 'login_problem.png'}"
        )
    return current


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------

CSV_FIELDS = [
    "index", "post_id", "time", "actor", "text", "reactions", "comments", "shares",
    "attachments", "attachment_types", "media", "url", "source",
]


_VIDEO_URL_RE = re.compile(
    r'"(progressive_url|browser_native_hd_url|browser_native_sd_url|playable_url)":"(https:[^"]+)"'
)


def resolve_video_url(page: Page, video_page_url: str) -> str | None:
    """Timeline responses omit video file links (lightweight renderer). Opening the video/reel
    page makes Facebook fetch them: its own GraphQL call (FBUnifiedVideoContainerQuery) and the
    page HTML contain `progressive_urls` (direct MP4, HD + SD) and a DASH manifest. We listen to
    that page's GraphQL responses and also scan the HTML, then prefer the HD progressive MP4."""
    bodies: list = []
    handler = lambda r: bodies.append(r) if "/api/graphql" in r.url and r.request.method == "POST" else None  # noqa: E731
    page.on("response", handler)
    try:
        page.goto(video_page_url, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(random.uniform(5, 7))
        text = page.content()
        for r in bodies:
            try:
                text += r.text()
            except Exception:
                pass
    except Exception:
        return None
    finally:
        page.remove_listener("response", handler)

    best_hd = best_any = legacy = None
    for m in _VIDEO_URL_RE.finditer(text):
        try:
            url = json.loads(f'"{m.group(2)}"')  # un-escape the JSON string (\/ and \u00xx)
        except json.JSONDecodeError:
            continue
        if m.group(1) == "progressive_url":
            tail = text[m.end(): m.end() + 200]
            if '"quality":"HD"' in tail and best_hd is None:
                best_hd = url
            best_any = best_any or url
        elif legacy is None:
            legacy = url
    return best_hd or best_any or legacy


def download_media(request_ctx: Any, page: Page, posts: list[dict], out_dir: Path) -> tuple[int, int]:
    """Fetch every attachment's direct media file into out_dir/media/. Returns (ok, failed)."""
    media_dir = out_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    ok = failed = 0
    for p in posts:
        for n, a in enumerate(p.get("attachment_list") or [], 1):
            if a["type"] == "Video" and not a.get("media_url") and a.get("url"):
                print(f"  resolving video link via {a['url'][:70]} …", flush=True)
                a["media_url"] = resolve_video_url(page, a["url"])
            url = a.get("media_url")
            if not url:
                if a["type"] in ("Photo", "Video"):
                    failed += 1
                    a["download_error"] = "no direct media url found"
                    print(f"  FAILED {a['type']} for post {p.get('post_id')}: no direct media url found", flush=True)
                continue
            try:
                resp = request_ctx.get(url, timeout=90_000)
                if not resp.ok:
                    raise RuntimeError(f"HTTP {resp.status}")
                ctype = resp.headers.get("content-type", "")
                ext = ".mp4" if "video" in ctype or a["type"] == "Video" else (
                    ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg")
                dest = media_dir / f"{p.get('post_id') or p['index']}_{n}{ext}"
                dest.write_bytes(resp.body())
                a["local_file"] = str(dest.relative_to(out_dir))
                ok += 1
                print(f"  saved {dest.name} ({dest.stat().st_size // 1024} KB)", flush=True)
            except Exception as e:  # expired link, network, etc. — keep going
                failed += 1
                a["download_error"] = str(e)[:200]
                print(f"  FAILED {a['type']} for post {p.get('post_id')}: {str(e)[:120]}", flush=True)
    return ok, failed


def save_results(posts: list[dict], out_dir: Path, meta: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "posts.json").write_text(
        json.dumps({**meta, "count": len(posts), "posts": posts}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    with (out_dir / "posts.csv").open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig: Excel-friendly
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for p in posts:
            media = "; ".join(
                a.get("local_file") or a.get("media_url") or "" for a in p.get("attachment_list") or []
            ).strip("; ")
            w.writerow({**p, "media": media})
    (out_dir / "run_meta.json").write_text(json.dumps({**meta, "count": len(posts)}, indent=2), encoding="utf-8")


def print_summary(posts: list[dict], out_dir: Path, source: str) -> None:
    n = len(posts)
    print("\n" + "=" * 70)
    print(f"Done. {n} post(s) saved → {out_dir / 'posts.json'}  and  {out_dir / 'posts.csv'}")
    if not n:
        print("No posts were extracted. Check output/last_view.png to see what the browser saw.")
        print("If the page shows your timeline, Facebook changed its GraphQL shape; see README → Troubleshooting.")
        return
    print(f"  source: {source}")
    with_text = sum(1 for p in posts if p.get("text"))
    with_att = sum(1 for p in posts if (p.get("attachments") or 0) > 0)
    times = [p["time"] for p in posts if p.get("timestamp")]
    if times:
        print(f"  date range: {min(times)}  →  {max(times)}")
    print(f"  with text: {with_text}   with photos/videos/links: {with_att}")
    reacted = [p for p in posts if isinstance(p.get("reactions"), int)]
    if reacted:
        total_r = sum(p["reactions"] for p in reacted)
        print(f"  reactions: total {total_r:,}   comments: {sum(p.get('comments') or 0 for p in posts):,}"
              f"   shares: {sum(p.get('shares') or 0 for p in posts):,}")
        top = sorted(reacted, key=lambda p: p["reactions"], reverse=True)[:3]
        print("  top posts by reactions:")
        for p in top:
            preview = (p.get("text") or f"({p.get('attachment_types') or 'no text'})").replace("\n", " ")
            preview = preview[:60] + ("…" if len(preview) > 60 else "")
            print(f"    {p['reactions']:>6}  {p.get('time') or '':<17} {preview}")
    print("=" * 70)


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only scraper for a Facebook timeline, hashtag feed or post search.")
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--profile", default=None, help='"me" (default), a username, a numeric id, or a full URL')
    what.add_argument("--hashtag", metavar="TAG", help='hashtag feed, e.g. --hashtag "#জমিদখল" (the # is optional)')
    what.add_argument("--search", metavar="WORDS", help='post search, e.g. --search "জমি দখল"')
    ap.add_argument("--since", metavar="YYYY-MM-DD", help="(search only) posts created on/after this date")
    ap.add_argument("--until", metavar="YYYY-MM-DD", help="(search only) posts created on/before this date")
    ap.add_argument("--recent", action="store_true", help="(search only) newest-first instead of relevance ranking")
    ap.add_argument("--sort", default="facebook",
                    choices=["facebook", "reactions", "comments", "shares", "newest", "oldest"],
                    help="order of the saved posts: Facebook's own ranking (default) or re-sorted locally")
    ap.add_argument("--max-posts", type=int, default=30, help="stop after this many posts (default 30)")
    ap.add_argument("--cookies", default="cookies.json", help="cookie export file (JSON or cookies.txt)")
    ap.add_argument("--out", default="output", help="output folder (default ./output)")
    ap.add_argument("--headless", action="store_true", help="run without a visible browser window")
    ap.add_argument("--min-delay", type=float, default=2.0, help="min seconds between scrolls")
    ap.add_argument("--max-delay", type=float, default=5.0, help="max seconds between scrolls")
    ap.add_argument("--max-idle-scrolls", type=int, default=6, help="give up after N scrolls with no new posts")
    ap.add_argument("--dump-graphql", action="store_true", help="save raw GraphQL responses to output/graphql/")
    ap.add_argument("--download-media", action="store_true", help="download photos/videos to output/media/")
    ap.add_argument("--comments", type=int, default=0, metavar="N",
                    help="also open each post and collect up to N top-level comments (default 0 = off)")
    args = ap.parse_args()

    if args.min_delay < 1.0:
        print("Refusing to scroll faster than once per second; using --min-delay 1.0", flush=True)
        args.min_delay = 1.0
    args.max_delay = max(args.max_delay, args.min_delay)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    cookies = load_cookies(Path(args.cookies))
    uid = own_user_id(cookies)
    if not args.search and (args.since or args.until or args.recent):
        sys.exit("--since / --until / --recent only work with --search")
    if args.hashtag:
        requested = f"hashtag #{args.hashtag.lstrip('#')}"
        target = f"{FB}/hashtag/{quote(args.hashtag.lstrip('#'))}"
    elif args.search:
        since, until = _parse_date(args.since), _parse_date(args.until)
        if since and until and since > until:
            sys.exit("--since must not be after --until")
        requested = f"search: {args.search}" + (f" from {since}" if since else "") + (f" to {until}" if until else "") \
            + (" (recent first)" if args.recent else "")
        target = search_url(args.search, since, until, args.recent)
    else:
        requested = f"profile: {args.profile or 'me'}"
        target = profile_url(args.profile or "me")
    print(f"Cookies loaded: {len(cookies)} for facebook.com" + (f" (user id {uid})" if uid else ""), flush=True)
    print(f"Target: {target}   max posts: {args.max_posts}   sort: {args.sort}   headless: {args.headless}", flush=True)

    gql_posts: dict[str, dict] = {}   # post_id -> record   (primary)
    dom_posts: dict[str, dict] = {}   # key     -> raw DOM  (fallback)
    order = 0
    meta = {
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "requested": requested,
        "profile_url": None,
        "sort": args.sort,
        "source": None,
        "tool": "fb-self-scraper (Playwright, cookie session, read-only, GraphQL interception)",
    }

    gql_pending: list = []
    gql_seen_responses = 0
    gql_saved = 0
    gql_dir = out_dir / "graphql"
    if args.dump_graphql:
        gql_dir.mkdir(parents=True, exist_ok=True)

    def current() -> dict[str, dict]:
        return gql_posts if gql_posts else dom_posts

    def build_result() -> tuple[str, list[dict]]:
        if gql_posts:
            source, posts = "graphql", sorted(gql_posts.values(), key=lambda p: p["index"])
        else:
            dom = sorted(dom_posts.values(), key=lambda p: p["index"])
            source, posts = "dom", [{"index": p["index"], **dom_to_record(p)} for p in dom]
        if args.search and (args.since or args.until):
            # Safety net: Facebook's date filter is usually honoured, but drop anything outside anyway.
            lo = datetime.combine(_parse_date(args.since) or date(2004, 2, 4), datetime.min.time()).timestamp()
            hi = datetime.combine(_parse_date(args.until) or date.today(), datetime.max.time()).timestamp()
            before = len(posts)
            posts = [p for p in posts if p.get("timestamp") is None or lo <= p["timestamp"] <= hi]
            if len(posts) != before:
                print(f"Dropped {before - len(posts)} post(s) outside {args.since or '…'} – {args.until or '…'}", flush=True)
            for i, p in enumerate(posts, 1):
                p["index"] = i
        posts = posts[: args.max_posts]
        if args.sort != "facebook":
            keys = {
                "reactions": lambda p: -(p.get("reactions") or 0),
                "comments": lambda p: -(p.get("comments") or 0),
                "shares": lambda p: -(p.get("shares") or 0),
                "newest": lambda p: -(p.get("timestamp") or 0),
                "oldest": lambda p: p.get("timestamp") or 0,
            }
            posts = sorted(posts, key=keys[args.sort])
            for i, p in enumerate(posts, 1):
                p["facebook_rank"], p["index"] = p["index"], i   # keep Facebook's original order too
        return source, posts

    result: list[dict] | None = None
    source = "graphql"
    media_ok = media_failed = 0
    all_comments: list[dict] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=args.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        ctx_kwargs: dict = {"viewport": {"width": 1280, "height": 900}, "locale": "en-US"}
        if args.headless:
            ctx_kwargs["user_agent"] = desktop_user_agent(browser)
        context = browser.new_context(**ctx_kwargs)
        context.add_cookies(cookies)
        page = context.new_page()

        # Facebook's front end fetches everything through POST /api/graphql/. We just listen.
        def on_response(r: Any) -> None:
            if "/api/graphql" in r.url and r.request.method == "POST":
                gql_pending.append(r)

        page.on("response", on_response)

        def drain_graphql() -> int:
            """Parse every GraphQL response received since the last call. Returns new post count."""
            nonlocal gql_seen_responses, gql_saved, order
            new = 0
            while gql_pending:
                r = gql_pending.pop(0)
                try:
                    body = r.text()
                except Exception:
                    continue
                gql_seen_responses += 1
                name = r.request.headers.get("x-fb-friendly-name", "graphql")
                if args.dump_graphql and gql_saved < 300:
                    gql_saved += 1
                    safe = re.sub(r"[^A-Za-z0-9_]+", "_", name)[:80]
                    (gql_dir / f"{gql_saved:03d}_{safe}.json").write_text(body, encoding="utf-8")
                for rec in extract_stories(body):
                    if rec["post_id"] not in gql_posts:
                        order += 1
                        gql_posts[rec["post_id"]] = {"index": order, **rec}
                        new += 1
            return new

        try:
            meta["profile_url"] = ensure_logged_in(page, target, out_dir)
            print(f"Logged in. Now at: {meta['profile_url']}", flush=True)

            scroll = 0
            idle = 0
            while len(current()) < args.max_posts and idle < args.max_idle_scrolls:
                scroll += 1
                new = drain_graphql()

                # DOM fallback (only matters if GraphQL yields nothing)
                expand_see_more(page)
                for p in page.evaluate(JS_EXTRACT):
                    key = make_key(p)
                    if not key:
                        continue
                    if key in dom_posts:
                        merge(dom_posts[key], p)
                    else:
                        dom_posts[key] = {"index": len(dom_posts) + 1, **p}
                        if not gql_posts:
                            new += 1

                idle = idle + 1 if new == 0 else 0
                print(
                    f"[scroll {scroll:>3}] posts: {len(gql_posts):>4} via GraphQL, {len(dom_posts):>3} via DOM"
                    + (f"   (+{new})" if new else "   (no new posts)"),
                    flush=True,
                )
                if len(current()) >= args.max_posts:
                    break
                page.mouse.wheel(0, random.randint(1500, 3000))
                time.sleep(random.uniform(args.min_delay, args.max_delay))

            # responses that arrived during the last pause
            time.sleep(1.5)
            drain_graphql()
            if idle >= args.max_idle_scrolls:
                print("Reached the end of the timeline (or nothing new is loading).", flush=True)

            source, result = build_result()
            if args.download_media:
                n_media = sum(1 for p in result for a in p.get("attachment_list") or [] if a["type"] in ("Photo", "Video"))
                print(f"Downloading {n_media} media file(s) …", flush=True)
                # context.request reuses the session cookies / user-agent, like the page itself would
                media_ok, media_failed = download_media(context.request, page, result, out_dir)

            if args.comments > 0:
                page.remove_listener("response", on_response)  # timeline phase is over
                targets = [p for p in result if p.get("url") and p.get("source") == "graphql"]
                print(f"Collecting up to {args.comments} comments on each of {len(targets)} post(s) …", flush=True)
                for p in targets:
                    cs = scrape_comments(page, p, args.comments, args.min_delay, args.max_delay)
                    p["comments_scraped"] = len(cs)
                    all_comments.extend(cs)
                    print(f"  post {p['post_id']}: {len(cs)} comments collected (Facebook reports {p.get('comments')})", flush=True)
                    time.sleep(random.uniform(args.min_delay, args.max_delay))
        except KeyboardInterrupt:
            print("\nInterrupted — saving what was collected so far.", flush=True)
        finally:
            try:
                page.screenshot(path=str(out_dir / "last_view.png"))
            except Exception:
                pass
            browser.close()

    if result is None:  # interrupted before build_result ran
        source, result = build_result()
    meta["source"] = source
    meta["graphql_responses_seen"] = gql_seen_responses

    save_results(result, out_dir, meta)
    print_summary(result, out_dir, source)
    if args.comments > 0:
        save_comments(all_comments, out_dir)
        print(f"Comments: {len(all_comments)} saved → {out_dir / 'comments.json'}  and  {out_dir / 'comments.csv'}")
    if args.download_media:
        print(f"Media: {media_ok} downloaded, {media_failed} failed → {out_dir / 'media'}/")
    if args.dump_graphql:
        print(f"GraphQL responses saved: {gql_saved} file(s) in {gql_dir}/")


if __name__ == "__main__":
    main()
