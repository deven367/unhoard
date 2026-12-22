"""Readwise-style Daily Deck curation, Fri-Sat-Sun Push Digest generation, and OpenMail delivery."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import html
import json
import logging
from pathlib import Path
import random
import subprocess
from typing import Any
from urllib.parse import urlparse

from .config import AppConfig
from .db import BookmarkStore

LOG = logging.getLogger("unhoard.curation")

WEEKEND_THEMES = {
    4: ("Friday Warmup", "Fresh saves & quick high-signal hits to kick off the weekend"),
    5: ("Saturday Deep Dive", "Papers, repos, and dense technical threads from your vault"),
    6: ("Sunday Vault Gems", "Forgotten classics resurfaced from 2023-2026 + a weekend read"),
}
DEFAULT_THEME = ("Bookmark Brief", "Curated picks from your Notion bookmark vault")


def _today_str(target_date: date | None = None) -> str:
    return (target_date or date.today()).isoformat()


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


SNOOZE_NEXT_WEEKEND = "next_weekend"
MAX_SNOOZE_DAYS = 3650


def resolve_snooze_until(snooze_days: Any, *, today: date | None = None) -> str:
    """Return the ISO date a snooze ends.

    ``snooze_days`` is a positive day count or ``"next_weekend"`` (the next
    Saturday strictly after ``today``). Raises ValueError for anything else.
    """
    base = today or date.today()
    if snooze_days == SNOOZE_NEXT_WEEKEND:
        days = (5 - base.weekday()) % 7 or 7
    else:
        if isinstance(snooze_days, bool) or not isinstance(snooze_days, (int, str)):
            raise ValueError(f"Invalid snooze_days: {snooze_days!r}")
        days = int(snooze_days)
        if not 1 <= days <= MAX_SNOOZE_DAYS:
            raise ValueError(f"snooze_days must be between 1 and {MAX_SNOOZE_DAYS}")
    return (base + timedelta(days=days)).isoformat()


def is_snooze_due(bm: dict[str, Any], *, today: date | None = None) -> bool:
    """True when a snoozed bookmark's snooze has ended (or never had an end date)."""
    if bm.get("review_state") != "snoozed":
        return False
    until = bm.get("snooze_until")
    return not until or until <= _today_str(today)


def is_pending_review(bm: dict[str, Any], *, today: date | None = None) -> bool:
    """True when a deck card still needs triage: unread, or a snooze that has come due."""
    return bm.get("review_state") == "unread" or is_snooze_due(bm, today=today)


def _eligible_unread(
    store: BookmarkStore,
    *,
    exclude_surfaced_days: int = 14,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Return bookmarks eligible for resurfacing (unread, or snoozed past snooze_until).

    The surfacing cooldown only applies to unread rows: a snooze that has come due
    is always eligible, otherwise snoozing a deck card for < 14 days would hide it
    until the cooldown also expired.
    """
    today_s = _today_str(today)
    cutoff = datetime.now(timezone.utc) - timedelta(days=exclude_surfaced_days)
    rows = store.conn.execute(
        """
        SELECT * FROM bookmarks
        WHERE blocks_fetched_at IS NOT NULL
          AND (
            review_state = 'unread'
            OR (review_state = 'snoozed' AND (snooze_until IS NULL OR snooze_until <= ?))
          )
        ORDER BY imported_at DESC
        """,
        (today_s,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = store._row_to_dict(r)
        last_s = _parse_dt(d.get("last_surfaced_at"))
        if d["review_state"] == "unread" and last_s and last_s > cutoff:
            continue
        out.append(d)
    return out


def _diverse_pick(
    candidates: list[dict[str, Any]],
    count: int,
    chosen_ids: set[str],
    chosen_authors: set[str],
    rng: random.Random,
) -> list[dict[str, Any]]:
    picked: list[dict[str, Any]] = []
    # Prefer authors not already in the set
    for pass_num in (0, 1):
        pool = [
            c
            for c in candidates
            if c["page_id"] not in chosen_ids
            and (pass_num == 1 or c["author"].lower() not in chosen_authors)
        ]
        if not pool:
            continue
        # Sample from top slice to keep quality high while staying varied
        top_slice = pool[: max(count * 4, 12)]
        rng.shuffle(top_slice)
        for item in top_slice:
            if len(picked) >= count:
                break
            if item["page_id"] in chosen_ids:
                continue
            if pass_num == 0 and item["author"].lower() in chosen_authors:
                continue
            picked.append(item)
            chosen_ids.add(item["page_id"])
            if item["author"]:
                chosen_authors.add(item["author"].lower())
        if len(picked) >= count:
            break
    return picked


def build_daily_deck_ids(
    store: BookmarkStore,
    *,
    deck_date: date | None = None,
    size: int = 5,
    salt: int = 0,
) -> list[str]:
    target = deck_date or date.today()
    rng = random.Random(f"{target.isoformat()}:{salt}")
    pool = _eligible_unread(store, exclude_surfaced_days=14, today=target)
    if len(pool) < size:
        # Relax cooldown if vault is nearly cleared
        pool = _eligible_unread(store, exclude_surfaced_days=0, today=target)
    if not pool:
        return []

    chosen_ids: set[str] = set()
    chosen_authors: set[str] = set()
    selected: list[dict[str, Any]] = []

    # Bucket 1: Fresh (2 items from most recent ~30 imports, favoring signal >= 3)
    fresh_pool = sorted(
        pool[:40],
        key=lambda x: (
            -(x.get("signal_score") or 3),
            x.get("times_surfaced") or 0,
        ),
    )
    n_fresh = min(2, max(1, size // 2))
    selected.extend(_diverse_pick(fresh_pool, n_fresh, chosen_ids, chosen_authors, rng))

    # Bucket 2: Vault Gems (2 high-signal older papers/repos/threads)
    older = pool[40:] if len(pool) > 50 else pool
    vault_pool = sorted(
        older,
        key=lambda x: (
            -(x.get("signal_score") or (4 if x["bookmark_type"] == "Thread" else 3)),
            x.get("times_surfaced") or 0,
            0 if x.get("kind") in ("Paper", "Repo", "Thread") else 1,
        ),
    )
    n_vault = min(2, size - len(selected))
    selected.extend(_diverse_pick(vault_pool, n_vault, chosen_ids, chosen_authors, rng))

    # Bucket 3: Wildcard / Quick Hit (remaining slots)
    remaining = size - len(selected)
    if remaining > 0:
        quick_pool = sorted(
            pool,
            key=lambda x: (
                0 if x.get("effort") == "Quick" else 1,
                -(x.get("signal_score") or 3),
                x.get("times_surfaced") or 0,
            ),
        )
        selected.extend(_diverse_pick(quick_pool, remaining, chosen_ids, chosen_authors, rng))

    return [x["page_id"] for x in selected]


def get_or_create_daily_deck(
    store: BookmarkStore,
    *,
    deck_date: date | None = None,
    size: int = 5,
    reshuffle: bool = False,
) -> list[dict[str, Any]]:
    dstr = _today_str(deck_date)
    if not reshuffle:
        existing = store.get_daily_deck(dstr)
        if existing:
            return store.get_bookmarks_by_ids(existing)
    salt = int(datetime.now(timezone.utc).timestamp()) if reshuffle else 0
    page_ids = build_daily_deck_ids(store, deck_date=deck_date, size=size, salt=salt)
    if page_ids:
        store.save_daily_deck(dstr, page_ids)
        store.mark_surfaced(page_ids)
    return store.get_bookmarks_by_ids(page_ids)


def _primary_link(bm: dict[str, Any]) -> tuple[str, str]:
    """Return (label, url) preferring extracted paper/repo/article over raw tweet URL."""
    urls = bm.get("external_urls") or []
    unfurled = bm.get("unfurled") or {}
    for u in urls:
        host = (urlparse(u).hostname or "").lower()
        meta = unfurled.get(u) or {}
        if "arxiv.org" in host or "huggingface.co/papers" in u or "alphaxiv.org" in host:
            return ("Read Paper", u)
        if "github.com" in host:
            stars = meta.get("stars")
            lbl = f"GitHub ({stars:,}★)" if isinstance(stars, int) and stars > 0 else "View Repo"
            return (lbl, u)
    if urls:
        host = (urlparse(urls[0]).hostname or "link").removeprefix("www.")
        return (f"Open {host}", urls[0])
    return ("Open Tweet", bm.get("tweet_url") or bm.get("notion_url") or "#")


def select_digest_bookmarks(
    store: BookmarkStore,
    *,
    target_date: date | None = None,
    count: int = 4,
) -> tuple[str, str, list[dict[str, Any]], dict[str, Any] | None]:
    """Select curated picks + 1 Deep Read Spotlight tuned for Fri / Sat / Sun."""
    d = target_date or date.today()
    day_title, day_subtitle = WEEKEND_THEMES.get(d.weekday(), DEFAULT_THEME)
    rng = random.Random(f"digest:{d.isoformat()}")
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)

    candidates = [
        b
        for b in _eligible_unread(store, exclude_surfaced_days=0)
        if not (_parse_dt(b.get("last_digested_at")) and _parse_dt(b.get("last_digested_at")) > cutoff)
    ]
    if len(candidates) < count + 1:
        candidates = _eligible_unread(store, exclude_surfaced_days=0)

    chosen_ids: set[str] = set()
    chosen_authors: set[str] = set()
    picks: list[dict[str, Any]] = []

    if d.weekday() == 4:  # Friday: Fresh + Quick Wins
        fresh = sorted(candidates[:35], key=lambda x: -(x.get("signal_score") or 3))
        picks.extend(_diverse_pick(fresh, min(2, count), chosen_ids, chosen_authors, rng))
        quick = sorted(
            candidates,
            key=lambda x: (0 if x.get("effort") in ("Quick", "Medium") else 1, -(x.get("signal_score") or 3)),
        )
        picks.extend(_diverse_pick(quick, count - len(picks), chosen_ids, chosen_authors, rng))
    elif d.weekday() == 5:  # Saturday: Papers, Repos & Deep Threads
        tech = sorted(
            candidates,
            key=lambda x: (
                0 if x.get("kind") in ("Paper", "Repo", "Thread") else 1,
                -(x.get("signal_score") or 3),
                0 if x.get("external_urls") else 1,
            ),
        )
        picks.extend(_diverse_pick(tech, count, chosen_ids, chosen_authors, rng))
    else:  # Sunday (or weekday test): Vault Gems resurfaced from older years
        older = [c for c in candidates if (c.get("posted_at") or "2026")[:4] <= "2025"] or candidates
        gems = sorted(
            older,
            key=lambda x: (
                -(x.get("signal_score") or 3),
                x.get("times_surfaced") or 0,
            ),
        )
        picks.extend(_diverse_pick(gems, count, chosen_ids, chosen_authors, rng))

    # Spotlight: 1 Deep Read (Paper / Repo / Long Thread)
    deep_pool = sorted(
        [c for c in candidates if c["page_id"] not in chosen_ids],
        key=lambda x: (
            0 if x.get("effort") == "Deep Read" else 1,
            0 if x.get("kind") in ("Paper", "Repo", "Article") else 1,
            -(x.get("signal_score") or 3),
        ),
    )
    spotlight_list = _diverse_pick(deep_pool, 1, chosen_ids, chosen_authors, rng)
    spotlight = spotlight_list[0] if spotlight_list else None
    return day_title, day_subtitle, picks, spotlight


def _esc(val: str | None) -> str:
    return html.escape(val or "", quote=True)


def render_digest_html(
    *,
    digest_date: date,
    day_title: str,
    day_subtitle: str,
    picks: list[dict[str, Any]],
    spotlight: dict[str, Any] | None,
    stats: dict[str, Any],
    dashboard_url: str,
) -> str:
    done_cnt = stats["by_state"].get("done", 0) + stats["by_state"].get("archived", 0)
    total_cnt = stats["total"]
    unread_cnt = stats["by_state"].get("unread", 0)
    pretty_date = digest_date.strftime("%A, %b %-d, %Y")

    def card_html(bm: dict[str, Any], accent: str = "#2563eb", badge_prefix: str = "") -> str:
        title = _esc(bm["display_title"])
        tldr = _esc(bm.get("tldr") or (bm.get("plain_text") or "")[:240])
        author = _esc(bm.get("author") or "Unknown")
        posted = _esc((bm.get("posted_at") or bm.get("imported_at") or "")[:10])
        kind = _esc(bm.get("kind") or bm.get("bookmark_type") or "Tweet")
        effort = _esc(bm.get("effort") or "")
        tags = bm.get("tags") or []
        takeaways = bm.get("key_takeaways") or []
        p_label, p_url = _primary_link(bm)
        dash_link = f"{dashboard_url}/#card/{bm['page_id']}"
        tweet_url = bm.get("tweet_url") or ""

        meta_bits = [kind]
        if effort:
            meta_bits.append(effort)
        if posted:
            meta_bits.append(posted)
        meta_line = " · ".join(meta_bits)

        tags_html = ""
        if tags:
            pills = " ".join(
                f'<span style="display:inline-block;padding:2px 7px;margin-right:4px;'
                f'background:#f1f5f9;color:#475569;border-radius:4px;font-size:11px;">#{_esc(t)}</span>'
                for t in tags[:4]
            )
            tags_html = f'<div style="margin-top:8px;">{pills}</div>'

        bullets_html = ""
        if takeaways:
            lis = "".join(
                f'<li style="margin:3px 0;color:#334155;font-size:13px;line-height:1.45;">{_esc(b)}</li>'
                for b in takeaways[:3]
            )
            bullets_html = f'<ul style="margin:8px 0 0 18px;padding:0;">{lis}</ul>'

        prefix_html = (
            f'<div style="font-size:11px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;'
            f'color:{accent};margin-bottom:4px;">{_esc(badge_prefix)}</div>'
            if badge_prefix
            else ""
        )

        links_parts = [
            f'<a href="{_esc(p_url)}" style="color:{accent};font-weight:600;text-decoration:none;">{_esc(p_label)} →</a>'
        ]
        if tweet_url and tweet_url != p_url:
            links_parts.append(
                f'<a href="{_esc(tweet_url)}" style="color:#64748b;text-decoration:none;">Tweet</a>'
            )
        links_parts.append(
            f'<a href="{_esc(dash_link)}" style="color:#64748b;text-decoration:none;">Triage in Dashboard</a>'
        )
        links_bar = ' &nbsp;·&nbsp; '.join(links_parts)

        return f"""
        <div style="background:#ffffff;border:1px solid #e2e8f0;border-left:3px solid {accent};border-radius:8px;padding:16px 18px;margin-bottom:14px;">
          {prefix_html}
          <div style="font-size:12px;color:#64748b;margin-bottom:4px;">{author} &nbsp;·&nbsp; {meta_line}</div>
          <div style="font-size:16px;font-weight:700;color:#0f172a;line-height:1.35;margin-bottom:6px;">
            <a href="{_esc(p_url)}" style="color:#0f172a;text-decoration:none;">{title}</a>
          </div>
          <div style="font-size:14px;color:#334155;line-height:1.55;">{tldr}</div>
          {bullets_html}
          {tags_html}
          <div style="margin-top:12px;padding-top:10px;border-top:1px solid #f1f5f9;font-size:12px;">
            {links_bar}
          </div>
        </div>
        """

    cards = "\n".join(card_html(b) for b in picks)
    spotlight_html = (
        card_html(spotlight, accent="#b45309", badge_prefix="Weekend Deep Read Spotlight")
        if spotlight
        else ""
    )

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;">
  <div style="max-width:620px;margin:0 auto;padding:24px 16px;">
    <div style="margin-bottom:20px;">
      <div style="font-size:11px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;color:#64748b;">
        Bookmarks Brief &nbsp;·&nbsp; {_esc(pretty_date)}
      </div>
      <h1 style="margin:4px 0 6px;font-size:22px;line-height:1.25;color:#0f172a;">{_esc(day_title)}</h1>
      <p style="margin:0;font-size:14px;color:#475569;line-height:1.5;">{_esc(day_subtitle)}</p>
    </div>

    {cards}
    {spotlight_html}

    <div style="margin-top:20px;padding:14px 16px;background:#f1f5f9;border-radius:8px;font-size:12px;color:#475569;line-height:1.6;">
      <strong>Vault Progress:</strong> {done_cnt} cleared &nbsp;·&nbsp; {unread_cnt} unread &nbsp;·&nbsp; {total_cnt} total.<br>
      <a href="{_esc(dashboard_url)}" style="color:#2563eb;font-weight:600;text-decoration:none;">Open Readwise Triage Dashboard →</a>
    </div>
  </div>
</body>
</html>
"""


def render_digest_markdown(
    *,
    digest_date: date,
    day_title: str,
    day_subtitle: str,
    picks: list[dict[str, Any]],
    spotlight: dict[str, Any] | None,
    stats: dict[str, Any],
    dashboard_url: str,
) -> str:
    lines = [
        f"# {day_title} — {digest_date.strftime('%A, %b %-d, %Y')}",
        f"_{day_subtitle}_",
        "",
    ]
    for idx, bm in enumerate(picks, start=1):
        p_label, p_url = _primary_link(bm)
        lines.append(f"## {idx}. {bm['display_title']}")
        lines.append(
            f"**{bm['author']}** · {bm.get('kind') or bm['bookmark_type']} · "
            f"{bm.get('effort') or ''} · {(bm.get('posted_at') or '')[:10]}"
        )
        lines.append("")
        lines.append(bm.get("tldr") or (bm.get("plain_text") or "")[:240])
        for b in bm.get("key_takeaways") or []:
            lines.append(f"- {b}")
        lines.append(f"\n[{p_label}]({p_url}) · [Tweet]({bm['tweet_url']}) · [Dashboard]({dashboard_url}/#card/{bm['page_id']})")
        lines.append("")

    if spotlight:
        p_label, p_url = _primary_link(spotlight)
        lines.append("---")
        lines.append(f"## Weekend Deep Read Spotlight: {spotlight['display_title']}")
        lines.append(spotlight.get("tldr") or "")
        for b in spotlight.get("key_takeaways") or []:
            lines.append(f"- {b}")
        lines.append(f"\n[{p_label}]({p_url}) · [Tweet]({spotlight['tweet_url']}) · [Dashboard]({dashboard_url}/#card/{spotlight['page_id']})")
        lines.append("")

    done_cnt = stats["by_state"].get("done", 0) + stats["by_state"].get("archived", 0)
    lines.append(f"Vault progress: {done_cnt}/{stats['total']} cleared ({stats['by_state'].get('unread', 0)} unread).")
    return "\n".join(lines)


def send_via_openmail(
    config: AppConfig,
    *,
    recipient: str,
    subject: str,
    html_body: str,
    idempotency_key: str,
) -> dict[str, Any]:
    env = config.openmail_environment()
    inbox_id = env["OPENMAIL_INBOX_ID"]
    cmd = [
        "openmail",
        "send",
        "--inbox-id",
        inbox_id,
        "--to",
        recipient,
        "--subject",
        subject,
        "--body",
        html_body,
        "--idempotency-key",
        idempotency_key,
        "--json",
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"openmail send failed (rc={proc.returncode})")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return {"raw": proc.stdout.strip()}


def generate_digest(
    config: AppConfig,
    store: BookmarkStore,
    *,
    target_date: date | None = None,
    send: bool = False,
) -> dict[str, Any]:
    d = target_date or date.today()
    day_title, day_subtitle, picks, spotlight = select_digest_bookmarks(
        store, target_date=d, count=config.digest_items
    )
    if not picks and not spotlight:
        raise RuntimeError("No unread bookmarks available to build a digest.")

    stats = store.get_stats()
    subject = f"{day_title}: {picks[0]['display_title'][:55]}" if picks else day_title
    html_body = render_digest_html(
        digest_date=d,
        day_title=day_title,
        day_subtitle=day_subtitle,
        picks=picks,
        spotlight=spotlight,
        stats=stats,
        dashboard_url=config.dashboard_url,
    )
    md_body = render_digest_markdown(
        digest_date=d,
        day_title=day_title,
        day_subtitle=day_subtitle,
        picks=picks,
        spotlight=spotlight,
        stats=stats,
        dashboard_url=config.dashboard_url,
    )

    out_dir = config.digests_dir
    stamp = d.isoformat()
    html_path = out_dir / f"digest-{stamp}.html"
    md_path = out_dir / f"digest-{stamp}.md"
    html_path.write_text(html_body, encoding="utf-8")
    md_path.write_text(md_body, encoding="utf-8")

    all_ids = [b["page_id"] for b in picks] + ([spotlight["page_id"]] if spotlight else [])
    idem_key = f"unhoard-digest-{stamp}"
    status = "preview"
    receipt_id = None

    if send:
        if not config.recipient_email:
            raise RuntimeError("recipient_email must be set in config.toml before using --send")
        receipt = send_via_openmail(
            config,
            recipient=config.recipient_email,
            subject=subject,
            html_body=html_body,
            idempotency_key=idem_key,
        )
        status = "sent"
        receipt_id = str(receipt.get("id") or receipt.get("data", {}).get("id") or "")
        store.mark_digested(all_ids)

    digest_id = store.record_digest(
        digest_date=stamp,
        day_theme=day_title,
        subject=subject,
        page_ids=[b["page_id"] for b in picks],
        spotlight_page_id=spotlight["page_id"] if spotlight else None,
        html_path=str(html_path),
        md_path=str(md_path),
        status=status,
        recipient=config.recipient_email,
        idempotency_key=idem_key,
        receipt_id=receipt_id,
    )

    return {
        "id": digest_id,
        "digest_date": stamp,
        "day_theme": day_title,
        "subject": subject,
        "status": status,
        "recipient": config.recipient_email,
        "html_path": str(html_path),
        "md_path": str(md_path),
        "receipt_id": receipt_id,
        "picks": [{"page_id": b["page_id"], "title": b["display_title"]} for b in picks],
        "spotlight": {"page_id": spotlight["page_id"], "title": spotlight["display_title"]} if spotlight else None,
    }
