"""Playwright screenshots for /vetting person-review UI."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from rhexas.worker.dashboard import bind_server, make_handler
from rhexas.worker.live import DB_NAME, Store
from rhexas.worker.vetting.person_reviews import set_review
from rhexas.worker.vetting.store import migrate as vetting_migrate


def _seed_ui_rows(cache: Path) -> None:
    Store(cache)
    conn = sqlite3.connect(cache / DB_NAME)
    conn.row_factory = sqlite3.Row
    vetting_migrate(conn)
    rows = [
        (101, 83, "Needs review", "pending"),
        (102, 83, "Needs review", "done"),
        (103, 83, "Passed automated checks", "done"),
    ]
    for tic, sector, verdict, state in rows:
        conn.execute(
            """INSERT INTO vetting (tic, sector, verdict, state, result_json, vetted_at, updated_at, attempts)
               VALUES (?, ?, ?, ?, '{"checks":[{"name":"simbad","title":"SIMBAD","status":"warn","reason":"Check","numbers":{}}],"plot":null,"links":{},"disclaimer":"Advisory only."}', 1, 1, 0)
               ON CONFLICT(tic, sector) DO UPDATE SET verdict=excluded.verdict, state=excluded.state, result_json=excluded.result_json""",
            (tic, sector, verdict, state),
        )
    conn.commit()
    set_review(conn, 102, 83, "binary", note="Secondary 6 sigma; leans EB", reviewer="fixture")
    conn.commit()
    conn.close()


@pytest.fixture
def vetting_server(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    _seed_ui_rows(cache)
    httpd, port = bind_server("127.0.0.1", 0, make_handler(cache, {"vetting_enabled": True}))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        thread.join(timeout=2)


@pytest.mark.skipif(
    __import__("importlib").util.find_spec("playwright") is None,
    reason="playwright not installed",
)
def test_vetting_person_review_screenshots(vetting_server):
    shots = Path("/opt/cursor/artifacts")
    shots.mkdir(parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{vetting_server}/vetting"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_function(
                "() => document.getElementById('rows').children.length > 0",
                timeout=10000,
            )
            page.screenshot(path=str(shots / "vetting-person-review-list.png"), full_page=True)

            page.locator('tr.pick[data-tic="102"]').click()
            page.wait_for_selector("#person-box", state="visible")
            page.wait_for_selector("#pnote")
            assert page.locator(".pill.p-binary").count() >= 1
            page.screenshot(path=str(shots / "vetting-person-review-detail.png"), full_page=True)

            page.locator('button[data-v="unreviewed"]').click()
            page.wait_for_timeout(200)
            page.screenshot(path=str(shots / "vetting-person-review-unreviewed-filter.png"), full_page=True)
        finally:
            browser.close()