"""Person review table, API, CLI, seed idempotency, and rerun isolation."""
from __future__ import annotations

import json
import sqlite3
import threading
import urllib.request
from pathlib import Path

import pytest

from rhexas.worker.dashboard import bind_server, make_handler
from rhexas.worker.live import DB_NAME, Store
from rhexas.worker.vetting.person_reviews import (
    META_SEED_KEY,
    clear_review,
    get,
    import_rows,
    list_rows,
    migrate,
    set_review,
)
from rhexas.worker.vetting.runner import request_rerun, status_payload
from rhexas.worker.vetting.store import mark_pending, save_result


def _conn(cache: Path, write: bool = True):
    conn = sqlite3.connect(cache / DB_NAME)
    conn.row_factory = sqlite3.Row
    if write:
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _vetting_table(conn) -> None:
    conn.executescript(
        """CREATE TABLE IF NOT EXISTS vetting (
            tic INTEGER NOT NULL, sector INTEGER NOT NULL, unit INTEGER, period REAL,
            t0 REAL, duration REAL, depth REAL, snr REAL, sde REAL, ra REAL, dec REAL,
            verdict TEXT, state TEXT NOT NULL DEFAULT 'pending', result_json TEXT,
            vetted_at REAL, updated_at REAL, retry_at REAL,
            attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (tic, sector)
        );"""
    )


def _vetting_done(conn, tic: int, sector: int, verdict: str = "Needs review") -> None:
    _vetting_table(conn)
    conn.execute(
        """INSERT INTO vetting (tic, sector, verdict, state, result_json, vetted_at, updated_at, attempts)
           VALUES (?, ?, ?, 'done', '{}', 1, 1, 0)
           ON CONFLICT(tic, sector) DO UPDATE SET verdict=excluded.verdict, state='done'""",
        (int(tic), int(sector), verdict),
    )


def _post(port: int, path: str, payload: dict) -> dict:
    import urllib.error

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8"))


def test_person_reviews_table_and_labels(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    Store(cache)
    conn = _conn(cache)
    try:
        migrate(conn)
        _vetting_done(conn, 42, 83)
        set_review(conn, 42, 83, "binary", note="Gaia RUWE high", reviewer="tester")
        conn.commit()
        row = get(conn, 42, 83)
        assert row["person_verdict"] == "binary"
        assert row["person_label"] == "Reviewed: binary"
        assert row["person_note"] == "Gaia RUWE high"
        assert row["person_updated_at"] is not None
        vetting = conn.execute("SELECT verdict FROM vetting WHERE tic=42 AND sector=83").fetchone()
        assert vetting["verdict"] == "Needs review"
        clear_review(conn, 42, 83)
        conn.commit()
        assert get(conn, 42, 83)["person_verdict"] is None
    finally:
        conn.close()


def test_seed_applies_once_and_skips_missing_vetting(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    conn = _conn(cache)
    try:
        _vetting_done(conn, 230069712, 83)
        conn.commit()
        migrate(conn)
        conn.commit()
        marked = conn.execute("SELECT value FROM kv WHERE key=?", (META_SEED_KEY,)).fetchone()
        assert marked is not None
        row = conn.execute(
            "SELECT verdict, note FROM person_reviews WHERE tic=? AND sector=?",
            (230069712, 83),
        ).fetchone()
        assert row is not None
        assert row["verdict"] == "known"
        assert "ASASSN" in row["note"]
        before = conn.execute("SELECT COUNT(*) AS n FROM person_reviews").fetchone()["n"]
        migrate(conn)
        conn.commit()
        after = conn.execute("SELECT COUNT(*) AS n FROM person_reviews").fetchone()["n"]
        assert after == before
        clear_review(conn, 230069712, 83)
        conn.commit()
        migrate(conn)
        assert conn.execute(
            "SELECT 1 FROM person_reviews WHERE tic=? AND sector=?", (230069712, 83)
        ).fetchone() is None
    finally:
        conn.close()


def test_api_person_review_and_list_payload(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    Store(cache)
    conn = _conn(cache)
    _vetting_done(conn, 9, 83, "Needs review")
    conn.commit()
    conn.close()

    httpd, port = bind_server("127.0.0.1", 0, make_handler(cache, {"vetting_enabled": True}))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        payload = _post(
            port,
            "/api/vetting/person-review",
            {"tic": 9, "sector": 83, "verdict": "follow_up", "note": "Worth pixel check"},
        )
        assert payload["ok"] is True
        assert payload["person_verdict"] == "follow_up"
        api = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/vetting", timeout=5).read().decode("utf-8")
        )
        row = next(item for item in api["candidates"] if item["tic"] == 9)
        assert row["person_verdict"] == "follow_up"
        assert api["unreviewed_count"] == 0
        detail = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/vetting/detail?tic=9&sector=83", timeout=5).read()
        )
        assert detail["person_note"] == "Worth pixel check"
        cleared = _post(port, "/api/vetting/person-review", {"tic": 9, "sector": 83, "verdict": None})
        assert cleared["ok"] is True
        assert cleared.get("cleared") is True
        bad = _post(port, "/api/vetting/person-review", {"tic": 9, "sector": 83, "verdict": "planet"})
        assert bad["ok"] is False
    finally:
        httpd.shutdown()
        thread.join(timeout=2)


def test_rerun_does_not_clear_person_review(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    conn = _conn(cache)
    try:
        from rhexas.worker.vetting.store import migrate as vetting_migrate

        vetting_migrate(conn)
        _vetting_done(conn, 7, 83)
        set_review(conn, 7, 83, "blend", note="neighbor")
        conn.commit()
        request_rerun(cache, 7, 83, True)
        row = get(conn, 7, 83)
        assert row["person_verdict"] == "blend"
        vetting = conn.execute("SELECT state FROM vetting WHERE tic=7 AND sector=83").fetchone()
        assert vetting["state"] == "pending"
        save_result(
            conn, 7, 83,
            verdict="Likely false positive",
            result={"checks": [], "plot": None, "links": {}, "disclaimer": "x"},
            fields={},
            retry_at=None,
            attempts=1,
            now=2.0,
        )
        conn.commit()
        row = get(conn, 7, 83)
        assert row["person_verdict"] == "blend"
    finally:
        conn.close()
    payload = status_payload(cache, True)
    item = next(c for c in payload["candidates"] if c["tic"] == 7)
    assert item["verdict"] == "Likely false positive"
    assert item["person_verdict"] == "blend"


def test_review_cli_import_and_list(tmp_path, capsys):
    cache = (tmp_path / "cache").resolve()
    cache.mkdir()
    Store(cache)
    conn = _conn(cache)
    _vetting_done(conn, 1, 83)
    _vetting_done(conn, 2, 83)
    conn.commit()
    conn.close()

    imp = tmp_path / "reviews.json"
    imp.write_text(
        json.dumps([
            {"tic": 1, "sector": 83, "verdict": "instrument", "note": "half tess orbit"},
            {"tic": 2, "sector": 83, "verdict": "known", "note": "catalog EB"},
        ]),
        encoding="utf-8",
    )

    from dataclasses import replace

    from rhexas.config import default_config
    from rhexas.worker.vetting.review_cli import run

    base = default_config()
    cfg = replace(base, worker=replace(base.worker, cache_dir=str(cache)))

    class Args:
        review_cmd = "import"
        file = str(imp)
        reviewer = "pytest"

    assert run(cfg, Args()) == 0
    assert "Applied" in capsys.readouterr().out

    class ListArgs:
        review_cmd = "list"

    assert run(cfg, ListArgs()) == 0
    out = capsys.readouterr().out.strip()
    assert out, "review list should print JSON"
    data = json.loads(out)
    assert len(data) == 2
    assert {row["tic"] for row in data} == {1, 2}

    conn = _conn(cache)
    try:
        rows = list_rows(conn)
        assert import_rows(conn, [{"tic": 3, "sector": 99, "verdict": "binary", "note": "skip"}]) == 0
    finally:
        conn.close()