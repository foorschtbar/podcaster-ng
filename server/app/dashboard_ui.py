"""Admin UI: dashboard (workers first, key figures, charts). The sections are built by separate functions so the
live updates (``fragments.py``) render exactly what the page renders."""

from datetime import timedelta

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse

from . import charts, notifications, queue, settings, stats
from .web import Session, db, env_defaults, protected, render, require_session, templates
from .workers_ui import worker_cards, worker_summary

DAYS = 30
METRICS = {"downloads": "Downloads", "feeds": "Feed requests"}

templates.env.globals["rank_bar"] = charts.rank_bar
templates.env.globals["meter"] = charts.meter
templates.env.globals["sparkline"] = charts.sparkline


def workers_context(conn, defaults: dict, show: str | None = None) -> dict:
    cards = worker_cards(conn, defaults, show)
    everything = cards if not show else worker_cards(conn, defaults)
    return {"cards": cards, "summary": worker_summary(everything), "show": show}


def _delta(values: list[int]) -> dict:
    """Last 7 days against the 7 days before."""
    now, before = sum(values[-7:]), sum(values[-14:-7])
    if not before:
        return {"now": now, "pct": None}
    return {"now": now, "pct": round(100 * (now - before) / before)}


def kpi_context(conn, data_dir, metric: str = "downloads") -> dict:
    """Key figures with trend, the 30-day chart and the storage overview."""
    metric = metric if metric in METRICS else "downloads"
    today = stats.today()
    series = stats.daily_series(conn, DAYS, today)
    days = [row["day"] for row in series]
    feeds = [row["feed"] for row in series]
    files = [row["file"] for row in series]
    sent = [row["bytes"] for row in series]
    storage = stats.storage_overview(conn, data_dir)
    done = queue.done_per_day(conn, DAYS, today)
    values, area = (files, False) if metric == "downloads" else (feeds, True)
    peak = max(series, key=lambda r: r["file"])
    return {
        "days": DAYS, "series": series, "metric": metric, "metrics": METRICS, "storage": storage,
        "totals": {"feed": sum(feeds), "file": sum(files), "bytes": sum(sent),
                   "week_feed": sum(feeds[-7:]), "week_file": sum(files[-7:]), "week_bytes": sum(sent[-7:])},
        "deltas": {"file": _delta(files), "feed": _delta(feeds), "bytes": _delta(sent)},
        "sparks": {"file": charts.sparkline(files), "feed": charts.sparkline(feeds), "bytes": charts.sparkline(sent),
                   "queue": charts.sparkline(done)},
        "chart": charts.column_chart(days, values, label=f"{METRICS[metric]} per day, last {DAYS} days",
                                     unit=METRICS[metric].lower(), area=area),
        "chart_total": sum(values), "peak": peak if peak["file"] and metric == "downloads" else None,
        "disk_used_fraction": (storage["disk"]["used"] / storage["disk"]["total"]) if storage["disk"] else 0,
        "queue": queue.counts(conn),
    }


def queue_context(conn) -> dict:
    done = queue.done_per_day(conn, 14)
    return {"queue": queue.counts(conn), "done_14": done, "done_14_total": sum(done), "done_spark": charts.sparkline(done, 200, 30)}


def errors_context(conn) -> dict:
    return {"recent_errors": queue.recent_errors(conn, 3)}


def dashboard_context(conn, data_dir, env_defaults: dict | None = None, metric: str = "downloads") -> dict:
    """Everything the dashboard shows."""
    today = stats.today()
    defaults = settings.get_all(conn, env_defaults)
    top = stats.top_episodes(conn, DAYS, 10, today)
    storage = stats.storage_overview(conn, data_dir)
    return {
        **workers_context(conn, defaults), **kpi_context(conn, data_dir, metric), **queue_context(conn),
        **errors_context(conn),
        "top_episodes": top, "top_max": top[0]["count"] if top else 1,
        "apps_files": _shares(stats.app_shares(conn, "file", DAYS, today)),
        "apps_feeds": _shares(stats.app_shares(conn, "feed", DAYS, today)),
        "attempt_stats": _attempt_stats(conn), "messages": notifications.recent(conn, 5),
        "storage_max": max([p["size"] for p in storage["podcasts"]], default=0) or 1,
        "since": today - timedelta(days=DAYS - 1),
    }


def _shares(rows: list[tuple[str, int]]) -> dict:
    total = sum(n for _, n in rows)
    return {"rows": [(g, n, n / total) for g, n in rows], "total": total, "max": rows[0][1] if rows else 1}


@protected.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request, metric: str = "downloads", session: Session = Depends(require_session)):
    with db(request) as conn:
        ctx = dashboard_context(conn, request.app.state.config.data_dir, env_defaults(request), metric)
    return render(request, "dashboard.html", session, active="dashboard", title="Dashboard", **ctx)


def _attempt_stats(conn) -> dict:
    stats_ = queue.error_stats(conn, days=14)
    days = [stats.today() - timedelta(days=13 - i) for i in range(14)]
    values = [stats_["bot_check_per_day"].get(d.isoformat(), 0) for d in days]
    rows = [{**w, "rate": round(100 * w["ok"] / (w["ok"] + w["failed"])) if (w["ok"] + w["failed"]) else None}
            for w in stats_["workers"]]
    return {"workers": rows, "bot_total": sum(values), "bot_peak": max(values, default=0),
            "bot_chart": charts.column_chart(days, values, label="bot_check failures per day, last 14 days",
                                             unit="bot_check failures")}
