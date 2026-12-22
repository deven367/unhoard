"""Lightweight stdlib ThreadingHTTPServer Readwise-style dashboard for unhoard."""

from __future__ import annotations

from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .config import AppConfig
from .curation import (
    generate_digest,
    get_or_create_daily_deck,
    is_pending_review,
    resolve_snooze_until,
)
from .db import REVIEW_STATES, BookmarkStore

LOG = logging.getLogger("unhoard.web")
STATIC_DIR = Path(__file__).parent / "static"


class _APIError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _parse_int(params: dict[str, list[str]], key: str, default: int, *, lo: int, hi: int) -> int:
    raw = (params.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise _APIError(400, f"Invalid integer for {key}") from exc
    if val < lo or val > hi:
        raise _APIError(400, f"{key} must be between {lo} and {hi}")
    return val


def _parse_bool(params: dict[str, list[str]], key: str, default: bool = False) -> bool:
    raw = (params.get(key) or [None])[0]
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_str(params: dict[str, list[str]], key: str, default: str = "") -> str:
    raw = (params.get(key) or [None])[0]
    return default if raw is None else raw


class UnhoardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], config: AppConfig) -> None:
        self.config = config
        self.store = BookmarkStore(config.db_path)
        self.db_lock = threading.RLock()
        super().__init__(server_address, _RequestHandler)

    def server_close(self) -> None:
        super().server_close()
        with self.db_lock:
            self.store.close()


class _RequestHandler(BaseHTTPRequestHandler):
    server: UnhoardHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        LOG.info("%s - %s", self.address_string(), format % args)

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        payload: bytes,
        *,
        cache_control: str = "no-cache",
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only:
            self.wfile.write(payload)

    def _send_json(self, status: int, data: Any, *, head_only: bool = False) -> None:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw, head_only=head_only)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise _APIError(413, "Request body too large")
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _APIError(400, "Invalid JSON body") from exc
        if not isinstance(obj, dict):
            raise _APIError(400, "Expected JSON object body")
        return obj

    def _handle(self, method: str, *, head_only: bool = False) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query, keep_blank_values=True)
        cfg = self.server.config
        store = self.server.store
        lock = self.server.db_lock

        try:
            if method == "GET":
                if path == "/":
                    html_bytes = (STATIC_DIR / "index.html").read_bytes()
                    self._send_bytes(200, "text/html; charset=utf-8", html_bytes, head_only=head_only)
                    return

                if path == "/favicon.svg":
                    svg_bytes = (STATIC_DIR / "favicon.svg").read_bytes()
                    self._send_bytes(
                        200,
                        "image/svg+xml; charset=utf-8",
                        svg_bytes,
                        cache_control="public, max-age=86400",
                        head_only=head_only,
                    )
                    return

                if path == "/favicon.ico":
                    self.send_response(302)
                    self.send_header("Location", "/favicon.svg")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                if path == "/openapi.json":
                    self._send_json(
                        200,
                        {
                            "openapi": "3.1.0",
                            "info": {"title": "unhoard Readwise Dashboard", "version": __version__},
                        },
                        head_only=head_only,
                    )
                    return

                if path == "/api/stats":
                    with lock:
                        stats = store.get_stats()
                    stats["long_video_minutes"] = cfg.long_video_minutes
                    self._send_json(200, stats, head_only=head_only)
                    return

                if path == "/api/daily":
                    size = _parse_int(params, "size", cfg.daily_deck_size, lo=1, hi=20)
                    reshuffle = _parse_bool(params, "reshuffle", False)
                    today = date.today()
                    with lock:
                        items = get_or_create_daily_deck(
                            store, deck_date=today, size=size, reshuffle=reshuffle
                        )
                    # A snooze that has come due is still pending on today's deck.
                    reviewed = sum(1 for b in items if not is_pending_review(b, today=today))
                    self._send_json(
                        200,
                        {
                            "date": today.isoformat(),
                            "size": size,
                            "total": len(items),
                            "reviewed": reviewed,
                            "items": items,
                        },
                    )
                    return

                if path == "/api/bookmarks":
                    q = _parse_str(params, "q")
                    review_state = _parse_str(params, "review_state", "all")
                    kind = _parse_str(params, "kind", "all")
                    tag = _parse_str(params, "tag")
                    author = _parse_str(params, "author")
                    year = _parse_str(params, "year")
                    bookmark_type = _parse_str(params, "bookmark_type", "all")
                    min_signal = _parse_int(params, "min_signal", 0, lo=0, hi=5)
                    sort = _parse_str(params, "sort", "imported_desc")
                    limit = _parse_int(params, "limit", 30, lo=1, hi=100)
                    offset = _parse_int(params, "offset", 0, lo=0, hi=100_000)
                    with lock:
                        items, total = store.search_bookmarks(
                            query=q,
                            review_state=review_state,
                            kind=kind,
                            tag=tag or None,
                            author=author or None,
                            year=year or None,
                            bookmark_type=bookmark_type,
                            min_signal=min_signal if min_signal > 0 else None,
                            sort="relevance" if q.strip() and sort == "imported_desc" else sort,
                            limit=limit,
                            offset=offset,
                        )
                    self._send_json(200, {"total": total, "items": items})
                    return

                if path == "/api/digests":
                    with lock:
                        digests = store.list_digests(limit=15)
                    self._send_json(200, {"digests": digests})
                    return

                parts = [unquote(p) for p in path.strip("/").split("/") if p]
                if len(parts) == 3 and parts[0] == "api" and parts[1] == "bookmarks":
                    page_id = parts[2]
                    with lock:
                        bm = store.get_bookmark(page_id)
                    if not bm:
                        raise _APIError(404, "Bookmark not found")
                    self._send_json(200, bm)
                    return

                if (
                    len(parts) == 5
                    and parts[0] == "api"
                    and parts[1] == "bookmarks"
                    and parts[3] == "video"
                    and parts[4] == "status"
                ):
                    page_id = parts[2]
                    with lock:
                        bm = store.get_bookmark(page_id)
                        if not bm:
                            raise _APIError(404, "Bookmark not found")
                        vmap = store.get_video_transcripts_for_page(page_id)
                    self._send_json(200, {"page_id": page_id, "video_transcripts": vmap})
                    return

                raise _APIError(404, "Not found")

            if method == "POST":
                if path == "/api/sync":
                    max_blocks = _parse_int(params, "max_blocks", 25, lo=1, hi=200)
                    from .notion_sync import NotionClient, sync_database

                    api_key, db_id = cfg.notion_credentials()
                    client = NotionClient(api_key, db_id)
                    try:
                        with lock:
                            report = sync_database(
                                client, store, full_blocks=False, max_block_fetches=max_blocks
                            )
                    finally:
                        client.close()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "rows_seen": report.rows_seen,
                            "rows_needing_blocks": report.rows_needing_blocks,
                            "blocks_fetched": report.blocks_fetched,
                            "block_errors": report.block_errors,
                        },
                    )
                    return

                if path == "/api/digest/preview":
                    body = self._read_json_body()
                    tdate = _parse_str(params, "target_date") or str(body.get("target_date") or "")
                    d = date.fromisoformat(tdate) if tdate else date.today()
                    with lock:
                        res = generate_digest(cfg, store, target_date=d, send=False)
                    html_text = Path(res["html_path"]).read_text(encoding="utf-8")
                    self._send_json(200, {**res, "html": html_text})
                    return

                parts = [unquote(p) for p in path.strip("/").split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "bookmarks" and parts[3] == "triage":
                    page_id = parts[2]
                    body = self._read_json_body()
                    new_state = str(body.get("state") or "")
                    if new_state not in REVIEW_STATES:
                        raise _APIError(400, f"Invalid state: {new_state}")
                    sync_to_notion = bool(body.get("sync_to_notion", True))
                    snooze_until: str | None = None
                    if "snooze_until" in body:
                        # Absolute end date (used by Undo to restore a prior snooze
                        # exactly, including expired ones); null = open-ended snooze.
                        raw_until = body["snooze_until"]
                        if raw_until is not None:
                            if new_state != "snoozed":
                                raise _APIError(400, "snooze_until is only valid with state 'snoozed'")
                            try:
                                snooze_until = date.fromisoformat(str(raw_until)).isoformat()
                            except ValueError as exc:
                                raise _APIError(400, "snooze_until must be an ISO date (YYYY-MM-DD)") from exc
                    elif new_state == "snoozed":
                        try:
                            snooze_until = resolve_snooze_until(body.get("snooze_days", 14))
                        except ValueError as exc:
                            raise _APIError(400, str(exc)) from exc

                    with lock:
                        existing = store.get_bookmark(page_id)
                    if not existing:
                        raise _APIError(404, "Bookmark not found")
                    previous = {
                        "review_state": existing["review_state"],
                        "snooze_until": existing["snooze_until"],
                    }

                    notion_synced = False
                    notion_done_val: str | None = None
                    notion_error: str | None = None

                    if sync_to_notion and (new_state == "done" or existing["review_state"] == "done"):
                        try:
                            from .notion_sync import NotionClient

                            api_key, db_id = cfg.notion_credentials()
                            client = NotionClient(api_key, db_id)
                            try:
                                is_done = new_state == "done"
                                client.update_done_reading(page_id, is_done)
                                notion_done_val = "Done" if is_done else "Pending"
                                notion_synced = True
                            finally:
                                client.close()
                        except Exception as exc:  # noqa: BLE001
                            # Undo must stay retryable if the original action reached Notion.
                            if body.get("require_notion_sync") and not notion_synced:
                                raise _APIError(502, "Could not reverse the Notion update") from exc
                            notion_error = str(exc)

                    with lock:
                        updated = store.update_review_state(
                            page_id,
                            new_state,
                            snooze_until=snooze_until,
                            notion_done_reading=notion_done_val,
                        )
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "notion_synced": notion_synced,
                            "notion_error": notion_error,
                            "previous": previous,
                            "bookmark": updated,
                        },
                    )
                    return

                if len(parts) == 4 and parts[0] == "api" and parts[1] == "bookmarks" and parts[3] == "note":
                    page_id = parts[2]
                    body = self._read_json_body()
                    note = str(body.get("note", ""))
                    with lock:
                        updated = store.update_note(page_id, note)
                    if not updated:
                        raise _APIError(404, "Bookmark not found")
                    self._send_json(200, {"ok": True, "bookmark": updated})
                    return

                if (
                    len(parts) == 5
                    and parts[0] == "api"
                    and parts[1] == "bookmarks"
                    and parts[3] == "video"
                    and parts[4] == "transcribe"
                ):
                    page_id = parts[2]
                    body = self._read_json_body()
                    video_url = str(body.get("video_url") or "").strip()
                    if not video_url:
                        raise _APIError(400, "Missing video_url")
                    dur_raw = body.get("duration_seconds")
                    duration_seconds = float(dur_raw) if dur_raw is not None else None
                    force = bool(body.get("force", False))

                    from .video_summary import start_transcription_job

                    with lock:
                        bm = store.get_bookmark(page_id)
                        if not bm:
                            raise _APIError(404, "Bookmark not found")
                        record = start_transcription_job(
                            cfg,
                            store,
                            page_id=page_id,
                            video_url=video_url,
                            duration_seconds=duration_seconds,
                            force=force,
                        )
                    self._send_json(200, {"ok": True, "transcript": record})
                    return

                raise _APIError(404, "Not found")

            raise _APIError(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")
        except _APIError as exc:
            self._send_json(exc.status, {"detail": exc.detail})
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Unhandled error on %s %s", method, path)
            self._send_json(500, {"detail": str(exc)})

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("GET", head_only=True)

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")


def create_server(
    config: AppConfig | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> UnhoardHTTPServer:
    cfg = config or AppConfig.load()
    return UnhoardHTTPServer((host, port), cfg)


def run_server(
    config: AppConfig | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> None:
    server = create_server(config, host=host, port=port)
    LOG.info("unhoard v%s listening on http://%s:%d", __version__, host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
