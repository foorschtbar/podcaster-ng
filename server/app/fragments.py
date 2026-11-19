"""The live regions of the admin UI as HTML fragments: the page render, the WebSocket push and the polling fallback
all call ``render_fragment``, so there is one source of markup. Fragments never contain forms, tokens or secrets."""

from urllib.parse import parse_qs

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, Response

from . import __version__, events, podcasts, queue, settings, tasks_ui, workers, workers_ui
from .dashboard_ui import errors_context, kpi_context, queue_context, workers_context
from .db import connect
from .web import Session, protected, require_session, templates

SHOWS = ("problems", "working", "idle")


def _params(query: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(query[:200], keep_blank_values=False).items()}


def _html(name: str, **ctx) -> str:
    return templates.get_template(name).render(**ctx)


def render_fragment(config, topic: str, query: str = "") -> str | None:
    """HTML of one live region, or None for an unknown topic or a missing item (the client keeps what it has)."""
    q = _params(query)
    conn = connect(config.db_path)
    try:
        defaults = settings.get_all(conn, {"base_url": config.base_url})
        if topic == "nav":
            return _html("_nav_badge.html", problems=workers.problem_count(conn, defaults["worker_online_seconds"], __version__))
        if topic == "banner":
            return _html("_banner.html", **workers_context(conn, defaults))
        if topic == "workers":
            show = q.get("show") if q.get("show") in SHOWS else None
            ctx = workers_context(conn, defaults, show)
            return _html("_workers_section.html" if q.get("view") == "dash" else "_worker_grid.html", **ctx)
        if topic == "wdetail":
            ctx = workers_ui.detail_context(conn, defaults, q.get("id", ""))
            return _html("_worker_detail.html", **ctx) if ctx else None
        if topic == "kpi":
            return _html("_kpis.html", **kpi_context(conn, config.data_dir, q.get("metric", "downloads")))
        if topic == "queue":
            return _html("_queue_card.html", **queue_context(conn))
        if topic == "errors":
            return _html("_errors_card.html", **errors_context(conn))
        if topic == "tasks":
            state, podcast, type_ = tasks_ui._filters(q.get("state"), q.get("podcast"), q.get("type"))
            rows = queue.list_tasks(conn, state, podcast, type_, tasks_ui.PAGE_SIZE, 0)
            return _html("_task_rows.html", tasks=rows, state=state, podcast=podcast, type=type_)
        if topic == "events":
            kind = q.get("kind") if q.get("kind") in events.KINDS else None
            podcast = q.get("podcast") if q.get("podcast") and podcasts.SLUG_RE.match(q["podcast"]) else None
            rows = events.list_events(conn, kind, podcast, 50, 0)
            return _html("_event_rows.html", rows=rows, kind=kind, podcast=podcast)
        return None
    finally:
        conn.close()


@protected.get("/fragments/{topic}", response_class=HTMLResponse, include_in_schema=False)
def fragment(request: Request, topic: str, q: str = "", session: Session = Depends(require_session)):
    """Polling fallback for browsers or proxies that cannot keep a WebSocket open."""
    from starlette.concurrency import run_in_threadpool  # noqa: F401
    html = render_fragment(request.app.state.config, topic, q)
    return HTMLResponse(html) if html is not None else Response(status_code=404)
