# ACTIVE — unhoard (`unhoard-cli`)

- **Release:** `v0.3.0` (#5) brings compact daily review cards and expandable Explore results, mobile triage, a shortcut guide, session Undo, snooze presets, and deck resume and completion. Due snoozes bypass the surfacing cooldown. Previous release `v0.2.2` fixed Explore search focus, request cancellation and FTS5 punctuation.
- **Dashboard smoke test:** With system Chromium, run `uv run --with playwright pytest -q` to include the browser regression test using a temporary vault.
- **Workflow:** Active **Track → Fix → Release** maintenance loop (see [`AGENTS.md`](../AGENTS.md)).
- **Implemented Components:**
  - Incremental Notion sync + recursive Tweetsmash callout/thread parser (`src/unhoard/notion_sync.py`)
  - Local SQLite + FTS5 cache (`src/unhoard/db.py`)
  - External link unfurler for arXiv, HuggingFace Papers, alphaXiv, GitHub, and articles (`src/unhoard/unfurl.py`)
  - Batch LLM enrichment via Codex CLI (`gpt-6.2-sol`) or Claude Code CLI (`claude-opus-5-5`) (`src/unhoard/enrich.py`)
  - Auto-transcription & structured chapter summaries for >30 min videos (`src/unhoard/video_summary.py`)
  - Readwise-style local triage dashboard with keyboard shortcuts, reader font switcher, and inline HTML5 video player (`src/unhoard/web.py`, `src/unhoard/static/index.html`)
  - Weekend (Fri–Sat–Sun) HTML/Markdown digest builder + optional OpenMail delivery (`src/unhoard/curation.py`)
  - Stdio MCP server (`src/unhoard/mcp_server.py`)
  - GitHub Actions CI (`.github/workflows/ci.yml`) & OIDC Trusted Publishing release workflow (`.github/workflows/publish.yml`)
  - GitHub Pages landing homepage (`site/index.html`, `.github/workflows/pages.yml` → `https://deven367.github.io/unhoard/`)

## Backlog / Next Improvements
1. Support custom Notion property-name mapping in `config.toml` for non-Tweetsmash bookmark databases.
2. Add semantic embeddings alongside FTS5 for conceptual search across bookmarks.
