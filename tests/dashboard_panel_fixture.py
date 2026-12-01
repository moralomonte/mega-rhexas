"""Shared cache seed for dashboard panel screenshots and integration checks."""
from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

from rhexas.worker.live import DB_NAME, Store, publish_star, snapshot

from tests.test_star_records import _curve, _limits, _spec

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
DSS_FIXTURE = _FIXTURES / "dss-tic42-82p5-m12p25.jpg"
DASHBOARD_TIC = 42


def centroid_payload() -> dict:
    """Realistic in-transit centroid wiggle in arcsec (TESS-style column/row)."""
    hours = [round(-4.8 + i * (9.6 / 17), 3) for i in range(18)]
    col: list[float] = []
    row: list[float] = []
    for h in hours:
        in_tr = abs(h) < 0.6
        col.append(round((0.22 if in_tr else 0.02) * (h / 5.0) + (0.14 if in_tr else 0), 4))
        row.append(round((-0.16 if in_tr else -0.01) * (h / 4.0) + (-0.05 if in_tr else 0), 4))
    return {
        "hours": hours,
        "column": col,
        "row": row,
        "sigma": 0.55,
        "shift_arcsec": 0.21,
    }


def dashboard_row(**extra) -> dict:
    row = {
        "tic": DASHBOARD_TIC,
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
        "ra": 82.5,
        "dec": -12.25,
        "tmag": 9.4,
        "_pgram_p": [1.0, 2.5, 4.0],
        "_pgram_w": [0.2, 9.0, 0.4],
        "_aperture": [[0, 1], [1, 1]],
        "_centroid": centroid_payload(),
    }
    row.update(extra)
    return row


def install_dss_jpeg(cache: Path, tic: int = DASHBOARD_TIC) -> Path:
    if not DSS_FIXTURE.is_file():
        raise FileNotFoundError(f"missing DSS fixture: {DSS_FIXTURE}")
    dest = Path(cache) / "images" / f"dss-{int(tic)}.jpg"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(DSS_FIXTURE, dest)
    return dest


def seed_searching_batch(cache: Path, *, sector: int = 107, unit: int = 3) -> None:
    store = Store(cache)
    store.begin_batch(
        {
            "project": "exoplanets",
            "sector": sector,
            "unit_id": unit,
            "assignment_id": 1,
            "n_tics": 500,
            "tics": list(range(1, 21)),
        },
        "searching",
    )
    store.update_batch(stars_done=120, stars_total=500, per_s=2.5, eta_min=3)
    store.set_pid(os.getpid())
    store.publish_pace({"mode": "turbo", "procs": 4, "threads": 2, "priority": "low", "paused": False})


def seed_full_dashboard_star(cache: Path) -> dict:
    """Full record on disk for TIC 42, DSS JPEG cached, batch searching."""
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    spec = _spec(cache)
    time_values, flux = _curve()
    publish_star(spec, dashboard_row(), time_values, flux, processing=False)
    seed_searching_batch(cache)
    install_dss_jpeg(cache)
    star = snapshot(cache)["current_star"]
    assert star and star.get("odd") and star.get("centroid"), star
    return star


def strip_star_curves(cache: Path, tic: int = DASHBOARD_TIC) -> None:
    """Evict JSON curves; row stays as a summary for empty-state UI."""
    path = Path(cache) / DB_NAME
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE stars SET record_json=NULL WHERE tic=?", (int(tic),))
        conn.commit()
    finally:
        conn.close()