"""Status polls stay small; catalog does not rebuild the full snapshot."""
import json
import threading
import urllib.request
from pathlib import Path

import pytest

from rhexas.worker.dashboard import SharedSnapshot, bind_server, make_handler
from rhexas.worker.live import DB_NAME, Store, snapshot, status_snapshot


def _serve(cache, fallback=None):
    httpd, port = bind_server("127.0.0.1", 0, make_handler(cache, fallback or {"max_cache_gb": 20}))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return httpd, port, thread


def _stop(httpd, thread):
    httpd.dashboard_stop.set()
    httpd.shutdown()
    thread.join(timeout=3)
    httpd.server_close()


def _get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as response:
        return response, response.read()


def _heavy_candidates(store: Store, n: int = 40) -> None:
    import sqlite3

    conn = sqlite3.connect(store.path)
    try:
        conn.row_factory = sqlite3.Row
        phase = json.dumps([float(i) for i in range(400)], separators=(",", ":"))
        flux = json.dumps([1.0, 0.99] * 200, separators=(",", ":"))
        for tic in range(1, n + 1):
            conn.execute(
                """INSERT OR REPLACE INTO candidates (
                       project, sector, unit_id, tic, period, depth, snr, sde,
                       phase_json, flux_json, found_at, status
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("exoplanets", 83, 1, tic, 4.0, 0.01, 8.0, 7.0, phase, flux, 1.0, "NEW"),
            )
        conn.commit()
    finally:
        conn.close()


def test_status_page_does_not_overlap_polls():
    page = (
        Path(__file__).resolve().parents[1] / "src" / "rhexas" / "worker" / "static" / "index.html"
    ).read_text(encoding="utf-8")
    assert "pollBusy" in page
    assert "schedulePoll" in page
    assert "setInterval(poll" not in page


def test_status_payload_omits_heavy_snapshot_fields(tmp_path):
    store = Store(tmp_path)
    store.begin_batch(
        {"project": "exoplanets", "sector": 83, "unit_id": 2, "assignment_id": 1, "n_tics": 500, "tics": list(range(1, 11))},
        "searching",
    )
    _heavy_candidates(store, 50)
    full = snapshot(tmp_path)
    light = status_snapshot(tmp_path)
    assert light["batch"]["sector"] == 83
    assert light["resources"]["worker_alive"] in (True, False)
    assert "candidates" not in light
    assert "log_tail" not in light
    assert "records" not in light
    assert light["candidate_stats"]["rows"] >= 50
    assert len(full.get("candidates") or []) >= 50
    assert any((row.get("phase") or row.get("folded")) for row in full["candidates"])
    httpd, port, thread = _serve(tmp_path)
    try:
        _response, raw = _get(port, "/api/status")
        body = json.loads(raw)
        assert "candidates" not in body
        assert "log_tail" not in body
        assert body["candidate_stats"]["rows"] >= 50
        assert len(raw) < len(json.dumps(full, separators=(",", ":"))) // 4
    finally:
        _stop(httpd, thread)


def test_batches_catalog_does_not_call_full_snapshot(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.begin_batch(
        {"project": "exoplanets", "sector": 96, "unit_id": 1, "assignment_id": 1, "n_tics": 3, "tics": [1, 2, 3]},
        "claimed",
    )

    def _boom(*args, **kwargs):
        raise AssertionError("catalog must not build the full snapshot")

    monkeypatch.setattr("rhexas.worker.dashboard.snapshot", _boom)
    httpd, port, thread = _serve(tmp_path)
    try:
        _response, raw = _get(port, "/api/batches/catalog")
        body = json.loads(raw)
        assert body["default"] == {"sector": 96, "unit": 1}
        assert any(s["sector"] == 96 for s in body["sectors"])
    finally:
        _stop(httpd, thread)


def test_shared_snapshot_serializes_concurrent_readers(tmp_path):
    store = Store(tmp_path)
    store.begin_batch(
        {"project": "exoplanets", "sector": 1, "unit_id": 1, "assignment_id": 1, "n_tics": 1, "tics": [1]},
        "searching",
    )
    shared = SharedSnapshot(max_age=10.0)
    calls = {"n": 0}
    real = snapshot

    def counted(cache, *, fallback=None):
        calls["n"] += 1
        return real(cache, fallback=fallback)

    import rhexas.worker.dashboard as dash

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(dash, "snapshot", counted)
    try:
        out_a = shared.get(tmp_path, {})
        out_b = shared.get(tmp_path, {})
        assert out_a["batch"]["sector"] == 1
        assert out_b["batch"]["sector"] == 1
        assert calls["n"] == 1
    finally:
        monkeypatch.undo()