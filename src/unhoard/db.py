"""SQLite + FTS5 local cache and Readwise review state store."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

REVIEW_STATES = ("unread", "done", "deep_read", "snoozed", "archived")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _loads(val: str | None, default: Any) -> Any:
    if not val:
        return default
    try:
        return json.loads(val)
    except (ValueError, TypeError):
        return default


def _dumps(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False)


class BookmarkStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA cache_size=-2000")
        self.conn.execute("PRAGMA temp_store=FILE")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS bookmarks (
                page_id TEXT PRIMARY KEY,
                internal_id TEXT,
                internal_tweet_id TEXT,
                author TEXT NOT NULL DEFAULT '',
                author_handle TEXT NOT NULL DEFAULT '',
                tweet_title TEXT NOT NULL DEFAULT '',
                tweet_url TEXT NOT NULL DEFAULT '',
                notion_url TEXT NOT NULL DEFAULT '',
                bookmark_type TEXT NOT NULL DEFAULT 'Tweet',
                posted_at TEXT,
                imported_at TEXT,
                notion_created_at TEXT,
                notion_last_edited_at TEXT,
                notion_done_reading TEXT,
                notion_tags_json TEXT NOT NULL DEFAULT '[]',

                raw_blocks_json TEXT NOT NULL DEFAULT '[]',
                blocks_fetched_at TEXT,
                plain_text TEXT NOT NULL DEFAULT '',
                external_urls_json TEXT NOT NULL DEFAULT '[]',
                media_json TEXT NOT NULL DEFAULT '[]',
                unfurled_json TEXT NOT NULL DEFAULT '{}',
                unfurled_at TEXT,

                clean_title TEXT,
                tldr TEXT,
                key_takeaways_json TEXT NOT NULL DEFAULT '[]',
                kind TEXT,
                effort TEXT,
                signal_score INTEGER,
                tags_json TEXT NOT NULL DEFAULT '[]',
                enriched_at TEXT,
                enriched_model TEXT,
                notion_tags_synced_at TEXT,

                review_state TEXT NOT NULL DEFAULT 'unread',
                snooze_until TEXT,
                times_surfaced INTEGER NOT NULL DEFAULT 0,
                last_surfaced_at TEXT,
                last_digested_at TEXT,
                reviewed_at TEXT,
                user_note TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_bookmarks_review_state ON bookmarks(review_state);
            CREATE INDEX IF NOT EXISTS idx_bookmarks_imported_at ON bookmarks(imported_at DESC);
            CREATE INDEX IF NOT EXISTS idx_bookmarks_posted_at ON bookmarks(posted_at DESC);
            CREATE INDEX IF NOT EXISTS idx_bookmarks_kind ON bookmarks(kind);
            CREATE INDEX IF NOT EXISTS idx_bookmarks_signal ON bookmarks(signal_score DESC);

            CREATE VIRTUAL TABLE IF NOT EXISTS bookmarks_fts USING fts5(
                page_id UNINDEXED,
                clean_title,
                tldr,
                plain_text,
                author,
                tags_text,
                urls_text,
                user_note,
                tokenize='porter unicode61'
            );

            CREATE TABLE IF NOT EXISTS daily_decks (
                deck_date TEXT PRIMARY KEY,
                page_ids_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS digests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                digest_date TEXT NOT NULL,
                day_theme TEXT NOT NULL,
                subject TEXT NOT NULL,
                page_ids_json TEXT NOT NULL,
                spotlight_page_id TEXT,
                html_path TEXT NOT NULL,
                md_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'preview',
                recipient TEXT,
                idempotency_key TEXT,
                sent_at TEXT,
                receipt_id TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sync_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS video_transcripts (
                video_url TEXT PRIMARY KEY,
                page_id TEXT NOT NULL,
                duration_seconds REAL,
                status TEXT NOT NULL DEFAULT 'pending',
                status_detail TEXT NOT NULL DEFAULT '',
                transcript TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                key_points_json TEXT NOT NULL DEFAULT '[]',
                chapters_json TEXT NOT NULL DEFAULT '[]',
                whisper_model TEXT NOT NULL DEFAULT '',
                summary_model TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_video_transcripts_page_id ON video_transcripts(page_id);
            """
        )
        self.conn.commit()

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO sync_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def _video_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["key_points"] = _loads(d.pop("key_points_json"), [])
        d["chapters"] = _loads(d.pop("chapters_json"), [])
        return d

    def get_video_transcript(self, video_url: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM video_transcripts WHERE video_url = ?",
            (video_url,),
        ).fetchone()
        return self._video_row_to_dict(row) if row else None

    def get_video_transcripts_for_page(self, page_id: str) -> dict[str, dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM video_transcripts WHERE page_id = ?",
            (page_id,),
        ).fetchall()
        return {r["video_url"]: self._video_row_to_dict(r) for r in rows}

    def upsert_video_transcript(
        self,
        *,
        video_url: str,
        page_id: str,
        status: str,
        status_detail: str = "",
        duration_seconds: float | None = None,
        transcript: str | None = None,
        summary: str | None = None,
        key_points: list[str] | None = None,
        chapters: list[dict[str, Any]] | None = None,
        whisper_model: str | None = None,
        summary_model: str | None = None,
    ) -> dict[str, Any]:
        existing = self.get_video_transcript(video_url)
        now = utc_now()
        dur = duration_seconds if duration_seconds is not None else (existing["duration_seconds"] if existing else None)
        tr = transcript if transcript is not None else (existing["transcript"] if existing else "")
        sm = summary if summary is not None else (existing["summary"] if existing else "")
        kp = key_points if key_points is not None else (existing["key_points"] if existing else [])
        ch = chapters if chapters is not None else (existing["chapters"] if existing else [])
        wm = whisper_model if whisper_model is not None else (existing["whisper_model"] if existing else "")
        smod = summary_model if summary_model is not None else (existing["summary_model"] if existing else "")

        with self.conn:
            self.conn.execute(
                """
                INSERT INTO video_transcripts(
                    video_url, page_id, duration_seconds, status, status_detail,
                    transcript, summary, key_points_json, chapters_json,
                    whisper_model, summary_model, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_url) DO UPDATE SET
                    page_id=excluded.page_id,
                    duration_seconds=excluded.duration_seconds,
                    status=excluded.status,
                    status_detail=excluded.status_detail,
                    transcript=excluded.transcript,
                    summary=excluded.summary,
                    key_points_json=excluded.key_points_json,
                    chapters_json=excluded.chapters_json,
                    whisper_model=excluded.whisper_model,
                    summary_model=excluded.summary_model,
                    updated_at=excluded.updated_at
                """,
                (
                    video_url,
                    page_id,
                    dur,
                    status,
                    status_detail,
                    tr,
                    sm,
                    _dumps(kp),
                    _dumps(ch),
                    wm,
                    smod,
                    now,
                ),
            )
            if status == "done":
                self._update_fts_for_page(page_id)
        return self.get_video_transcript(video_url)  # type: ignore[return-value]

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["notion_tags"] = _loads(d.pop("notion_tags_json"), [])
        d["raw_blocks"] = _loads(d.pop("raw_blocks_json"), [])
        d["external_urls"] = _loads(d.pop("external_urls_json"), [])
        d["media"] = _loads(d.pop("media_json"), [])
        d["unfurled"] = _loads(d.pop("unfurled_json"), {})
        d["key_takeaways"] = _loads(d.pop("key_takeaways_json"), [])
        d["tags"] = _loads(d.pop("tags_json"), [])
        d["display_title"] = d["clean_title"] or d["tweet_title"] or "(Untitled bookmark)"
        d["video_transcripts"] = self.get_video_transcripts_for_page(d["page_id"])
        return d

    def _update_fts_for_page(self, page_id: str) -> None:
        row = self.conn.execute(
            """
            SELECT page_id, COALESCE(clean_title, tweet_title, '') AS title_text,
                   COALESCE(tldr, '') AS tldr_text,
                   COALESCE(plain_text, '') AS body_text,
                   COALESCE(author, '') || ' ' || COALESCE(author_handle, '') AS author_text,
                   COALESCE(tags_json, '[]') AS tags_json,
                   COALESCE(external_urls_json, '[]') AS urls_json,
                   COALESCE(unfurled_json, '{}') AS unfurled_json,
                   COALESCE(user_note, '') AS note_text
            FROM bookmarks WHERE page_id = ?
            """,
            (page_id,),
        ).fetchone()
        self.conn.execute("DELETE FROM bookmarks_fts WHERE page_id = ?", (page_id,))
        if not row:
            return
        tags = " ".join(_loads(row["tags_json"], []))
        urls = " ".join(_loads(row["urls_json"], []))
        unfurled = _loads(row["unfurled_json"], {})
        unfurl_bits = []
        for meta in unfurled.values():
            if isinstance(meta, dict):
                if meta.get("title"):
                    unfurl_bits.append(str(meta["title"]))
                if meta.get("description"):
                    unfurl_bits.append(str(meta["description"])[:400])
        urls_text = (urls + " " + " ".join(unfurl_bits)).strip()
        vrows = self.conn.execute(
            "SELECT summary, transcript FROM video_transcripts WHERE page_id = ? AND status = 'done'",
            (page_id,),
        ).fetchall()
        video_bits = []
        for vr in vrows:
            if vr["summary"]:
                video_bits.append(vr["summary"])
            if vr["transcript"]:
                video_bits.append(vr["transcript"][:16000])
        body_text = row["body_text"]
        if video_bits:
            body_text = (body_text + "\n\n" + "\n\n".join(video_bits)).strip()
        self.conn.execute(
            """
            INSERT INTO bookmarks_fts(
                page_id, clean_title, tldr, plain_text, author, tags_text, urls_text, user_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                page_id,
                row["title_text"],
                row["tldr_text"],
                body_text,
                row["author_text"],
                tags,
                urls_text,
                row["note_text"],
            ),
        )

    def upsert_notion_row(self, item: dict[str, Any]) -> bool:
        """Insert or update metadata from a Notion database row.

        Returns True if blocks need to be fetched (new page or edited since last block fetch).
        """
        existing = self.conn.execute(
            "SELECT page_id, notion_last_edited_at, blocks_fetched_at, review_state, notion_done_reading "
            "FROM bookmarks WHERE page_id = ?",
            (item["page_id"],),
        ).fetchone()

        notion_done = item.get("notion_done_reading")
        notion_tags = item.get("notion_tags", [])
        if existing is None:
            initial_state = "done" if notion_done == "Done" else "unread"
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO bookmarks(
                        page_id, internal_id, internal_tweet_id, author, author_handle,
                        tweet_title, tweet_url, notion_url, bookmark_type,
                        posted_at, imported_at, notion_created_at, notion_last_edited_at,
                        notion_done_reading, notion_tags_json, review_state
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["page_id"],
                        item.get("internal_id"),
                        item.get("internal_tweet_id"),
                        item.get("author", ""),
                        item.get("author_handle", ""),
                        item.get("tweet_title", ""),
                        item.get("tweet_url", ""),
                        item.get("notion_url", ""),
                        item.get("bookmark_type", "Tweet"),
                        item.get("posted_at"),
                        item.get("imported_at"),
                        item.get("notion_created_at"),
                        item.get("notion_last_edited_at"),
                        notion_done,
                        _dumps(notion_tags),
                        initial_state,
                    ),
                )
                self._update_fts_for_page(item["page_id"])
            return True

        # Preserve local review_state unless Notion explicitly marked Done
        new_state = existing["review_state"]
        if notion_done == "Done" and existing["notion_done_reading"] != "Done":
            new_state = "done"

        with self.conn:
            self.conn.execute(
                """
                UPDATE bookmarks SET
                    internal_id = ?,
                    internal_tweet_id = ?,
                    author = ?,
                    tweet_title = ?,
                    tweet_url = ?,
                    notion_url = ?,
                    bookmark_type = ?,
                    posted_at = ?,
                    imported_at = ?,
                    notion_created_at = ?,
                    notion_last_edited_at = ?,
                    notion_done_reading = ?,
                    notion_tags_json = ?,
                    review_state = ?
                WHERE page_id = ?
                """,
                (
                    item.get("internal_id"),
                    item.get("internal_tweet_id"),
                    item.get("author", ""),
                    item.get("tweet_title", ""),
                    item.get("tweet_url", ""),
                    item.get("notion_url", ""),
                    item.get("bookmark_type", "Tweet"),
                    item.get("posted_at"),
                    item.get("imported_at"),
                    item.get("notion_created_at"),
                    item.get("notion_last_edited_at"),
                    notion_done,
                    _dumps(notion_tags),
                    new_state,
                    item["page_id"],
                ),
            )
            self._update_fts_for_page(item["page_id"])

        if not existing["blocks_fetched_at"]:
            return True
        if existing["notion_last_edited_at"] != item.get("notion_last_edited_at"):
            return True
        return False

    def save_page_blocks(
        self,
        page_id: str,
        *,
        raw_blocks: list[dict[str, Any]],
        plain_text: str,
        author_handle: str,
        external_urls: list[str],
        media: list[dict[str, Any]],
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE bookmarks SET
                    raw_blocks_json = ?,
                    blocks_fetched_at = ?,
                    plain_text = ?,
                    author_handle = CASE WHEN ? != '' THEN ? ELSE author_handle END,
                    external_urls_json = ?,
                    media_json = ?
                WHERE page_id = ?
                """,
                (
                    _dumps(raw_blocks),
                    utc_now(),
                    plain_text,
                    author_handle,
                    author_handle,
                    _dumps(external_urls),
                    _dumps(media),
                    page_id,
                ),
            )
            self._update_fts_for_page(page_id)

    def save_unfurled(self, page_id: str, unfurled: dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE bookmarks SET unfurled_json = ?, unfurled_at = ? WHERE page_id = ?",
                (_dumps(unfurled), utc_now(), page_id),
            )
            self._update_fts_for_page(page_id)

    def save_enrichment(
        self,
        page_id: str,
        *,
        clean_title: str,
        tldr: str,
        key_takeaways: list[str],
        kind: str,
        effort: str,
        signal_score: int,
        tags: list[str],
        model: str,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE bookmarks SET
                    clean_title = ?,
                    tldr = ?,
                    key_takeaways_json = ?,
                    kind = ?,
                    effort = ?,
                    signal_score = ?,
                    tags_json = ?,
                    enriched_at = ?,
                    enriched_model = ?
                WHERE page_id = ?
                """,
                (
                    clean_title,
                    tldr,
                    _dumps(key_takeaways),
                    kind,
                    effort,
                    int(signal_score),
                    _dumps(tags),
                    utc_now(),
                    model,
                    page_id,
                ),
            )
            self._update_fts_for_page(page_id)

    def mark_tags_synced(self, page_id: str, tags: list[str]) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE bookmarks SET notion_tags_json = ?, notion_tags_synced_at = ? WHERE page_id = ?",
                (_dumps(tags), utc_now(), page_id),
            )

    def update_review_state(
        self,
        page_id: str,
        state: str,
        *,
        snooze_until: str | None = None,
        user_note: str | None = None,
        notion_done_reading: str | None = None,
    ) -> dict[str, Any] | None:
        if state not in REVIEW_STATES:
            raise ValueError(f"Invalid review state: {state}")
        now = utc_now()
        with self.conn:
            self.conn.execute(
                """
                UPDATE bookmarks SET
                    review_state = ?,
                    snooze_until = ?,
                    reviewed_at = ?,
                    user_note = COALESCE(?, user_note),
                    notion_done_reading = COALESCE(?, notion_done_reading)
                WHERE page_id = ?
                """,
                (state, snooze_until, now, user_note, notion_done_reading, page_id),
            )
            self._update_fts_for_page(page_id)
        return self.get_bookmark(page_id)

    def update_note(self, page_id: str, note: str) -> dict[str, Any] | None:
        with self.conn:
            self.conn.execute(
                "UPDATE bookmarks SET user_note = ? WHERE page_id = ?",
                (note, page_id),
            )
            self._update_fts_for_page(page_id)
        return self.get_bookmark(page_id)

    def mark_surfaced(self, page_ids: list[str]) -> None:
        now = utc_now()
        with self.conn:
            for pid in page_ids:
                self.conn.execute(
                    "UPDATE bookmarks SET times_surfaced = times_surfaced + 1, last_surfaced_at = ? "
                    "WHERE page_id = ?",
                    (now, pid),
                )

    def mark_digested(self, page_ids: list[str]) -> None:
        now = utc_now()
        with self.conn:
            for pid in page_ids:
                self.conn.execute(
                    "UPDATE bookmarks SET last_digested_at = ? WHERE page_id = ?",
                    (now, pid),
                )

    def get_bookmark(self, page_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM bookmarks WHERE page_id = ?", (page_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def get_bookmarks_by_ids(self, page_ids: list[str]) -> list[dict[str, Any]]:
        if not page_ids:
            return []
        placeholders = ",".join("?" for _ in page_ids)
        rows = self.conn.execute(
            f"SELECT * FROM bookmarks WHERE page_id IN ({placeholders})",
            page_ids,
        ).fetchall()
        by_id = {r["page_id"]: self._row_to_dict(r) for r in rows}
        return [by_id[pid] for pid in page_ids if pid in by_id]

    def list_needing_blocks(self, limit: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM bookmarks WHERE blocks_fetched_at IS NULL ORDER BY imported_at DESC"
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [self._row_to_dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def list_needing_unfurl(self, limit: int | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM bookmarks "
            "WHERE blocks_fetched_at IS NOT NULL AND unfurled_at IS NULL "
            "AND external_urls_json != '[]' "
            "ORDER BY imported_at DESC"
        )
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [self._row_to_dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def list_needing_enrichment(self, limit: int | None = None, force: bool = False) -> list[dict[str, Any]]:
        if force:
            sql = "SELECT * FROM bookmarks WHERE blocks_fetched_at IS NOT NULL ORDER BY imported_at DESC"
        else:
            sql = (
                "SELECT * FROM bookmarks "
                "WHERE blocks_fetched_at IS NOT NULL AND enriched_at IS NULL "
                "ORDER BY imported_at DESC"
            )
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [self._row_to_dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def list_needing_tag_sync(self, limit: int | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM bookmarks "
            "WHERE enriched_at IS NOT NULL AND tags_json != '[]' "
            "AND (notion_tags_synced_at IS NULL OR notion_tags_synced_at < enriched_at) "
            "ORDER BY imported_at DESC"
        )
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [self._row_to_dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def search_bookmarks(
        self,
        *,
        query: str = "",
        review_state: str | None = None,
        kind: str | None = None,
        tag: str | None = None,
        author: str | None = None,
        year: str | None = None,
        bookmark_type: str | None = None,
        min_signal: int | None = None,
        sort: str = "imported_desc",
        limit: int = 40,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        join = ""

        # Quote each alphanumeric token as an FTS5 phrase with prefix matching.
        words = [word.strip('"\'()*:') for word in query.replace("\x00", " ").split()]
        tokens = [word.replace('"', '""') for word in words if any(c.isalnum() for c in word)]
        has_fts = bool(tokens)
        if has_fts:
            fts_expr = " AND ".join(f'"{token}"*' for token in tokens)
            join = "JOIN bookmarks_fts fts ON fts.page_id = b.page_id"
            where.append("bookmarks_fts MATCH ?")
            params.append(fts_expr)

        if review_state and review_state != "all":
            where.append("b.review_state = ?")
            params.append(review_state)
        if kind and kind != "all":
            where.append("b.kind = ?")
            params.append(kind)
        if bookmark_type and bookmark_type != "all":
            where.append("b.bookmark_type = ?")
            params.append(bookmark_type)
        if tag:
            where.append("LOWER(b.tags_json) LIKE ?")
            params.append(f'%"{tag.lower()}"%')
        if author:
            where.append("(LOWER(b.author) LIKE ? OR LOWER(b.author_handle) LIKE ?)")
            params.extend([f"%{author.lower()}%", f"%{author.lower()}%"])
        if year:
            where.append("COALESCE(b.posted_at, b.imported_at) LIKE ?")
            params.append(f"{year}%")
        if min_signal is not None:
            where.append("COALESCE(b.signal_score, 0) >= ?")
            params.append(min_signal)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""

        newest_first = "b.imported_at DESC, b.posted_at DESC, b.page_id DESC"
        order_map = {
            "imported_desc": newest_first,
            "posted_desc": "b.posted_at DESC, b.imported_at DESC, b.page_id DESC",
            "posted_asc": "b.posted_at ASC, b.imported_at ASC, b.page_id ASC",
            "signal_desc": "COALESCE(b.signal_score, 0) DESC, b.imported_at DESC, b.page_id DESC",
            "relevance": (
                "bm25(bookmarks_fts) ASC, COALESCE(b.signal_score, 0) DESC, b.page_id DESC"
                if has_fts else newest_first
            ),
        }
        order_sql = order_map.get(sort, newest_first)

        total = self.conn.execute(
            f"SELECT COUNT(*) AS c FROM bookmarks b {join} {where_sql}",
            params,
        ).fetchone()["c"]

        rows = self.conn.execute(
            f"SELECT b.* FROM bookmarks b {join} {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return [self._row_to_dict(r) for r in rows], total

    def get_stats(self) -> dict[str, Any]:
        total = self.conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
        blocks_fetched = self.conn.execute(
            "SELECT COUNT(*) FROM bookmarks WHERE blocks_fetched_at IS NOT NULL"
        ).fetchone()[0]
        enriched = self.conn.execute(
            "SELECT COUNT(*) FROM bookmarks WHERE enriched_at IS NOT NULL"
        ).fetchone()[0]
        unfurled = self.conn.execute(
            "SELECT COUNT(*) FROM bookmarks WHERE unfurled_at IS NOT NULL"
        ).fetchone()[0]

        by_state = {
            r["review_state"]: r["c"]
            for r in self.conn.execute(
                "SELECT review_state, COUNT(*) AS c FROM bookmarks GROUP BY review_state"
            ).fetchall()
        }
        by_kind = {
            (r["kind"] or "Unclassified"): r["c"]
            for r in self.conn.execute(
                "SELECT kind, COUNT(*) AS c FROM bookmarks GROUP BY kind ORDER BY c DESC"
            ).fetchall()
        }
        by_type = {
            r["bookmark_type"]: r["c"]
            for r in self.conn.execute(
                "SELECT bookmark_type, COUNT(*) AS c FROM bookmarks GROUP BY bookmark_type"
            ).fetchall()
        }
        by_year = {
            r["yr"]: r["c"]
            for r in self.conn.execute(
                "SELECT substr(COALESCE(posted_at, imported_at), 1, 4) AS yr, COUNT(*) AS c "
                "FROM bookmarks WHERE COALESCE(posted_at, imported_at) IS NOT NULL "
                "GROUP BY yr ORDER BY yr DESC"
            ).fetchall()
            if r["yr"]
        }
        top_authors = [
            {"author": r["author"], "count": r["c"]}
            for r in self.conn.execute(
                "SELECT author, COUNT(*) AS c FROM bookmarks WHERE author != '' "
                "GROUP BY author ORDER BY c DESC LIMIT 20"
            ).fetchall()
        ]

        tag_counts: dict[str, int] = {}
        for r in self.conn.execute("SELECT tags_json FROM bookmarks WHERE tags_json != '[]'").fetchall():
            for t in _loads(r["tags_json"], []):
                tag_counts[t] = tag_counts.get(t, 0) + 1
        top_tags = [
            {"tag": k, "count": v}
            for k, v in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:30]
        ]

        return {
            "total": total,
            "blocks_fetched": blocks_fetched,
            "unfurled": unfurled,
            "enriched": enriched,
            "by_state": by_state,
            "by_kind": by_kind,
            "by_type": by_type,
            "by_year": by_year,
            "top_authors": top_authors,
            "top_tags": top_tags,
            "last_sync_at": self.get_meta("last_sync_at"),
        }

    def get_daily_deck(self, deck_date: str) -> list[str] | None:
        row = self.conn.execute(
            "SELECT page_ids_json FROM daily_decks WHERE deck_date = ?",
            (deck_date,),
        ).fetchone()
        return _loads(row["page_ids_json"], []) if row else None

    def save_daily_deck(self, deck_date: str, page_ids: list[str]) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO daily_decks(deck_date, page_ids_json, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(deck_date) DO UPDATE SET page_ids_json=excluded.page_ids_json, "
                "created_at=excluded.created_at",
                (deck_date, _dumps(page_ids), utc_now()),
            )

    def record_digest(
        self,
        *,
        digest_date: str,
        day_theme: str,
        subject: str,
        page_ids: list[str],
        spotlight_page_id: str | None,
        html_path: str,
        md_path: str,
        status: str,
        recipient: str | None,
        idempotency_key: str | None,
        receipt_id: str | None = None,
    ) -> int:
        now = utc_now()
        sent_at = now if status == "sent" else None
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO digests(
                    digest_date, day_theme, subject, page_ids_json, spotlight_page_id,
                    html_path, md_path, status, recipient, idempotency_key,
                    sent_at, receipt_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    digest_date,
                    day_theme,
                    subject,
                    _dumps(page_ids),
                    spotlight_page_id,
                    html_path,
                    md_path,
                    status,
                    recipient,
                    idempotency_key,
                    sent_at,
                    receipt_id,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def list_digests(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM digests ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["page_ids"] = _loads(d.pop("page_ids_json"), [])
            out.append(d)
        return out
