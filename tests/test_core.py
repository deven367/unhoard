"""Unit & HTTP API tests for unhoard."""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import tomllib
import urllib.error
from urllib.parse import urlencode
import urllib.request

import pytest
import yaml

from unhoard.config import AppConfig
from unhoard.curation import generate_digest, get_or_create_daily_deck
from unhoard.db import BookmarkStore
from unhoard.notion_sync import parse_notion_row, simplify_block_tree
from unhoard.web import create_server


def test_pages_workflow_and_sdist_exclude():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/pages.yml").read_text(encoding="utf-8"))
    assert any(
        step.get("uses", "").startswith("actions/deploy-pages@")
        for job in workflow["jobs"].values()
        for step in job["steps"]
    )

    with (root / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)
    assert "site" in project["tool"]["hatch"]["build"]["targets"]["sdist"]["exclude"]


def _sample_blocks():
    return [
        {
            "type": "callout",
            "callout": {
                "rich_text": [
                    {"plain_text": "AK @_akhaliq \nThinking Inertia paper: ", "href": None},
                    {"plain_text": "huggingface.co/papers/2610.11765", "href": "https://huggingface.co/papers/2610.11765"},
                ]
            },
            "_children": [
                {
                    "type": "callout",
                    "callout": {
                        "rich_text": [
                            {"plain_text": "Quote author @q \nCode: ", "href": None},
                            {"plain_text": "github.com/org/inertia", "href": "https://github.com/org/inertia"},
                        ]
                    },
                    "_children": [
                        {"type": "image", "image": {"external": {"url": "https://media.tweetsmash.com/img.png"}}, "_children": []}
                    ],
                }
            ],
        }
    ]


def _http_req(base: str, path: str, *, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "application/json" in ctype else raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw)


def test_simplify_block_tree_extracts_nested_urls_and_media():
    structured, plain, handle, urls, media = simplify_block_tree(_sample_blocks())
    assert len(structured) == 1
    assert handle == "@_akhaliq"
    assert "Thinking Inertia" in plain
    assert "Quote author" in plain
    assert urls == [
        "https://huggingface.co/papers/2610.11765",
        "https://github.com/org/inertia",
    ]
    assert media == [{"type": "image", "url": "https://media.tweetsmash.com/img.png"}]


def test_store_fts_daily_deck_digest_and_stdlib_http_server(tmp_path: Path):
    db_path = tmp_path / "bookmarks.sqlite3"
    store = BookmarkStore(db_path)

    for i in range(10):
        pid = f"page-{i:02d}"
        store.upsert_notion_row(
            {
                "page_id": pid,
                "author": f"Author {i}",
                "author_handle": f"@author{i}",
                "tweet_title": f"Raw title {i}",
                "tweet_url": f"https://twitter.com/author{i}/status/{1000 + i}",
                "notion_url": f"https://notion.so/{pid}",
                "bookmark_type": "Thread" if i % 2 == 0 else "Tweet",
                "posted_at": f"2024-05-0{(i % 9) + 1}T12:00:00Z" if i >= 4 else f"2026-10-1{i}T12:00:00Z",
                "imported_at": f"2024-06-0{(i % 9) + 1}T12:00:00Z" if i >= 4 else f"2026-10-2{i}T12:00:00Z",
                "notion_created_at": "2026-10-20T00:00:00Z",
                "notion_last_edited_at": "2026-10-20T00:00:00Z",
                "notion_done_reading": "Pending",
                "notion_tags": [],
            }
        )
        store.save_page_blocks(
            pid,
            raw_blocks=[{"type": "callout", "text": f"Full thread text about interpretability and cuda kernels {i}", "links": [], "children": []}],
            plain_text=f"Full thread text about interpretability and cuda kernels {i}",
            author_handle=f"@author{i}",
            external_urls=[f"https://arxiv.org/abs/2610.000{i:02d}"],
            media=[],
        )
        store.save_enrichment(
            pid,
            clean_title=f"Interpretability & Kernel Paper #{i}",
            tldr=f"Concrete takeaway about sparse features and fast CUDA kernels for item {i}.",
            key_takeaways=[f"Finding A-{i}", f"Finding B-{i}"],
            kind="Paper" if i % 2 == 0 else "Repo",
            effort="Deep Read" if i % 3 == 0 else "Quick",
            signal_score=5 if i % 2 == 0 else 4,
            tags=["interpretability", "cuda-kernels"],
            model="codex:gpt-6.2-sol",
        )

    # FTS5 search works
    hits, total = store.search_bookmarks(query="interpretability")
    assert total == 10
    assert len(hits) == 10

    # Daily deck is deterministic for a date and capped
    deck = get_or_create_daily_deck(store, deck_date=date(2026, 12, 4), size=5)
    assert len(deck) == 5
    deck_again = get_or_create_daily_deck(store, deck_date=date(2026, 12, 4), size=5)
    assert [b["page_id"] for b in deck] == [b["page_id"] for b in deck_again]

    # Dry-run Fri digest produces valid HTML + MD files
    cfg = AppConfig(
        notion_env=tmp_path / "notion.env",
        state_dir=tmp_path,
        openmail_env=tmp_path / "openmail.env",
        recipient_email="user@example.edu",
        dashboard_url="http://127.0.0.1:8765",
    )
    digest = generate_digest(cfg, store, target_date=date(2026, 12, 4), send=False)
    assert digest["status"] == "preview"
    assert digest["day_theme"] == "Friday Warmup"
    assert Path(digest["html_path"]).exists()
    assert "Interpretability" in Path(digest["html_path"]).read_text(encoding="utf-8")

    # Video transcript persistence + FTS indexing
    vurl = "https://video.twimg.com/example-talk.mp4"
    store.upsert_video_transcript(
        video_url=vurl,
        page_id="page-00",
        status="done",
        duration_seconds=3300.0,
        transcript="[00:00] Quantum error correction and cognitive atrophy.",
        summary="Talk on preventing skill atrophy while using AI assistants.",
        key_points=["Stay hands-on on core derivations."],
        chapters=[{"timestamp": "00:00", "seconds": 0, "title": "Intro", "takeaway": "Opening thesis"}],
        whisper_model="faster-whisper:base.en",
        summary_model="codex:gpt-6.2-sol",
    )
    hits_vid, _ = store.search_bookmarks(query="cognitive atrophy")
    assert any(h["page_id"] == "page-00" for h in hits_vid)
    store.close()

    # Real stdlib ThreadingHTTPServer endpoints work end-to-end
    srv = create_server(cfg, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        st, html = _http_req(base, "/")
        assert st == 200 and "<title>unhoard" in html and 'href="/favicon.svg"' in html

        st, svg = _http_req(base, "/favicon.svg")
        assert st == 200 and "<svg" in svg and "#2563eb" in svg

        st, openapi = _http_req(base, "/openapi.json")
        assert st == 200 and openapi["info"]["version"]

        st, stats = _http_req(base, "/api/stats")
        assert st == 200 and stats["total"] == 10 and stats["long_video_minutes"] == 30

        st, daily = _http_req(base, "/api/daily")
        assert st == 200 and len(daily["items"]) == 5

        st, search = _http_req(base, "/api/bookmarks?q=interpretability&limit=5")
        assert st == 200 and search["total"] == 10 and len(search["items"]) == 5

        st, bm = _http_req(base, "/api/bookmarks/page-00")
        assert st == 200 and bm["page_id"] == "page-00"

        st, tr = _http_req(
            base,
            "/api/bookmarks/page-00/triage",
            method="POST",
            body={"state": "deep_read", "sync_to_notion": False},
        )
        assert st == 200 and tr["bookmark"]["review_state"] == "deep_read"

        st, note = _http_req(
            base,
            "/api/bookmarks/page-00/note",
            method="POST",
            body={"note": "Great read"},
        )
        assert st == 200 and note["bookmark"]["user_note"] == "Great read"

        st, vstat = _http_req(base, "/api/bookmarks/page-00/video/status")
        assert st == 200 and vstat["video_transcripts"][vurl]["status"] == "done"

        st, prev = _http_req(base, "/api/digest/preview", method="POST", body={"target_date": "2026-12-04"})
        assert st == 200 and "html" in prev

        st, missing = _http_req(base, "/api/bookmarks/does-not-exist")
        assert st == 404 and "detail" in missing
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_parse_notion_row_handles_empty_optional_fields():
    raw = {
        "id": "abc-123",
        "url": "https://notion.so/abc123",
        "created_time": "2026-10-01T00:00:00Z",
        "last_edited_time": "2026-10-01T00:00:00Z",
        "properties": {
            "Tweet": {"type": "title", "title": [{"plain_text": "Hello"}]},
            "Author": {"type": "rich_text", "rich_text": [{"plain_text": "Alice"}]},
            "Tweet Link": {"type": "url", "url": "https://twitter.com/alice/status/42"},
            "Type": {"type": "select", "select": {"name": "Thread"}},
            "Done Reading?": {"type": "select", "select": None},
            "Tags": {"type": "multi_select", "multi_select": []},
        },
    }
    parsed = parse_notion_row(raw)
    assert parsed["author_handle"] == "@alice"
    assert parsed["bookmark_type"] == "Thread"
    assert parsed["notion_done_reading"] is None


@pytest.fixture
def tied_bookmarks(tmp_path):
    cfg = AppConfig(notion_env=tmp_path / "notion.env", state_dir=tmp_path)
    store = BookmarkStore(cfg.db_path)
    try:
        for page_id in ("page-c", "page-e", "page-a", "page-d", "page-b"):
            title = 'Bookmark model"v2' if page_id == "page-a" else "Bookmark model v3"
            store.upsert_notion_row({
                "page_id": page_id,
                "posted_at": "2025-01-01T00:00:00Z",
                "imported_at": "2025-01-02T00:00:00Z",
                "tweet_title": title,
            })
            store.save_enrichment(
                page_id, clean_title=title, tldr="", key_takeaways=[], kind="Note",
                effort="Quick", signal_score=3, tags=[], model="test",
            )
        yield cfg, store
    finally:
        store.close()


def test_search_handles_fts_syntax_and_embedded_quotes(tied_bookmarks):
    cfg, store = tied_bookmarks
    default_items, _ = store.search_bookmarks()
    default_ids = [item["page_id"] for item in default_items]
    punctuation = ("*", '"', "()", ":::", "* () :::", "-", "---", "\x00")
    cases = (
        [(query, default_ids) for query in punctuation]
        + [
            ('model"v2', ["page-a"]),
            ("Bookmark - v2", ["page-a"]),
            ("model\x00v2", ["page-a"]),
        ]
    )

    srv = create_server(cfg, host="127.0.0.1", port=0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        for query, expected_ids in cases:
            for sort in ("imported_desc", "relevance"):
                items, total = store.search_bookmarks(query=query, sort=sort)
                assert total == len(expected_ids)
                assert [item["page_id"] for item in items] == expected_ids

                params = {"q": query}
                if sort == "relevance":
                    params["sort"] = sort
                status, payload = _http_req(base, f"/api/bookmarks?{urlencode(params)}")
                assert status == 200, (query, sort, payload)
                assert payload["total"] == len(expected_ids)
                assert [item["page_id"] for item in payload["items"]] == expected_ids
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("sort,query,ascending", [
    ("imported_desc", "", False),
    ("posted_desc", "", False),
    ("posted_asc", "", True),
    ("signal_desc", "", False),
    ("relevance", "bookmark", False),
    ("relevance", ":::()", False),
])
def test_search_paginates_tied_rows_in_page_id_order(tied_bookmarks, sort, query, ascending):
    _, store = tied_bookmarks
    seen = []
    for offset in (0, 2, 4, 6):
        items, total = store.search_bookmarks(query=query, sort=sort, limit=2, offset=offset)
        assert total == 5
        seen.extend(item["page_id"] for item in items)
    expected = ["page-a", "page-b", "page-c", "page-d", "page-e"]
    assert seen == (expected if ascending else expected[::-1])


def test_explore_search_markup_and_request_guards():
    path = Path(__file__).resolve().parents[1] / "src/unhoard/static/index.html"
    script, = re.findall(r"<script>(.*?)</script>", path.read_text(encoding="utf-8"), re.DOTALL)
    for marker in (
        'id="explore-results"',
        'id="f-q-clear"',
        'aria-label="Search bookmarks"',
        "new AbortController()",
        "compositionstart",
        "compositionend",
        "button, a, summary, video",
    ):
        assert marker in script

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available for inline JS syntax check")
    subprocess.run([node, "--check", "-"], input=script, text=True, check=True)


def test_serve_imports_stay_lightweight():
    """Importing cli + web must not eagerly load mcp, httpx, fastapi, uvicorn, or faster_whisper."""
    code = (
        "import sys, unhoard.cli, unhoard.web; "
        "heavy = [m for m in ('mcp', 'httpx', 'fastapi', 'uvicorn', 'faster_whisper', 'pydantic') if m in sys.modules]; "
        "assert not heavy, f'Unexpected heavy imports: {heavy}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_mcp_server_registers_expected_tools():
    from unhoard.mcp_server import mcp

    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert {
        "search_bookmarks",
        "get_bookmark",
        "get_daily_review",
        "list_deep_reads",
        "mark_bookmark",
        "get_vault_stats",
        "sync_notion",
        "transcribe_long_video",
    } <= names


def test_resolve_snooze_until_presets_and_validation():
    from unhoard.curation import resolve_snooze_until

    fri, sat, sun = date(2026, 12, 18), date(2026, 12, 19), date(2026, 12, 20)
    assert resolve_snooze_until("next_weekend", today=fri) == "2026-12-19"
    # Strictly after today: on Saturday the next weekend is a week away.
    assert resolve_snooze_until("next_weekend", today=sat) == "2026-12-26"
    assert resolve_snooze_until("next_weekend", today=sun) == "2026-12-26"
    assert resolve_snooze_until(14, today=fri) == "2027-01-01"
    assert resolve_snooze_until("3", today=fri) == "2026-12-21"
    for bad in (0, -1, 3651, "soon", None, True, 1.5):
        with pytest.raises(ValueError):
            resolve_snooze_until(bad, today=fri)


def _seed_ready_bookmarks(store: BookmarkStore, n: int) -> None:
    for i in range(n):
        pid = f"bm-{i}"
        store.upsert_notion_row({
            "page_id": pid,
            "author": f"Author {i}",
            "imported_at": f"2026-11-{i + 1:02d}T00:00:00Z",
            "notion_done_reading": "Pending",
        })
        store.save_page_blocks(
            pid, raw_blocks=[], plain_text=f"text {i}", author_handle=None, external_urls=[], media=[]
        )


def test_due_snooze_bypasses_surfacing_cooldown(tmp_path: Path):
    from unhoard.curation import build_daily_deck_ids, is_pending_review

    store = BookmarkStore(tmp_path / "db.sqlite3")
    try:
        _seed_ready_bookmarks(store, 8)
        today = date.today()
        # All recently surfaced → every unread card is on cooldown.
        store.mark_surfaced([f"bm-{i}" for i in range(8)])
        store.update_review_state("bm-1", "snoozed", snooze_until=today.isoformat())
        store.update_review_state("bm-2", "snoozed", snooze_until=None)
        store.update_review_state("bm-3", "snoozed", snooze_until="2999-01-01")

        from unhoard.curation import _eligible_unread

        eligible = {b["page_id"] for b in _eligible_unread(store, exclude_surfaced_days=14)}
        assert eligible == {"bm-1", "bm-2"}  # due snoozes only; future snooze + cooled unread excluded

        assert is_pending_review(store.get_bookmark("bm-1"), today=today)
        assert is_pending_review(store.get_bookmark("bm-2"), today=today)
        assert not is_pending_review(store.get_bookmark("bm-3"), today=today)
        assert is_pending_review(store.get_bookmark("bm-0"), today=today)
        ids = build_daily_deck_ids(store, deck_date=today, size=2)
        assert set(ids) == {"bm-1", "bm-2"}
    finally:
        store.close()


def test_daily_size_pending_snooze_and_triage_undo_api(tmp_path: Path, monkeypatch):
    cfg = AppConfig(notion_env=tmp_path / "notion.env", state_dir=tmp_path, daily_deck_size=3)
    store = BookmarkStore(cfg.db_path)
    _seed_ready_bookmarks(store, 6)
    store.close()

    # Any attempt to talk to Notion must fail loudly in tests.
    import unhoard.notion_sync as ns

    notion_calls: list[tuple[str, bool]] = []

    class FakeNotion:
        def __init__(self, *a, **k):
            pass

        def update_done_reading(self, page_id, done):
            notion_calls.append((page_id, done))

        def close(self):
            pass

    monkeypatch.setattr(ns, "NotionClient", FakeNotion)
    monkeypatch.setattr(AppConfig, "notion_credentials", lambda self: ("k", "db"))

    srv = create_server(cfg, host="127.0.0.1", port=0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        st, daily = _http_req(base, "/api/daily")
        assert st == 200
        assert daily["size"] == 3 and daily["total"] == 3 and daily["reviewed"] == 0
        assert daily["date"] == date.today().isoformat()
        assert all("snooze_until" in b for b in daily["items"])
        pid = daily["items"][0]["page_id"]
        url = f"/api/bookmarks/{pid}/triage"

        # Snooze to next weekend; response carries the prior state for Undo.
        st, tr = _http_req(base, url, method="POST", body={"state": "snoozed", "snooze_days": "next_weekend", "sync_to_notion": False})
        assert st == 200
        assert tr["previous"] == {"review_state": "unread", "snooze_until": None}
        until = date.fromisoformat(tr["bookmark"]["snooze_until"])
        assert until.weekday() == 5 and 1 <= (until - date.today()).days <= 7
        st, daily = _http_req(base, "/api/daily")
        assert daily["reviewed"] == 1

        # Expired snooze (absolute date) counts as pending again on the deck.
        st, tr = _http_req(base, url, method="POST", body={"state": "snoozed", "snooze_until": "2000-01-01", "sync_to_notion": False})
        assert st == 200 and tr["bookmark"]["snooze_until"] == "2000-01-01"
        assert tr["previous"]["snooze_until"] == until.isoformat()
        st, daily = _http_req(base, "/api/daily")
        assert daily["reviewed"] == 0

        # Mark done (Notion → Done), then Undo restores the expired snooze exactly (Notion → Pending).
        st, tr = _http_req(base, url, method="POST", body={"state": "done"})
        assert st == 200 and tr["notion_synced"] is True
        prev = tr["previous"]
        # Keep the local change intact if reversing a synced action fails.
        with monkeypatch.context() as fail:
            def offline(*args):
                raise RuntimeError("offline")

            fail.setattr(FakeNotion, "update_done_reading", offline)
            st, _ = _http_req(base, url, method="POST", body={
                "state": prev["review_state"], "snooze_until": prev["snooze_until"],
                "require_notion_sync": True,
            })
            assert st == 502
            assert _http_req(base, f"/api/bookmarks/{pid}")[1]["review_state"] == "done"
        assert prev == {"review_state": "snoozed", "snooze_until": "2000-01-01"}
        st, tr = _http_req(base, url, method="POST", body={"state": prev["review_state"], "snooze_until": prev["snooze_until"]})
        assert st == 200
        assert tr["bookmark"]["review_state"] == "snoozed" and tr["bookmark"]["snooze_until"] == "2000-01-01"
        assert tr["bookmark"]["notion_done_reading"] == "Pending"
        assert notion_calls == [(pid, True), (pid, False)]

        # Undo to an open-ended (legacy) snooze, and a plain unread Undo with null snooze_until.
        st, tr = _http_req(base, url, method="POST", body={"state": "snoozed", "snooze_until": None, "sync_to_notion": False})
        assert st == 200 and tr["bookmark"]["snooze_until"] is None
        st, tr = _http_req(base, url, method="POST", body={"state": "unread", "snooze_until": None, "sync_to_notion": False})
        assert st == 200 and tr["bookmark"]["review_state"] == "unread" and tr["bookmark"]["snooze_until"] is None
        assert len(notion_calls) == 2  # non-done transitions never touch Notion

        # Validation → 400, no state change.
        for body in (
            {"state": "snoozed", "snooze_days": 0},
            {"state": "snoozed", "snooze_days": "someday"},
            {"state": "snoozed", "snooze_until": "not-a-date"},
            {"state": "done", "snooze_until": "2030-01-01"},
        ):
            st, err = _http_req(base, url, method="POST", body={**body, "sync_to_notion": False})
            assert st == 400 and "detail" in err, body
        st, bm = _http_req(base, f"/api/bookmarks/{pid}")
        assert bm["review_state"] == "unread"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_dashboard_review_flow(tmp_path: Path, monkeypatch):
    """Run with uv run --with playwright pytest -k dashboard_review_flow and system Chromium."""
    pw = pytest.importorskip("playwright.sync_api")
    chromium = shutil.which("chromium") or shutil.which("google-chrome")
    if not chromium:
        pytest.skip("No system Chromium")

    cfg = AppConfig(notion_env=tmp_path / "notion.env", state_dir=tmp_path)
    store = BookmarkStore(cfg.db_path)
    _seed_ready_bookmarks(store, 10)
    store.save_daily_deck(date.today().isoformat(), [f"bm-{i}" for i in range(5)])
    store.close()
    # No credentials or requests to external services, even on a configured workstation.
    monkeypatch.setattr(AppConfig, "notion_credentials", lambda self: pytest.fail("Unexpected write"))
    srv = create_server(cfg, host="127.0.0.1", port=0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with pw.sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=chromium)
            page = browser.new_page()
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base)

            def selected(i):
                pw.expect(page.locator(".card.selected")).to_have_attribute("data-id", f"bm-{i}")

            selected(0)
            page.focus('[data-id="bm-1"] .deep-btn')
            selected(1)
            page.keyboard.press("x")
            selected(2)
            page.keyboard.press("u")
            selected(1)
            page.keyboard.press("k")
            selected(0)
            page.click('[data-id="bm-2"] [data-act="archived"]')
            selected(3)
            page.reload()
            selected(3)
            page.keyboard.press("z")
            page.click('[data-days="1"]')
            selected(4)
            page.click("#toast button")
            selected(3)
            page.set_viewport_size({"width": 360, "height": 740})
            assert page.locator(".triage-btns:visible").count() == 1
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            for i in (4, 0, 1):
                page.click(".selected .deep-btn")
                selected(i)
            page.keyboard.press("x")
            pw.expect(page.locator("#btn-reshuffle")).to_be_visible()
            page.keyboard.press("u")
            selected(1)
            page.keyboard.press("x")
            page.click("#btn-reshuffle")
            pw.expect(page.locator(".card")).to_have_count(5)
            page.select_option("#mobile-nav", "explore")
            pw.expect(page.locator(".library-row")).to_have_count(10)
            page.fill("#f-q", "text 7")
            pw.expect(page.locator(".library-row")).to_have_count(1)
            pw.expect(page.locator("#f-q")).to_be_focused()
            page.click(".row-open")
            pw.expect(page.locator(".thread-reader")).to_be_visible()
            pw.expect(page.locator(".selected")).to_be_focused()
            assert not errors
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
