"""Local worker dashboard. Nothing here contacts MAST or a coordinator."""
import json
import socket
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from rhexas.cli import build_parser
from rhexas.config import FilterConfig, default_config
from rhexas.worker.dashboard import bind_server, make_handler, resolve_bind
from rhexas.worker.live import (
    CANDIDATE_LABEL,
    DB_NAME,
    Store,
    fold_curve,
    numeric_pass,
    pace_settings,
    public_coordinator_url,
    publish_star,
    snapshot,
)
from rhexas.worker.loop import resolve_worker, run_worker


@pytest.fixture(autouse=True)
def _close_child_connection():
    yield
    from rhexas.worker import live as live_mod
    conn = live_mod._CHILD.get("conn")
    if conn is not None:
        conn.close()
        live_mod._CHILD["conn"] = None
        live_mod._CHILD["path"] = None


def _keys(value, found):
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(str(key).lower())
            _keys(item, found)
    elif isinstance(value, list):
        for item in value:
            _keys(item, found)


def _passing_row(**extra):
    row = {
        "tic": 42,
        "file": "star.fits",
        "period": 2.5,
        "t0": 100.0,
        "duration": 0.1,
        "depth": 0.01,
        "snr": 12.0,
        "sde": 9.0,
        "n_transits": 4,
        "odd_even_sigma": 0.4,
        "sec_sigma": 0.2,
    }
    row.update(extra)
    return row


def _curve():
    import numpy as np
    time_values = np.linspace(100.0, 127.0, 360)
    phase = np.mod(time_values - 100.0, 2.5) / 2.5
    phase = np.where(phase > 0.5, phase - 1.0, phase)
    flux = np.where(np.abs(phase) < 0.02, 0.99, 1.0)
    return time_values, flux


class _Coord:
    def __init__(self, assignment):
        self.assignment = assignment
        self.submitted = []
        self.claimed = False

    def current(self):
        if self.claimed and self.assignment is not None:
            return {"assignment": self.assignment}
        return {"assignment": None}

    def claim(self):
        self.claimed = True
        return {"assignment": self.assignment}

    def submit(self, assignment_id, stars, candidates):
        self.submitted.append({"assignment_id": assignment_id, "stars": stars, "candidates": candidates})
        self.assignment = None
        self.claimed = False
        return {"verdict": "pending", "token": "rhx_test"}

    def heartbeat(self, assignment_id):
        return {"expires_at": "2026-01-01T00:00:00+00:00"}


def test_numeric_pass_and_fold_keep_a_dip_at_phase_zero():
    limits = {
        "sde_min": 6, "snr_min": 7, "min_transits": 3, "max_depth": 0.05,
        "odd_even_max_sigma": 3, "secondary_max_sigma": 3, "max_duration_fraction": 0.12,
    }
    assert numeric_pass(_passing_row(), limits)
    assert not numeric_pass(_passing_row(snr=1), limits)
    assert not numeric_pass({"tic": 1, "period": 1.0}, limits)
    time_values, flux = _curve()
    phase, folded = fold_curve(time_values, flux, 2.5, 100.0)
    assert phase and folded
    assert min(phase) >= -0.5 and max(phase) <= 0.5
    center = folded[min(range(len(phase)), key=lambda i: abs(phase[i]))]
    assert center < 0.995
    assert public_coordinator_url("https://user:rhx_secret@api.example/v1?x=1") == "https://api.example/v1"


def test_publish_star_writes_a_curve_and_an_unverified_candidate(tmp_path):
    spec = {"db": str(tmp_path / DB_NAME), "project": "exoplanets", "sector": 107, "unit_id": 3}
    spec.update({
        "sde_min": 6, "snr_min": 7, "min_transits": 3, "max_depth": 0.05,
        "odd_even_max_sigma": 3, "secondary_max_sigma": 3, "max_duration_fraction": 0.12,
    })
    time_values, flux = _curve()
    publish_star(spec, _passing_row(), time_values, flux, processing=True)
    mid = snapshot(tmp_path)
    assert mid["current_star"] is None
    assert mid["processing"]["tic"] == 42
    assert mid["candidates"] == []
    publish_star(spec, _passing_row(), time_values, flux, processing=False)
    publish_star(spec, _passing_row(tic=99), time_values, flux, processing=True)
    held = snapshot(tmp_path)
    assert held["current_star"]["tic"] == 42
    assert held["current_star"]["period"] == pytest.approx(2.5)
    assert held["current_star"]["flux"]
    assert held["processing"]["tic"] == 99
    publish_star(spec, _passing_row(tic=99, snr=1), time_values, flux, processing=False)
    snap = snapshot(tmp_path)
    assert snap["current_star"]["tic"] == 99
    assert snap["current_star"]["flux"]
    assert snap["processing"] is None
    assert [row["tic"] for row in snap["candidates"]] == [42]
    hit = snap["candidates"][0]
    assert hit["label"] == CANDIDATE_LABEL
    assert hit["period"] == pytest.approx(2.5)
    assert hit["depth"] == pytest.approx(0.01)
    assert hit["snr"] == pytest.approx(12)
    assert hit["phase"] and hit["folded"]
    assert b"rhx_" not in (tmp_path / DB_NAME).read_bytes()


def test_lifetime_counters_and_redaction(tmp_path):
    store = Store(tmp_path)
    store.set_worker(
        pid=0, procs=2, threads=2, priority="low", max_cache_gb=20,
        coordinator_url="https://api.megarhexas.com",
    )
    store.set_connection(True, "connected rhx_secretvalue")
    store.note_submit({"verdict": "agreed", "token": "rhx_secretvalue"}, 4)
    store.note_submit({"verdict": "pending"}, 1)
    store.note_submit({"verdict": "disagreed"}, 2)
    blob = b"".join(path.read_bytes() for path in tmp_path.glob("dashboard.sqlite*"))
    assert b"rhx_secretvalue" not in blob
    snap = snapshot(tmp_path)
    life = snap["lifetime"]
    assert life == {
        "stars_searched": 7,
        "batches_submitted": 3,
        "batches_agreed": 1,
        "batches_verified": 1,
        "contributions_pending": 1,
        "contributions_verified": 1,
    }
    assert "rhx_secretvalue" not in snap["connection"]["detail"]
    assert "rhx_redacted" in snap["connection"]["detail"]
    assert snap["resources"]["max_cache_gb"] == 20
    assert snap["resources"]["procs"] == 2
    keys = set()
    _keys(snap, keys)
    assert "token" not in keys


def test_worker_writes_the_state_file_and_never_the_token(tmp_path, monkeypatch):
    monkeypatch.setattr("rhexas.worker.loop.apply_priority", lambda priority: 0)

    def download(cfg, tics):
        cfg.sector_data.mkdir(parents=True, exist_ok=True)

    def search(cfg, tics, procs):
        cfg.sector_results.mkdir(parents=True, exist_ok=True)
        lines = ["tic,period,sde,depth,snr,error"]
        for tic in sorted(tics):
            lines.append(f"{tic},1.5,10,0.01,9,")
        (cfg.sector_results / "bls_raw.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def filt(cfg, tics):
        (cfg.sector_results / "candidates.csv").write_text(
            "tic,period,depth,snr,sde,status,score,flags\n7,1.5,0.01,9,10,NEW,12,\n",
            encoding="utf-8",
        )

    assignment = {
        "assignment_id": 8,
        "unit_id": 1,
        "generation": 1,
        "sector": 107,
        "project": "exoplanets",
        "tics": [7, 8],
        "n_tics": 2,
        "expires_at": "2026-01-02T00:00:00+00:00",
    }
    cfg = resolve_worker(default_config(tmp_path), token="rhx_test", procs=2, threads=2, environ={})
    code = run_worker(
        cfg, once=True, client=_Coord(assignment), download=download, search=search, filt=filt, heartbeat_s=0,
    )
    assert code == 0
    cache = tmp_path / "worker-cache"
    assert (cache / DB_NAME).is_file()
    assert not (cache / "state.json").exists()
    blob = b"".join(path.read_bytes() for path in cache.glob("dashboard.sqlite*"))
    assert b"rhx_test" not in blob
    log = (cache / "worker.log").read_text(encoding="utf-8")
    assert "rhx_test" not in log
    assert "coordinator" in log
    snap = snapshot(cache)
    assert "rhx_test" not in json.dumps(snap)
    batch = snap["batch"]
    assert batch["project"] == "exoplanets"
    assert batch["sector"] == 107
    assert batch["unit_id"] == 1
    assert batch["stars_done"] == 2
    assert batch["stars_total"] == 2
    assert batch["stage"] == "uploaded"
    life = snap["lifetime"]
    assert life["stars_searched"] == 2
    assert life["batches_submitted"] == 1
    assert life["batches_agreed"] == 0
    assert life["batches_verified"] == 0
    assert life["contributions_pending"] == 1
    assert life["contributions_verified"] == 0
    assert snap["candidates"][0]["tic"] == 7
    assert snap["candidates"][0]["period"] == pytest.approx(1.5)
    assert snap["candidates"][0]["depth"] == pytest.approx(0.01)
    assert snap["candidates"][0]["snr"] == pytest.approx(9)
    assert snap["candidates"][0]["label"] == CANDIDATE_LABEL
    assert snap["resources"]["procs"] == 2
    assert snap["resources"]["threads"] == 2
    assert snap["resources"]["max_cache_gb"] == 20
    assert snap["connection"]["ok"] is True
    keys = set()
    _keys(snap, keys)
    assert "token" not in keys


def _start(cache):
    httpd, port = bind_server("127.0.0.1", 0, make_handler(cache, {"max_cache_gb": 20, "procs": 2, "threads": 2}))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    return httpd, port, thread


def _stop(httpd, thread):
    httpd.dashboard_stop.set()
    httpd.shutdown()
    thread.join(timeout=3)
    httpd.server_close()


def _get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
        body = response.read()
        ctype = response.headers.get("Content-Type", "")
    return ctype, body


def test_mission_payload_maps_worker_snapshot(tmp_path):
    store = Store(tmp_path)
    store.begin_batch(
        {"project": "exoplanets", "sector": 83, "unit_id": 2, "assignment_id": 1, "n_tics": 10, "tics": list(range(1, 11))},
        "searching",
    )
    httpd, port, thread = _start(tmp_path)
    try:
        _ctype, body = _get(port, "/api/mission")
        payload = json.loads(body)
        assert payload["state"]["sector"] == 83
        assert "hist" in payload and "sde" in payload["hist"]
        assert isinstance(payload["cands"], list)
    finally:
        _stop(httpd, thread)


def test_dashboard_endpoints_return_json_and_hide_the_token(tmp_path):
    store = Store(tmp_path)
    store.begin_batch({
        "project": "exoplanets", "sector": 96, "unit_id": 4, "assignment_id": 9,
        "n_tics": 10, "tics": [1],
    }, "searching")
    store.update_batch(stars_done=3, stars_total=10, per_s=0.5, eta_min=12.0, progress_kind="stars")
    store.set_worker(pid=0, procs=2, threads=2, priority="low", max_cache_gb=20, coordinator_url="https://api.megarhexas.com")
    store.record_candidates(
        {"project": "exoplanets", "sector": 96, "unit_id": 4},
        [{"tic": 15, "period": 3.25, "depth": 0.002, "snr": 11.5, "sde": 8}],
    )
    conn = sqlite3.connect(tmp_path / DB_NAME)
    conn.execute(
        """INSERT INTO kv (key, value) VALUES ('connection', ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        ('{"ok": true, "detail": "rhx_secretvalue", "token": "rhx_secretvalue"}',),
    )
    conn.commit()
    conn.close()
    (tmp_path / "worker.log").write_text("searching TIC 15\nrhx_secretvalue\n", encoding="utf-8")
    secret = b"rhx_secretvalue"
    httpd, port, thread = _start(tmp_path)
    try:
        ctype, body = _get(port, "/api/state")
        assert ctype.startswith("application/json")
        assert secret not in body
        payload = json.loads(body)
        assert payload["batch"]["project"] == "exoplanets"
        assert payload["batch"]["sector"] == 96
        assert payload["batch"]["unit_id"] == 4
        assert payload["batch"]["stars_done"] == 3
        assert payload["batch"]["stars_total"] == 10
        assert payload["batch"]["eta_min"] == pytest.approx(12)
        assert payload["batch"]["per_s"] == pytest.approx(0.5)
        hit = payload["candidates"][0]
        assert hit["tic"] == 15
        assert hit["period"] == pytest.approx(3.25)
        assert hit["depth"] == pytest.approx(0.002)
        assert hit["snr"] == pytest.approx(11.5)
        assert hit["label"] == CANDIDATE_LABEL
        assert payload["resources"]["max_cache_gb"] == 20
        assert payload["resources"]["procs"] == 2
        assert "rhx_redacted" in payload["connection"]["detail"]
        assert any("searching TIC 15" in line for line in payload["log_tail"])
        keys = set()
        _keys(payload, keys)
        assert "token" not in keys

        ctype, log_body = _get(port, "/api/log")
        assert ctype.startswith("application/json")
        assert secret not in log_body
        log_payload = json.loads(log_body)
        assert any("searching TIC 15" in line for line in log_payload["lines"])
        assert any("rhx_redacted" in line for line in log_payload["lines"])

        ctype, page = _get(port, "/")
        assert ctype.startswith("text/html")
        text = page.decode("utf-8")
        assert "candidates, unverified" in text
        assert "pollBusy" in text and "schedulePoll" in text
        assert "POLL_MS=250" in text
        assert "requestAnimationFrame(frameLoop)" in text
        assert "animation:trspin 12s linear infinite" in text
        assert "hue-rotate(349deg)" not in text
        assert "triskelion" in text
        assert "does not announce a discovery" in text.lower()
        assert secret not in page

        ctype, events = _get(port, "/events?once=1")
        assert "text/event-stream" in ctype
        assert events.startswith(b"data: ")
        assert secret not in events
        event = json.loads(events.split(b"\n", 1)[0][len(b"data: "):])
        assert event["batch"]["unit_id"] == 4
        assert event["candidates"][0]["label"] == CANDIDATE_LABEL
    finally:
        _stop(httpd, thread)


def test_busy_port_is_skipped_and_the_default_bind_is_loopback():
    host, port = resolve_bind(None, None)
    assert (host, port) == ("127.0.0.1", 8080)
    assert resolve_bind("  ", None) == ("127.0.0.1", 8080)
    assert resolve_bind("0.0.0.0", 9090) == ("0.0.0.0", 9090)
    with pytest.raises(ValueError):
        resolve_bind("127.0.0.1", 70000)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    busy = sock.getsockname()[1]
    try:
        httpd, chosen = bind_server("127.0.0.1", busy, make_handler(".", {}))
    finally:
        sock.close()
    try:
        assert chosen != busy
        assert busy < chosen <= busy + 49
    finally:
        httpd.server_close()


def test_cli_accepts_dashboard_flags_without_a_token_flag_on_attach():
    worker = build_parser().parse_args([
        "worker", "--dashboard", "--dashboard-port", "9091", "--dashboard-host", "0.0.0.0", "--no-browser", "--once",
    ])
    assert worker.dashboard is True
    assert worker.dashboard_port == 9091
    assert worker.dashboard_host == "0.0.0.0"
    assert worker.no_browser is True
    attached = build_parser().parse_args([
        "worker-dashboard", "--cache-dir", "worker-cache", "--dashboard-port", "9092", "--no-browser",
    ])
    assert attached.cmd == "worker-dashboard"
    assert attached.dashboard_port == 9092
    assert attached.cache_dir == "worker-cache"
    assert not hasattr(attached, "token")
    plain = build_parser().parse_args(["worker", "--once"])
    assert plain.dashboard is False
    assert plain.dashboard_port is None
    assert plain.dashboard_host is None


def test_spawn_pool_installs_the_live_spec_in_the_child():
    """The dashboard search path must reach the child without inheriting parent handles."""
    from multiprocessing import get_context

    from rhexas.config import SearchConfig
    from rhexas.search import _installed_live, _pool_init

    spec = {"cache": str(Path("/tmp/rhexas-live-spec")), "project": "tess", "sector": 1, "unit_id": 7}
    ctx = get_context("spawn")
    with ctx.Pool(1, initializer=_pool_init, initargs=(SearchConfig(), spec)) as pool:
        installed = pool.apply(_installed_live)
    assert installed == spec
    assert _installed_live() is None


def test_download_watcher_reports_file_rate_and_eta(tmp_path):
    from rhexas.worker.loop import _watch_downloads

    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "a_lc.fits").write_bytes(b"x")
    (folder / "b_lc.fits").write_bytes(b"x")
    store = Store(tmp_path)
    stop = threading.Event()
    thread = threading.Thread(target=_watch_downloads, args=(store, folder, 4, stop), daemon=True)
    thread.start()
    deadline = time.time() + 5
    batch = {}
    while time.time() < deadline:
        batch = snapshot(tmp_path)["batch"] or {}
        if batch.get("stars_done") == 2 and batch.get("per_s"):
            break
        time.sleep(0.05)
    stop.set()
    thread.join(timeout=3)
    assert batch["stage"] == "downloading"
    assert batch["progress_kind"] == "files"
    assert batch["stars_done"] == 2
    assert batch["stars_total"] == 4
    assert batch["per_s"] > 0
    assert batch["eta_min"] is not None and batch["eta_min"] >= 0


def test_cutout_serves_cached_dss_fixture(tmp_path):
    import json
    import threading
    import urllib.request

    from tests.dashboard_panel_fixture import DASHBOARD_TIC, install_dss_jpeg, seed_full_dashboard_star

    cache = tmp_path / "cache"
    seed_full_dashboard_star(cache)
    install_dss_jpeg(cache, DASHBOARD_TIC)
    httpd, port = bind_server("127.0.0.1", 0, make_handler(cache, {"max_cache_gb": 20}))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        star = snapshot(cache)["current_star"]
        url = f"http://127.0.0.1:{port}/api/cutout?tic={DASHBOARD_TIC}&ra={star['ra']}&dec={star['dec']}"
        with urllib.request.urlopen(url, timeout=10) as response:
            body = response.read()
            ctype = response.headers.get("Content-Type", "")
        assert ctype.startswith("image/jpeg")
        assert body[:2] == b"\xff\xd8"
        assert len(body) > 500
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/star?tic={DASHBOARD_TIC}", timeout=10,
        ) as response:
            payload = json.loads(response.read())
        assert payload["centroid"] and len(payload["centroid"]) == 3
        assert payload["centroid_sigma"] == pytest.approx(0.55)
        assert payload["centroid_shift_arcsec"] == pytest.approx(0.21)
    finally:
        httpd.dashboard_stop.set()
        httpd.shutdown()
        thread.join(timeout=3)
        httpd.server_close()


def test_page_is_the_restored_mission_dashboard():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "src" / "rhexas" / "worker" / "static" / "index.html").read_text(encoding="utf-8")
    assert "Mega Rhexas" in text and 'class="trisk"' in text
    assert 'id="nowcard"' in text and 'id="concard"' in text and "hexrow" in text
    assert "repeat(auto-fill,121.66px)" in text
    assert 'id="hexc"' in text and "/api/batches/view" in text
    assert "POLL_MS=250" in text and "pollBusy" in text
    assert "/api/mission" in text and "/api/status" in text
    assert "EventSource" not in text
    assert "setInterval(poll" not in text
    assert 'href="/sectors?v=__APP_VERSION__"' in text
    assert 'href="/batches?v=__APP_VERSION__"' in text
    assert "does not announce a discovery" in text.lower()
    assert "passes vetting" not in text
    assert "Not in this build" not in text
    assert 'id="cutc"' in text and 'id="vc_oe"' in text and 'id="vc_sec"' in text and 'id="vc_cen"' in text
    assert "vetFetch" in text and "/api/star?tic=" in text
    assert "DSS Consortium" in text or "STScI" in text
    assert "★ NEW" in text
    assert "PAGE_VERSION" in text
    assert 'id="run-switch"' in text
    assert 'role="switch"' in text
    assert "prefers-reduced-motion" in text


def test_speed_buttons_post_mode_without_sse_connect():
    from pathlib import Path
    import re

    text = (Path(__file__).resolve().parents[1] / "src" / "rhexas" / "worker" / "static" / "index.html").read_text(encoding="utf-8")
    assert "connect()" not in text
    assert "function connect" not in text
    assert text.count("\nbindSpeedButtons();\n") == 1
    assert re.search(r"fetch\('/api/mode'", text)
    assert "document.querySelectorAll('#speed .btn').forEach(b=>b.onclick=()=>{MODE=localStorage.mode=b.dataset.m;connect()" not in text
    assert "Panel grows to fit its charts" not in text
    assert 'id="sel_note"' not in text


def test_publish_star_stores_aperture_for_the_star_panel(tmp_path):
    from rhexas.worker.present import pixels_payload

    spec = {"db": str(tmp_path / DB_NAME), "project": "exoplanets", "sector": 107, "unit_id": 3}
    spec.update({
        "sde_min": 6, "snr_min": 7, "min_transits": 3, "max_depth": 0.05,
        "odd_even_max_sigma": 3, "secondary_max_sigma": 3, "max_duration_fraction": 0.12,
    })
    time_values, flux = _curve()
    publish_star(spec, _passing_row(_aperture=[[0, 1, 0], [1, 1, 0]]), time_values, flux, processing=False)
    snap = snapshot(tmp_path)
    assert snap["current_star"]["aperture"] == [[0, 1, 0], [1, 1, 0]]
    payload = pixels_payload(snap, 42)
    assert payload["kind"] == "aperture"
    assert payload["aperture"] == [[0, 1, 0], [1, 1, 0]]
    assert pixels_payload(snap, 999)["aperture"] is None


def test_attach_aperture_reads_pipeline_bits(tmp_path):
    import numpy as np
    from astropy.io import fits

    from rhexas.search import _attach_aperture

    path = tmp_path / "star_lc.fits"
    fits.writeto(path, np.zeros((2, 2)))
    fits.append(path, np.array([[1, 2], [3, 6]]))
    # Name the second extension APERTURE the way SPOC files do.
    with fits.open(path, mode="update") as hdul:
        hdul[1].name = "APERTURE"
    row = {}
    _attach_aperture(row, path)
    assert row["_aperture"] == [[0, 1], [1, 1]]

def test_mission_events_follow_the_worker_snapshot(tmp_path):
    from rhexas.worker.present import detail_payload, mission_cands, mission_lc, mission_state

    spec = {"db": str(tmp_path / DB_NAME), "project": "exoplanets", "sector": 82, "unit_id": 14}
    spec.update({
        "sde_min": 6, "snr_min": 7, "min_transits": 3, "max_depth": 0.05,
        "odd_even_max_sigma": 3, "secondary_max_sigma": 3, "max_duration_fraction": 0.12,
    })
    time_values, flux = _curve()
    row = _passing_row(ra=82.5, dec=-12.25, tmag=9.4, _pgram_p=[1.0, 2.5, 4.0], _pgram_w=[0.2, 9.0, 0.4])
    publish_star(spec, row, time_values, flux, processing=False)
    snap = snapshot(tmp_path)
    state = mission_state(snap)
    assert state["stage"] == "Starting"
    assert state["new_counts"]["total"] == 1
    panel = mission_state({
        "lifetime": {
            "stars_searched": 390, "batches_submitted": 2, "batches_agreed": 1,
            "batches_verified": 1, "contributions_pending": 1, "contributions_verified": 1,
        },
        "resources": {
            "procs": 4, "threads": 2, "priority": "low", "pid": 12, "worker_alive": True,
            "cache_bytes": 2_600_000, "max_cache_gb": 20, "cpu_percent": 15,
        },
        "connection": {"ok": True, "url": "https://coord.example/v1", "detail": "heartbeat ok"},
        "batch": {"stage": "searching"},
    })["worker_panel"]
    assert panel["stars_searched"] == 390
    assert panel["batches_submitted"] == 2
    assert panel["batches_agreed"] == 1
    assert panel["batches_verified"] == 1
    assert panel["contributions_pending"] == 1
    assert panel["contributions_verified"] == 1
    assert panel["procs"] == 4 and panel["threads"] == 2 and panel["priority"] == "low"
    assert panel["max_cache_gb"] == 20
    assert panel["ok"] is True
    assert "coordinator" in state["coord_line"]
    assert "discovery" not in json.dumps(state).lower()
    lc = mission_lc(snap["current_star"])
    assert lc["passed"] is True
    assert lc["status"] == CANDIDATE_LABEL
    assert lc["pgram"][0][1] == pytest.approx(2.5)
    assert lc["fold"][0]
    assert lc["ra"] == pytest.approx(82.5)
    cands = mission_cands(snap)
    assert cands[0]["label"] == CANDIDATE_LABEL
    assert cands[0]["status"] == "NEW"
    detail = detail_payload(snap, 42)
    assert detail["vet"]["verdict"] == CANDIDATE_LABEL
    assert detail["odd"] and detail["even"]
    assert detail["img"] is None
    blob = json.dumps(detail)
    assert "rhx_" not in blob
    assert "token" not in blob
    limits = {name: getattr(FilterConfig(), name) for name in (
        "sde_min", "snr_min", "min_transits", "max_depth", "odd_even_max_sigma",
        "secondary_max_sigma", "max_duration_fraction",
    )}
    assert numeric_pass(_passing_row(), limits)


def test_pace_settings_ignore_picture_speed():
    base = {"procs": 2, "threads": 2, "priority": "low"}
    same = {"procs": 2, "threads": 2, "priority": "low", "paused": False}
    assert pace_settings("live", base) == {"mode": "live", **same}
    assert pace_settings("eco", base) == {"mode": "eco", **same}
    turbo = pace_settings("turbo", base)
    assert turbo == {"mode": "turbo", **same}
    for name in ("slow", "normal", "realtime", "nope"):
        assert pace_settings(name, base) == {"mode": "live", **same}
    assert pace_settings("turbo", {"procs": 8, "threads": 8, "priority": "low"})["procs"] == 8
    assert pace_settings("eco", {"procs": 8, "threads": 8, "priority": "low"})["paused"] is False


def test_mission_progress_proxy_without_hook(tmp_path):
    from rhexas.worker.dashboard import bind_server, make_handler
    handler = make_handler(tmp_path, {}, services=None)
    httpd, port = bind_server("127.0.0.1", 0, handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        import urllib.request
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/mission/progress", timeout=5).read()
        payload = json.loads(body)
        assert payload["ok"] is False
        assert "not configured" in payload["detail"]
    finally:
        httpd.shutdown()


def test_aperture_from_disk_and_sky_cutout_cache(tmp_path):
    import io
    import zipfile
    from urllib.error import URLError

    import numpy as np
    from astropy.io import fits

    from rhexas.worker.images import cutout_jpeg, resolve_pixels

    tic = 42
    folder = tmp_path / "data" / "s0107"
    folder.mkdir(parents=True)
    path = folder / f"tess2026221103959-s0107-{tic:016d}-0309-s_lc.fits"
    fits.writeto(path, np.zeros((2, 2)))
    fits.append(path, np.array([[1, 2], [3, 6]]))
    with fits.open(path, mode="update") as hdul:
        hdul[1].name = "APERTURE"
    calls = {"n": 0}

    def boom(*_a, **_k):
        calls["n"] += 1
        raise URLError("offline")

    payload = resolve_pixels(tmp_path, {"current_star": None, "views": {}}, tic, getter=boom)
    assert payload["aperture"] == [[0, 1], [1, 1]]
    assert calls["n"] == 0

    snap = {"current_star": {"tic": 7, "ra": 12.5, "dec": -4.25, "sector": 1}, "views": {}, "batch": {}}
    jpeg = b"\xff\xd8" + b"\x00" * 40
    seen = {"n": 0}

    def hips(url, timeout=0, params=None):
        seen["n"] += 1
        seen["url"] = url
        seen["params"] = params
        return 200, jpeg

    body = cutout_jpeg(tmp_path, 7, 12.5, -4.25, getter=hips)
    assert body[:2] == b"\xff\xd8"
    assert "hips2fits" in seen["url"]
    assert seen["params"]["hips"] == "CDS/P/DSS2/color"
    again = cutout_jpeg(tmp_path, 7, 12.5, -4.25, getter=hips)
    assert again == body
    assert seen["n"] == 1

    order = []

    def fallback(url, timeout=0, params=None):
        order.append(url)
        if "hips2fits" in url:
            raise URLError("page unavailable")
        return 200, jpeg

    other = tmp_path / "other"
    fallen = cutout_jpeg(other, 3, 10, -20, getter=fallback)
    assert fallen[:2] == b"\xff\xd8"
    assert "hips2fits" in order[0] and "skyview" in order[1]

    def offline(*_a, **_k):
        raise URLError("offline")

    missing = cutout_jpeg(tmp_path, 8, 1.0, 2.0, getter=offline)
    assert missing is None
    no_sky = resolve_pixels(tmp_path, {"current_star": {"tic": 9}, "views": {}}, 9, getter=offline)
    assert no_sky["aperture"] is None
    assert "No aperture stored" in no_sky["note"]

    image = np.arange(25, dtype=float).reshape(5, 5)
    mask = np.zeros((5, 5), dtype=int)
    mask[2, 2] = 2
    blob = io.BytesIO()
    fits.HDUList([fits.PrimaryHDU(image), fits.ImageHDU(mask, name="APERTURE")]).writeto(blob)
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("cut.fits", blob.getvalue())

    def tess(url, timeout=0, params=None):
        seen["tess"] = params
        return 200, packed.getvalue()

    cut = resolve_pixels(
        tmp_path,
        {"current_star": {"tic": 11, "ra": 20.0, "dec": -30.0, "sector": 5}, "views": {}, "batch": {}},
        11,
        getter=tess,
    )
    assert cut["kind"] == "cutout"
    assert cut["image"][0][0] == 0
    assert cut["aperture"][2][2] == 1
    assert seen["tess"]["x"] == 5 and seen["tess"]["sector"] == 5
    cached = resolve_pixels(
        tmp_path,
        {"current_star": {"tic": 11, "ra": 20.0, "dec": -30.0}, "views": {}},
        11,
        getter=offline,
    )
    assert cached["image"][0][0] == 0

    timed = resolve_pixels(
        tmp_path,
        {"current_star": {"tic": 12, "ra": 1.0, "dec": 2.0, "sector": 6}, "views": {}},
        12,
        getter=offline,
    )
    assert timed["offline"] is True
    assert "offline or timed out" in timed["note"]


def test_sample_machine_refreshes_faster_than_one_second(tmp_path, monkeypatch):
    """Status telemetry cache (~350 ms) matches the 250 ms dashboard poll."""
    import rhexas.worker.live as live

    live._SAMPLE.update(
        path=str(tmp_path),
        at=1000.0,
        walk_at=1000.0,
        cache_bytes=12,
        cpu_percent=9.0,
        net_recv=5000,
        net_sent=6000,
        net_recv_bps=1000.0,
        net_sent_bps=200.0,
    )
    clock = iter([1000.15, 1000.4])

    def tick():
        return next(clock)

    monkeypatch.setattr(live.time, "time", tick)

    class _Counters:
        bytes_recv = 5200
        bytes_sent = 6100

    monkeypatch.setattr("psutil.cpu_percent", lambda interval=None: 31.0)
    monkeypatch.setattr("psutil.net_io_counters", lambda: _Counters())

    _, cpu_cached, _, _ = live._sample_machine(tmp_path)
    assert cpu_cached == pytest.approx(9.0)

    _, cpu_fresh, recv_bps, _ = live._sample_machine(tmp_path)
    assert cpu_fresh == pytest.approx(31.0)
    assert recv_bps is not None
    assert recv_bps >= 0.0
