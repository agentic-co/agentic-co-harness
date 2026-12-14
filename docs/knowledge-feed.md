# Knowledge feed (URL sources and web-clipper drops to vault notes)

Deterministic and read-mostly: no model call. Each new item becomes ONE new markdown note in
a vault folder; nothing existing is modified, moved or deleted (files are created with
exclusive-create, a taken name means skip).

Code: `agentco_harness/knowledge_feed/` (run), `ext/personal_feed.py` (registers the
`knowledge_feed` cycle handler). Add `agentco_harness.ext.personal_feed` to `extensions:` and file a
recurring bead `{"type": "knowledge_feed", "feed_config": "/abs/path/feed.yaml"}`.

## Sources

- `rss`: RSS 2.0 or Atom. DTDs are refused. Newest `max_items` entries.
- `page`: one URL, filed once (canonical URL is the identity).
- `index`: an index page; same-host links, optionally filtered by `link_pattern` (regex on the
  path), each new one fetched and filed as a page. For blogs with no feed.
- clipper: `clippings_dir` (vault-relative). Each clipping is filed once, keyed by content hash in
  `state_dir/clippings-ledger.jsonl`. The original is left where it is.

Fetching is http(s) only, refuses hosts that resolve to private space (also after redirects),
caps size and time. Text is reduced to plain text, invisible characters removed, prompt-injection
shapes flagged (`injection_attempt: true`) and never acted on.

## Notes

Frontmatter: `type, source, source_url, item_id, published, status: unprocessed, company, topic,
tags, [author], [related], [actionable_hints], [injection_attempt]`. Body: title, source link,
excerpt, "Related work" wikilinks. Dedupe is by normalised `source_url` or `item_id` across the whole
feeds tree, so notes written by other pipelines count.

## Related work

`related_roots` (vault folders) are indexed by note title; an item links to notes whose title words
overlap its title and first 1500 characters. `topics: {Link Name: [keyword, ...]}` adds explicit links.
Links are proposed in the new note only; linked notes are not edited.

## Actionable items

`actionable_keywords` matches write `actionable_hints` and one line to `state_dir/proposals.jsonl`.
Nothing is filed on a hub by this code; a reviewer or a separate step decides.

## Config

```yaml
vault: ~/vault
feeds_dir: 3 - Resources/Feeds
state_dir: ~/.local/state/knowledge-feed
clippings_dir: Clippings
related_roots: [1 - Projects, 2 - Areas]
topics: {Some Project: [keyword one, keyword two]}
actionable_keywords: [deadline, action required]
max_new_per_run: 40
sources:
  - {kind: rss, url: https://example.com/feed.xml, name: Example, topic: AI}
  - {kind: index, url: https://example.com/engineering, link_pattern: "^/engineering/"}
```
