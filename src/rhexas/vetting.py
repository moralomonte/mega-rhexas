"""Automated astrophysical vetting for transit detections.

Evaluates each detection across:
1. Catalog cross-match (NASA Confirmed Planets, TOIs, CTOIs, period-aware)
2. Implied planet radius (R_earth / R_jup) from stellar radius & transit depth
3. Photometric EB checks (odd/even mismatch, secondary eclipse, V-vs-U shape, TLS SDE)
4. Centroid offset & aperture crowding (CROWDSAP)
5. Gaia DR3 astrometric binary (RUWE) & nearby-star blend check via MAST Gaia DR3 Cone
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any

import requests

from .catalogs import CatalogIndex, CatalogMatch
from .config import Config, VetConfig
from .db import Database
from .fetch import MAST_INVOKE_URL, make_http_session

R_SUN_TO_R_EARTH = 109.0763
R_JUP_TO_R_EARTH = 11.20898


@dataclass
class GaiaNeighbor:
    source_id: str
    sep_arcsec: float
    g_mag: float
    delta_mag: float
    max_blend_depth: float
    can_explain_dip: bool


@dataclass
class VettingReport:
    detection_id: int
    tic: int
    verdict: str  # "candidate", "ambiguous", "likely_fp", "known_confirmed", "known_toi", "known_ctoi", "known_fp"
    catalog_status: str
    score: float
    rp_earth: float | None
    rp_jup: float | None
    gaia_ruwe: float | None
    gaia_neighbors_42arcsec: int
    blend_contaminants: list[GaiaNeighbor] = field(default_factory=list)
    hard_flags: list[str] = field(default_factory=list)
    soft_flags: list[str] = field(default_factory=list)
    catalog_match: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def compute_planet_radius(depth: float, stellar_rad_rsun: float | None) -> tuple[float | None, float | None]:
    """Compute implied planet radius in (R_earth, R_jup) from depth and stellar radius."""
    if stellar_rad_rsun is None or stellar_rad_rsun <= 0 or depth <= 0:
        return None, None
    rp_re = float(stellar_rad_rsun * math.sqrt(depth) * R_SUN_TO_R_EARTH)
    rp_rj = float(rp_re / R_JUP_TO_R_EARTH)
    return round(rp_re, 2), round(rp_rj, 3)


def _angsep_arcsec(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    r1, d1 = math.radians(ra1), math.radians(dec1)
    r2, d2 = math.radians(ra2), math.radians(dec2)
    dra = r2 - r1
    ddec = d2 - d1
    a = math.sin(ddec / 2.0) ** 2 + math.cos(d1) * math.cos(d2) * math.sin(dra / 2.0) ** 2
    return math.degrees(2.0 * math.asin(min(1.0, math.sqrt(max(0.0, a))))) * 3600.0


def query_gaia_dr3_cone(
    ra: float,
    dec: float,
    *,
    radius_arcsec: float = 42.0,
    timeout_s: float = 20.0,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Query MAST's fast Gaia DR3 cone search (~0.9s) around (ra, dec)."""
    sess = session or make_http_session()
    req = {
        "service": "Mast.Catalogs.GaiaDR3.Cone",
        "format": "json",
        "params": {
            "ra": float(ra),
            "dec": float(dec),
            "radius": float(radius_arcsec) / 3600.0,
        },
        "pagesize": 100,
        "page": 1,
    }
    resp = sess.post(MAST_INVOKE_URL, data={"request": json.dumps(req)}, timeout=timeout_s)
    resp.raise_for_status()
    return list(resp.json().get("data") or [])


def analyze_gaia_field(
    ra: float,
    dec: float,
    depth: float,
    gaia_rows: list[dict[str, Any]],
    *,
    max_sep_arcsec: float = 42.0,
) -> tuple[float | None, int, list[GaiaNeighbor]]:
    """Extract primary RUWE and identify nearby stars bright enough to cause the transit dip."""
    parsed: list[tuple[float, dict[str, Any]]] = []
    for row in gaia_rows:
        try:
            r_ra = float(row["ra"])
            r_dec = float(row["dec"])
            g_mag = float(row["phot_g_mean_mag"])
        except (KeyError, TypeError, ValueError):
            continue
        sep = _angsep_arcsec(ra, dec, r_ra, r_dec)
        if sep <= max_sep_arcsec:
            parsed.append((sep, row))

    if not parsed:
        return None, 0, []

    parsed.sort(key=lambda pair: pair[0])
    primary_sep, primary = parsed[0]
    primary_g = float(primary["phot_g_mean_mag"])
    ruwe_raw = primary.get("ruwe")
    try:
        ruwe = round(float(ruwe_raw), 3) if ruwe_raw is not None and math.isfinite(float(ruwe_raw)) else None
    except (TypeError, ValueError):
        ruwe = None

    neighbors = parsed[1:] if primary_sep <= 5.0 else parsed
    contaminants: list[GaiaNeighbor] = []
    for sep, row in neighbors:
        g_mag = float(row["phot_g_mean_mag"])
        dmag = g_mag - primary_g
        # Flux fraction relative to primary: 10^(-0.4 * delta_mag).
        # Even a 100% total eclipse on this neighbor can produce at most flux_ratio / (1 + flux_ratio).
        flux_ratio = 10.0 ** (-0.4 * dmag)
        max_blend = flux_ratio / (1.0 + flux_ratio)
        can_explain = depth > 0 and max_blend >= depth * 0.85
        if can_explain:
            contaminants.append(
                GaiaNeighbor(
                    source_id=str(row.get("source_id", "")),
                    sep_arcsec=round(sep, 2),
                    g_mag=round(g_mag, 2),
                    delta_mag=round(dmag, 2),
                    max_blend_depth=round(max_blend, 5),
                    can_explain_dip=True,
                )
            )

    contaminants.sort(key=lambda n: n.sep_arcsec)
    return ruwe, len(neighbors), contaminants


def evaluate_detection(
    det: dict[str, Any],
    *,
    target: dict[str, Any] | None,
    catalogs: CatalogIndex,
    vet_cfg: VetConfig,
    gaia_rows: list[dict[str, Any]] | None = None,
) -> VettingReport:
    """Compute full automated vetting verdict and flags for one detection row."""
    det_id = int(det["id"])
    tic = int(det["tic"])
    period = float(det["period"])
    depth = float(det["depth"])
    snr = float(det["snr"])
    sde = float(det["sde"])
    odd_even = float(det.get("odd_even_sigma") or 0.0)
    secondary = float(det.get("secondary_sigma") or 0.0)
    tls_sde = det.get("tls_sde")

    extra = {}
    if det.get("vet_json"):
        try:
            extra = json.loads(det["vet_json"])
        except Exception:
            extra = {}

    v_shape = float(extra.get("v_shape_ratio") or 1.0)
    centroid_px = extra.get("centroid_shift_px")
    centroid_sigma = extra.get("centroid_sigma")
    crowdsap = extra.get("crowdsap")

    stellar_rad = target.get("rad") if target else None
    ra = target.get("ra") if target else None
    dec = target.get("dec") if target else None

    cat_match: CatalogMatch = catalogs.match(tic, period)
    rp_re, rp_rj = compute_planet_radius(depth, stellar_rad)

    gaia_ruwe: float | None = None
    gaia_n = 0
    contaminants: list[GaiaNeighbor] = []
    if gaia_rows is not None and ra is not None and dec is not None:
        gaia_ruwe, gaia_n, contaminants = analyze_gaia_field(
            float(ra),
            float(dec),
            depth,
            gaia_rows,
            max_sep_arcsec=vet_cfg.gaia_radius_arcsec,
        )

    hard_flags: list[str] = []
    soft_flags: list[str] = []

    if depth > vet_cfg.eb_depth_max:
        hard_flags.append(f"deep_eb_transit ({depth * 100:.2f}% > {vet_cfg.eb_depth_max * 100:.1f}%)")
    if rp_rj is not None and rp_rj > vet_cfg.max_planet_rjup:
        hard_flags.append(f"non_planetary_radius ({rp_rj:.2f} R_Jup > {vet_cfg.max_planet_rjup:.1f})")
    if odd_even > vet_cfg.odd_even_max_sigma:
        hard_flags.append(f"odd_even_mismatch ({odd_even:.1f} sigma)")
    if secondary > vet_cfg.secondary_max_sigma:
        hard_flags.append(f"secondary_eclipse ({secondary:.1f} sigma)")
    elif secondary < -vet_cfg.secondary_max_sigma:
        hard_flags.append(f"sinusoidal_modulation ({secondary:.1f} sigma)")
    if centroid_sigma is not None and centroid_px is not None:
        if float(centroid_sigma) > vet_cfg.centroid_max_sigma and float(centroid_px) > vet_cfg.centroid_max_px:
            hard_flags.append(f"centroid_offset ({float(centroid_px):.3f} px, {float(centroid_sigma):.1f} sigma)")

    if v_shape > vet_cfg.v_shape_max_ratio:
        soft_flags.append(f"v_shaped_ingress ({v_shape:.2f})")
    if tls_sde is not None and float(tls_sde) < vet_cfg.tls_sde_min:
        soft_flags.append(f"weak_tls (SDE={float(tls_sde):.1f})")
    if crowdsap is not None and float(crowdsap) < vet_cfg.crowdsap_min:
        soft_flags.append(f"crowded_aperture (CROWDSAP={float(crowdsap):.2f})")
    if gaia_ruwe is not None and gaia_ruwe > vet_cfg.gaia_ruwe_max:
        soft_flags.append(f"elevated_gaia_ruwe ({gaia_ruwe:.2f})")
    if contaminants:
        nearest = contaminants[0]
        soft_flags.append(
            f"gaia_blend_risk ({len(contaminants)} star(s), nearest {nearest.sep_arcsec:.1f}\" dG={nearest.delta_mag:+.1f})"
        )

    # Determine final automated verdict
    if cat_match.status in ("known_confirmed", "known_toi", "known_ctoi", "known_fp"):
        verdict = cat_match.status
    elif hard_flags:
        verdict = "likely_fp"
    elif len(soft_flags) >= 2:
        verdict = "ambiguous"
    else:
        verdict = "candidate"

    # Composite discovery priority score (higher = inspect first!)
    base = snr * min(sde, 30.0) / 10.0
    if tls_sde is not None and float(tls_sde) > 7.0:
        base *= 1.25
    if cat_match.status == "new_in_known_system":
        base *= 1.15
    if rp_re is not None and 0.5 <= rp_re <= 6.0:
        # Bonus for small super-Earths / sub-Neptunes!
        base *= 1.2
    penalty = (0.25 if hard_flags else 1.0) * (0.85 ** len(soft_flags))
    score = round(base * penalty, 2)

    return VettingReport(
        detection_id=det_id,
        tic=tic,
        verdict=verdict,
        catalog_status=cat_match.status,
        score=score,
        rp_earth=rp_re,
        rp_jup=rp_rj,
        gaia_ruwe=gaia_ruwe,
        gaia_neighbors_42arcsec=gaia_n,
        blend_contaminants=contaminants[:5],
        hard_flags=hard_flags,
        soft_flags=soft_flags,
        catalog_match=asdict(cat_match),
    )


def run_vetting(
    cfg: Config,
    db: Database,
    *,
    run_id: int | None = None,
    only_pending: bool = True,
    with_gaia: bool = True,
    refresh_catalogs: bool = False,
    allow_network: bool = True,
) -> list[VettingReport]:
    """Vet detections in SQLite and save updated vet_status + full vet_json reports."""
    detections = db.list_detections(run_id=run_id, only_pending=only_pending)
    if not detections:
        return []

    sess = make_http_session()
    catalogs = CatalogIndex.load(
        cfg,
        refresh=refresh_catalogs,
        allow_network=allow_network,
        session=sess,
    )
    tics = [int(d["tic"]) for d in detections]
    targets_map = db.get_targets_map(tics)
    gaia_cache: dict[int, list[dict[str, Any]]] = {}

    reports: list[VettingReport] = []
    for det in detections:
        tic = int(det["tic"])
        target = targets_map.get(tic)
        gaia_rows: list[dict[str, Any]] | None = None
        if with_gaia and allow_network and target and target.get("ra") is not None and target.get("dec") is not None:
            if tic not in gaia_cache:
                try:
                    gaia_cache[tic] = query_gaia_dr3_cone(
                        float(target["ra"]),
                        float(target["dec"]),
                        radius_arcsec=cfg.vet.gaia_radius_arcsec,
                        session=sess,
                    )
                except Exception:
                    gaia_cache[tic] = []
            gaia_rows = gaia_cache[tic]

        report = evaluate_detection(
            det,
            target=target,
            catalogs=catalogs,
            vet_cfg=cfg.vet,
            gaia_rows=gaia_rows,
        )
        # Merge existing search diagnostics (v_shape_ratio, centroid, crowdsap) with vetting report
        merged: dict[str, Any] = {}
        if det.get("vet_json"):
            try:
                merged = json.loads(det["vet_json"])
            except Exception:
                merged = {}
        merged["vetting"] = asdict(report)
        db.update_detection_vetting(
            detection_id=report.detection_id,
            vet_status=report.verdict,
            vet_json=json.dumps(merged, sort_keys=True),
        )
        reports.append(report)

    reports.sort(key=lambda r: r.score, reverse=True)
    return reports
