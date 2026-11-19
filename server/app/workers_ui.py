"""Admin UI: workers (create, edit, activate, regenerate token, delete)."""

import re
import time

from fastapi import Depends, Path, Request
from fastapi.responses import HTMLResponse
from markupsafe import Markup, escape

from . import __version__, queue, settings, workers
from .tasks_ui import until
from .web import Session, db, env_defaults, protected, redirect, render, require_session, templates

FLASH = {"updated": "Worker saved.", "activated": "Worker activated.", "deactivated": "Worker deactivated.",
         "deleted": "Worker deleted."}
FORM_KEYS = ["name", "tier", "pause_min_s", "pause_max_s", "downloads_per_hour"]
ID = Path(ge=1, le=2**31 - 1)


def ago(seconds) -> str:
    if seconds is None:
        return "never"
    seconds = int(seconds)
    if seconds < 90:
        return f"{max(seconds, 0)} s ago"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} min ago"
    if seconds < 36 * 3600:
        return f"{round(seconds / 3600)} h ago"
    return f"{round(seconds / 86400)} days ago"


templates.env.filters["ago"] = ago


def seen_tag(seconds) -> Markup:
    """'3 s ago' as a <time> element the browser keeps ticking (live.js); the text inside is only the first paint."""
    if seconds is None:
        return Markup("never")
    epoch = int(time.time() - seconds)
    return Markup(f'<time data-ago="{epoch}">{escape(ago(seconds))}</time>')


templates.env.filters["seen"] = seen_tag


def size_mb(mb) -> str:
    """MB as '812 MB' or '3.4 GB' or '1.2 TB'."""
    if mb is None:
        return ""
    mb = float(mb)
    for limit, unit, size in ((1024, "MB", 1), (1024 * 1024, "GB", 1024), (10**12, "TB", 1024 * 1024)):
        if mb < limit:
            return f"{mb / size:.0f} {unit}" if unit == "MB" or mb / size >= 100 else f"{mb / size:.1f} {unit}"
    return ""


def span(seconds) -> str:
    """Seconds as '5 min', '3 h' or '2 days'."""
    if seconds is None:
        return ""
    seconds = int(seconds)
    for limit, unit, size in ((90, "s", 1), (90 * 60, "min", 60), (36 * 3600, "h", 3600), (10**12, "days", 86400)):
        if seconds < limit:
            return f"{max(1, round(seconds / size))} {unit}"
    return ""


templates.env.filters["size_mb"] = size_mb
templates.env.filters["span"] = span


def _old_ytdlp(tools: dict) -> int | None:
    age = workers.ytdlp_age_days(tools)
    return age if age is not None and age > workers.YTDLP_OLD_DAYS else None


PERCENT = re.compile(r"(\d{1,3})\s*%")


def progress_percent(text: str | None) -> int | None:
    """A percentage in the task's free-text progress ('uploading audio 40%'), else None."""
    match = PERCENT.search(text or "")
    return min(100, int(match.group(1))) if match else None


def _problem(card: dict) -> tuple[str, str] | None:
    """The one-line reason shown on a card for its state: (text, 'crit' | 'warn')."""
    state, row = card["state"], card["row"]
    if state == "offline":
        return (f"Offline, last seen {ago(card['seen'])}" if card["seen"] is not None else "Offline"), "crit"
    if state == "blocked":
        return f"bot_check, downloads paused until {card['blocked_until'][11:16]} UTC ({until(card['blocked_until'])}); scans continue", "warn"
    if state == "outdated":
        parts = []
        if card["version_differs"]:
            parts.append(f"version {row['version']} differs from the server ({card['server_version']})")
        if card["ytdlp_age"]:
            parts.append(f"yt-dlp is {card['ytdlp_age']} days old")
        return "; ".join(parts) + ": update the worker's image", "warn"
    return None


def worker_cards(conn, defaults: dict, show: str | None = None) -> list[dict]:
    """Workers with their display state, sorted problems first; also used by the dashboard.

    ``show`` filters: 'problems', 'working' or 'idle' (anything else: all).
    """
    online = defaults["worker_online_seconds"]
    now = queue.ts(queue.utcnow())
    busy = queue.activity(conn)
    rates = {r["name"]: r for r in queue.error_stats(conn)["workers"]}
    cards = []
    for row in workers.list_all(conn):
        act = busy.get(row["id"], {"current": None, "last": None})
        state = workers.health(row, online, __version__, working=bool(act["current"]))
        label, tone, order = workers.STATES[state]
        device = workers.device_of(row)
        done = rates.get(row["name"])
        card = {"row": row, "status": workers.status(row, online), "state": state, "label": label, "tone": tone,
                "order": order, "seen": workers.seconds_since_seen(row), "capabilities": workers.capabilities_of(row),
                "tools": workers.tools_of(row), "device": device, "activity": act, "server_version": __version__,
                "version_differs": workers.version_differs(row["version"], __version__),
                "ytdlp_age": _old_ytdlp(workers.tools_of(row)), "warnings": workers.resource_warnings(device),
                "blocked_until": row["download_blocked_until"] if (row["download_blocked_until"] or "") > now else None,
                "percent": progress_percent(act["current"]["progress"]) if act["current"] else None,
                "rate": round(100 * done["ok"] / (done["ok"] + done["failed"])) if done and (done["ok"] + done["failed"]) else None}
        card["problem"] = _problem(card)
        cards.append(card)
    cards.sort(key=lambda c: (c["order"], c["row"]["tier"], c["row"]["name"].lower()))
    if show == "problems":
        cards = [c for c in cards if c["state"] in workers.PROBLEM_STATES]
    elif show in ("working", "idle"):
        cards = [c for c in cards if c["state"] == show]
    return cards


def worker_summary(cards: list[dict]) -> dict:
    """Counts for headings and the banner."""
    problems = [c for c in cards if c["state"] in workers.PROBLEM_STATES]
    return {"total": len(cards), "online": sum(1 for c in cards if c["status"] == "online"),
            "working": sum(1 for c in cards if c["state"] == "working"), "problems": problems,
            "worst": "crit" if any(c["tone"] == "crit" for c in problems) else "warn" if problems else "ok"}


def detail_context(conn, defaults: dict, worker_id) -> dict | None:
    """What the worker detail page and its live region show; None if there is no such worker."""
    if not str(worker_id).isdigit() or not 1 <= int(worker_id) <= 2**31 - 1:
        return None
    row = workers.get(conn, int(worker_id))
    if not row:
        return None
    card = next(c for c in worker_cards(conn, defaults) if c["row"]["id"] == row["id"])
    d = card["device"]
    def used(total, free):
        return (1 - free / total) if total and free is not None else None
    return {"c": card, "w": row, "d": d, "attempts": queue.attempts_of_worker(conn, row["id"]),
            "mem_used": used(d.get("mem_total_mb"), d.get("mem_available_mb")),
            "disk_used": used(d.get("disk_total_mb"), d.get("disk_free_mb")),
            "online_seconds": defaults["worker_online_seconds"]}


def _values(row) -> dict:
    v = {k: ("" if row[k] is None else row[k]) for k in FORM_KEYS}
    v["active"] = bool(row["active"])
    return v


def _form_page(request, session, *, creating, values, errors, worker=None, status_code=200):
    with db(request) as conn:
        defaults = settings.get_all(conn, env_defaults(request))
    return render(request, "worker_form.html", session, status_code=status_code, active="workers",
                  title="New worker" if creating else "Edit worker", creating=creating, v=values, errors=errors,
                  defaults=defaults, worker=worker)


def _not_found(request, session):
    return render(request, "not_found.html", session, status_code=404, active="workers", title="Not found",
                  back="/workers", back_label="Back to workers")


def _token_page(request, session, worker, token: str, *, created: bool):
    with db(request) as conn:
        defaults = settings.get_all(conn, env_defaults(request))
    server_url = defaults["base_url"] or str(request.base_url).rstrip("/")
    return render(request, "worker_token.html", session, active="workers", title="Worker token", worker=worker,
                  token=token, created=created, server_url=server_url)


@protected.get("/workers", response_class=HTMLResponse, include_in_schema=False)
def worker_list(request: Request, msg: str | None = None, show: str | None = None,
                session: Session = Depends(require_session)):
    show = show if show in ("problems", "working", "idle") else None
    with db(request) as conn:
        defaults = settings.get_all(conn, env_defaults(request))
        everything = worker_cards(conn, defaults)
    cards = [c for c in everything if show is None or (c["state"] in workers.PROBLEM_STATES if show == "problems" else c["state"] == show)]
    summary = worker_summary(everything)
    counts = {"": len(everything), "problems": len(summary["problems"]), "working": summary["working"],
              "idle": sum(1 for c in everything if c["state"] == "idle")}
    return render(request, "workers.html", session, active="workers", title="Workers", cards=cards, summary=summary,
                  show=show, counts=counts, online_seconds=defaults["worker_online_seconds"], flash=FLASH.get(msg or ""))


@protected.get("/workers/new", response_class=HTMLResponse, include_in_schema=False)
def worker_new(request: Request, session: Session = Depends(require_session)):
    values = {k: "" for k in FORM_KEYS} | {"tier": 1, "active": True}
    return _form_page(request, session, creating=True, values=values, errors={})


@protected.post("/workers", response_class=HTMLResponse, include_in_schema=False)
async def worker_create(request: Request, session: Session = Depends(require_session)):
    form = await request.form()
    with db(request) as conn:
        defaults = settings.get_all(conn, env_defaults(request))
        data, errors = workers.validate(form, defaults)
        if not errors:
            try:
                worker_id, token = workers.create(conn, data)
                # The token is only ever shown in this response, never in a redirect or URL.
                return _token_page(request, session, workers.get(conn, worker_id), token, created=True)
            except workers.NameExists:
                errors["name"] = "is already used by another worker"
        elif data.get("name") and workers.NAME_RE.match(data["name"]) and conn.execute(
                "SELECT 1 FROM workers WHERE name = ?", (data["name"],)).fetchone():
            errors["name"] = "is already used by another worker"
    values = {k: str(form.get(k) or "") for k in FORM_KEYS} | {"active": bool(form.get("active"))}
    return _form_page(request, session, creating=True, values=values, errors=errors, status_code=422)


@protected.get("/workers/{worker_id}", response_class=HTMLResponse, include_in_schema=False)
def worker_detail(request: Request, worker_id: int = ID, msg: str | None = None, session: Session = Depends(require_session)):
    with db(request) as conn:
        ctx = detail_context(conn, settings.get_all(conn, env_defaults(request)), worker_id)
    if not ctx:
        return _not_found(request, session)
    return render(request, "worker_detail.html", session, active="workers", title=ctx["w"]["name"],
                  flash=FLASH.get(msg or ""), **ctx)


@protected.get("/workers/{worker_id}/edit", response_class=HTMLResponse, include_in_schema=False)
def worker_edit(request: Request, worker_id: int = ID, session: Session = Depends(require_session)):
    with db(request) as conn:
        row = workers.get(conn, worker_id)
    if not row:
        return _not_found(request, session)
    return _form_page(request, session, creating=False, values=_values(row), errors={}, worker=row)


@protected.post("/workers/{worker_id}", response_class=HTMLResponse, include_in_schema=False)
async def worker_update(request: Request, worker_id: int = ID, session: Session = Depends(require_session)):
    form = await request.form()
    with db(request) as conn:
        row = workers.get(conn, worker_id)
        if not row:
            return _not_found(request, session)
        defaults = settings.get_all(conn, env_defaults(request))
        data, errors = workers.validate(form, defaults)
        if not errors:
            try:
                workers.update(conn, worker_id, data)
                return redirect("/workers?msg=updated")
            except workers.NameExists:
                errors["name"] = "is already used by another worker"
        elif data.get("name") and workers.NAME_RE.match(data["name"]) and conn.execute(
                "SELECT 1 FROM workers WHERE name = ? AND id != ?", (data["name"], worker_id)).fetchone():
            errors["name"] = "is already used by another worker"
    values = {k: str(form.get(k) or "") for k in FORM_KEYS} | {"active": bool(form.get("active"))}
    return _form_page(request, session, creating=False, values=values, errors=errors, worker=row, status_code=422)


def _toggle(request, worker_id, session, active):
    with db(request) as conn:
        if not workers.set_active(conn, worker_id, active):
            return _not_found(request, session)
    return redirect("/workers?msg=" + ("activated" if active else "deactivated"))


@protected.post("/workers/{worker_id}/deactivate", include_in_schema=False)
def worker_deactivate(request: Request, worker_id: int = ID, session: Session = Depends(require_session)):
    return _toggle(request, worker_id, session, False)


@protected.post("/workers/{worker_id}/activate", include_in_schema=False)
def worker_activate(request: Request, worker_id: int = ID, session: Session = Depends(require_session)):
    return _toggle(request, worker_id, session, True)


def _confirm(request, session, worker_id, *, action: str):
    with db(request) as conn:
        row = workers.get(conn, worker_id)
    if not row:
        return _not_found(request, session)
    return render(request, "worker_confirm.html", session, active="workers", title="Confirm", worker=row, action=action)


@protected.get("/workers/{worker_id}/regenerate", response_class=HTMLResponse, include_in_schema=False)
def worker_regenerate_confirm(request: Request, worker_id: int = ID, session: Session = Depends(require_session)):
    return _confirm(request, session, worker_id, action="regenerate")


@protected.post("/workers/{worker_id}/regenerate", response_class=HTMLResponse, include_in_schema=False)
def worker_regenerate(request: Request, worker_id: int = ID, session: Session = Depends(require_session)):
    with db(request) as conn:
        token = workers.regenerate_token(conn, worker_id)
        if token is None:
            return _not_found(request, session)
        return _token_page(request, session, workers.get(conn, worker_id), token, created=False)


@protected.get("/workers/{worker_id}/delete", response_class=HTMLResponse, include_in_schema=False)
def worker_delete_confirm(request: Request, worker_id: int = ID, session: Session = Depends(require_session)):
    return _confirm(request, session, worker_id, action="delete")


@protected.post("/workers/{worker_id}/delete", include_in_schema=False)
def worker_delete(request: Request, worker_id: int = ID, session: Session = Depends(require_session)):
    with db(request) as conn:
        if not workers.delete(conn, worker_id):
            return _not_found(request, session)
    return redirect("/workers?msg=deleted")
