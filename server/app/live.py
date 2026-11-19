"""Live updates for the admin UI: an in-process broker that pushes server-rendered HTML fragments over a WebSocket.

Callers announce what changed with ``publish(topic, ...)`` from anywhere (also from worker threads). Topics are
coalesced: each one is re-rendered at most every ``MIN_INTERVAL`` seconds, once per distinct filter, and only when
somebody watches it. A fragment that did not change is not sent. A new connection gets a full snapshot of what it
subscribed to, so a missed message can never leave stale data. See ``docs/ui-concept.md`` (§7).
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool

from . import auth

log = logging.getLogger(__name__)

TOPICS = ("nav", "banner", "workers", "wdetail", "kpi", "queue", "errors", "tasks", "events")
MIN_INTERVAL = {"kpi": 10.0}          # seconds between pushes of one topic (default 2)
DEFAULT_INTERVAL = 2.0
TICK_TOPICS = ("nav", "banner", "workers", "wdetail", "queue")   # change with time alone (a worker goes offline)
TICK_SECONDS = 10.0
KPI_TICK_SECONDS = 60.0
PING_SECONDS = 25.0
MAX_SUBSCRIPTIONS = 12
MAX_CONNECTIONS = 30
MAX_MESSAGE = 2048
TIME_TEXT = re.compile(r"(<time[^>]*>)[^<]*")


def normalise(html: str) -> str:
    """The text inside <time> elements ticks in the browser; it must not make a fragment look changed."""
    return TIME_TEXT.sub(r"\1", html)


@dataclass(eq=False)
class Sub:
    ws: WebSocket
    wants: set = field(default_factory=set)      # {(topic, query string)}


class Broker:
    def __init__(self):
        self.subs: set[Sub] = set()
        self.dirty: set[str] = set()
        self.last_push: dict[str, float] = {}
        self.sent: dict[tuple[str, str], str] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.render = None                        # callable(topic, query) -> html, runs in a thread
        self._task: asyncio.Task | None = None

    # -- called from anywhere ------------------------------------------------------------------
    def publish(self, *topics: str) -> None:
        loop = self.loop
        if loop is None or not self.subs:
            return
        try:
            loop.call_soon_threadsafe(self.dirty.update, topics)
        except RuntimeError:                      # loop already closed
            pass

    # -- lifecycle --------------------------------------------------------------------------------
    def start(self, render) -> None:
        self.loop = asyncio.get_running_loop()
        self.render = render
        self.dirty.clear()
        self.last_push.clear()
        self.sent.clear()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self.loop = None
        self.subs.clear()

    # -- loop -------------------------------------------------------------------------------------
    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        next_tick, next_kpi = started + TICK_SECONDS, started + KPI_TICK_SECONDS
        while True:
            await asyncio.sleep(0.5)
            now = loop.time()
            if now >= next_tick:
                self.dirty.update(TICK_TOPICS)
                next_tick = now + TICK_SECONDS
            if now >= next_kpi:
                self.dirty.update(("kpi", "errors"))
                next_kpi = now + KPI_TICK_SECONDS
            due = [t for t in list(self.dirty) if now - self.last_push.get(t, 0) >= MIN_INTERVAL.get(t, DEFAULT_INTERVAL)]
            for topic in due:
                self.dirty.discard(topic)
                self.last_push[topic] = now
                try:
                    await self._push(topic)
                except Exception:  # noqa: BLE001 - one broken fragment must not stop the others
                    log.warning("Live update of %s failed", topic, exc_info=True)

    async def _push(self, topic: str) -> None:
        queries = {q for sub in self.subs for t, q in sub.wants if t == topic}
        for query in queries:
            html = await run_in_threadpool(self.render, topic, query)
            key = (topic, query)
            if html is None or normalise(html) == self.sent.get(key):
                continue
            self.sent[key] = normalise(html)
            await self._send([s for s in self.subs if key in s.wants], key, html)
        for key in [k for k in self.sent if k[0] == topic and k[1] not in queries]:
            del self.sent[key]                    # nobody watches this filter any more

    async def _send(self, subs: list[Sub], key: tuple[str, str], html: str) -> None:
        message = json.dumps({"topic": key[0], "q": key[1], "html": html})
        for sub in subs:
            try:
                await sub.ws.send_text(message)
            except Exception:  # noqa: BLE001 - dead connection, its handler cleans up
                self.subs.discard(sub)

    async def snapshot(self, sub: Sub, wants: set) -> None:
        for key in sorted(wants):
            html = await run_in_threadpool(self.render, *key)
            if html is not None:
                self.sent.setdefault(key, normalise(html))
                await self._send([sub], key, html)


broker = Broker()


def publish(*topics: str) -> None:
    broker.publish(*topics)


def parse_wants(data) -> set | None:
    """Validate a subscribe message: ``{"subscribe": [{"t": topic, "q": query}, ...]}``."""
    items = data.get("subscribe") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) > MAX_SUBSCRIPTIONS:
        return None
    wants = set()
    for item in items:
        if not (isinstance(item, dict) and item.get("t") in TOPICS and isinstance(item.get("q", ""), str)
                and len(item.get("q", "")) <= 200):
            return None
        wants.add((item["t"], item.get("q", "")))
    return wants


def origin_allowed(origin: str | None, host: str | None, base_url: str = "") -> bool:
    """A browser always sends Origin on a WebSocket; it has to be this site. (No Origin: not a browser.)"""
    if not origin:
        return True
    netloc = urlsplit(origin).netloc.lower()
    allowed = {(host or "").lower(), urlsplit(base_url or "").netloc.lower()} - {""}
    return netloc in allowed


router = APIRouter()


@router.websocket("/ws")
async def websocket(ws: WebSocket):
    app = ws.app
    from .web import COOKIE  # late import: web imports the page modules

    def session_ok() -> bool:
        payload = auth.unsign(app.state.secret, "session", ws.cookies.get(COOKIE))
        return bool(payload and payload.get("u") == app.state.config.admin_user)

    if not app.state.config.admin_configured or not session_ok() or not origin_allowed(
            ws.headers.get("origin"), ws.headers.get("host"), app.state.config.base_url) or broker.loop is None \
            or len(broker.subs) >= MAX_CONNECTIONS:
        await ws.close(code=1008)
        return
    await ws.accept()
    sub = Sub(ws)
    broker.subs.add(sub)
    try:
        while True:
            try:
                raw = await asyncio.wait_for(ws.receive_text(), timeout=PING_SECONDS)
            except asyncio.TimeoutError:
                if not session_ok():
                    await ws.close(code=4401)
                    return
                await ws.send_text('{"ping":1}')
                continue
            if len(raw) > MAX_MESSAGE:
                await ws.close(code=1009)
                return
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if data == "ping" or (isinstance(data, dict) and "ping" in data):
                continue
            wants = parse_wants(data)
            if wants is None:
                await ws.close(code=1003)
                return
            sub.wants = wants
            await broker.snapshot(sub, wants)
    except WebSocketDisconnect:
        pass
    finally:
        broker.subs.discard(sub)
