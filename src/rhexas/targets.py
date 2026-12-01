"""Target catalog builder (M- and K-dwarf priority cohorts + custom TIC lists).

Avoids slow full-sky TIC table scans by sampling candidate TICs directly from
S3 sector holdings (SPOC or QLP) or user lists, then batch-enriching them via
MAST's fast indexed TIC-by-ID endpoint (~0.7s per 500 stars).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

import requests

from .config import Config, TargetFilterConfig
from .db import Database, TargetRow
from .fetch import MAST_INVOKE_URL, list_sector_items_from_s3, make_http_session

_TIC_INT_RE = re.compile(r"\d+")


def parse_tics_text(text: str) -> list[int]:
    """Parse TIC IDs from text supporting commas, whitespace, and # comments."""
    out: list[int] = []
    seen: set[int] = set()
    for line in text.splitlines():
        clean = line.split("#", 1)[0].strip()
        if not clean:
            continue
        for token in _TIC_INT_RE.findall(clean):
            tic = int(token)
            if tic > 0 and tic not in seen:
                seen.add(tic)
                out.append(tic)
    return out


def parse_tics_file(path: Path | str) -> list[int]:
    return parse_tics_text(Path(path).read_text(encoding="utf-8"))


def _opt_float(val: Any, *, positive_only: bool = False) -> float | None:
    if val is None:
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    if v != v:  # NaN
        return None
    if positive_only and v <= 0.0:
        return None
    return v


def classify_cohort(teff: float | None, rad: float | None) -> str:
    """Assign a stellar cohort label based on effective temperature and radius."""
    if teff is not None:
        if 2500.0 <= teff < 3900.0 and (rad is None or rad <= 0.65):
            return "mdwarf"
        if 3900.0 <= teff <= 5300.0 and (rad is None or rad <= 0.85):
            return "kdwarf"
    return "other"


def compute_priority(
    *,
    tmag: float | None,
    teff: float | None,
    rad: float | None,
) -> float:
    """Higher score = better transit discovery potential (smaller, cooler, brighter star).

    For a given planet radius R_p, transit depth scales as 1 / R_star^2, and
    photometric SNR improves sharply for brighter stars (lower Tmag).
    """
    score = 0.0
    if rad is not None and 0.08 <= rad <= 1.2:
        # Small M-dwarfs (0.2-0.5 R_sun) get strong boost
        score += min(60.0, 15.0 / (rad * rad))
    elif teff is not None and 2500.0 <= teff <= 5300.0:
        score += max(0.0, (5500.0 - teff) / 100.0)

    if tmag is not None:
        # Brighter Tmag gets higher score (e.g. Tmag 9 -> +50, Tmag 13 -> +10)
        score += max(0.0, (14.0 - tmag) * 10.0)
    return round(score, 2)


def enrich_tics_from_mast(
    tics: Iterable[int],
    *,
    batch_size: int = 400,
    timeout_s: float = 30.0,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Batch-lookup stellar parameters from MAST TIC v8.2 by indexed TIC ID."""
    tic_list = [int(t) for t in dict.fromkeys(tics)]
    if not tic_list:
        return []

    sess = session or make_http_session()
    results: list[dict[str, Any]] = []

    for i in range(0, len(tic_list), batch_size):
        chunk = [str(t) for t in tic_list[i : i + batch_size]]
        req = {
            "service": "Mast.Catalogs.Filtered.Tic.Rows",
            "format": "json",
            "params": {
                "columns": "ID,ra,dec,Tmag,Teff,rad,mass,d,objType,disposition",
                "filters": [{"paramName": "ID", "values": chunk}],
            },
            "pagesize": len(chunk) + 10,
            "page": 1,
        }
        resp = sess.post(MAST_INVOKE_URL, data={"request": json.dumps(req)}, timeout=timeout_s)
        resp.raise_for_status()
        payload = resp.json()
        results.extend(payload.get("data") or [])
    return results


def filter_mk_dwarfs(
    rows: Iterable[dict[str, Any]],
    filt: TargetFilterConfig,
) -> list[TargetRow]:
    """Filter enriched TIC rows into prioritized M- and K-dwarf TargetRows."""
    out: list[TargetRow] = []
    for row in rows:
        tic_raw = row.get("ID")
        if tic_raw is None:
            continue
        obj_type = str(row.get("objType") or "STAR").upper()
        if obj_type != "STAR":
            continue
        disp = str(row.get("disposition") or "").upper()
        if disp in ("DUPLICATE", "SPLIT"):
            continue

        tmag = _opt_float(row.get("Tmag"))
        teff = _opt_float(row.get("Teff"), positive_only=True)
        rad = _opt_float(row.get("rad"), positive_only=True)
        if tmag is None or tmag > filt.tmag_max:
            continue
        if teff is None or not (filt.teff_min <= teff <= filt.teff_max):
            continue
        if rad is not None and rad > filt.radius_max:
            continue

        cohort = classify_cohort(teff, rad)
        if cohort not in ("mdwarf", "kdwarf"):
            continue

        out.append(
            TargetRow(
                tic=int(tic_raw),
                ra=_opt_float(row.get("ra")),
                dec=_opt_float(row.get("dec")),
                tmag=tmag,
                teff=teff,
                rad=rad,
                mass=_opt_float(row.get("mass"), positive_only=True),
                dist=_opt_float(row.get("d"), positive_only=True),
                priority=compute_priority(tmag=tmag, teff=teff, rad=rad),
                cohort=cohort,
            )
        )
    out.sort(key=lambda t: (-t.priority, t.tic))
    return out


def discover_mk_dwarfs_in_sector(
    cfg: Config,
    db: Database,
    *,
    sector: int,
    product: str = "spoc",
    scan_limit: int = 1000,
    s3_client=None,
    session: requests.Session | None = None,
) -> dict[str, int]:
    """Sample TICs from an S3 sector, enrich via MAST TIC, and save M/K-dwarfs to SQLite."""
    items = list_sector_items_from_s3(
        sector,
        product=product,
        limit=scan_limit,
        s3_client=s3_client,
    )
    tics = [it.tic for it in items]
    enriched = enrich_tics_from_mast(tics, session=session)
    selected = filter_mk_dwarfs(enriched, cfg.targets)
    saved = db.upsert_targets(selected)
    n_m = sum(1 for t in selected if t.cohort == "mdwarf")
    n_k = sum(1 for t in selected if t.cohort == "kdwarf")
    return {
        "sector_sampled": len(tics),
        "tic_enriched": len(enriched),
        "saved": saved,
        "mdwarf": n_m,
        "kdwarf": n_k,
    }


def add_custom_tics(
    db: Database,
    tics: Iterable[int],
    *,
    enrich: bool = True,
    cohort: str = "custom",
    session: requests.Session | None = None,
) -> int:
    """Import explicit TIC IDs into the targets table, optionally enriching via MAST TIC."""
    tic_list = [int(t) for t in dict.fromkeys(tics)]
    if not tic_list:
        return 0

    by_tic: dict[int, dict[str, Any]] = {}
    if enrich:
        for row in enrich_tics_from_mast(tic_list, session=session):
            if row.get("ID") is not None:
                by_tic[int(row["ID"])] = row

    rows: list[TargetRow] = []
    for tic in tic_list:
        info = by_tic.get(tic, {})
        tmag = _opt_float(info.get("Tmag"))
        teff = _opt_float(info.get("Teff"), positive_only=True)
        rad = _opt_float(info.get("rad"), positive_only=True)
        resolved_cohort = cohort
        if cohort == "auto":
            resolved_cohort = classify_cohort(teff, rad)
        rows.append(
            TargetRow(
                tic=tic,
                ra=_opt_float(info.get("ra")),
                dec=_opt_float(info.get("dec")),
                tmag=tmag,
                teff=teff,
                rad=rad,
                mass=_opt_float(info.get("mass"), positive_only=True),
                dist=_opt_float(info.get("d"), positive_only=True),
                priority=compute_priority(tmag=tmag, teff=teff, rad=rad),
                cohort=resolved_cohort,
            )
        )
    return db.upsert_targets(rows)
