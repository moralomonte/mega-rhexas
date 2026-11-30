#!/usr/bin/env python3
"""Headless layout check: card widths at 1600/2560/3440 CSS pixels."""
from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

from rhexas.worker.dashboard import bind_server, make_handler
from rhexas.worker.live import Store, DB_NAME

WIDTHS = (1600, 2560, 3440)
SPANS = {"s3": 397, "s4": 534.6, "s5": 672.3, "s8": 1085.3, "s12": 1636}

MEASURE = """
() => {
  const pick = id => {
    const el = document.getElementById(id);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {w: r.width, id};
  };
  return {
    pipeline: pick('r_dl')?.w || document.querySelector('.card.s3')?.getBoundingClientRect().width,
    sky: document.getElementById('sky')?.parentElement?.getBoundingClientRect().width,
    current: document.getElementById('pixc')?.parentElement?.parentElement?.parentElement?.getBoundingClientRect().width,
    row1: [...document.querySelectorAll('.grid > .card, .grid > .hexrow')].filter(el => {
      const top = el.getBoundingClientRect().top;
      return top < 400;
    }).length,
  };
}
"""


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    cache = root / ".layout-verify-cache"
    cache.mkdir(exist_ok=True)
    store = Store(cache)
    store.begin_batch(
        {"project": "exoplanets", "sector": 83, "unit_id": 1, "assignment_id": 1, "n_tics": 20, "tics": list(range(1, 21))},
        "searching",
    )
    store.update_batch(stars_done=5, stars_total=20)
    conn = sqlite3.connect(cache / DB_NAME)
    conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES('worker',?)", ('{"pid":1,"mode":"live","max_cache_gb":20}',))
    conn.commit()
    conn.close()
    httpd, port = bind_server("127.0.0.1", 0, make_handler(cache, {"max_cache_gb": 20}))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    shots = Path("/opt/cursor/artifacts")
    shots.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            for w in WIDTHS:
                page.set_viewport_size({"width": w, "height": 1200})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_timeout(2000)
                m = page.evaluate(MEASURE)
                page.screenshot(path=str(shots / f"restore-dashboard-{w}.png"), full_page=True)
                print(w, m)
            browser.close()
    finally:
        httpd.shutdown()
        thread.join(timeout=3)
        httpd.server_close()


if __name__ == "__main__":
    main()