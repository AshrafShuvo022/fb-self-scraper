# How commercial scrapers do 100–200 profiles in 2–4 minutes (and why they fail where we don't)

Notes from a question on 2026-12-01: some scraping providers return 100–200 profiles in a
couple of minutes, yet they often fail on exactly the profiles that need our cookie-session
approach. Here's what they do differently. Companion to `KNOWLEDGE.md` and `MECHANISMS.md`.

---

## 1. Throughput is parallelism, not per-profile speed

200 profiles in 3 minutes is about one profile per second. Nobody does that sequentially.
They run **20–50 workers at once**, each doing roughly what `fb_scraper.py` does in ~15 s.

> 30 workers × 15 s per profile ≈ 200 profiles in ~100 s.

It's a queue, a worker pool and a database, not a faster scraper.

## 2. No browser: direct HTTP replay

Scale players don't launch Chromium per profile. They `POST /api/graphql/` directly with an
HTTP client, carrying the `doc_id`, `fb_dtsg`, `lsd` and `variables` copied from a real
session (see `MECHANISMS.md` §9). One profile becomes 1–2 HTTP calls of ~300 ms instead of
15 s of rendering plus polite waiting. With 20 workers that's hundreds of profiles a minute.

The price is fragility: `doc_id`s rotate, and when they do the whole fleet breaks until
someone re-captures them.

## 3. The big one: they scrape logged-out

This explains the failure pattern. Facebook still serves a lot **without any login**:

* Pages and public creator profiles: the logged-out HTML embeds the first posts as JSON
  (the same mechanism as the comments we found inside `<script type="application/json">`).
* Profile basics: name, picture, bio, follower count, sometimes intro fields.

Logged-out scraping is ideal for a provider: **no accounts to burn**, no cookies to refresh,
every worker anonymous and interchangeable. But it only works for content Facebook shows the
public. Personal profiles, friends-only timelines, groups and anything behind the
"log in to continue" wall come back empty. Those are the profiles that need a session, and
the provider either has none or has one that is already burned.

## 4. When they do log in: account pools + proxies

For session-gated content, the larger operations keep **pools of hundreds of accounts**
(bought or farmed, itself against Meta's terms), each behind its own residential-IP proxy so
it looks like a different household, with requests spread thinly so no single account draws
attention. Accounts get checkpointed constantly and are treated as consumables. Smaller
providers can't sustain this, so they skip gated profiles or return partial data.

## 5. Caching: the fast answer is often an old answer

Many "2-minute" results come from a **database of previously scraped profiles**. Only new or
stale profiles are fetched live. Check the timestamps in a provider's output: the data is
often days or weeks old.

## 6. Other tricks

* Mobile website / app endpoints: sometimes lighter checks and smaller payloads.
* Fingerprint rotation across workers (user agents, screen sizes, TLS fingerprints).
* Giving up early: a login wall or checkpoint is dropped instantly and the profile marked
  "unavailable", which keeps the average fast and hides the gaps.

## 7. How this maps to our tool

| | `fb_scraper.py` | Scale providers |
|---|---|---|
| Access | your real session (cookies) | logged-out HTML, or a disposable account pool |
| Engine | a real browser, 2–5 s waits | direct HTTP, 20–50 workers |
| Speed | ~15 s per profile (measured: 16.1 s for 5 posts) | ~1 s per profile aggregate |
| Fails on | nothing you can view in the browser | login-gated profiles; whenever `doc_id`s rotate |
| Risk | your one account | consumable accounts, legal exposure |

## 8. Realistic ways to get faster without the account-farm route

1. **Reuse one browser session across a list of profiles** instead of relaunching Chromium
   each time (saves 2–3 s per profile and looks more natural). Safe.
2. **A logged-out mode for public pages** that skips cookies entirely: parse the embedded
   JSON in the public HTML. Safe, and it protects the account.
3. **3–5 workers at most on one account.** Already raises checkpoint risk; beyond this is
   where providers start burning accounts.

Items 1 and 2 are worth adding; item 3 is the ceiling for a single-account tool.
