#!/usr/bin/env python3
"""Playwright captures of the worker dashboard vetting panels (fixture cache)."""
from __future__ import annotations

import shutil
import sys
import threading
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright

from rhexas.worker.dashboard import bind_server, make_handler
from tests.dashboard_panel_fixture import DASHBOARD_TIC, seed_full_dashboard_star, strip_star_curves

OUT = Path("/opt/cursor/artifacts")

WAIT_FULL = f"""
async () => {{
  const want = {DASHBOARD_TIC};
  for (let i = 0; i < 100; i++) {{
    const m = await fetch('/api/mission', {{cache:'no-store'}}).then(r => r.json()).catch(() => null);
    const tic = m && m.lc && m.lc.tic;
    if (tic !== want) {{
      await new Promise(r => setTimeout(r, 200));
      continue;
    }}
    const s = await fetch('/api/star?tic=' + want, {{cache:'no-store'}}).then(r => r.json()).catch(() => null);
    if (!s || !s.odd || !s.centroid || s.ra == null) {{
      await new Promise(r => setTimeout(r, 200));
      continue;
    }}
    const cut = await fetch(`/api/cutout?tic=${{want}}&ra=${{s.ra}}&dec=${{s.dec}}`, {{cache:'no-store'}});
    if (!cut.ok) {{
      await new Promise(r => setTimeout(r, 200));
      continue;
    }}
    const blob = await cut.blob();
    if (blob.size < 100) {{
      await new Promise(r => setTimeout(r, 200));
      continue;
    }}
    const oe = document.getElementById('vc_oe');
    if (oe) {{
      const ctx = oe.getContext('2d');
      const d = ctx.getImageData(0, 0, Math.min(oe.width, 80), Math.min(oe.height, 80)).data;
      let lit = 0;
      for (let j = 0; j < d.length; j += 4) if (d[j + 3] > 0 && d[j] + d[j + 1] + d[j + 2] > 60) lit++;
      if (lit > 20) return true;
    }}
    await new Promise(r => setTimeout(r, 200));
  }}
  return false;
}}
"""

WAIT_SUMMARY = f"""
async () => {{
  const want = {DASHBOARD_TIC};
  for (let i = 0; i < 80; i++) {{
    const s = await fetch('/api/star?tic=' + want, {{cache:'no-store'}}).then(r => r.json()).catch(() => null);
    if (s && s.summary && !s.odd) {{
      const el = document.getElementById('vc_oe');
      const text = el && el.getContext('2d');
      if (text) {{
        await new Promise(r => setTimeout(r, 1200));
        return true;
      }}
    }}
    await new Promise(r => setTimeout(r, 200));
  }}
  return false;
}}
"""


def _serve(cache: Path):
    httpd, port = bind_server("127.0.0.1", 0, make_handler(cache, {"max_cache_gb": 20, "processed_limit_gb": 20}))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return httpd, port, thread


def _stop(httpd, thread) -> None:
    httpd.dashboard_stop.set()
    httpd.shutdown()
    thread.join(timeout=3)
    httpd.server_close()


def capture(cache: Path, *, suffix: str = "") -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    httpd, port, thread = _serve(cache)
    url = f"http://127.0.0.1:{port}/"
    wait_fn = WAIT_SUMMARY if suffix == "-summary-empty" else WAIT_FULL
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1600, "height": 1200})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_function(
                "() => document.getElementById('stage').textContent && "
                "document.getElementById('stage').textContent !== 'Connecting…'",
                timeout=25000,
            )
            page.locator("#speed .btn[data-m=turbo]").click()
            ok = page.evaluate(wait_fn)
            assert ok, f"panels did not become ready (suffix={suffix})"
            page.wait_for_timeout(2800)

            for name, sel in (
                ("panel-dss-cutout", "#cutc"),
                ("panel-odd-even", "#vc_oe"),
                ("panel-secondary", "#vc_sec"),
                ("panel-centroid", "#vc_cen"),
            ):
                page.locator(sel).screenshot(path=str(OUT / f"{name}{suffix}.png"))

            for width in (1600, 2560):
                page.set_viewport_size({"width": width, "height": 1400})
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => document.getElementById('stage').textContent !== 'Connecting…'",
                    timeout=25000,
                )
                page.locator("#speed .btn[data-m=turbo]").click()
                assert page.evaluate(wait_fn)
                page.wait_for_timeout(2500)
                page.screenshot(path=str(OUT / f"dashboard-full-{width}{suffix}.png"), full_page=True)

            if errors:
                print("page errors:", errors)
            assert not errors, errors
            browser.close()
    finally:
        _stop(httpd, thread)


def main() -> None:
    full_cache = Path(tempfile.mkdtemp(prefix="rhexas-dash-full-"))
    summary_cache = Path(tempfile.mkdtemp(prefix="rhexas-dash-summary-"))
    try:
        seed_full_dashboard_star(full_cache)
        capture(full_cache)

        seed_full_dashboard_star(summary_cache)
        strip_star_curves(summary_cache)
        capture(summary_cache, suffix="-summary-empty")

        for width in (1600, 2560):
            src = OUT / f"dashboard-full-{width}.png"
            if src.is_file():
                shutil.copyfile(src, OUT / f"dashboard-full-{width}px.png")
        print("screenshots written to", OUT)
    finally:
        shutil.rmtree(full_cache, ignore_errors=True)
        shutil.rmtree(summary_cache, ignore_errors=True)


if __name__ == "__main__":
    main()