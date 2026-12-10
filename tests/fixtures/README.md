# Test fixtures

## `timeline_sample.json`

One **real** GraphQL response body captured from a live `--dump-graphql` run against a
public profile (`zuck`). It is the raw `x-fb-friendly-name: ProfileCometTimelineFeedRefetchQuery`
response — the exact string `extract_stories()` consumes — and contains a handful of
`"__typename":"Story"` nodes with full `comet_sections`.

`tests/test_extract.py` parses this file and asserts the parser still recognises the shape.

### Why it's checked in
It's public-figure content, used only to pin the *shape* of the JSON so we can detect
drift offline. No cookies, tokens or private data are in it.

### When to regenerate it
Re-capture every few months, or whenever you suspect Facebook changed the timeline shape,
so the test keeps reflecting the current format:

```bash
# from the repo root, with the venv active and FRESH cookies
python fb_scraper.py --profile zuck --max-posts 5 --headless --dump-graphql --out /tmp/fixgen

# pick a Story-bearing response (ProfileCometTimelineFeedRefetchQuery) that parses to a
# few complete posts, and copy the smallest good one over the fixture:
grep -l '"__typename":"Story"' /tmp/fixgen/graphql/*.json
cp /tmp/fixgen/graphql/0NN_ProfileCometTimelineFeedRefetchQuery.json tests/fixtures/timeline_sample.json

# confirm it still parses, then commit:
python tests/test_extract.py
```

If, after re-capturing, `test_extract.py` goes **red**, that's parser drift: open the new
fixture, find a `"__typename":"Story"` node, and compare against `fb_scraper.STORY_KEYS`
to see which key was renamed. The fix is usually one line in that dict.
