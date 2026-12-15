# Guides (the guides arm's context)

Each `*.md` file in this folder (other than this README) is one MotherDuck guide.
`atm guides-load` publishes them and records the server-minted uuids in
`guides.lock.json`; `atm evaluate --arm guides` pre-seeds the topic map in the
system prompt and refuses to run until every file here is published.

## Frontmatter

```markdown
---
title: Short human title
description: One line saying what the guide covers and when to read it. The agent sees this in list_guides before deciding whether to open the guide.
topic: schema
---

Guide body in markdown.
```

| field | required | meaning |
|---|---|---|
| `title` | yes | Guide title shown by `list_guides`, and listed under its topic in the system prompt. |
| `description` | yes | One-line summary shown by `list_guides`. |
| `topic` | yes | Topic **suffix**. The guide is published under `<TRACE_GUIDES_PREFIX>/<topic>` (default prefix `trace-query`, so `topic: schema` becomes `trace-query/schema`). Plain `[A-Za-z0-9._-]` segments, `/`-separated. |

The file name (without `.md`) is the guide's stable id: it keys `guides.lock.json`
and is sent as `external_id`. Renaming a file publishes a new guide; the old one
stays on the server until deleted.

## Rules

- Never write a guide from the answer key (`data/fixture-4000/cohort.json` →
  `answer_key`) or from scored results. The harness never puts the key in a
  prompt, tool output or results file.
- The README's Results section separates **guides v1** (frozen, written without
  looking at answers) from **guides iterated**; keep a copy or tag of the v1 set
  before iterating.
