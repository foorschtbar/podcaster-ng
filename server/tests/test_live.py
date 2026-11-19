"""Worker status model and live updates: broker rules, WebSocket access, snapshots, pushes, fragments."""

import json
import time
from datetime import timedelta

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import live, queue, workers
from app.db import connect
from app.main import create_app
from app.workers_ui import progress_percent, worker_cards, worker_summary

from helpers import do_login, make_config
from qhelpers import NOW, add_download, add_podcast, add_worker, claim

ONLINE = 120


def stamp(delta_s=0):
    return queue.ts(queue.utcnow() + timedelta(seconds=delta_s))


@pytest.fixture
def conn(tmp_path):
    from app.migrations import migrate
    config = make_config(tmp_path)
    migrate(config.db_path, config.backup_dir)
    c = connect(config.db_path)
    add_podcast(c, "abgt")
    yield c
    c.close()


def health(conn, w, working=False, server="v2.0.0"):
    return workers.health(workers.get(conn, w["id"]), ONLINE, server, working)


# --- status model (first match wins) -----------------------------------------------------------------------------

def test_every_state_of_the_status_model(conn):
    fresh = {"yt-dlp": queue.utcnow().strftime("%Y.%m.%d")}
    never = add_worker(conn, "never")
    inactive = add_worker(conn, "inactive", active=0)
    offline = add_worker(conn, "offline")
    blocked = add_worker(conn, "blocked")
    outdated = add_worker(conn, "outdated")
    idle = add_worker(conn, "idle")
    working = add_worker(conn, "working")
    for w in (inactive, offline, blocked, outdated, idle, working):
        conn.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (stamp(), w["id"]))
        workers.record_hello(conn, w["id"], "v2.0.0", ["scan"], fresh)
    conn.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (stamp(-3600), offline["id"]))
    conn.execute("UPDATE workers SET download_blocked_until = ? WHERE id = ?", (stamp(1800), blocked["id"]))
    workers.record_hello(conn, outdated["id"], "v1.0.0", ["scan"], fresh)
    assert [health(conn, w, working=(w is working)) for w in (never, inactive, offline, blocked, outdated, idle, working)] == [
        "never", "inactive", "offline", "blocked", "outdated", "idle", "working"]
    # precedence: offline beats blocked, blocked beats outdated, outdated beats working
    conn.execute("UPDATE workers SET download_blocked_until = ? WHERE id = ?", (stamp(1800), offline["id"]))
    assert health(conn, offline) == "offline"
    conn.execute("UPDATE workers SET download_blocked_until = ? WHERE id = ?", (stamp(1800), outdated["id"]))
    assert health(conn, outdated, working=True) == "blocked"
    conn.execute("UPDATE workers SET download_blocked_until = NULL WHERE id = ?", (outdated["id"],))
    assert health(conn, outdated, working=True) == "outdated"


def test_an_old_yt_dlp_makes_a_worker_outdated_after_60_days(conn):
    w = add_worker(conn)
    conn.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (stamp(), w["id"]))
    for days, expected in ((59, "idle"), (61, "outdated")):
        released = (queue.utcnow() - timedelta(days=days)).strftime("%Y.%m.%d")
        workers.record_hello(conn, w["id"], "v2.0.0", ["scan"], {"yt-dlp": released})
        assert health(conn, w) == expected


def test_cards_are_sorted_problems_first_and_counted(conn):
    fresh = {"yt-dlp": queue.utcnow().strftime("%Y.%m.%d")}
    a, b, c_ = add_worker(conn, "a-idle", tier=1), add_worker(conn, "b-offline", tier=2), add_worker(conn, "c-blocked", tier=1)
    for w in (a, b, c_):
        conn.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (stamp(), w["id"]))
        workers.record_hello(conn, w["id"], "dev", ["scan"], fresh)
    conn.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (stamp(-3600), b["id"]))
    conn.execute("UPDATE workers SET download_blocked_until = ? WHERE id = ?", (stamp(1800), c_["id"]))
    cards = worker_cards(conn, {"worker_online_seconds": ONLINE})
    assert [c["row"]["name"] for c in cards] == ["b-offline", "c-blocked", "a-idle"]
    summary = worker_summary(cards)
    assert summary["worst"] == "crit" and len(summary["problems"]) == 2 and summary["online"] == 2
    assert [c["row"]["name"] for c in worker_cards(conn, {"worker_online_seconds": ONLINE}, "problems")] == ["b-offline", "c-blocked"]
    assert workers.problem_count(conn, ONLINE, "dev") == 2


def test_resource_warnings_and_progress_percent():
    assert workers.resource_warnings({"disk_total_mb": 1000, "disk_free_mb": 50, "mem_total_mb": 1000, "mem_available_mb": 600}) == ["Disk 95 % full"]
    assert workers.resource_warnings({"disk_total_mb": 1000, "disk_free_mb": 100}) == ["Disk 90 % full"]
    assert workers.resource_warnings({}) == []
    assert progress_percent("uploading audio 40%") == 40 and progress_percent("downloading") is None and progress_percent("250 %") == 100


# --- broker rules -------------------------------------------------------------------------------------------------

def test_wants_are_validated():
    assert live.parse_wants({"subscribe": [{"t": "workers", "q": "show=problems"}, {"t": "nav"}]}) == {("workers", "show=problems"), ("nav", "")}
    assert live.parse_wants({"subscribe": [{"t": "nope"}]}) is None
    assert live.parse_wants({"subscribe": [{"t": "tasks", "q": "x" * 500}]}) is None
    assert live.parse_wants({"subscribe": [{"t": "nav"}] * 13}) is None
    assert live.parse_wants("subscribe") is None and live.parse_wants({"subscribe": "all"}) is None


def test_origin_must_be_this_site():
    assert live.origin_allowed("https://pod.example", "pod.example")
    assert live.origin_allowed("https://other.example", "pod.example", "https://other.example") is True
    assert not live.origin_allowed("https://evil.example", "pod.example", "https://pod.example")
    assert live.origin_allowed(None, "pod.example")          # no Origin: not a browser


def test_the_ticking_time_text_does_not_count_as_a_change():
    a = 'seen <time data-ago="1">3 s ago</time> x'
    b = 'seen <time data-ago="1">9 s ago</time> x'
    assert live.normalise(a) == live.normalise(b) and live.normalise(a) != live.normalise(a.replace(" x", " y"))


# --- WebSocket ------------------------------------------------------------------------------------------------------

@pytest.fixture
def ui(tmp_path):
    with TestClient(create_app(make_config(tmp_path)), base_url="https://testserver", follow_redirects=False) as client:
        do_login(client)
        client.db = client.app.state.config.db_path
        c = connect(client.db)
        add_podcast(c, "abgt")
        client.worker = add_worker(c, "homesrv01", tier=2)
        c.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (stamp(), client.worker["id"]))
        c.close()
        yield client


HEAD = {"origin": "https://testserver"}


def ws_of(client, **headers):
    """The Secure session cookie is not sent over ws:// by the test client, so it is passed by hand."""
    jar = {c.name: c.value for c in client.cookies.jar}
    return client.websocket_connect("/ws", headers={**HEAD, "cookie": f"pn_session={jar['pn_session']}", **headers})


def subscribe(ws, *wants):
    ws.send_text(json.dumps({"subscribe": [{"t": t, "q": q} for t, q in wants]}))
    got = {}
    for _ in wants:
        m = json.loads(ws.receive_text())
        got[(m["topic"], m["q"])] = m["html"]
    return got


def test_the_socket_needs_a_session(tmp_path):
    with TestClient(create_app(make_config(tmp_path)), base_url="https://testserver") as anon:
        with pytest.raises(WebSocketDisconnect):
            with anon.websocket_connect("/ws", headers=HEAD):
                pass


def test_a_foreign_origin_is_refused(ui):
    with pytest.raises(WebSocketDisconnect):
        with ws_of(ui, origin="https://evil.example"):
            pass


def test_snapshot_on_subscribe_equals_the_page_fragments(ui):
    with ws_of(ui) as ws:
        got = subscribe(ws, ("nav", ""), ("workers", "view=dash"), ("banner", ""), ("queue", ""))
    assert "homesrv01" in got[("workers", "view=dash")] and "All fine" in got[("banner", "")]
    for (topic, q), html in got.items():
        assert ui.get(f"/fragments/{topic}", params={"q": q}).text == html           # one source of markup
    assert "homesrv01" in ui.get("/dashboard").text and 'data-live="workers"' in ui.get("/dashboard").text


def test_fragments_hold_no_forms_tokens_or_secrets(ui):
    page_token = ui.get("/dashboard").text
    for topic in live.TOPICS:
        html = ui.get(f"/fragments/{topic}", params={"q": "id=1"}).text
        assert "<form" not in html and "csrf" not in html.lower() and "token_hash" not in html and "pnw_" not in html, topic
    assert page_token


def test_a_change_is_pushed_without_asking(ui):
    with ws_of(ui) as ws:
        got = subscribe(ws, ("banner", ""))
        assert "All fine" in got[("banner", "")]
        conn = connect(ui.db)
        conn.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (stamp(-3600), ui.worker["id"]))
        workers.touch(conn, 99999)                     # any worker activity announces the change
        conn.close()
        started = time.time()
        m = json.loads(ws.receive_text())
        assert m["topic"] == "banner" and "1 worker needs attention: homesrv01" in m["html"]
        assert time.time() - started < 6


def test_bad_messages_close_the_socket(ui):
    with ws_of(ui) as ws:
        ws.send_text(json.dumps({"subscribe": [{"t": "secrets"}]}))
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_text()
        assert info.value.code == 1003
    with ws_of(ui) as ws:
        ws.send_text("x" * 5000)
        with pytest.raises(WebSocketDisconnect) as info:
            ws.receive_text()
        assert info.value.code == 1009


def test_fragment_endpoint_needs_login_and_knows_its_topics(ui, tmp_path):
    assert ui.get("/fragments/nothing").status_code == 404
    assert ui.get("/fragments/tasks", params={"q": "state=pending"}).status_code == 200
    assert ui.get("/fragments/wdetail", params={"q": "id=999"}).status_code == 404
    with TestClient(create_app(make_config(tmp_path / "x")), base_url="https://testserver", follow_redirects=False) as anon:
        assert anon.get("/fragments/workers").status_code == 303


def test_the_task_list_fragment_follows_its_filter(ui):
    c = connect(ui.db)
    add_download(c, "abgt", "v1", title="Pending one")
    add_download(c, "abgt", "v2", title="Closed one", state="closed")
    c.close()
    html = ui.get("/fragments/tasks", params={"q": "state=closed"}).text
    assert "Closed one" in html and "Pending one" not in html
    assert "Pending one" in ui.get("/fragments/tasks").text


def test_the_nav_badge_counts_problem_workers(ui):
    assert 'class="cnt"' not in ui.get("/dashboard").text
    c = connect(ui.db)
    c.execute("UPDATE workers SET last_seen = ? WHERE id = ?", (stamp(-3600), ui.worker["id"]))
    c.close()
    assert ui.get("/dashboard").text.count('class="cnt"') >= 2          # sidebar and bottom tabs
    assert 'class="cnt"' in ui.get("/fragments/nav").text
