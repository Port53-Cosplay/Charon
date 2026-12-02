"""Local HTTP dashboard for browsing the funnel.

`charon manifest` starts a small server on localhost and opens the
dashboard in your default browser. First cut: a single "Ready" tab —
score-sorted, score-badged, with "Mark Applied" buttons that bridge
straight into the applications table and flip the discovery's status
to 'applied' atomically.

Built on Python's stdlib http.server — no new dependencies. The
server is read-only for funnel state (discoveries/judgements) except
for the one allowed write: marking a ready discovery as applied,
which is the killer ergonomic win.

Future tabs (Gathered, Judged, Provisioned, Crossed, Sirens) plug
into the same dispatch table. See ROADMAP §10.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import uuid
import threading
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


TEMPLATES_DIR = Path(__file__).parent / "templates"
ASSETS_DIR = TEMPLATES_DIR / "assets"
MANIFEST_TEMPLATE = "manifest.html"
DEFAULT_PORT = 7777
LOOPBACK = "127.0.0.1"

# Image / static asset MIME map. Kept tight — we don't want surprise types.
_STATIC_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


class DashboardError(Exception):
    pass


# ── data layer ──────────────────────────────────────────────────────


def _env_info() -> dict[str, Any]:
    """Report whether this is the deployed portal or a local dev instance.

    The deployed VM sets CHARON_DEPLOYMENT=portal (or =production). Anything
    else — unset, "dev", "local" — is treated as a local instance and the
    dashboard shows a banner warning that actions here don't sync to the
    portal's live data. Default-to-local is deliberate: the dangerous case
    is fat-fingering a real action into a stale local DB, so local is
    flagged unless production explicitly opts out.
    """
    import os
    from charon.db import DB_PATH

    deployment = (os.environ.get("CHARON_DEPLOYMENT") or "").strip().lower()
    is_portal = deployment in ("portal", "production", "prod")
    return {
        "deployment": deployment or "local",
        "is_local": not is_portal,
        "db_path": str(DB_PATH),
    }


def _profile_links() -> dict[str, str]:
    """The profile's `links` block, for the sidebar's copy buttons.

    Only the known keys with https URLs come through; a broken profile
    just means no buttons."""
    from charon.profile import VALID_LINK_KEYS, load_profile

    try:
        links = load_profile().get("links") or {}
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(links, dict):
        return {}
    return {
        k: v for k, v in links.items()
        if k in VALID_LINK_KEYS and isinstance(v, str) and v.startswith("https://")
    }


# A dossier older than this gets flagged on the card. Company culture and
# finances move slowly, so it's a nudge to consider a rebuild, not a block.
# Contacts use the same threshold for now.
DOSSIER_STALE_DAYS = 182

# Per-company research kinds, each stored as `history` rows with this command.
RESEARCH_KINDS = ("dossier", "contacts")


def _company_key(name: str | None) -> str:
    return " ".join((name or "").split()).casefold()


def _research_index(kind: str) -> dict[str, dict[str, Any]]:
    """Newest research row of `kind` per company, keyed by normalised name."""
    from charon.db import get_connection

    if kind not in RESEARCH_KINDS:
        raise ValueError(f"unknown research kind: {kind!r}")
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, timestamp, company, input_value, score FROM history "
            "WHERE command = ? ORDER BY timestamp DESC",
            (kind,),
        ).fetchall()
    finally:
        conn.close()

    now = datetime.now(timezone.utc)
    index: dict[str, dict[str, Any]] = {}
    for row_id, stamp, company, input_value, score in rows:
        key = _company_key(company or input_value)
        if not key or key in index:
            continue
        age_days: int | None = None
        try:
            built = datetime.fromisoformat(stamp)
            if built.tzinfo is None:
                built = built.replace(tzinfo=timezone.utc)
            age_days = (now - built).days
        except (TypeError, ValueError):
            pass
        index[key] = {
            "id": row_id,
            "built_at": stamp,
            "score": _round1(score),
            "age_days": age_days,
            "stale": age_days is not None and age_days > DOSSIER_STALE_DAYS,
        }
    return index


def _dossier_index() -> dict[str, dict[str, Any]]:
    """Newest dossier per company, keyed by normalised company name."""
    return _research_index("dossier")


def _contacts_index() -> dict[str, dict[str, Any]]:
    """Newest company-contacts search per company."""
    return _research_index("contacts")


def _attach_research(summary: dict[str, Any], company: str | None,
                     dossiers: dict[str, Any], contacts: dict[str, Any]) -> dict[str, Any]:
    key = _company_key(company)
    summary["dossier"] = dossiers.get(key)
    summary["dossier_building"] = _research_job_running("dossier", company)
    summary["company_contacts"] = contacts.get(key)
    summary["company_contacts_building"] = _research_job_running("contacts", company)
    summary["prep_building"] = (
        isinstance(summary.get("id"), int) and _prep_job_running(summary["id"])
    )
    return summary


def _ready_discoveries() -> list[dict[str, Any]]:
    from charon.db import get_discoveries

    rows = get_discoveries(status="ready", order_by="combined_score")
    rows = [r for r in rows if r.get("judged_at")]
    # Not capped: Ready holds a handful of rows and it's where postings
    # actually get read.
    dossiers = _dossier_index()
    contacts = _contacts_index()
    return [
        _attach_research(_summarize_discovery(r), r.get("company"), dossiers, contacts)
        for r in rows
    ]


# ── per-company research builds ────────────────────────────────────────
# Dossiers and contact searches both make several web searches and routinely
# outlast the 100 seconds Cloudflare allows a request on charon.empire12.net,
# so builds run on a thread and the page polls for the result. One build of
# each kind per company at a time.

_research_lock = threading.Lock()
_research_jobs: dict[tuple[str, str], dict[str, Any]] = {}

_RESEARCH_LABELS = {"dossier": "A dossier", "contacts": "A contacts search"}


def _research_job_running(kind: str, company: str | None) -> bool:
    with _research_lock:
        job = _research_jobs.get((kind, _company_key(company)))
        return bool(job and job.get("running"))


def _research_job_snapshot(kind: str, company: str | None) -> dict[str, Any]:
    key = _company_key(company)
    with _research_lock:
        job = dict(_research_jobs.get((kind, key)) or {})
    job[kind] = _research_index(kind).get(key)
    job.setdefault("running", False)
    return job


def _dossier_job_running(company: str | None) -> bool:
    return _research_job_running("dossier", company)


def _dossier_job_snapshot(company: str | None) -> dict[str, Any]:
    return _research_job_snapshot("dossier", company)


def _run_research(kind: str, company: str, role: str | None) -> int:
    """Do the research for one company and store it. Returns the history id."""
    from charon.db import save_history
    from charon.profile import load_profile

    profile = load_profile()
    if kind == "dossier":
        from charon.dossier import analyze_dossier, save_dossier_markdown

        result = analyze_dossier(company, profile, role_title=role, include_contacts=False)
        history_id = save_history(
            "dossier", "company", company, result.get("weighted_score"), result,
            company=company,
        )
        save_path = (profile.get("dossier") or {}).get("save_path", "~/.charon/dossiers/")
        try:
            save_dossier_markdown(result, save_path)
        except OSError:
            pass  # the history row is the record; the markdown copy is a convenience
        return history_id

    from charon.prep import search_contacts

    return search_contacts(company, profile)


def _research_worker(kind: str, company: str, role: str | None) -> None:
    from charon.ai import AIError

    error: str | None = None
    history_id: int | None = None
    try:
        history_id = _run_research(kind, company, role)
    except AIError as e:
        error = str(e)
    except Exception as e:  # noqa: BLE001 — surface, don't kill the server thread
        error = f"{type(e).__name__}: {e}"
    finally:
        with _research_lock:
            job = _research_jobs.setdefault((kind, _company_key(company)), {})
            job.update({
                "running": False,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "error": error,
                "history_id": history_id,
            })


def _start_research(kind: str, discovery_id: int) -> dict[str, Any]:
    from charon.db import get_discovery

    if kind not in RESEARCH_KINDS:
        raise DashboardError(f"Unknown research kind: {kind}")
    discovery = get_discovery(discovery_id)
    if discovery is None:
        raise DashboardError(f"No discovery with id {discovery_id}.")
    company = (discovery.get("company") or "").strip()
    if not company:
        raise DashboardError(f"Discovery #{discovery_id} has no company name.")

    job_key = (kind, _company_key(company))
    with _research_lock:
        if (_research_jobs.get(job_key) or {}).get("running"):
            label = _RESEARCH_LABELS[kind]
            raise DashboardError(f"{label} on {company} is already being built.")
        _research_jobs[job_key] = {
            "running": True,
            "company": company,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "error": None,
            "history_id": None,
        }
    threading.Thread(
        target=_research_worker, args=(kind, company, discovery.get("role")), daemon=True
    ).start()
    return _research_job_snapshot(kind, company)


def _start_dossier_build(discovery_id: int) -> dict[str, Any]:
    return _start_research("dossier", discovery_id)


def _history_row(kind: str, history_id: int) -> tuple[Any, ...]:
    from charon.db import get_connection

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, timestamp, company, input_value, score, result_json "
            "FROM history WHERE id = ? AND command = ?",
            (history_id, kind),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        noun = "dossier" if kind == "dossier" else "contacts search"
        raise DashboardError(f"No {noun} with id {history_id}.")
    return tuple(row)


def _load_result(raw: str | None) -> dict[str, Any]:
    try:
        result = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        result = {}
    return result if isinstance(result, dict) else {}


def _freshness(kind: str, company: str | None, row_id: int) -> dict[str, Any]:
    entry = _research_index(kind).get(_company_key(company)) or {}
    latest = entry.get("id") == row_id
    return {
        "age_days": entry.get("age_days") if latest else None,
        "stale": bool(entry.get("stale")) if latest else False,
        "is_latest": latest,
    }


def _dossier_payload(history_id: int) -> dict[str, Any]:
    """A stored dossier, shaped for the page. Contacts are left out: they're
    their own action now, and older dossiers carry LinkedIn-only lists."""
    row_id, stamp, company, input_value, score, raw = _history_row("dossier", history_id)
    result = _load_result(raw)
    dims = result.get("dimensions") if isinstance(result.get("dimensions"), dict) else {}
    return {
        "id": row_id,
        "company": result.get("company") or company or input_value,
        "built_at": stamp,
        **_freshness("dossier", company or input_value, row_id),
        "weighted_score": _round1(result.get("weighted_score", score)),
        "overall_score": _round1(result.get("overall_score")),
        "summary": result.get("summary") or "",
        "verdict": result.get("verdict") or "",
        "dimensions": dims,
        "stock": result.get("stock") if isinstance(result.get("stock"), dict) else None,
    }


def _contacts_payload(history_id: int) -> dict[str, Any]:
    """A stored company-contacts search, re-validated on the way out so a row
    written by an older prompt can't leak LinkedIn links onto the page."""
    from charon.contacts import validate_company_contacts

    row_id, stamp, company, input_value, _score, raw = _history_row("contacts", history_id)
    cleaned = validate_company_contacts(_load_result(raw))
    return {
        "id": row_id,
        "company": company or input_value,
        "built_at": stamp,
        **_freshness("contacts", company or input_value, row_id),
        "contacts": cleaned["contacts"],
        "search_notes": cleaned["search_notes"],
    }


def _gathered_discoveries(limit: int = 200) -> list[dict[str, Any]]:
    """Un-judged discoveries — the queue waiting for a judge pass.

    Sorted by discovered_at DESC so the freshest postings show first.
    Filters out enrichment_tier='failed' rows (same as judge's pool)
    since those are orphaned and can't be judged. Includes pre-enrich
    rows (enrichment_tier IS NULL) so the user can see what's still in
    the early pipeline.
    """
    from charon.db import get_connection

    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM discoveries "
            "WHERE judged_at IS NULL "
            "AND (enrichment_tier IS NULL OR enrichment_tier NOT IN ('failed', 'closed')) "
            "ORDER BY discovered_at DESC "
            "LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    out: list[dict[str, Any]] = []
    for r in rows:
        row = dict(r)
        out.append({
            "id": row["id"],
            "company": row.get("company"),
            "role": row.get("role"),
            "url": row.get("url"),
            "location": row.get("location"),
            "tier": row.get("tier"),
            "category": row.get("category"),
            "ats": row.get("ats"),
            "enrichment_tier": row.get("enrichment_tier"),
            "discovered_at": row.get("discovered_at"),
        })
    return out


REFUSED_WINDOW_DAYS_DEFAULT = 30


def _refused_window_cutoff(days: int | None) -> str | None:
    """ISO cutoff for the refused recency window, or None for all time."""
    if days is None:
        return None
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _refused_discoveries(
    limit: int = 200,
    days: int | None = REFUSED_WINDOW_DAYS_DEFAULT,
) -> list[dict[str, Any]]:
    """Discoveries the judge filtered out — 'refused' in the UI's voice.

    Ordered by score and capped, since a long judge run can produce
    thousands of refusals and they're an audit view, not the daily flow.

    `days` keeps the view to recent judgements (None = all time). Ordering
    the whole pile by score means the best postings Charon ever saw sit at
    the top permanently — useful once, dispiriting daily, and a bad
    comparison besides: the board mix behind the pool has changed, so a
    May score and a September score aren't measuring the same market.
    """
    from charon.db import get_discoveries

    rows = get_discoveries(
        status="rejected",
        order_by="combined_score",
        limit=limit,
        judged_since=_refused_window_cutoff(days),
    )
    rows = [r for r in rows if r.get("judged_at")]
    return [
        _summarize_discovery(
            r, preview_chars=DESCRIPTION_PREVIEW_CHARS, include_digest=False
        )
        for r in rows
    ]


def _count_refused(days: int | None) -> int:
    """How many refused rows fall inside the window (None = all time)."""
    from charon.db import get_connection

    sql = (
        "SELECT COUNT(*) FROM discoveries "
        "WHERE screened_status = 'rejected' AND judged_at IS NOT NULL"
    )
    params: list[Any] = []
    cutoff = _refused_window_cutoff(days)
    if cutoff:
        sql += " AND judged_at >= ?"
        params.append(cutoff)
    conn = get_connection()
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def _unreject_discovery(discovery_id: int) -> dict[str, Any]:
    """Flip a refused or expired discovery back to ready (override the judge).

    Doesn't re-judge — keeps the existing scores and reason for context.
    """
    from charon.db import get_connection, get_discovery

    discovery = get_discovery(discovery_id)
    if discovery is None:
        raise DashboardError(f"No discovery with id {discovery_id}.")
    if discovery.get("screened_status") not in ("rejected", "expired"):
        raise DashboardError(
            f"Discovery #{discovery_id} isn't refused or expired "
            f"(status={discovery.get('screened_status')})."
        )
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE discoveries SET screened_status = 'ready', expired_at = NULL "
            "WHERE id = ?",
            (discovery_id,),
        )
        conn.commit()
    finally:
        conn.close()
    return {"id": discovery_id, "new_status": "ready"}


def _expire_stale_ready(days: int) -> dict[str, Any]:
    """Archive ready discoveries judged more than `days` days ago.

    Synchronous — a single UPDATE, no worker thread. Refuses to run while
    a pipeline job is writing statuses.
    """
    from charon.db import expire_ready_discoveries

    if not 1 <= days <= 3650:
        raise DashboardError("days must be between 1 and 3650.")
    busy = _pipeline_busy()
    if busy is not None:
        raise DashboardError(f"A {busy} job is already running — wait for it.")
    count = expire_ready_discoveries(older_than_days=days)
    return {"expired": count, "days": days}


_RESCORE_MAX_ROWS = 50


def _rescore_resume(ids: list[int] | None, status: str | None) -> dict[str, Any]:
    """Re-run résumé match for chosen rows inside the service.

    Lives here rather than only in the CLI because the Anthropic key is in the
    service's environment, not in a login shell's. Capped at a few dozen rows
    since it runs synchronously — one AI call a row.
    """
    from charon.profile import load_profile
    from charon.screen import rescore_resume_batch

    if not ids and status not in {"ready", "rejected"}:
        raise DashboardError("Pass ids, or status 'ready' or 'rejected'.")
    if ids and len(ids) > _RESCORE_MAX_ROWS:
        raise DashboardError(f"At most {_RESCORE_MAX_ROWS} rows per rescore.")
    busy = _pipeline_busy()
    if busy is not None:
        raise DashboardError(f"A {busy} job is already running — wait for it.")
    try:
        profile = load_profile()
    except Exception as e:  # noqa: BLE001
        raise DashboardError(f"Profile error: {e}") from e

    if not ids:
        from charon.db import get_discoveries

        pending = [d for d in get_discoveries(status=status) if d.get("judged_at")]
        if len(pending) > _RESCORE_MAX_ROWS:
            raise DashboardError(
                f"{len(pending)} {status} rows is more than {_RESCORE_MAX_ROWS} "
                "per rescore — pass ids instead."
            )

    rows = rescore_resume_batch(profile=profile, ids=ids or None, status=status)
    out = []
    for r in rows:
        out.append({
            k: r.get(k) for k in (
                "discovery_id", "company", "role", "resume_kind", "closest_target",
                "old_resume_match", "new_resume_match", "old_combined",
                "new_combined", "old_status", "screened_status", "error",
            )
        })
    return {"rows": out, "count": len(out)}


def _rewrite_cover_letter(discovery_id: int) -> dict[str, Any]:
    """Regenerate one discovery's cover letter with the current voice.

    The previous letter is kept alongside as cover_letter.previous-<time>.md
    (and .html) rather than overwritten, so the two can be compared and
    nothing she has already sent is lost. Runs inside the service because
    that's where the API key is.
    """
    import shutil

    from charon.db import get_discovery, update_discovery_petitioned
    from charon.letter import petition_discovery
    from charon.profile import load_profile
    from charon.render import RenderError, render_offering

    discovery = get_discovery(discovery_id)
    if discovery is None:
        raise DashboardError(f"No discovery with id {discovery_id}.")
    try:
        profile = load_profile()
    except Exception as e:  # noqa: BLE001
        raise DashboardError(f"Profile error: {e}") from e

    kept: list[str] = []
    folder_raw = discovery.get("offerings_path")
    if folder_raw:
        folder = Path(folder_raw)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        for ext in (".md", ".html"):
            current = folder / f"cover_letter{ext}"
            if current.is_file():
                backup = folder / f"cover_letter.previous-{stamp}{ext}"
                shutil.copy2(current, backup)
                kept.append(backup.name)

    result = petition_discovery(discovery, profile=profile, force=True)
    if result.get("error"):
        raise DashboardError(result["error"])
    update_discovery_petitioned(discovery_id, offerings_path=result.get("offerings_path"))

    render_errors: list[str] = []
    try:
        render_errors = list(render_offering(discovery_id).get("errors") or [])
    except RenderError as e:
        render_errors = [str(e)]

    text = Path(result["letter_path"]).read_text(encoding="utf-8")
    return {
        "discovery_id": discovery_id,
        "letter_path": result["letter_path"],
        "previous": kept,
        "dash_cleanup": result.get("dash_cleanup"),
        "letter_check": result.get("letter_check"),
        "unverified_claims": result.get("unverified_claims") or [],
        "words": len(text.split()),
        "dashes_remaining": sum(text.count(d) for d in ("\u2014", "\u2013")),
        "render_errors": render_errors,
    }


def _stats(include_charts: bool = False) -> dict[str, Any]:
    """Pipeline-wide counters for the stats band.

    With include_charts=True, returns extra data for the visualization
    page: per-status application counts and a weekly application series.
    """
    from charon.db import (
        AWAITING_CULL_SQL,
        HAS_USABLE_TEXT_SQL,
        PAST_CULL_SQL,
        get_connection,
    )

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM discoveries")
        gathered = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM discoveries WHERE judged_at IS NOT NULL")
        judged = cur.fetchone()[0]
        # Split the cheap cull-rejections out of "judged" — they got a verdict
        # from the DeepSeek cull pass, not from Sonnet. cull stamps a reason
        # prefixed '[cull]'. judged_sonnet is the real, paid judging work.
        cur.execute(
            "SELECT COUNT(*) FROM discoveries WHERE judged_at IS NOT NULL "
            "AND judgement_reason LIKE '[cull]%'"
        )
        culled = cur.fetchone()[0]
        judged_sonnet = max(judged - culled, 0)
        # "Judgeable" = the actionable backlog: unjudged rows past the cull
        # that carry text an analyzer can read, i.e. exactly what the judge
        # picker (get_unjudged_discoveries, require_enriched=True) will grab.
        # Un-culled rows belong to `cullable` instead, so a fresh harvest
        # can't inflate the gate or its price. The rest of the unjudged pool
        # has no description at all — that part is genuinely stuck.
        cur.execute(
            "SELECT COUNT(*) FROM discoveries WHERE judged_at IS NULL "
            f"AND {PAST_CULL_SQL} AND {HAS_USABLE_TEXT_SQL}"
        )
        judgeable = cur.fetchone()[0]
        # "Awaiting enrich" = rows that still need a description fetched:
        # out of the cull queue, never enriched OR a prior attempt failed,
        # and no usable text on hand either way. This is the "stuck" figure in the
        # UI, so it counts only rows a human might care about — a row that
        # arrived with its own description needs nothing (even though the
        # enrich picker will still re-stamp its tier for free on the next
        # crossing), and a row the cull hasn't reached yet isn't stuck.
        cur.execute(
            "SELECT COUNT(*) FROM discoveries WHERE "
            "(enrichment_tier IS NULL OR enrichment_tier = 'failed') "
            f"AND NOT {AWAITING_CULL_SQL} AND NOT {HAS_USABLE_TEXT_SQL} "
            "AND (screened_status IS NULL "
            "     OR screened_status NOT IN ('rejected', 'expired'))"
        )
        awaiting_enrich = cur.fetchone()[0]
        # "Cullable" = rows the cull picker (get_unculled_discoveries) will
        # grab: never culled, never judged, not already rejected.
        cur.execute(
            "SELECT COUNT(*) FROM discoveries WHERE culled_at IS NULL "
            "AND judged_at IS NULL "
            "AND (screened_status IS NULL "
            "     OR screened_status NOT IN ('rejected', 'expired'))"
        )
        cullable = cur.fetchone()[0]
        cur.execute("SELECT MAX(discovered_at) FROM discoveries")
        last_gather = cur.fetchone()[0]
        cur.execute("SELECT MAX(last_seen_at) FROM discoveries")
        last_seen = cur.fetchone()[0]
        cooldown = _harvest_cooldown(max(filter(None, (last_gather, last_seen)), default=None))
        cur.execute("SELECT COUNT(*) FROM discoveries WHERE screened_status = 'ready'")
        ready = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM discoveries WHERE screened_status = 'rejected'")
        refused = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM discoveries WHERE screened_status = 'expired'")
        expired = cur.fetchone()[0]
        cur.execute("SELECT status, COUNT(*) FROM applications GROUP BY status")
        app_buckets = dict(cur.fetchall())

        weekly: list[dict[str, Any]] = []
        if include_charts:
            # Weekly buckets keyed to the Monday of each week. SQLite's
            # `weekday 0` = Sunday; subtract a day to anchor to Monday.
            cur.execute(
                "SELECT date(applied_at, 'weekday 1', '-7 days') AS week_start, "
                "       COUNT(*) AS submitted, "
                "       SUM(CASE WHEN status NOT IN ('applied','ghosted') THEN 1 ELSE 0 END) AS engaged, "
                "       SUM(CASE WHEN status = 'offered' THEN 1 ELSE 0 END) AS offered "
                "FROM applications "
                "WHERE applied_at IS NOT NULL "
                "GROUP BY week_start "
                "ORDER BY week_start"
            )
            for row in cur.fetchall():
                weekly.append({
                    "week_start": row[0],
                    "submitted": row[1] or 0,
                    "engaged": row[2] or 0,
                    "offered": row[3] or 0,
                })
    finally:
        conn.close()

    total_apps = sum(app_buckets.values())
    stranded = app_buckets.get("ghosted", 0)
    pending = app_buckets.get("applied", 0)
    engaged = total_apps - stranded - pending
    reply_rate = (engaged / total_apps * 100.0) if total_apps else None

    out: dict[str, Any] = {
        "gathered": gathered,
        "judged": judged,
        "judged_sonnet": judged_sonnet,
        "culled": culled,
        "unjudged": max(gathered - judged, 0),
        "judgeable": judgeable,
        "awaiting_enrich": awaiting_enrich,
        "cullable": cullable,
        "last_gather": last_gather,
        # The harvest runs once a day. "Last harvest" is the newest row seen
        # (last_seen_at moves on every harvest, discovered_at only on new rows).
        "last_harvest_at": cooldown["last_harvest_at"],
        "harvest_age_hours": cooldown["age_hours"],
        "harvest_blocked": cooldown["blocked"],
        "harvest_next_at": cooldown["next_at"],
        "ready": ready,
        "refused": refused,
        "expired": expired,
        "applied_total": total_apps,
        "stranded": stranded,
        "pending": pending,
        "engaged": engaged,
        "reply_rate": round(reply_rate, 1) if reply_rate is not None else None,
    }

    if include_charts:
        # Application status breakdown — order matches the dashboard's
        # status palette so the donut wedge colors line up.
        breakdown_order = (
            "applied", "acknowledged", "responded",
            "interviewing", "offered", "rejected", "ghosted",
        )
        out["breakdown"] = [
            {"status": s, "count": app_buckets.get(s, 0)}
            for s in breakdown_order
        ]
        # Funnel waterfall. Each stage's share is taken against the stage
        # before it, unless "of" names another one: Stranded and Engaged
        # are both slices of Applied, so both read as a share of it.
        offered = app_buckets.get("offered", 0)
        out["funnel"] = [
            {"label": "Gathered",  "count": gathered,      "key": "gathered"},
            {"label": "Judged",    "count": judged_sonnet, "key": "judged"},
            {"label": "Ready",     "count": ready,         "key": "ready"},
            {"label": "Applied",   "count": total_apps, "key": "applied"},
            {"label": "Stranded",  "count": stranded,   "key": "stranded", "of": "applied"},
            {"label": "Engaged",   "count": engaged,    "key": "engaged",  "of": "applied"},
            {"label": "Offered",   "count": offered,    "key": "offered"},
        ]
        out["weekly"] = weekly
    return out


ARCHIVE_DAYS = 45
TERMINAL_STATUSES_FOR_ARCHIVE = ("ghosted", "rejected", "offered")


def _applications(include_archived: bool = False) -> tuple[list[dict[str, Any]], int]:
    """Fetch tracked applications, with best-effort back-link to the
    discovery row so the dashboard can offer "Open folder" /
    "Find contacts" buttons on applications that came from the funnel.

    The link is by exact (company, role) match — applications don't carry
    a discovery_id today. Manually-typed `apply --add` rows that don't
    match a discovery just won't get the offering-side actions.
    Logged as a §11.5 candidate for a real FK later.

    By default, applications in a terminal status (stranded / rejected /
    offered) drop out of the view after ``ARCHIVE_DAYS``, counted from
    updated_at for rejected/offered and from applied_at for stranded —
    they're not deleted, just hidden so the active view stays focused.
    Pass include_archived=True to see everything.
    """
    from datetime import datetime, timezone
    from charon.contacts import CONTACTS_FILENAME
    from charon.db import get_applications, get_connection
    from charon.salary import SALARY_FILENAME

    apps = get_applications()
    if not apps:
        return [], 0

    # One-shot lookup: company+role -> (discovery_id, offerings_path)
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, company, role, offerings_path, salary_data FROM discoveries "
            "WHERE offerings_path IS NOT NULL OR screened_status = 'applied'"
        ).fetchall()
    finally:
        conn.close()
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        key = ((r["company"] or "").strip().lower(), (r["role"] or "").strip().lower())
        by_key[key] = {
            "discovery_id": r["id"],
            "offerings_path": r["offerings_path"],
            "salary_data": r["salary_data"],
        }

    now = datetime.now(timezone.utc)
    out: list[dict[str, Any]] = []
    archived_count = 0
    for app in apps:
        key = ((app.get("company") or "").strip().lower(),
               (app.get("role") or "").strip().lower())
        link = by_key.get(key) or {}
        offerings_path = link.get("offerings_path")

        has_contacts = False
        has_resume = False
        has_letter = False
        has_salary = False
        if offerings_path:
            try:
                has_contacts = (Path(offerings_path) / CONTACTS_FILENAME).exists()
            except OSError:
                has_contacts = False
            try:
                has_salary = (Path(offerings_path) / SALARY_FILENAME).exists()
            except OSError:
                has_salary = False
            has_resume = _offering_has(offerings_path, "resume")
            has_letter = _offering_has(offerings_path, "cover_letter")

        days_since = None
        applied_at = app.get("applied_at")
        if applied_at:
            try:
                applied_dt = datetime.fromisoformat(applied_at.replace("Z", "+00:00"))
                if applied_dt.tzinfo is None:
                    applied_dt = applied_dt.replace(tzinfo=timezone.utc)
                days_since = (now - applied_dt).days
            except (ValueError, AttributeError):
                pass

        # Archive filter: hide terminal-status applications once ARCHIVE_DAYS
        # have passed. Stays in the DB; just falls out of the default view.
        #
        # Which date that counts from depends on the status. Rejected and
        # offered are events the company caused on a day she recorded, so
        # updated_at is right. Stranded is the opposite — nothing happened.
        # The silence started when she applied, and the sweep flipping the
        # row months later shouldn't restart the clock, or an application
        # that went quiet in June sticks around for another 45 days because
        # Charon only just admitted it.
        status = app.get("status")
        is_archived = False
        if status in TERMINAL_STATUSES_FOR_ARCHIVE:
            anchor = applied_at if status == "ghosted" else None
            anchor = anchor or app.get("updated_at")
            if anchor:
                try:
                    anchor_dt = datetime.fromisoformat(anchor.replace("Z", "+00:00"))
                    if anchor_dt.tzinfo is None:
                        anchor_dt = anchor_dt.replace(tzinfo=timezone.utc)
                    if (now - anchor_dt).days >= ARCHIVE_DAYS:
                        is_archived = True
                except (ValueError, AttributeError):
                    pass
        if is_archived and not include_archived:
            archived_count += 1
            continue

        out.append({
            "id": app["id"],
            "company": app["company"],
            "role": app["role"],
            "url": app.get("url"),
            "status": status,
            "applied_at": applied_at,
            "updated_at": app.get("updated_at"),
            "notes": app.get("notes"),
            "days_since": days_since,
            "discovery_id": link.get("discovery_id"),
            "offerings_path": offerings_path,
            "has_offerings": bool(offerings_path),
            "has_contacts": has_contacts,
            "has_resume": has_resume,
            "resume_file": _offering_file(offerings_path, "resume") if offerings_path else None,
            "has_letter": has_letter,
            "letter_file": _offering_file(offerings_path, "cover_letter") if offerings_path else None,
            **_letter_flags(offerings_path if has_letter else None),
            "has_salary": has_salary,
            "salary_data": _parse_salary_data(link.get("salary_data")),
            "is_archived": is_archived,
        })
    dossiers = _dossier_index()
    contacts = _contacts_index()
    for item in out:
        _attach_research(item, item.get("company"), dossiers, contacts)
    return out, archived_count


_judge_lock = threading.Lock()
_judge_state: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "limit": 0,
    "processed": 0,
    "ready_added": 0,
    "refused_added": 0,
    "skipped": 0,
    "error": None,
}

_cull_lock = threading.Lock()
_cull_state: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "limit": 0,
    "processed": 0,
    "passed": 0,
    "refused": 0,
    "errors": 0,
    "error": None,
}

_gather_lock = threading.Lock()
_gather_state: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "ats": None,
    "slug": None,
    "dry_run": False,
    "current_employer": None,
    "completed_employers": 0,
    "total_employers": 0,
    "total_new": 0,
    "total_dupes": 0,
    "total_errors": 0,
    "summaries": [],   # most recent per-employer summaries (truncated)
    "error": None,
}


_enrich_lock = threading.Lock()
_enrich_state: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "limit": 0,
    "processed": 0,
    "recovered": 0,   # got a usable description (any non-failed tier)
    "paid": 0,        # fell through to the paid LLM tier (ai_fallback)
    "closed": 0,      # posting gone (e.g. Workday 403) — terminal, not retried
    "failed": 0,      # no description recovered
    "error": None,
}


def _judge_status_snapshot() -> dict[str, Any]:
    with _judge_lock:
        return dict(_judge_state)


def _enrich_status_snapshot() -> dict[str, Any]:
    with _enrich_lock:
        return dict(_enrich_state)


def _enrich_worker(limit: int, ats: str | None, slug: str | None) -> None:
    from charon.enrich import enrich_batch
    from charon.profile import load_profile

    def on_progress(result: dict[str, Any]) -> None:
        tier = result.get("tier")
        with _enrich_lock:
            _enrich_state["processed"] += 1
            if tier == "closed":
                _enrich_state["closed"] += 1
            elif tier == "failed" or result.get("error"):
                _enrich_state["failed"] += 1
            else:
                _enrich_state["recovered"] += 1
                if tier == "ai_fallback":
                    _enrich_state["paid"] += 1

    try:
        profile = load_profile()
        enrich_batch(
            ats=ats,
            slug=slug,
            include_failed=True,
            limit=limit,
            profile=profile,
            on_progress=on_progress,
        )
    except Exception as e:  # noqa: BLE001
        with _enrich_lock:
            _enrich_state["error"] = f"{type(e).__name__}: {e}"
    finally:
        with _enrich_lock:
            _enrich_state["running"] = False
            _enrich_state["finished_at"] = datetime.now(timezone.utc).isoformat()


def _start_enrich_batch(
    limit: int,
    ats: str | None = None,
    slug: str | None = None,
) -> dict[str, Any]:
    """Kick off an enrich flush in a worker thread."""
    if limit < 1 or limit > 1000:
        raise DashboardError("limit must be between 1 and 1000.")
    with _ferry_lock:
        if _ferry_state["running"]:
            raise DashboardError("The ferry is crossing — wait for it to finish.")
    with _enrich_lock:
        if _enrich_state["running"]:
            raise DashboardError("An enrich flush is already running.")
        _enrich_state.update({
            "running": True,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "limit": limit,
            "processed": 0,
            "recovered": 0,
            "paid": 0,
            "closed": 0,
            "failed": 0,
            "error": None,
        })
    threading.Thread(
        target=_enrich_worker, args=(limit, ats, slug), daemon=True
    ).start()
    return _enrich_status_snapshot()


def _cull_status_snapshot() -> dict[str, Any]:
    with _cull_lock:
        return dict(_cull_state)


def _cull_worker(limit: int, ats: str | None, slug: str | None) -> None:
    from charon.cull import cull_batch
    from charon.db import get_unculled_discoveries
    from charon.profile import load_profile

    try:
        profile = load_profile()
    except Exception as e:  # noqa: BLE001
        with _cull_lock:
            _cull_state["error"] = f"profile load failed: {e}"
            _cull_state["running"] = False
            _cull_state["finished_at"] = datetime.now(timezone.utc).isoformat()
        return

    try:
        rows = get_unculled_discoveries(ats=ats, slug=slug, limit=limit)
    except Exception as e:  # noqa: BLE001
        with _cull_lock:
            _cull_state["error"] = f"picker failed: {e}"
            _cull_state["running"] = False
            _cull_state["finished_at"] = datetime.now(timezone.utc).isoformat()
        return

    with _cull_lock:
        _cull_state["limit"] = len(rows)

    def _on_result(row: dict, outcome: str | None, error: Exception | None) -> None:
        # Runs in this worker thread (the cull_batch result loop), not the pool
        # workers — so the DB write already happened and this is safe under lock.
        with _cull_lock:
            _cull_state["processed"] += 1
            if error is not None:
                _cull_state["errors"] += 1
                if _cull_state["error"] is None:
                    _cull_state["error"] = str(error)
            elif outcome == "refused":
                _cull_state["refused"] += 1
            else:
                _cull_state["passed"] += 1

    try:
        cull_batch(rows, profile, on_result=_on_result)
    except Exception as e:  # noqa: BLE001
        with _cull_lock:
            if _cull_state["error"] is None:
                _cull_state["error"] = f"{type(e).__name__}: {e}"
    finally:
        with _cull_lock:
            _cull_state["running"] = False
            _cull_state["finished_at"] = datetime.now(timezone.utc).isoformat()


def _start_cull_batch(
    limit: int,
    ats: str | None = None,
    slug: str | None = None,
) -> dict[str, Any]:
    """Kick off a cull batch in a worker thread."""
    if limit < 1 or limit > 500:
        raise DashboardError("limit must be between 1 and 500.")
    with _ferry_lock:
        if _ferry_state["running"]:
            raise DashboardError("The ferry is crossing — wait for it to finish.")
    with _cull_lock:
        if _cull_state["running"]:
            raise DashboardError("A cull batch is already running.")
        _cull_state.update({
            "running": True,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "limit": limit,
            "processed": 0,
            "passed": 0,
            "refused": 0,
            "errors": 0,
            "error": None,
        })
    threading.Thread(
        target=_cull_worker, args=(limit, ats, slug), daemon=True
    ).start()
    return _cull_status_snapshot()


def _gather_status_snapshot() -> dict[str, Any]:
    with _gather_lock:
        snap = dict(_gather_state)
        # summaries list is mutable; copy to detach
        snap["summaries"] = list(snap["summaries"])
        return snap


def _gather_worker(
    ats: str | None,
    slug: str | None,
    dry_run: bool,
) -> None:
    from charon.gather import gather_registry, list_employers, load_registry

    def on_progress(summary: dict[str, Any]) -> None:
        with _gather_lock:
            _gather_state["completed_employers"] += 1
            _gather_state["current_employer"] = None
            _gather_state["total_new"] += int(summary.get("new", 0) or 0)
            _gather_state["total_dupes"] += int(summary.get("dupes", 0) or 0)
            if summary.get("error"):
                _gather_state["total_errors"] += 1
            keep = {
                "ats": summary.get("ats"),
                "slug": summary.get("slug"),
                "name": summary.get("name"),
                "new": summary.get("new"),
                "dupes": summary.get("dupes"),
                "error": summary.get("error"),
            }
            # Keep the tail so the UI can render recent activity without
            # ballooning the JSON; full list is in stdout if anyone needs it.
            _gather_state["summaries"].append(keep)
            if len(_gather_state["summaries"]) > 50:
                _gather_state["summaries"] = _gather_state["summaries"][-50:]

    try:
        # Pre-count total employers for the progress bar
        registry = load_registry()
        pairs = list_employers(registry, ats=ats)
        if slug:
            pairs = [(a, e) for a, e in pairs if e.get("slug") == slug]
        with _gather_lock:
            _gather_state["total_employers"] = len(pairs)

        gather_registry(
            ats=ats,
            slug=slug,
            dry_run=dry_run,
            on_progress=on_progress,
        )
    except Exception as e:  # noqa: BLE001
        with _gather_lock:
            _gather_state["error"] = f"{type(e).__name__}: {e}"
    finally:
        with _gather_lock:
            _gather_state["running"] = False
            _gather_state["finished_at"] = datetime.now(timezone.utc).isoformat()
            _gather_state["current_employer"] = None


def _start_gather(
    ats: str | None = None,
    slug: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Kick off a gather run in a worker thread.

    Returns the initial state snapshot. Frontend polls /api/gather/status
    until `running` is False.
    """
    with _ferry_lock:
        if _ferry_state["running"]:
            raise DashboardError("The ferry is crossing — wait for it to finish.")
    with _gather_lock:
        if _gather_state["running"]:
            raise DashboardError("A gather run is already in progress.")
        _gather_state.update({
            "running": True,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "ats": ats,
            "slug": slug,
            "dry_run": dry_run,
            "current_employer": None,
            "completed_employers": 0,
            "total_employers": 0,
            "total_new": 0,
            "total_dupes": 0,
            "total_errors": 0,
            "summaries": [],
            "error": None,
        })
    threading.Thread(
        target=_gather_worker, args=(ats, slug, dry_run), daemon=True
    ).start()
    return _gather_status_snapshot()


def _judge_worker(
    limit: int,
    ats: str | None,
    slug: str | None,
    tier: list[str] | None,
) -> None:
    from datetime import datetime, timezone
    from charon.profile import load_profile
    from charon.screen import judge_batch

    def on_progress(result: dict[str, Any]) -> None:
        status = result.get("screened_status")
        with _judge_lock:
            _judge_state["processed"] += 1
            # A result with an "error" key means judge_one_id failed
            # before writing — the DB never sets judged_at. Bucket as
            # "skipped" instead of "refused" so the dashboard count
            # reflects real outcomes, not error-disguised-as-refusal.
            if result.get("error"):
                _judge_state["skipped"] += 1
            elif status == "ready":
                _judge_state["ready_added"] += 1
            elif status == "rejected":
                _judge_state["refused_added"] += 1

    try:
        profile = load_profile()
        judge_batch(
            ats=ats,
            slug=slug,
            tier=tier,
            limit=limit,
            profile=profile,
            on_progress=on_progress,
        )
    except Exception as e:  # noqa: BLE001
        with _judge_lock:
            _judge_state["error"] = f"{type(e).__name__}: {e}"
    finally:
        with _judge_lock:
            _judge_state["running"] = False
            _judge_state["finished_at"] = datetime.now(timezone.utc).isoformat()


def _start_judge_batch(
    limit: int,
    ats: str | None = None,
    slug: str | None = None,
    tier: list[str] | None = None,
) -> dict[str, Any]:
    """Kick off a judge batch in a worker thread.

    Returns the initial state snapshot. Frontend polls /api/judge/status
    until `running` is False to find out when it finishes.
    """
    from datetime import datetime, timezone

    if limit < 1 or limit > 500:
        raise DashboardError("limit must be between 1 and 500.")
    with _ferry_lock:
        if _ferry_state["running"]:
            raise DashboardError("The ferry is crossing — wait for it to finish.")
    with _judge_lock:
        if _judge_state["running"]:
            raise DashboardError("A judge batch is already running.")
        _judge_state.update({
            "running": True,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "limit": limit,
            "processed": 0,
            "ready_added": 0,
            "refused_added": 0,
            "skipped": 0,
            "error": None,
        })
    threading.Thread(
        target=_judge_worker, args=(limit, ats, slug, tier), daemon=True
    ).start()
    return _judge_status_snapshot()


# ── the ferry ────────────────────────────────────────────────────────
# One chained crossing: gather → cull → enrich in a single worker thread,
# then PAUSE (thread ends, phase='awaiting_judge') until the user confirms
# the paid Sonnet judge leg. The judge leg runs in its own thread.
#
# The legacy per-stage jobs above stay for the CLI and Don's fork; the
# dashboard UI only drives the ferry.

# Real-world judge cost per row, measured 2026-08-25 against the imported
# board pool (avg ~5.4k-char descriptions): each row is FOUR Sonnet calls,
# each re-sending the posting, plus the resume on the match call. The old
# $0.02–$0.05 figure was calibrated on shorter curated-board postings and
# under-billed a $20 refill by half.
_JUDGE_COST_LOW = 0.08
_JUDGE_COST_HIGH = 0.11
# Fallback per-row wall-clock seconds, used only until the DB has enough judge
# history to measure. These were guesses (3-6s) that ran 4x optimistic for
# months: real throughput on the portal was 17.5s a row. Measured now, see
# _measured_judge_seconds().
_JUDGE_SECS_LOW = 8
_JUDGE_SECS_HIGH = 20
# Completion gaps longer than this mean the batch stopped and another started
# later — a pause, not a slow row.
_JUDGE_GAP_CEILING_SECS = 600
_JUDGE_HISTORY_ROWS = 120

_ferry_lock = threading.Lock()


def _fresh_ferry_state() -> dict[str, Any]:
    return {
        "running": False,
        "phase": "idle",  # idle|gather|cull|enrich|awaiting_judge|judge|done|error
        "run_id": None,  # ties the status file to this crossing
        "started_at": None,
        "finished_at": None,
        "error": None,
        # Sub-dicts mirror the legacy per-job status shapes.
        "gather": {
            "completed_employers": 0,
            "total_employers": 0,
            "total_new": 0,
            "total_dupes": 0,
            "total_errors": 0,
        },
        "cull": {"limit": 0, "processed": 0, "passed": 0, "refused": 0, "errors": 0},
        "enrich": {
            "limit": 0,
            "processed": 0,
            "recovered": 0,
            "paid": 0,
            "closed": 0,
            "failed": 0,
        },
        "judge": {
            "limit": 0,
            "processed": 0,
            "ready_added": 0,
            "refused_added": 0,
            "skipped": 0,
        },
        # Filled when the chain pauses at the judge gate.
        "judgeable_count": 0,
        "cost_low": 0.0,
        "cost_high": 0.0,
        "est_minutes_low": 0,
        "est_minutes_high": 0,
    }


_ferry_state: dict[str, Any] = _fresh_ferry_state()

# A harvest walks ~1,100 boards and is the heavy stage. Once a day is plenty,
# and a second click inside that window was usually an accident.
HARVEST_COOLDOWN_HOURS = 24


def _last_harvest_at() -> str | None:
    """ISO timestamp of the last harvest: the newest discovered_at or
    last_seen_at across all rows (last_seen_at moves on every harvest, even
    one that found nothing new)."""
    from charon.db import get_connection

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT MAX(discovered_at), MAX(last_seen_at) FROM discoveries"
        ).fetchone()
    finally:
        conn.close()
    stamps = [x for x in (row[0], row[1]) if x]
    return max(stamps) if stamps else None


def _harvest_cooldown(last: str | None, now: datetime | None = None) -> dict[str, Any]:
    """Is a fresh harvest allowed yet? `last` is an ISO timestamp or None."""
    now = now or datetime.now(timezone.utc)
    out: dict[str, Any] = {
        "last_harvest_at": last,
        "age_hours": None,
        "blocked": False,
        "next_at": None,
    }
    if not last:
        return out
    try:
        then = datetime.fromisoformat(last)
    except (TypeError, ValueError):
        return out
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    age = (now - then).total_seconds() / 3600.0
    out["age_hours"] = round(age, 1)
    if age < HARVEST_COOLDOWN_HOURS:
        out["blocked"] = True
        out["next_at"] = (then + timedelta(hours=HARVEST_COOLDOWN_HOURS)).isoformat()
    return out


def _ferry_status_snapshot() -> dict[str, Any]:
    with _ferry_lock:
        snap = dict(_ferry_state)
        for k in ("gather", "cull", "enrich", "judge"):
            snap[k] = dict(snap[k])
        return snap


def _pipeline_busy() -> str | None:
    """Name of whichever pipeline job is currently running, or None.

    Checked before starting a ferry (either leg). Single-user dashboard:
    the check-then-start gap is a benign race, not worth a global lock.
    A crossing launched outside the dashboard counts too.
    """
    try:
        _adopt_foreign_crossing()
    except Exception:  # noqa: BLE001 - a bad status file must not block the pipeline
        pass
    for name, lock, state in (
        ("ferry", _ferry_lock, _ferry_state),
        ("gather", _gather_lock, _gather_state),
        ("cull", _cull_lock, _cull_state),
        ("enrich", _enrich_lock, _enrich_state),
        ("judge", _judge_lock, _judge_state),
    ):
        with lock:
            if state["running"]:
                return name
    return None


def _count_judgeable() -> int:
    """COUNT of what the judge picker will grab. Lives in charon.crossing so
    the child process and the dashboard share one predicate; kept here as a
    name because the gate code (and tests) reach for it."""
    from charon.crossing import count_judgeable

    return count_judgeable()


def _measured_judge_seconds() -> tuple[float, float] | None:
    """Wall-clock seconds per row, measured from recent judging.

    Reads completion timestamps from the last `_JUDGE_HISTORY_ROWS` paid
    judgements and takes the spread of the gaps between them. Because those
    gaps already include however much parallelism was in play, this must NOT
    be divided by the worker count — doing that by hand, against a guessed
    per-row latency, is what made the old estimate promise 4-7 minutes for a
    batch that took 85.

    Returns (low, high) seconds per row, or None without enough history.
    """
    from charon.db import get_connection

    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT judged_at FROM discoveries "
            "WHERE judged_at IS NOT NULL "
            "  AND judgement_reason NOT LIKE '[cull]%' "
            "  AND judgement_reason NOT LIKE '[prune]%' "
            "ORDER BY judged_at DESC LIMIT ?",
            (_JUDGE_HISTORY_ROWS,),
        ).fetchall()
    except Exception:  # noqa: BLE001 — an estimate is never worth an error
        return None
    finally:
        conn.close()

    stamps: list[datetime] = []
    for (raw,) in rows:
        try:
            stamps.append(datetime.fromisoformat(raw))
        except (TypeError, ValueError):
            continue
    if len(stamps) < 12:
        return None

    stamps.sort()
    gaps = sorted(
        gap
        for a, b in zip(stamps, stamps[1:])
        if 0 < (gap := (b - a).total_seconds()) <= _JUDGE_GAP_CEILING_SECS
    )
    if len(gaps) < 10:
        return None

    def pct(p: float) -> float:
        return gaps[min(len(gaps) - 1, int(p * len(gaps)))]

    low, high = pct(0.25), pct(0.75)
    if high < low:
        low, high = high, low
    return max(0.5, low), max(1.0, high)


def _ferry_judge_estimates(n: int) -> dict[str, Any]:
    """Cost + wall-time estimate for judging n rows, from measured throughput."""
    measured = _measured_judge_seconds()
    if measured:
        secs_low, secs_high = measured
        basis = "measured"
    else:
        secs_low, secs_high = float(_JUDGE_SECS_LOW), float(_JUDGE_SECS_HIGH)
        basis = "estimated"
    return {
        "judgeable_count": n,
        "cost_low": round(n * _JUDGE_COST_LOW, 2),
        "cost_high": round(n * _JUDGE_COST_HIGH, 2),
        "secs_per_row_low": round(secs_low, 1),
        "secs_per_row_high": round(secs_high, 1),
        "time_basis": basis,
        "est_minutes_low": max(1, round(n * secs_low / 60)) if n else 0,
        "est_minutes_high": max(1, round(n * secs_high / 60)) if n else 0,
    }


def _ferry_fail(msg: str) -> None:
    with _ferry_lock:
        _ferry_state["phase"] = "error"
        _ferry_state["error"] = msg
        _ferry_state["running"] = False
        _ferry_state["finished_at"] = datetime.now(timezone.utc).isoformat()


_FERRY_STAGES = ("gather", "cull", "enrich", "judge")

# The crossing (gather -> cull -> enrich) runs as a child process so a
# memory-cap kill takes the crossing, not the dashboard. See charon.crossing.
_CROSSING_POLL_SECS = 1.0
_crossing_proc: Any = None  # Popen-like: poll() -> None | int


def _crossing_status_path() -> Path:
    from charon.crossing import default_status_path

    return default_status_path()


def _spawn_crossing(start_stage: str, status_path: Path, run_id: str) -> Any:
    """Launch `charon crossing` as its own process. Returns a Popen.

    The child inherits this process's environment, so the API keys the
    service unit provides reach it without touching the key drop-ins.
    Its stdout/stderr append to crossing.log beside the status file.
    """
    from charon.crossing import LOG_FILENAME

    cmd = [
        sys.executable, "-m", "charon.cli", "crossing",
        "--from", start_stage,
        "--status-file", str(status_path),
        "--run-id", run_id,
    ]
    status_path.parent.mkdir(parents=True, exist_ok=True)
    log_path = status_path.with_name(LOG_FILENAME)
    with open(log_path, "ab") as log:
        log.write(f"\n--- {datetime.now(timezone.utc).isoformat()} crossing from {start_stage} ({run_id})\n".encode())
        return subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            close_fds=True,
        )


def _absorb_crossing_status(status_path: Path) -> dict[str, Any] | None:
    """Copy the child's latest status into _ferry_state. Ignores a file
    from some other run (stale, or a hand-run `charon crossing`)."""
    from charon.crossing import read_status

    doc = read_status(status_path)
    if doc is None:
        return None
    with _ferry_lock:
        if doc.get("run_id") != _ferry_state.get("run_id"):
            return None
        for key in ("phase", "error", "judgeable_count"):
            if key in doc:
                _ferry_state[key] = doc[key]
        for stage in ("gather", "cull", "enrich"):
            if isinstance(doc.get(stage), dict):
                _ferry_state[stage] = dict(doc[stage])
    return doc


def _finish_crossing(returncode: int | None) -> None:
    """Settle _ferry_state once the child is gone.

    A child that died mid-stage never writes a terminal phase, so the
    phase is still a stage name here: that is the memory-cap kill, and the
    message says so. A clean finish at the gate gets its price estimate.
    """
    with _ferry_lock:
        phase = _ferry_state["phase"]
        error = _ferry_state["error"]
    if phase in ("gather", "cull", "enrich") or (returncode not in (0, None) and phase not in ("error",)):
        if returncode is None:
            how = "process gone, no exit code"
        elif returncode in (-9, 137):
            how = "killed, most likely out of memory"
        elif returncode < 0:
            how = f"killed by signal {-returncode}"
        else:
            how = f"exit code {returncode}"
        _ferry_fail(
            f"The crossing died during {phase} ({how}). Everything it saved is "
            f"kept; start again from '{phase}' to pick up where it stopped."
            + (f" Last error: {error}" if error else "")
        )
        return
    estimates: dict[str, Any] = {}
    if phase == "awaiting_judge":
        try:
            estimates = _ferry_judge_estimates(_count_judgeable())
        except Exception:  # noqa: BLE001 - an estimate is never worth an error
            estimates = {}
    with _ferry_lock:
        _ferry_state.update(estimates)
        if phase == "awaiting_judge" and estimates.get("judgeable_count") == 0:
            _ferry_state["phase"] = "done"
        _ferry_state["running"] = False
        _ferry_state["finished_at"] = _ferry_state.get("finished_at") or datetime.now(
            timezone.utc
        ).isoformat()


def _crossing_monitor(proc: Any, status_path: Path) -> None:
    """Follow the child: absorb its status until it exits, then settle."""
    global _crossing_proc
    try:
        while True:
            rc = proc.poll()
            _absorb_crossing_status(status_path)
            if rc is not None:
                break
            time.sleep(_CROSSING_POLL_SECS)
        _absorb_crossing_status(status_path)
        _finish_crossing(rc)
    except Exception as e:  # noqa: BLE001
        _ferry_fail(f"crossing monitor: {type(e).__name__}: {e}")
    finally:
        _crossing_proc = None


class _PidWatch:
    """Popen stand-in for a crossing the dashboard did not launch itself
    (it was restarted underneath a running child). poll() can only say
    alive or gone; the exit code is unknown."""

    def __init__(self, pid: int):
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        from charon.crossing import pid_alive

        if self.returncode is None and not pid_alive(self.pid):
            self.returncode = 0
        return self.returncode


def _adopt_foreign_crossing() -> bool:
    """If a crossing this dashboard did not launch is running (the nightly
    timer, or `charon crossing` by hand), follow it as if it were ours, so
    the page shows it and nobody starts a second one on top. Returns True
    when something was adopted."""
    global _crossing_proc
    from charon.crossing import pid_alive, read_status

    with _ferry_lock:
        if _ferry_state["running"]:
            return False
        own = _ferry_state.get("run_id")
    status_path = _crossing_status_path()
    doc = read_status(status_path)
    if not doc or not doc.get("running") or doc.get("run_id") == own:
        return False
    pid = doc.get("pid")
    if not isinstance(pid, int) or not pid_alive(pid):
        return False
    with _ferry_lock:
        if _ferry_state["running"]:
            return False
        _ferry_state.clear()
        _ferry_state.update(_fresh_ferry_state())
        _ferry_state["run_id"] = doc.get("run_id")
        _ferry_state["started_at"] = doc.get("started_at")
        _ferry_state["running"] = True
    _absorb_crossing_status(status_path)
    watch = _PidWatch(pid)
    _crossing_proc = watch
    threading.Thread(target=_crossing_monitor, args=(watch, status_path), daemon=True).start()
    return True


def _restore_crossing_state() -> None:
    """On dashboard start, pick the last crossing back up from its status file.

    A parked judge gate survives a restart this way (it used to be
    forgotten). A crossing still running under a live pid is adopted and
    watched; one whose pid is gone but never finished is reported as died.
    """
    global _crossing_proc
    from charon.crossing import pid_alive, read_status

    status_path = _crossing_status_path()
    doc = read_status(status_path)
    if doc is None:
        return
    with _ferry_lock:
        if _ferry_state["running"]:
            return
        _ferry_state.clear()
        _ferry_state.update(_fresh_ferry_state())
        _ferry_state["run_id"] = doc.get("run_id")
        _ferry_state["started_at"] = doc.get("started_at")
        _ferry_state["finished_at"] = doc.get("finished_at")
    _absorb_crossing_status(status_path)
    if doc.get("running"):
        pid = doc.get("pid")
        if isinstance(pid, int) and pid_alive(pid):
            with _ferry_lock:
                _ferry_state["running"] = True
            watch = _PidWatch(pid)
            _crossing_proc = watch
            threading.Thread(
                target=_crossing_monitor, args=(watch, status_path), daemon=True
            ).start()
        else:
            _finish_crossing(None)
        return
    _finish_crossing(0)


def _ferry_judge_worker(limit: int | None = None) -> None:
    """The paid leg: judge up to `limit` rows (None = everything judgeable).

    After a partial batch the gate re-parks with whoever's left, so
    judging in affordable chunks never loses the pending-confirm state.
    """
    from charon.profile import load_profile
    from charon.screen import judge_batch

    def on_progress(result: dict[str, Any]) -> None:
        status = result.get("screened_status")
        with _ferry_lock:
            j = _ferry_state["judge"]
            j["processed"] += 1
            if result.get("error"):
                j["skipped"] += 1
            elif status == "ready":
                j["ready_added"] += 1
            elif status == "rejected":
                j["refused_added"] += 1

    try:
        profile = load_profile()
        judge_batch(limit=limit, profile=profile, on_progress=on_progress)
    except Exception as e:  # noqa: BLE001
        with _ferry_lock:
            _ferry_state["error"] = f"{type(e).__name__}: {e}"
    finally:
        remaining = 0
        estimates: dict[str, Any] = {}
        with _ferry_lock:
            errored = _ferry_state["error"] is not None
        if not errored:
            try:
                remaining = _count_judgeable()
                estimates = _ferry_judge_estimates(remaining)
            except Exception:  # noqa: BLE001 — fall through to 'done'
                remaining = 0
        with _ferry_lock:
            if _ferry_state["error"]:
                _ferry_state["phase"] = "error"
            elif remaining > 0:
                _ferry_state.update(estimates)
                _ferry_state["phase"] = "awaiting_judge"
            else:
                _ferry_state["phase"] = "done"
            _ferry_state["running"] = False
            _ferry_state["finished_at"] = datetime.now(timezone.utc).isoformat()


def _start_ferry(start_stage: str = "gather", *, force: bool = False) -> dict[str, Any]:
    """Launch the crossing, optionally skipping straight to a later stage.

    A new ferry supersedes any pending judge gate. Stages before the gate
    run in a child process (see charon.crossing); "judge" just re-derives
    the gate from the database, which is instant and stays in-process.

    A fresh harvest is refused inside HARVEST_COOLDOWN_HOURS of the last
    one unless `force` is set; the later stages are never rate-limited.
    """
    global _crossing_proc
    if start_stage not in _FERRY_STAGES:
        raise DashboardError(f"Unknown ferry stage: {start_stage!r}")
    if start_stage == "gather" and not force:
        cd = _harvest_cooldown(_last_harvest_at())
        if cd["blocked"]:
            age = cd["age_hours"] or 0.0
            ago = f"{round(age * 60)} min" if age < 1 else f"{age:g}h"
            raise DashboardError(
                f"Harvested {ago} ago. The harvest runs once a day; "
                f"the next one is allowed at {cd['next_at'][:16].replace('T', ' ')} UTC. "
                "The 'to cull' and 'to enrich' links still work now."
            )
    busy = _pipeline_busy()
    if busy == "ferry":
        raise DashboardError("The ferry is already crossing.")
    if busy:
        raise DashboardError(f"A {busy} job is already running — wait for it.")

    run_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    with _ferry_lock:
        _ferry_state.clear()
        _ferry_state.update(_fresh_ferry_state())
        _ferry_state["run_id"] = run_id
        _ferry_state["phase"] = start_stage
        _ferry_state["started_at"] = now

    if start_stage == "judge":
        # No stage work: count the gate and park (or finish) right away.
        try:
            n = _count_judgeable()
            estimates = _ferry_judge_estimates(n)
        except Exception as e:  # noqa: BLE001
            _ferry_fail(f"judge count failed: {type(e).__name__}: {e}")
            return _ferry_status_snapshot()
        with _ferry_lock:
            _ferry_state.update(estimates)
            _ferry_state["phase"] = "awaiting_judge" if n > 0 else "done"
            _ferry_state["running"] = False
            _ferry_state["finished_at"] = datetime.now(timezone.utc).isoformat()
        return _ferry_status_snapshot()

    status_path = _crossing_status_path()
    try:
        # Clear the previous run's file so a stale "awaiting_judge" is never
        # read as this run's result before the child writes its first line.
        if status_path.exists():
            status_path.unlink()
        proc = _spawn_crossing(start_stage, status_path, run_id)
    except Exception as e:  # noqa: BLE001
        _ferry_fail(f"could not launch the crossing: {type(e).__name__}: {e}")
        return _ferry_status_snapshot()

    with _ferry_lock:
        _ferry_state["running"] = True
    _crossing_proc = proc
    threading.Thread(target=_crossing_monitor, args=(proc, status_path), daemon=True).start()
    return _ferry_status_snapshot()


def _api_canary() -> None:
    """One-token Anthropic call (~$0.0001) to fail fast before a batch.

    Raises DashboardError with a plain-language message when the account
    can't pay — a $20 refill once drained mid-batch and the next click
    silently skipped 300 rows; this turns that into an immediate answer.
    """
    from charon.ai import MODEL, get_client

    try:
        client = get_client()
        client.messages.create(
            model=MODEL,
            max_tokens=1,
            messages=[{"role": "user", "content": "hi"}],
        )
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "credit balance" in msg.lower():
            raise DashboardError(
                "Anthropic balance is empty — the ferryman's purse is bare. "
                "Top up at console.anthropic.com, then judge."
            ) from e
        raise DashboardError(f"Anthropic API check failed: {msg[:160]}") from e


def _start_ferry_judge(limit: int | None = None) -> dict[str, Any]:
    """Launch the paid judge leg — only valid while paused at the gate.

    `limit` judges just that many (highest-priority first per the judge
    picker's ordering); None judges the whole gate. A partial batch
    returns to the gate with the remainder when it finishes.
    """
    if limit is not None and limit < 1:
        raise DashboardError("Judge batch size must be at least 1.")
    busy = _pipeline_busy()
    if busy:
        raise DashboardError(f"A {busy} job is already running — wait for it.")
    with _ferry_lock:
        if _ferry_state["phase"] != "awaiting_judge":
            raise DashboardError("The ferry isn't waiting at the judge gate.")
    _api_canary()
    n = _count_judgeable()  # fresh count; no DB I/O under the lock
    batch = min(limit, n) if limit is not None else n
    with _ferry_lock:
        if _ferry_state["phase"] != "awaiting_judge":
            raise DashboardError("The ferry isn't waiting at the judge gate.")
        _ferry_state["judge"] = {
            "limit": batch,
            "processed": 0,
            "ready_added": 0,
            "refused_added": 0,
            "skipped": 0,
        }
        _ferry_state["running"] = True
        _ferry_state["phase"] = "judge"
        _ferry_state["error"] = None
        _ferry_state["finished_at"] = None
    threading.Thread(
        target=_ferry_judge_worker,
        args=(limit if limit is not None and limit < n else None,),
        daemon=True,
    ).start()
    return _ferry_status_snapshot()


def _generate_judge_prompt(limit: int, tier: list[str] | None = None) -> dict[str, Any]:
    """Build a self-contained prompt for Claude Code to judge a batch of
    discoveries without using the Charon API key. Returns the prompt
    text + the discovery IDs included + a generated batch ID.

    The prompt embeds: condensed analyzer instructions, the candidate's
    profile context (target_roles, dealbreakers, etc.), a resume
    excerpt, the discoveries to judge, the strict JSON output schema,
    and the SSH-write command for writing results back to the live DB.
    """
    import uuid
    from charon.db import get_unjudged_discoveries
    from charon.profile import load_profile
    from charon.resume_match import load_resume_text

    if limit < 1 or limit > 25:
        raise DashboardError("limit must be between 1 and 25 (paste size).")

    targets = get_unjudged_discoveries(tier=tier, limit=limit)
    if not targets:
        raise DashboardError("Nothing to judge — the unjudged pool is empty.")

    try:
        profile = load_profile()
    except Exception as e:  # noqa: BLE001
        raise DashboardError(f"Profile error: {e}") from e

    # The paste prompt covers a mixed batch, so it uses the IR résumé.
    from charon.resumes import load_resume_for

    _, loaded = load_resume_for(profile if isinstance(profile, dict) else None)
    resume_text = loaded or ""
    if len(resume_text) > 3500:
        resume_text = resume_text[:3500].rstrip() + "\n\n[truncated]"

    target_roles = profile.get("target_roles") or []
    dealbreakers = profile.get("dealbreakers") or []
    yellow_flags = profile.get("yellow_flags") or []
    green_flags = profile.get("green_flags") or []

    batch_id = uuid.uuid4().hex[:12]
    batch_ids = [t["id"] for t in targets]

    # Discovery blocks — id + company + role + location + description.
    # Cap each description so the prompt stays manageable.
    discovery_blocks: list[str] = []
    for t in targets:
        desc = (t.get("full_description") or "").strip()
        if len(desc) > 4500:
            desc = desc[:4500].rstrip() + "\n[description truncated]"
        block = (
            f"--- DISCOVERY id={t['id']} ---\n"
            f"Company: {t.get('company','')}\n"
            f"Role: {t.get('role','')}\n"
            f"Location: {t.get('location') or '(not specified)'}\n"
            f"ATS: {t.get('ats') or '?'}\n\n"
            f"Posting:\n{desc}"
        )
        discovery_blocks.append(block)
    discoveries_section = "\n\n".join(discovery_blocks)

    target_roles_str = "\n".join(f"  - {r}" for r in target_roles) or "  (none)"
    dealbreakers_str = "\n".join(f"  - {d}" for d in dealbreakers) or "  (none)"
    yellow_str = "\n".join(f"  - {f}" for f in yellow_flags) or "  (none)"
    green_str = "\n".join(f"  - {f}" for f in green_flags) or "  (none)"

    ingest_cmd = (
        "ssh root@ops \"ssh 192.168.14.149 sudo -u charon "
        "/home/charon/venv/bin/python /opt/charon-src/scripts/judge_ingest.py\""
    )

    prompt = f"""# Charon paste-judge — batch {batch_id} ({len(targets)} discoveries)

You are Charon's batch judge. Score each posting below on four
dimensions and write the JSON result back to Charon's database via
the SSH command at the end. The candidate is DeAnna Shanks (security
analyst, defensive-leaning, remote-only US).

## SCORING DIMENSIONS

For each discovery, produce four scores 0-100:

**ghost_score** (lower = better, 0 = clearly real, 100 = clearly fake):
  - Vague/generic description with no role specifics → high
  - No salary band anywhere → moderate increase
  - Posting language matches "we're hiring rockstars / ninjas" stock
    cliches → moderate increase
  - Specific tech stack + concrete day-to-day + recent dates → low
  - Cap at 100 if posting reads "no longer accepting applications"
    or similar closure language

**redflag_score** (lower = better):
  - Count dealbreaker hits (each hit = ~25 points; multiple hits cap
    at 100). Dealbreakers list:
{dealbreakers_str}
  - Yellow flags add 5-10 each (these are concerns, not blockers):
{yellow_str}
  - Green flags REDUCE score 5-10 each:
{green_str}
  - Also capture each hit by category in judgement_detail.redflags

**alignment_score** (higher = better, 0-100):
  - How closely does the role fit the candidate's target_roles?
{target_roles_str}
  - Direct match (role title in the list) → 80-95
  - Adjacent (related defensive security role) → 60-80
  - Stretch (broader security but plausible) → 40-60
  - Mismatch (offensive security, dev-heavy, GRC when target is SOC, etc.) → 0-40
  - Capture `closest_target` (best-fit entry from target_roles) in
    judgement_detail.role_alignment
  - **Hard floor: alignment < 50 will be auto-refused regardless of
    other scores. Use 50 as the line for "is this a security role
    she'd actually want?"**

**resume_match_score** (higher = better, 0-100):
  - Overlap between the candidate's resume (below) and what the
    posting actually asks for
  - direct match (4-6+ years matching the asks) → 75-95
  - adjacent (transferable skills cover most asks) → 55-75
  - stretch (significant gaps but story to tell) → 35-55
  - mismatch (asks for fundamentally different background) → 0-35
  - Capture `match_type` (direct/adjacent/stretch/mismatch) in
    judgement_detail.resume_match

## CANDIDATE RESUME (source of truth — don't invent beyond this)

{resume_text or '(no resume available — use generic security-analyst defaults)'}

## DISCOVERIES TO JUDGE

{discoveries_section}

## REQUIRED OUTPUT

A single JSON object with EXACTLY this shape (no markdown fences in the actual file you ingest):

```json
{{
  "batch_id": "{batch_id}",
  "judgements": [
    {{
      "discovery_id": <int>,
      "ghost_score": <0-100>,
      "redflag_score": <0-100>,
      "alignment_score": <0-100>,
      "resume_match_score": <0-100>,
      "judgement_reason": "1-2 sentences for why this scored where it did",
      "judgement_detail": {{
        "ghostbust": {{ "ghost_score": <int>, "signals": [], "summary": "..." }},
        "redflags": {{
          "redflag_score": <int>,
          "dealbreakers_found": [{{"flag": "...", "evidence": "...", "interpretation": "..."}}],
          "yellow_flags_found": [...],
          "green_flags_found": [...],
          "summary": "..."
        }},
        "role_alignment": {{
          "alignment_score": <int>,
          "closest_target": "...",
          "overlap": ["..."],
          "gaps": ["..."],
          "assessment": "1-2 sentences"
        }},
        "resume_match": {{
          "match_score": <int>,
          "match_type": "direct|adjacent|stretch|mismatch",
          "overlap": ["..."],
          "gaps": ["..."],
          "transferable": ["..."],
          "summary": "..."
        }}
      }}
    }}
  ]
}}
```

## INGEST STEP — WRITE THE RESULT BACK TO CHARON

After producing the JSON, save it to `/tmp/charon-judge-{batch_id}.json`,
then run this command from DeAnna's PC to write the results into the
live portal DB:

```bash
cat /tmp/charon-judge-{batch_id}.json | {ingest_cmd}
```

The ingest script will:
- Parse + validate the JSON
- Compute combined_score from her profile's judge.weights
  (ghost 0.15, redflag 0.20, alignment 0.25, resume 0.40)
- Apply alignment_floor=50 (auto-refuse below) and threshold=60
- Apply dealbreaker auto-refuse (any dealbreaker = rejected regardless of combined)
- Write each row's scores + screened_status + judged_at to the live DB
- Print "OK #1234 ready 75.5" or "ERR #1234 reason" per row, then a summary

After it finishes, tell DeAnna: "Done — N ready, M rejected. Refresh
Charon to see updated counts."

Discovery IDs in this batch: {batch_ids}
"""

    return {
        "batch_id": batch_id,
        "batch_size": len(targets),
        "discovery_ids": batch_ids,
        "prompt": prompt,
    }


def _ghost_check() -> dict[str, Any]:
    """Run the stale-applications sweep from the dashboard.

    Reads `applications.ghosted_after_days` from the profile (default 21),
    flips qualifying rows to 'ghosted', and returns a summary of what was
    touched alongside the refreshed applications list.
    """
    from charon.apply import ApplyError, check_ghosted
    from charon.profile import load_profile

    try:
        prof = load_profile()
    except Exception as e:  # noqa: BLE001
        raise DashboardError(f"Profile error: {e}") from e

    days = int((prof.get("applications") or {}).get("ghosted_after_days", 21))
    try:
        ghosted = check_ghosted(days)
    except ApplyError as e:
        raise DashboardError(str(e)) from e

    return {
        "days": days,
        "ghosted": [
            {"id": app["id"], "company": app["company"], "role": app["role"]}
            for app in ghosted
        ],
        "count": len(ghosted),
    }


def _update_status(app_id: int, status: str) -> dict[str, Any]:
    """Bridge for updating an application's status from the dashboard."""
    from charon.db import VALID_STATUSES, get_application, update_application_status

    if status not in VALID_STATUSES:
        raise DashboardError(
            f"Invalid status '{status}'. "
            f"Valid: {', '.join(sorted(VALID_STATUSES))}"
        )
    ok = update_application_status(app_id, status)
    if not ok:
        raise DashboardError(f"No application with id {app_id}.")
    app = get_application(app_id) or {}
    return {"id": app_id, "status": app.get("status")}


def _parse_salary_data(raw: Any) -> dict[str, Any] | None:
    """Parse the JSON blob from discoveries.salary_data, tolerating
    nulls and malformed rows."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


_OFFERING_OPEN_ORDER = (".html", ".md", ".pdf", ".docx")


def _offering_file(offerings_path: str, stem: str) -> str | None:
    """Filename to open for <stem> in an offering, or None if none exists.

    Rendered HTML wins, then markdown, then a finished .pdf or .docx — forge
    attaches a .docx résumé as-is, which never gets an HTML render.
    """
    try:
        folder = Path(offerings_path)
        for ext in _OFFERING_OPEN_ORDER:
            if (folder / f"{stem}{ext}").exists():
                return f"{stem}{ext}"
    except OSError:
        return None
    return None


def _offering_has(offerings_path: str, stem: str) -> bool:
    """True if <stem> exists in any openable form. Used to decide which
    'Open' buttons to show (resume always; cover letter only when petition
    ran)."""
    return _offering_file(offerings_path, stem) is not None


def _letter_flags(offerings_path: str | None) -> dict[str, Any]:
    """What the claim check left in the saved letter, for the card's warning.

    letter_flags: None = no check on file (older letter), -1 = the check
    failed to run, otherwise how many problems are still in the letter.
    """
    from charon.letter_check import flag_count, read_report

    report = read_report(offerings_path)
    count = flag_count(report)
    items: list[str] = []
    if report and count:
        if count == -1:
            items = [f"Claim check didn't run: {report.get('error') or 'unknown error'}"]
        else:
            items = [f"Not on résumé: \"{c.get('quote')}\"" for c in report.get("unsupported") or []]
            items += [f"{s.get('pattern')}: \"{s.get('quote')}\"" for s in report.get("style") or []]
    return {"letter_flags": count, "letter_flag_items": items}


DESCRIPTION_PREVIEW_CHARS = 600


def _summarize_discovery(
    r: dict[str, Any],
    *,
    preview_chars: int | None = None,
    include_digest: bool = True,
) -> dict[str, Any]:
    """Cherry-pick fields the dashboard cares about — keeps the JSON tight.

    Two levers keep list payloads small, both served on demand by
    /api/detail/<id> when a reader actually opens a card:

    - `preview_chars` truncates full_description.
    - `include_digest=False` drops judgement_digest, the analyzer detail
      (flag evidence, ghost signals). At ~13KB a row it was 94% of the
      Refused tab's 4MB response — 200 rows of it, re-downloaded and
      re-rendered on every window switch.
    """
    from charon.contacts import CONTACTS_FILENAME

    offerings_path = r.get("offerings_path")
    has_contacts = False
    has_salary = False
    has_resume = False
    has_letter = False
    if offerings_path:
        try:
            has_contacts = (Path(offerings_path) / CONTACTS_FILENAME).exists()
        except OSError:
            has_contacts = False
        try:
            from charon.salary import SALARY_FILENAME
            has_salary = (Path(offerings_path) / SALARY_FILENAME).exists()
        except OSError:
            has_salary = False
        has_resume = _offering_has(offerings_path, "resume")
        has_letter = _offering_has(offerings_path, "cover_letter")

    # Parse judgement_detail if it's structured JSON; surface a digest the UI
    # can render without re-parsing the whole blob.
    judgement_digest = None
    detail_raw = r.get("judgement_detail")
    if detail_raw:
        try:
            parsed = json.loads(detail_raw)
            judgement_digest = _digest_judgement(parsed)
        except (TypeError, ValueError, json.JSONDecodeError):
            judgement_digest = None

    description = r.get("full_description") or ""
    full_len = len(description)
    truncated = preview_chars is not None and full_len > preview_chars
    if truncated:
        description = description[:preview_chars]

    return {
        "id": r["id"],
        "company": r["company"],
        "role": r["role"],
        "url": r["url"],
        "location": r.get("location"),
        "combined_score": _round1(r.get("combined_score")),
        "alignment_score": _round1(r.get("alignment_score")),
        "ghost_score": _round1(r.get("ghost_score")),
        "redflag_score": _round1(r.get("redflag_score")),
        "resume_match_score": _round1(r.get("resume_match_score")),
        "monoculture_score": _round1(r.get("monoculture_score")),
        "tier": r.get("tier"),
        "ats": r.get("ats"),
        "judged_at": r.get("judged_at"),
        "offerings_path": offerings_path,
        "forged_at": r.get("forged_at"),
        "petition_at": r.get("petition_at"),
        "has_contacts": has_contacts,
        "has_salary": has_salary,
        "has_resume": has_resume,
        "resume_file": _offering_file(offerings_path, "resume") if offerings_path else None,
        "has_letter": has_letter,
        "letter_file": _offering_file(offerings_path, "cover_letter") if offerings_path else None,
        **_letter_flags(offerings_path if has_letter else None),
        "salary_data": _parse_salary_data(r.get("salary_data")),
        # Detail-view fields — eager so click-to-expand is instant, but the
        # posting text is capped for list views (see preview_chars).
        "full_description": description,
        "description_chars": full_len,
        "description_truncated": truncated,
        "judgement_reason": r.get("judgement_reason"),
        "judgement_digest": judgement_digest if include_digest else None,
        "digest_deferred": not include_digest,
    }


def _digest_judgement(parsed: dict[str, Any]) -> dict[str, Any] | None:
    """Extract the human-useful bits from judgement_detail's JSON.

    Top-level analyzer keys per screen.py: 'ghostbust', 'redflags',
    'role_alignment', 'resume_match' (note plurals + 'role_alignment',
    not 'redflag' / 'alignment').
    """
    out: dict[str, Any] = {}

    ghost = parsed.get("ghostbust")
    if isinstance(ghost, dict):
        signals: list[dict[str, Any]] = []
        for s in ghost.get("signals") or []:
            if isinstance(s, dict):
                signals.append({
                    "severity": s.get("severity") or "info",
                    "category": s.get("category"),
                    "finding":  s.get("finding") or "",
                })
        if signals or ghost.get("summary"):
            out["ghost"] = {"summary": ghost.get("summary"), "signals": signals}

    def _flatten_flags(raw_list: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for item in (raw_list or []):
            if isinstance(item, dict):
                items.append({
                    "flag":           item.get("flag") or "",
                    "evidence":       item.get("evidence") or "",
                    "interpretation": item.get("interpretation") or "",
                })
            elif isinstance(item, str):
                items.append({"flag": item, "evidence": "", "interpretation": ""})
        return items

    red = parsed.get("redflags")
    if isinstance(red, dict):
        red_block = {
            "summary":      red.get("summary"),
            "dealbreakers": _flatten_flags(red.get("dealbreakers_found")),
            "yellow":       _flatten_flags(red.get("yellow_flags_found")),
            "green":        _flatten_flags(red.get("green_flags_found")),
        }
        if any(red_block[k] for k in ("dealbreakers", "yellow", "green")) or red_block["summary"]:
            out["redflags"] = red_block

    align = parsed.get("role_alignment")
    if isinstance(align, dict):
        align_block = {
            "closest_target": align.get("closest_target"),
            "overlap":        [str(d) for d in (align.get("overlap") or [])],
            "gaps":           [str(d) for d in (align.get("gaps") or [])],
            "stepping_stone": align.get("stepping_stone"),
            "assessment":     align.get("assessment"),
        }
        if any(align_block.values()):
            out["alignment"] = align_block

    rm = parsed.get("resume_match")
    if isinstance(rm, dict):
        rm_block = {
            "match_type":   rm.get("match_type"),
            "summary":      rm.get("summary"),
            "overlap":      [str(d) for d in (rm.get("overlap") or [])],
            "gaps":         [str(d) for d in (rm.get("gaps") or [])],
            "transferable": [str(d) for d in (rm.get("transferable") or [])],
        }
        if any(rm_block.values()):
            out["resume_match"] = rm_block

    mono = parsed.get("screening_monoculture")
    if isinstance(mono, dict):
        mono_signals: list[dict[str, Any]] = []
        for s in (mono.get("signals") or []):
            if isinstance(s, dict):
                mono_signals.append({
                    "category": s.get("category"),
                    "evidence": s.get("evidence") or "",
                    "risk":     s.get("risk"),
                })
        mono_block = {
            "summary":         mono.get("summary"),
            "score":           mono.get("monoculture_score"),
            "ats_risk":        mono.get("ats_risk"),
            "size_risk":       mono.get("size_risk"),
            "jd_pattern_risk": mono.get("jd_pattern_risk"),
            "signals":         mono_signals,
        }
        if mono_block["summary"] or mono_signals:
            out["monoculture"] = mono_block

    return out or None


def _round1(v: float | None) -> float | None:
    if v is None:
        return None
    return round(float(v), 1)


def _apply_to_discovery(discovery_id: int, notes: str | None) -> dict[str, Any]:
    """Bridge: record an application + flip the discovery's status.

    Delegates to the shared `apply.track_application_from_discovery`
    helper so the CLI's `apply --add --id <N>` and this dashboard path
    end up writing identical rows.
    """
    from charon.apply import ApplyError, track_application_from_discovery

    try:
        return track_application_from_discovery(discovery_id, notes=notes)
    except ApplyError as e:
        raise DashboardError(str(e)) from e


def _reject_discovery(discovery_id: int, reason: str | None) -> dict[str, Any]:
    """User-driven rejection ("Not for me"). Flips the discovery's status to
    'rejected' and stores the optional reason in judgement_reason.

    The reason is captured so future rejections can be pattern-matched
    (e.g. "no federal-adjacent roles") and filtered upstream — but that
    filter doesn't exist yet. For now we just persist what the user said.
    """
    from charon.db import get_discovery, mark_discovery_rejected

    discovery = get_discovery(discovery_id)
    if discovery is None:
        raise DashboardError(f"No discovery with id {discovery_id}.")
    if discovery.get("screened_status") == "applied":
        raise DashboardError(
            f"Discovery #{discovery_id} was already applied to; can't reject it."
        )

    cleaned = (reason or "").strip() or None
    mark_discovery_rejected(discovery_id, cleaned)
    return {"id": discovery_id, "reason": cleaned}


def _provision_discovery(discovery_id: int) -> dict[str, Any]:
    """Bridge: write the blank letter template for a discovery.

    Same code as `charon provision` (charon.prep). Free and fast; contacts,
    which address the letter, are searched first by _start_prep when the
    company has none.
    """
    from charon.db import get_discovery
    from charon.prep import prep_discovery
    from charon.profile import load_profile

    discovery = get_discovery(discovery_id)
    if discovery is None:
        raise DashboardError(f"No discovery with id {discovery_id}.")
    try:
        profile = load_profile()
    except Exception as e:  # noqa: BLE001
        raise DashboardError(f"Profile error: {e}") from e

    summary = prep_discovery(discovery, profile)
    summary["ok"] = bool(summary.get("letter_path"))
    return summary


# ── Prep: contacts first (if the company has none), then the letter ──
# The contacts search outlasts Cloudflare's 100-second request limit, so when
# one is needed the whole prep runs on a thread and the page polls. Without
# one, prep is instant and answers inline.

PREP_CONTACTS_WAIT_SECONDS = 15 * 60

_prep_lock = threading.Lock()
_prep_jobs: dict[int, dict[str, Any]] = {}


def _prep_job_running(discovery_id: int) -> bool:
    with _prep_lock:
        return bool((_prep_jobs.get(discovery_id) or {}).get("running"))


def _prep_job_snapshot(discovery_id: int) -> dict[str, Any]:
    with _prep_lock:
        job = dict(_prep_jobs.get(discovery_id) or {})
    job.setdefault("running", False)
    return job


def _prep_worker(discovery_id: int, company: str) -> None:
    import time

    summary: dict[str, Any] | None = None
    error: str | None = None
    contacts_error: str | None = None
    try:
        deadline = time.monotonic() + PREP_CONTACTS_WAIT_SECONDS
        while _research_job_running("contacts", company) and time.monotonic() < deadline:
            time.sleep(3)
        contacts_error = _research_job_snapshot("contacts", company).get("error")
        # A failed search still gets a letter, addressed to the team.
        summary = _provision_discovery(discovery_id)
        if contacts_error:
            summary.setdefault("errors", []).insert(0, f"contacts: {contacts_error}")
    except Exception as e:  # noqa: BLE001 — surface, don't kill the server thread
        error = f"{type(e).__name__}: {e}"
    finally:
        with _prep_lock:
            _prep_jobs[discovery_id] = {
                "running": False,
                "company": company,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "error": error,
                "summary": summary,
            }


def _start_prep(discovery_id: int) -> dict[str, Any]:
    """Prep a Ready card. Returns {"pending": False, "summary"} when it ran
    inline, or {"pending": True, "job"} when a contacts search runs first."""
    from charon.db import get_discovery

    discovery = get_discovery(discovery_id)
    if discovery is None:
        raise DashboardError(f"No discovery with id {discovery_id}.")
    company = (discovery.get("company") or "").strip()
    if _prep_job_running(discovery_id):
        raise DashboardError(f"#{discovery_id} is already being prepped.")

    needs_search = bool(company) and _company_key(company) not in _contacts_index()
    if not needs_search:
        return {"pending": False, "summary": _provision_discovery(discovery_id)}

    if not _research_job_running("contacts", company):
        _start_research("contacts", discovery_id)
    with _prep_lock:
        _prep_jobs[discovery_id] = {
            "running": True,
            "company": company,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "error": None,
            "summary": None,
        }
    threading.Thread(
        target=_prep_worker, args=(discovery_id, company), daemon=True
    ).start()
    return {"pending": True, "job": _prep_job_snapshot(discovery_id)}


def _find_contacts(discovery_id: int) -> dict[str, Any]:
    """Bridge: surface LinkedIn contacts for a discovery and persist the list
    to its offerings folder. Synchronous web-search call — typically ~10–20s.
    """
    from charon.contacts import ContactsError, find_contacts_for_discovery

    try:
        return find_contacts_for_discovery(discovery_id)
    except ContactsError as e:
        raise DashboardError(str(e)) from e


def _salary_lookup(discovery_id: int) -> dict[str, Any]:
    """Bridge: pull salary intel for a discovery with web search + resume
    context, persist to its offerings folder, AND cache the structured
    numbers on the discovery row so the card can show the range without
    re-parsing the markdown. ~20-40s on Sonnet."""
    from charon.db import get_connection
    from charon.salary import SalaryError, suggest_salary_for_discovery

    try:
        result = suggest_salary_for_discovery(discovery_id)
    except SalaryError as e:
        raise DashboardError(str(e)) from e

    cached = {
        "currency": result.get("currency") or "USD",
        "low": result.get("low"),
        "mid": result.get("mid"),
        "high": result.get("high"),
        "confidence": result.get("confidence"),
        "posted_range": result.get("posted_range"),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    # The lookup creates the offerings folder when the row doesn't have one
    # yet (salary intel doesn't wait for prepped materials). Record it so the
    # file endpoint can serve the .md — COALESCE so a real forge path wins.
    folder = str(Path(result["path"]).parent) if result.get("path") else None
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE discoveries SET salary_data = ?, "
            "offerings_path = COALESCE(NULLIF(offerings_path, ''), ?) WHERE id = ?",
            (json.dumps(cached), folder, discovery_id),
        )
        conn.commit()
    finally:
        conn.close()
    return result


def _sirens_polish(payload: dict[str, Any]) -> dict[str, Any]:
    """Bridge to charon.sirens.polish_post — handles brain-dump polish.

    Optionally saves the draft to ~/.charon/sirens/drafts/ when the
    payload has `save: true` so refresh-friendly draft history is
    available even if the browser tab dies.
    """
    from charon.sirens import SirensError, polish_post, save_draft

    brain_dump = (payload.get("brain_dump") or "").strip() if isinstance(payload, dict) else ""
    if not brain_dump:
        raise DashboardError("brain_dump is required.")
    magical_question = payload.get("magical_question") if isinstance(payload, dict) else None
    context = payload.get("context") if isinstance(payload, dict) else None
    try:
        result = polish_post(
            brain_dump,
            magical_question=magical_question,
            context=context,
        )
    except SirensError as e:
        raise DashboardError(str(e)) from e
    if isinstance(payload, dict) and payload.get("save"):
        try:
            saved = save_draft({
                "name": payload.get("name"),
                "magical_question": magical_question,
                "dump": brain_dump,
                "polished_post": result.get("post", ""),
            })
            result["draft_path"] = saved["path"]
            result["draft_id"] = saved["id"]
        except Exception as e:  # noqa: BLE001 — non-fatal
            result["draft_save_error"] = f"{type(e).__name__}: {e}"
    return result


_OFFERING_ALLOWED_FILES = {
    "cover_letter.html",
    "cover_letter.md",
    "cover_letter.docx",
    "resume.html",
    "resume.md",
    "resume.docx",
    "resume.pdf",
    "forge_audit.md",
    "petition_audit.md",
    "salary_intel.md",
    "linkedin_contacts.md",
}


def _resolve_offering_file(discovery_id: int, filename: str) -> tuple[Path, dict[str, Any]]:
    """Validate (discovery_id, filename) and return the on-disk Path plus the
    discovery row. Used by the offering-file download endpoint. Raises
    DashboardError on any validation failure — never returns an unsafe path.
    """
    from charon.db import get_discovery

    if filename not in _OFFERING_ALLOWED_FILES:
        raise DashboardError(f"Filename not allowed: {filename}")

    discovery = get_discovery(discovery_id)
    if discovery is None:
        raise DashboardError(f"No discovery with id {discovery_id}.")
    folder_raw = discovery.get("offerings_path")
    if not folder_raw:
        raise DashboardError(f"No offerings folder for #{discovery_id}.")
    folder = Path(folder_raw).resolve()
    if not folder.is_dir():
        raise DashboardError(f"Offerings folder missing on disk: {folder_raw}")

    target = (folder / filename).resolve()
    try:
        target.relative_to(folder)
    except ValueError as e:
        raise DashboardError("Path escapes offerings folder.") from e
    if not target.is_file():
        raise DashboardError(f"{filename} not generated for #{discovery_id}.")
    return target, discovery


def _candidate_name_from_resume() -> str:
    """Read the first non-empty line of the candidate's resume — by
    convention the candidate's name. Falls back to 'Candidate' on any
    error (missing resume, unreadable, etc.)."""
    from charon.profile import load_profile
    from charon.resumes import load_resume_for

    try:
        _, text = load_resume_for(load_profile())
        text = text or ""
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
    except Exception:  # noqa: BLE001
        pass
    return "Candidate"


def _pdf_friendly_title(discovery: dict[str, Any], kind: str) -> str:
    """Build a job-specific title for the offering HTML so that browser
    'Save as PDF' uses something like 'DeAnna Shanks - Company - Role -
    Cover Letter' as the default filename."""
    candidate = _candidate_name_from_resume()
    company = (discovery.get("company") or "").strip() or "Company"
    role = (discovery.get("role") or "").strip() or "Role"
    return f"{candidate} - {company} - {role} - {kind}"


def _open_offerings_folder(discovery_id: int) -> dict[str, Any]:
    """Open the offering's folder in the user's file manager.

    Uses subprocess.Popen with the platform-native opener instead of
    click.launch / os.startfile. The HTTP server runs handlers in
    worker threads (ThreadingHTTPServer), and os.startfile relies on
    ShellExecuteEx which expects a single-threaded COM apartment —
    when called from a non-STA thread it can fail silently
    (returns success, no window appears). subprocess.Popen bypasses
    COM entirely by spawning the file manager as a child process,
    which inherits the user's interactive session correctly.
    """
    import subprocess
    import sys
    from charon.db import get_discovery

    discovery = get_discovery(discovery_id)
    if discovery is None:
        raise DashboardError(f"No discovery with id {discovery_id}.")
    folder = discovery.get("offerings_path")
    if not folder:
        raise DashboardError(f"No offerings folder for #{discovery_id}.")
    p = Path(folder)
    if not p.exists():
        raise DashboardError(f"Offerings folder missing on disk: {folder}")

    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer.exe", str(p)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
    except OSError as e:
        raise DashboardError(f"Couldn't launch file manager: {e}") from e

    return {"id": discovery_id, "folder": str(p)}


# ── HTTP request handler ────────────────────────────────────────────


class _Handler(BaseHTTPRequestHandler):
    server_version = "CharonManifest/0.10"

    # Silence default request logging — drowns the CLI.
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._serve_html()
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
            return
        if path == "/api/ready":
            self._serve_json({"ready": _ready_discoveries()})
            return
        if path == "/api/letter-bakeoff/status":
            from charon.bakeoff import job_snapshot

            qs = urllib.parse.parse_qs(parsed.query or "")
            try:
                discovery_id = int(qs.get("discovery_id", [""])[0])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery_id must be an integer")
                return
            self._serve_json({"job": job_snapshot(discovery_id)})
            return
        if path in ("/api/dossier/status", "/api/company-contacts/status"):
            kind = "dossier" if path.startswith("/api/dossier/") else "contacts"
            qs = urllib.parse.parse_qs(parsed.query or "")
            company = (qs.get("company", [""])[0] or "").strip()
            if not company:
                self._serve_status(HTTPStatus.BAD_REQUEST, "company is required")
                return
            self._serve_json({"job": _research_job_snapshot(kind, company)})
            return
        if path == "/api/prep/status":
            qs = urllib.parse.parse_qs(parsed.query or "")
            try:
                discovery_id = int(qs.get("discovery_id", [""])[0])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery_id must be an integer")
                return
            self._serve_json({"job": _prep_job_snapshot(discovery_id)})
            return
        if path.startswith("/api/dossier/") or path.startswith("/api/company-contacts/"):
            is_dossier = path.startswith("/api/dossier/")
            try:
                history_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "id must be an integer")
                return
            try:
                payload = (
                    _dossier_payload(history_id) if is_dossier
                    else _contacts_payload(history_id)
                )
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.NOT_FOUND)
                return
            self._serve_json({"dossier" if is_dossier else "contacts": payload})
            return
        if path.startswith("/api/detail/") or path.startswith("/api/description/"):
            # Everything a list payload left out: the full posting and the
            # analyzer detail, fetched when a card is actually opened.
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            from charon.db import get_discovery
            row = get_discovery(discovery_id)
            if row is None:
                self._serve_json(
                    {"error": f"No discovery with id {discovery_id}."},
                    status=HTTPStatus.NOT_FOUND,
                )
                return
            self._serve_json({
                "id": discovery_id,
                "full_description": row.get("full_description") or "",
                "judgement_digest": _summarize_discovery(row)["judgement_digest"],
            })
            return
        if path == "/api/refused":
            # ?days=30 (default) | ?days=all — the recency window. Anything
            # unparseable falls back to the default rather than erroring; this
            # is a view preference, not an operation.
            qs = urllib.parse.parse_qs(parsed.query or "")
            raw_days = (qs.get("days", [""])[0] or "").strip().lower()
            if raw_days in {"all", "0"}:
                days: int | None = None
            elif raw_days.isdigit() and int(raw_days) > 0:
                days = min(int(raw_days), 3650)
            else:
                days = REFUSED_WINDOW_DAYS_DEFAULT
            self._serve_json({
                "refused": _refused_discoveries(days=days),
                "total": _count_refused(days),
                "total_all": _count_refused(None),
                "days": days,
            })
            return
        if path == "/api/gathered":
            from charon.db import get_connection
            conn = get_connection()
            try:
                total = conn.execute(
                    "SELECT COUNT(*) FROM discoveries "
                    "WHERE judged_at IS NULL "
                    "AND (enrichment_tier IS NULL OR enrichment_tier NOT IN ('failed', 'closed'))"
                ).fetchone()[0]
            finally:
                conn.close()
            self._serve_json({
                "gathered": _gathered_discoveries(),
                "total": total,
            })
            return
        if path == "/api/stats":
            qs = urllib.parse.parse_qs(parsed.query or "")
            include_charts = qs.get("charts", ["0"])[0] in {"1", "true", "yes"}
            self._serve_json({"stats": _stats(include_charts=include_charts)})
            return
        if path.startswith("/api/offerings/"):
            self._serve_offering_file(path)
            return
        if path == "/api/judge/status":
            self._serve_json({"status": _judge_status_snapshot()})
            return
        if path == "/api/gather/status":
            self._serve_json({"status": _gather_status_snapshot()})
            return
        if path == "/api/cull/status":
            self._serve_json({"status": _cull_status_snapshot()})
            return
        if path == "/api/enrich/status":
            self._serve_json({"status": _enrich_status_snapshot()})
            return
        if path == "/api/ferry/status":
            try:
                _adopt_foreign_crossing()
            except Exception:  # noqa: BLE001
                pass
            self._serve_json({"status": _ferry_status_snapshot()})
            return
        if path == "/api/env":
            self._serve_json({"env": _env_info()})
            return
        if path == "/api/links":
            self._serve_json({"links": _profile_links()})
            return
        if path == "/api/sirens/question":
            from charon.sirens import random_magical_question
            self._serve_json({"question": random_magical_question()})
            return
        if path == "/api/sirens/drafts":
            from charon.sirens import list_drafts
            self._serve_json({"drafts": list_drafts()})
            return
        if path == "/api/applications":
            qs = urllib.parse.parse_qs(parsed.query or "")
            include_archived = qs.get("archived", ["0"])[0] in {"1", "true", "yes"}
            apps, archived_hidden = _applications(include_archived=include_archived)
            self._serve_json({"applications": apps, "archived_hidden": archived_hidden})
            return
        self._serve_status(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/apply/"):
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            body = self._read_json_body() or {}
            notes = body.get("notes") if isinstance(body, dict) else None
            try:
                app = _apply_to_discovery(discovery_id, notes)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "application": app, "ready": _ready_discoveries()})
            return
        if path.startswith("/api/unreject/"):
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            try:
                rec = _unreject_discovery(discovery_id)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({
                "ok": True,
                "unrejected": rec,
                "ready": _ready_discoveries(),
                "refused": _refused_discoveries(),
            })
            return
        if path in ("/api/dossier/build", "/api/company-contacts/build"):
            kind = "dossier" if path.startswith("/api/dossier/") else "contacts"
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                self._serve_status(HTTPStatus.BAD_REQUEST, "body must be a JSON object")
                return
            try:
                discovery_id = int(body.get("discovery_id"))
            except (TypeError, ValueError):
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery_id must be an integer")
                return
            try:
                snap = _start_research(kind, discovery_id)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "job": snap})
            return
        if path == "/api/rescore-resume":
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                self._serve_status(HTTPStatus.BAD_REQUEST, "body must be a JSON object")
                return
            raw_ids = body.get("ids")
            ids: list[int] | None = None
            if raw_ids is not None:
                if not isinstance(raw_ids, list):
                    self._serve_status(HTTPStatus.BAD_REQUEST, "ids must be a list")
                    return
                try:
                    ids = [int(i) for i in raw_ids]
                except (TypeError, ValueError):
                    self._serve_status(HTTPStatus.BAD_REQUEST, "ids must be integers")
                    return
            status = body.get("status")
            if status is not None and not isinstance(status, str):
                self._serve_status(HTTPStatus.BAD_REQUEST, "status must be a string")
                return
            try:
                result = _rescore_resume(ids, status)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, **result})
            return
        if path == "/api/expire":
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                self._serve_status(HTTPStatus.BAD_REQUEST, "body must be a JSON object")
                return
            try:
                days = int(body.get("days", 30))
            except (TypeError, ValueError):
                self._serve_status(HTTPStatus.BAD_REQUEST, "days must be an integer")
                return
            try:
                result = _expire_stale_ready(days)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({
                "ok": True,
                "result": result,
                "ready": _ready_discoveries(),
            })
            return
        if path.startswith("/api/reject/"):
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            body = self._read_json_body() or {}
            reason = body.get("reason") if isinstance(body, dict) else None
            try:
                rec = _reject_discovery(discovery_id, reason)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "rejection": rec, "ready": _ready_discoveries()})
            return
        if path == "/api/letter-bakeoff":
            from charon.bakeoff import BakeoffError, start_bakeoff

            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                self._serve_status(HTTPStatus.BAD_REQUEST, "body must be a JSON object")
                return
            try:
                discovery_id = int(body.get("discovery_id"))
            except (TypeError, ValueError):
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery_id must be an integer")
                return
            try:
                snap = start_bakeoff(discovery_id, body.get("models"))
            except BakeoffError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "job": snap})
            return
        if path.startswith("/api/rewrite-letter/"):
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            try:
                summary = _rewrite_cover_letter(discovery_id)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "summary": summary})
            return
        if path.startswith("/api/provision/"):
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            try:
                started = _start_prep(discovery_id)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            if started["pending"]:
                self._serve_json({"ok": True, "pending": True, "job": started["job"]})
                return
            summary = started["summary"]
            self._serve_json(
                {"ok": summary.get("ok", False), "summary": summary, "ready": _ready_discoveries()}
            )
            return
        if path.startswith("/api/contacts/"):
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            try:
                summary = _find_contacts(discovery_id)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json(
                {"ok": True, "contacts": summary, "ready": _ready_discoveries()}
            )
            return
        if path == "/api/sirens/polish":
            body = self._read_json_body() or {}
            try:
                result = _sirens_polish(body)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "result": result})
            return
        if path.startswith("/api/salary/"):
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            try:
                summary = _salary_lookup(discovery_id)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json(
                {"ok": True, "salary": summary, "ready": _ready_discoveries()}
            )
            return
        if path == "/api/judge/prompt":
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                body = {}
            try:
                limit = int(body.get("limit", 5))
            except (TypeError, ValueError):
                self._serve_status(HTTPStatus.BAD_REQUEST, "limit must be an integer")
                return
            tier_raw = body.get("tier")
            tier: list[str] | None = None
            if tier_raw is not None:
                if isinstance(tier_raw, str):
                    tier = [tier_raw] if tier_raw else None
                elif isinstance(tier_raw, list):
                    tier = [t for t in tier_raw if isinstance(t, str) and t]
                    if not tier:
                        tier = None
                else:
                    self._serve_status(HTTPStatus.BAD_REQUEST, "tier must be a string or list of strings")
                    return
            try:
                result = _generate_judge_prompt(limit, tier=tier)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, **result})
            return
        if path == "/api/ferry":
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                body = {}
            try:
                if body.get("stage") == "judge":
                    # Confirm the pending judge gate (requires awaiting_judge).
                    # Optional "limit" judges just a batch; the gate re-parks
                    # with the remainder.
                    raw_limit = body.get("limit")
                    limit: int | None = None
                    if raw_limit is not None:
                        try:
                            limit = int(raw_limit)
                        except (TypeError, ValueError):
                            self._serve_status(
                                HTTPStatus.BAD_REQUEST, "limit must be an integer"
                            )
                            return
                    snap = _start_ferry_judge(limit)
                else:
                    # New crossing; "from" skips straight to a later stage
                    from_stage = body.get("from") or "gather"
                    if not isinstance(from_stage, str):
                        from_stage = "gather"
                    snap = _start_ferry(from_stage, force=bool(body.get("force")))
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "status": snap})
            return
        if path == "/api/cull":
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                body = {}
            try:
                limit = int(body.get("limit", 100))
            except (TypeError, ValueError):
                self._serve_status(HTTPStatus.BAD_REQUEST, "limit must be an integer")
                return
            ats = body.get("ats")
            if ats is not None and (not isinstance(ats, str) or not ats):
                ats = None
            slug = body.get("slug")
            if slug is not None and (not isinstance(slug, str) or not slug):
                slug = None
            try:
                snap = _start_cull_batch(limit=limit, ats=ats, slug=slug)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "status": snap})
            return
        if path == "/api/enrich":
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                body = {}
            try:
                limit = int(body.get("limit", 500))
            except (TypeError, ValueError):
                self._serve_status(HTTPStatus.BAD_REQUEST, "limit must be an integer")
                return
            ats = body.get("ats")
            if ats is not None and (not isinstance(ats, str) or not ats):
                ats = None
            slug = body.get("slug")
            if slug is not None and (not isinstance(slug, str) or not slug):
                slug = None
            try:
                snap = _start_enrich_batch(limit=limit, ats=ats, slug=slug)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "status": snap})
            return
        if path == "/api/gather":
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                body = {}
            ats = body.get("ats")
            if ats is not None and (not isinstance(ats, str) or not ats):
                ats = None
            slug = body.get("slug")
            if slug is not None and (not isinstance(slug, str) or not slug):
                slug = None
            dry_run = bool(body.get("dry_run", False))
            try:
                snap = _start_gather(ats=ats, slug=slug, dry_run=dry_run)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "status": snap})
            return
        if path == "/api/judge":
            body = self._read_json_body() or {}
            if not isinstance(body, dict):
                body = {}
            try:
                limit = int(body.get("limit", 100))
            except (TypeError, ValueError):
                self._serve_status(HTTPStatus.BAD_REQUEST, "limit must be an integer")
                return
            ats = body.get("ats")
            if ats is not None and not isinstance(ats, str):
                self._serve_status(HTTPStatus.BAD_REQUEST, "ats must be a string")
                return
            slug = body.get("slug")
            if slug is not None and not isinstance(slug, str):
                self._serve_status(HTTPStatus.BAD_REQUEST, "slug must be a string")
                return
            tier_raw = body.get("tier")
            tier: list[str] | None = None
            if tier_raw is not None:
                if isinstance(tier_raw, str):
                    tier = [tier_raw] if tier_raw else None
                elif isinstance(tier_raw, list):
                    tier = [t for t in tier_raw if isinstance(t, str) and t]
                    if not tier:
                        tier = None
                else:
                    self._serve_status(HTTPStatus.BAD_REQUEST, "tier must be a string or list of strings")
                    return
            try:
                snap = _start_judge_batch(limit, ats=ats, slug=slug, tier=tier)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "status": snap})
            return
        if path == "/api/ghost-check":
            try:
                summary = _ghost_check()
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json(
                {"ok": True, "summary": summary, "applications": _applications()[0]}
            )
            return
        if path.startswith("/api/applications/") and path.endswith("/status"):
            try:
                app_id = int(path.split("/")[-2])
            except (ValueError, IndexError):
                self._serve_status(HTTPStatus.BAD_REQUEST, "application id must be an integer")
                return
            body = self._read_json_body() or {}
            new_status = body.get("status") if isinstance(body, dict) else None
            if not new_status or not isinstance(new_status, str):
                self._serve_status(HTTPStatus.BAD_REQUEST, "status (string) is required")
                return
            try:
                rec = _update_status(app_id, new_status)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "updated": rec, "applications": _applications()[0]})
            return
        if path.startswith("/api/open-offerings/"):
            try:
                discovery_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._serve_status(HTTPStatus.BAD_REQUEST, "discovery id must be an integer")
                return
            try:
                rec = _open_offerings_folder(discovery_id)
            except DashboardError as e:
                self._serve_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._serve_json({"ok": True, "opened": rec})
            return
        self._serve_status(HTTPStatus.NOT_FOUND, "not found")

    # ── helpers ─────────────────────────────────────────────────

    def _read_json_body(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _serve_html(self) -> None:
        path = TEMPLATES_DIR / MANIFEST_TEMPLATE
        try:
            body = path.read_bytes()
        except OSError:
            self._serve_status(HTTPStatus.INTERNAL_SERVER_ERROR, "template missing")
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Local-only — no caching needed and reload should pick up template edits
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, rel_path: str) -> None:
        """Serve a file from charon/templates/assets/.

        Path-traversal guarded: reject anything with '..' or absolute
        paths, and verify the resolved file is actually inside ASSETS_DIR.
        Only known image MIME types are served.
        """
        if not rel_path or ".." in rel_path or rel_path.startswith("/") or "\\" in rel_path:
            self._serve_status(HTTPStatus.BAD_REQUEST, "invalid asset path")
            return
        target = (ASSETS_DIR / rel_path).resolve()
        try:
            target.relative_to(ASSETS_DIR.resolve())
        except ValueError:
            self._serve_status(HTTPStatus.BAD_REQUEST, "asset path escapes /static")
            return
        if not target.is_file():
            self._serve_status(HTTPStatus.NOT_FOUND, "asset not found")
            return
        mime = _STATIC_MIME.get(target.suffix.lower())
        if mime is None:
            self._serve_status(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported asset type")
            return
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self.wfile.write(body)

    def _serve_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_offering_file(self, path: str) -> None:
        """GET /api/offerings/<discovery_id>/<filename>.

        Serves a single offering file inline so the browser opens it in
        a tab. For .html files, rewrites the <title> on the fly with a
        job-specific name so "Save as PDF" auto-fills a useful
        filename. Validates discovery_id, whitelists filename, and
        confirms the resolved path stays inside the offerings folder.
        """
        parts = path[len("/api/offerings/"):].split("/")
        if len(parts) != 2:
            self._serve_status(HTTPStatus.NOT_FOUND, "Not found")
            return
        try:
            discovery_id = int(parts[0])
        except ValueError:
            self._serve_status(HTTPStatus.BAD_REQUEST, "discovery_id must be an integer")
            return
        filename = parts[1]
        try:
            target, discovery = _resolve_offering_file(discovery_id, filename)
        except DashboardError as e:
            self._serve_status(HTTPStatus.NOT_FOUND, str(e))
            return

        try:
            body = target.read_bytes()
        except OSError as e:
            self._serve_status(HTTPStatus.INTERNAL_SERVER_ERROR, f"Read error: {e}")
            return

        if filename.endswith(".html"):
            kind = "Cover Letter" if "cover" in filename else "Resume" if "resume" in filename else "Document"
            new_title = _pdf_friendly_title(discovery, kind)
            # Single-shot title rewrite — keep it precise to avoid touching
            # any other <title>-looking string in the document body.
            import re
            text = body.decode("utf-8", errors="replace")
            text = re.sub(
                r"<title>[^<]*</title>",
                "<title>" + new_title.replace("<", "&lt;").replace(">", "&gt;") + "</title>",
                text,
                count=1,
            )
            body = text.encode("utf-8")
            ctype = "text/html; charset=utf-8"
        elif filename.endswith(".md"):
            ctype = "text/plain; charset=utf-8"
        elif filename.endswith(".pdf"):
            ctype = "application/pdf"
        elif filename.endswith(".docx"):
            ctype = (
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            )
        else:
            ctype = "application/octet-stream"

        # Browsers can't display a .docx, so it downloads under a useful name;
        # everything else opens in the tab.
        if filename.endswith(".docx"):
            import re

            kind = (
                "Resume" if filename.startswith("resume")
                else "Cover Letter" if filename.startswith("cover_letter")
                else "Document"
            )
            safe = re.sub(r'[\\/:*?"<>|]+', "-", _pdf_friendly_title(discovery, kind))
            disposition = f'attachment; filename="{safe}.docx"'
        else:
            disposition = "inline"

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", disposition)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_status(self, status: HTTPStatus, message: str) -> None:
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ── server lifecycle ────────────────────────────────────────────────


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # Match the real server: ThreadingHTTPServer sets allow_reuse_address,
        # so the preflight must too. Without SO_REUSEADDR this bind fails on a
        # lingering TIME_WAIT socket from a just-stopped instance and reports a
        # false "port in use" — which, under systemd Restart=always, turns into
        # an endless restart loop after every deploy/restart.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((LOOPBACK, port))
            return True
        except OSError:
            return False


def start_server(
    port: int = DEFAULT_PORT,
    *,
    open_browser: bool = True,
    block: bool = True,
) -> ThreadingHTTPServer:
    """Start the dashboard. Blocks on serve_forever() by default."""
    if not _port_is_free(port):
        raise DashboardError(
            f"Port {port} is already in use. "
            f"Use 'charon manifest --port <other>' to pick a different port."
        )

    httpd = ThreadingHTTPServer((LOOPBACK, port), _Handler)
    url = f"http://{LOOPBACK}:{port}/"
    try:
        _restore_crossing_state()
    except Exception:  # noqa: BLE001 - a bad status file must not stop the dashboard
        pass

    if open_browser:
        # Give the server a moment to come up before launching the browser
        threading.Timer(0.4, webbrowser.open, args=(url,)).start()

    if block:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
    return httpd


__all__ = ["DashboardError", "start_server", "DEFAULT_PORT"]
