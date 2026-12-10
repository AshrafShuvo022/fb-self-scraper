#!/usr/bin/env python3
"""
Golden-fixture smoke test for the GraphQL post parser (`extract_stories`).

Why this exists
---------------
`extract_stories()` pulls posts out of the raw JSON Facebook's own front end fetches
from POST /api/graphql/. That JSON shape is undocumented and Facebook reshapes it every
few months ("parser drift"). When a key gets renamed, the scraper silently returns 0
posts via GraphQL and falls back to DOM — the failure is quiet and easy to miss.

This test freezes one real GraphQL response (captured with `--dump-graphql`) as a golden
fixture and asserts the parser still recognises it. It gives you two things:

  1. A fast offline check that a drift-fix actually works — no need to run the live browser.
  2. An early warning: re-capture the fixture periodically (see `tests/fixtures/README.md`)
     and this test fails the moment Facebook changes the shape, pointing you straight at
     `extract_stories()`.

Run it:
    .venv/bin/python -m pytest tests/ -v          # if pytest is installed
    .venv/bin/python tests/test_extract.py        # plain, no pytest needed

If this test goes red after a re-capture, the shape drifted. Open the fixture, find a
`"__typename":"Story"` node, and see which of the keys in fb_scraper.STORY_KEYS was renamed.
Fix is usually a one-line change to that dict.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Import the scraper module from the repo root (one level up from tests/).
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import fb_scraper as fb  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "timeline_sample.json"


def load_posts() -> list[dict]:
    assert FIXTURE.exists(), (
        f"Golden fixture missing: {FIXTURE}\n"
        "Regenerate it with:  tests/fixtures/README.md"
    )
    body = FIXTURE.read_text(encoding="utf-8")
    return fb.extract_stories(body)


def test_parses_some_posts() -> None:
    """The parser must still find Story nodes in a known-good response."""
    posts = load_posts()
    assert posts, (
        "extract_stories() found 0 posts in the golden fixture. This is the parser-drift "
        "signature: Facebook most likely renamed a key. Check fb_scraper.STORY_KEYS against "
        "a '__typename\":\"Story' node in the fixture."
    )


def test_core_fields_present() -> None:
    """Every parsed post must carry the fields downstream code (csv/json) relies on."""
    posts = load_posts()
    for p in posts:
        # identity + permalink: never empty
        assert p.get("post_id"), f"post missing post_id: {p!r}"
        assert p.get("url"), f"post {p.get('post_id')} missing url"
        # text key always present (may legitimately be '' for a photo-only post)
        assert "text" in p, f"post {p.get('post_id')} missing text key"
        assert p.get("source") == "graphql", f"unexpected source: {p.get('source')}"
        # engagement counts are int or None, never a stray type
        for k in ("reactions", "comments", "shares"):
            assert p.get(k) is None or isinstance(p[k], int), (
                f"post {p.get('post_id')} field {k} is {type(p[k])}, expected int or None"
            )


def test_at_least_one_post_has_engagement() -> None:
    """A real timeline sample should have at least one post with a reaction count,
    otherwise the engagement block (comet_ufi_summary_and_actions_renderer) likely drifted."""
    posts = load_posts()
    assert any(isinstance(p.get("reactions"), int) for p in posts), (
        "No post has an integer reaction count. The feedback/engagement block probably "
        "drifted — check STORY_KEYS['feedback_renderer'] and the reaction_count path."
    )


def test_timestamps_are_sane() -> None:
    """Parsed timestamps, when present, should be plausible unix seconds (post-2004)."""
    posts = load_posts()
    for p in posts:
        ts = p.get("timestamp")
        if ts is not None:
            assert isinstance(ts, int) and ts > 1_072_915_200, (  # 2004-01-01
                f"post {p.get('post_id')} has implausible timestamp {ts}"
            )


def _main() -> int:
    """Run without pytest: execute every test_* function, print a summary."""
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL  {t.__name__}\n        {str(e).splitlines()[0]}")
        except Exception as e:  # fixture missing etc.
            failures += 1
            print(f"  ERROR {t.__name__}: {e}")
    n = len(tests)
    print(f"\n{n - failures}/{n} passed." + ("" if failures else "  Parser healthy ✅"))
    if failures:
        print("Parser drift likely — see this file's docstring for the fix workflow.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_main())
