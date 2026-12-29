# unhoard

[Project homepage](https://deven367.github.io/unhoard/)

Turn an overgrown Notion Twitter/X bookmarks database (exported via [Tweetsmash](https://www.tweetsmash.com/) or similar) into something you can actually keep up with:

1. **Readwise-style Daily Review Dashboard** — a calm, keyboard-driven local web UI showing a **5-card daily deck** by default (2 Fresh + 2 Vault Gems + 1 Wildcard), full thread & nested quote-tweet reader, Deep Read queue, and instant full-text search across your entire backlog.
2. **Weekend Push Email Digest (Fri–Sat–Sun)** — a short, Outlook-safe HTML brief curated from your unread vault so you steadily chip away at papers, repos, and threads without opening another app.
3. **Local MCP Server (`unhoard`)** — exposes your synced, enriched bookmark vault to coding agents (Claude Code, Codex, Antigravity, Cursor, etc.) so you can ask *"what did I bookmark about X?"* on demand.

---

## Screenshots

### Daily Review (Light Mode)
![Daily Review Dashboard](https://raw.githubusercontent.com/deven367/unhoard/main/docs/screenshots/daily-review.png)

[Mobile review with pinned actions](docs/screenshots/mobile.png)

### Expanded Thread Reader
![Expanded Thread Reader](https://raw.githubusercontent.com/deven367/unhoard/main/docs/screenshots/thread-reader.png)

### Explore Vault (Dark Mode & Instant FTS5 Search)
![Explore Vault in Dark Mode](https://raw.githubusercontent.com/deven367/unhoard/main/docs/screenshots/explore-dark.png)

### Weekend Push Email Digest Preview
![Weekend Digest Email Preview](https://raw.githubusercontent.com/deven367/unhoard/main/docs/screenshots/digest-preview.png)

---

## Why a Local SQLite Cache?

Notion's API rate-limits recursive block reads (~3 req/sec) and its built-in search doesn't index nested callout blocks well. `unhoard` syncs your Notion database and nested Tweetsmash callout trees **once** into a local SQLite + FTS5 database (`~/.local/state/unhoard/bookmarks.sqlite3`), then runs incremental syncs for new saves.

**Safe Notion write-back:** `unhoard` only ever writes to two existing Notion columns—**`Done Reading?`** (`Done` / `Pending`) and **`Tags`** (multi-select)—so your bookmark exporter never breaks. Local review states (`Deep Read`, `Snooze`, `Archived`), TL;DRs, signal scores, and personal notes live in SQLite.

---

## Prerequisites

- **Python 3.11+** and **[`uv`](https://docs.astral.sh/uv/)**
- A **Notion** database of exported Twitter/X bookmarks (tested with Tweetsmash's default schema)
- **Optional (for AI TL;DRs & auto-tagging):** either the [Codex CLI](https://github.com/openai/codex) (`codex`) or [Claude Code CLI](https://docs.anthropic.com/en/docs/claude-code) (`claude`)
- **Optional (for >30 min video transcription & summaries):** `ffmpeg` / `ffprobe` (plus `yt-dlp` for YouTube captions) and `uv sync --extra transcribe` (`faster-whisper`)
- **Optional (for weekend push email digests):** [OpenMail CLI](https://openmail.sh/) (`openmail`)

---

## Setup Guide

### 1. Create a Notion Internal Integration

1. Go to [notion.so/profile/integrations](https://www.notion.so/profile/integrations) and click **New integration**.
2. Name it anything (e.g. `bookmarks-vault`), choose your workspace, and keep **Read content** and **Update content** enabled.
3. Copy the **Internal Integration Secret** (starts with `ntn_` or `secret_`).
4. Open your bookmarks database in Notion → click **`···`** (top right) → **Connections** → add your new integration.
5. Copy the **32-character database ID** from your database URL:
   ```text
   https://www.notion.so/<workspace>/<DATABASE_ID>?v=<view_id>
                                      ^^^^^^^^^^^^ 32 hex chars
   ```

### 2. Install

**From PyPI (recommended):**

```bash
# With uv (recommended)
uv tool install unhoard-cli
# Or with local Whisper transcription for >30m videos:
uv tool install "unhoard-cli[transcribe]"

# Or with pip
pip install unhoard-cli
```

**Or from source:**

```bash
git clone https://github.com/deven367/unhoard.git
cd unhoard
uv sync --extra dev --extra transcribe
uv run pytest -q
```

### 3. Initialize Private Config

Run the bootstrap command to create owner-only (`0600`) config files in `~/.config/unhoard/` (never committed to Git):

```bash
uv run unhoard init
```

Edit `~/.config/unhoard/notion.env` and paste your Notion credentials:

```env
NOTION_API_KEY=ntn_...
NOTION_DATABASE_ID=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

See [`config.example.toml`](config.example.toml) for all options in `~/.config/unhoard/config.toml` (deck size, enrichment model, optional OpenMail settings).

### 4. Sync, Unfurl Links, and Enrich

Start with a small batch (e.g. your 30 newest bookmarks) to verify everything end-to-end:

```bash
# 1. Sync all database rows + fetch nested thread blocks for the first 30
uv run unhoard sync --limit 30

# 2. Unfurl linked arXiv papers, HuggingFace Papers, GitHub repos, and article titles
uv run unhoard unfurl --limit 30

# 3. Generate clean titles, 2-sentence TL;DRs, takeaways, signal scores, and tags
uv run unhoard enrich --limit 30
# Or use Claude instead of Codex:
# uv run unhoard enrich --provider claude --model claude-opus-5-5 --limit 30
```

Once you're happy with the output, run the full backfill (safe to stop and resume at any time):

```bash
make sync
make unfurl
make enrich
```

*(Optional)* Push the generated tags back into Notion's `Tags` multi-select column:

```bash
make push-tags
```

### 5. Launch the Readwise-Style Dashboard

```bash
make serve
# Opens on http://127.0.0.1:8765
```

Daily Review remembers your selected unread card on this device. Open a title to visit its source, use **•••** for other links, or choose **Show more** for takeaways, tags, the full post and notes. On phones, tap a card’s summary to select it. The bottom bar shows which bookmark you’re about to change.

When the deck is complete, stop for the day or request another deck. **Explore** shows compact search results. Select a row to read and act on it.

**Keyboard shortcuts**

| Key | Action |
|---|---|
| `j` / `k` | Move to next / previous card |
| `Space` | Expand / collapse full post or thread reader |
| `d` | Mark **Done** (syncs `Done Reading? → Done` back to Notion) |
| `s` | Save to **Deep Read** queue |
| `z` | Choose tomorrow, next weekend (the next Saturday), or two weeks |
| `x` | **Archive** locally |
| `u` | Undo the last review action in this session |
| `?` | Show all shortcuts |
| `o` | Open primary link (paper / repo / article) |
| `t` | Open original tweet |

The **☰** menu contains reader fonts, theme, digest preview, Notion sync, and Undo. Undo restores the prior review state and snooze date. If the original action synced to Notion, Undo also attempts to reverse that change.

### Long Video Auto-Transcription & Summaries (> 30 min)

Whenever you expand a post containing an embedded video longer than **30 minutes** (configurable via `long_video_minutes` in `config.toml`), the dashboard automatically extracts audio via `ffmpeg`, transcribes locally with `faster-whisper` (or grabs YouTube captions via `yt-dlp`), and generates an executive summary, key takeaways, and **clickable timestamped chapters** that seek the inline video player. Results are cached in SQLite and indexed in FTS5. You can also run batch transcription from the CLI:

```bash
uv sync --extra transcribe
uv run unhoard transcribe
```

---

## Connecting the MCP Server

Point any stdio MCP client (Claude Code, Codex, Antigravity, Cursor, etc.) at the installed entrypoint:

```json
{
  "mcpServers": {
    "notion-bookmarks": {
      "command": "/absolute/path/to/unhoard/.venv/bin/unhoard",
      "args": ["mcp"]
    }
  }
}
```

### Exposed MCP Tools

| Tool | Description |
|---|---|
| `search_bookmarks` | Full-text FTS5 + facet search (`query`, `kind`, `tag`, `author`, `review_state`, `year`, `min_signal`) across full threads, quote-tweets, unfurled titles, and notes |
| `get_bookmark` | Read a single bookmark in full (entire thread text, external URLs, unfurled metadata, media, personal note) |
| `get_daily_review` | Return today's capped Readwise-style daily review deck |
| `list_deep_reads` | List bookmarks saved to your Deep Read queue |
| `mark_bookmark` | Update triage state (`unread`/`done`/`deep_read`/`snoozed`/`archived`) + note, optionally syncing `Done Reading?` to Notion |
| `get_vault_stats` | Counts by status, kind, year, top tags, and top authors |
| `sync_notion` | Run an incremental Notion sync on demand |
| `transcribe_long_video` | Probe video duration and transcribe + summarize videos >30 min (or with `force=True`) |

---

## Weekend Push Email Digests (Optional)

You can preview a themed HTML + Markdown digest locally without configuring email:

```bash
uv run unhoard digest
# Saves preview to ~/.local/state/unhoard/digests/digest-YYYY-MM-DD.html
```

Digests adapt by day of week:
- **Friday:** *Friday Warmup* (fresh saves + quick high-signal hits)
- **Saturday:** *Saturday Deep Dive* (papers, repos, and technical threads)
- **Sunday:** *Sunday Vault Gems* (resurfaced older classics + a Weekend Deep Read Spotlight)

To send via [OpenMail](https://openmail.sh/):
1. Create `~/.config/unhoard/openmail.env` (`chmod 600`) with `OPENMAIL_API_KEY=...` and `OPENMAIL_INBOX_ID=...`.
2. Set `openmail_env` and `recipient_email` in `~/.config/unhoard/config.toml`.
3. Send a test digest:
   ```bash
   uv run unhoard digest --send
   ```

### Optional: Linux `systemd` User Services

Unit templates for keeping the dashboard running and emailing every **Fri / Sat / Sun at 08:30** live in [`deploy/`](deploy/):

```bash
mkdir -p ~/.config/systemd/user
cp deploy/unhoard-*.service deploy/unhoard-*.timer ~/.config/systemd/user/
# Edit paths/PATH in ~/.config/systemd/user/unhoard-*.service if needed
systemctl --user daemon-reload
systemctl --user enable --now unhoard-web.service
systemctl --user enable --now unhoard-digest.timer
```

---

## Expected Notion Database Schema

Built around [Tweetsmash](https://www.tweetsmash.com/)'s default Notion export schema:

| Property | Type | Usage |
|---|---|---|
| `Tweet` | `title` | Read (raw first-line title) |
| `Author` | `rich_text` | Read |
| `Tweet Link` | `url` | Read |
| `Type` | `select` | Read (`Tweet`, `Thread`, `Conversation`) |
| `Tweet Posted At` | `date` | Read |
| `App Imported Time` | `date` | Read |
| `Done Reading?` | `select` | **Read & Write** (`Done` / `Pending`) |
| `Tags` | `multi_select` | **Read & Write** (populated via `--push-tags` or `push-tags`) |
| Page Body | nested `callout` / `image` / `video` blocks | Read recursively (threads & quote-tweets) |

Missing optional properties degrade gracefully.

---

## License

[MIT + NO CLAUDE License (`MITNC-1.0`)](LICENSE) (`LicenseRef-MITNC-1.0`) — permissive MIT-style terms for everyone except Anthropic, PBC.
