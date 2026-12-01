"""Bayesian False-Positive Probability (FPP / NFPP) scorer for TESS candidates.

Computes normalized posterior probabilities across the four main astrophysical
hypotheses for a TESS transit-like signal:
  - TP  : Transiting Planet on the target star
  - EB  : Eclipsing Binary on the target star
  - BEB : Background / Hierarchical Blended Eclipsing Binary (unresolved)
  - NEB : Nearby Resolved Eclipsing Binary (Gaia DR3 neighbor / off-target TPF)

Yields:
  - FPP  = 1 - P(TP)  (overall false-positive probability)
  - NFPP = P(NEB)     (nearby-star false-positive probability)

Uses a self-contained, transparent Bayesian model (`rhexas-bayesian`) with zero
heavy dependency conflicts, and exposes clean provenance in the report.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from typing import Any

from .db import Database


@dataclass
class FppReport:
    detection_id: int
    tic: int
    engine: str  # "rhexas-bayesian"
    p_tp: float
    p_eb: float
    p_beb: float
    p_neb: float
    fpp: float
    nfpp: float
    disposition: str  # "validated_planet_like", "promising_candidate", "needs_followup", "likely_false_positive"
    evidence_notes: list[str]


def _log_gauss(x: float, mu: float, sigma: float) -> float:
    z = (x - mu) / max(sigma, 1e-6)
    return -0.5 * z * z


def compute_bayesian_fpp(
    det: dict[str, Any],
    *,
    target: dict[str, Any] | None = None,
) -> FppReport:
    """Compute Bayesian FPP & NFPP from photometric, Gaia DR3, and TPF diagnostics."""
    det_id = int(det["id"])
    tic = int(det["tic"])
    depth = float(det["depth"])
    period = float(det.get("period") or 0.0)
    odd_even = abs(float(det.get("odd_even_sigma") or 0.0))
    secondary = float(det.get("secondary_sigma") or 0.0)
    tls_sde = det.get("tls_sde")

    extra = json.loads(det["vet_json"]) if det.get("vet_json") else {}
    vet = extra.get("vetting") or {}
    tpf = extra.get("tpf") or {}

    rp_rj = vet.get("rp_jup")
    rp_re = vet.get("rp_earth")
    v_shape = float(extra.get("v_shape_ratio") or 1.0)
    c_sigma = extra.get("centroid_sigma")
    c_px = extra.get("centroid_shift_px")
    crowdsap = extra.get("crowdsap")
    gaia_ruwe = vet.get("gaia_ruwe")
    contams = vet.get("blend_contaminants") or []

    notes: list[str] = []

    # Astrophysical baseline priors for a TESS dwarf transit-like trigger
    log_tp = math.log(0.45)
    log_eb = math.log(0.25)
    log_beb = math.log(0.18)
    log_neb = math.log(0.12)

    # 1. Implied planet radius / transit depth likelihood
    if rp_rj is not None:
        if rp_rj <= 0.45:
            # Small sub-Neptune / super-Earth (rarely an unblended EB!)
            log_tp += 1.6
            log_eb -= 2.2
            notes.append(f"Planet-sized radius ({rp_re:.2f} R_e) strongly favors TP over EB")
        elif rp_rj <= 1.5:
            log_tp += 0.6
            log_eb -= 0.4
        elif rp_rj <= 2.2:
            log_tp -= 0.8
            log_eb += 0.9
            notes.append(f"Inflated Jupiter radius ({rp_rj:.2f} R_J) raises EB odds")
        else:
            log_tp -= 4.5
            log_eb += 2.5
            notes.append(f"Non-planetary radius ({rp_rj:.2f} R_J) strongly favors EB")
    elif depth > 0.03:
        log_tp -= 3.5
        log_eb += 2.0
        notes.append(f"Deep transit ({depth*100:.2f}%) favors EB")

    # 2. Odd/Even transit depth difference
    if odd_even <= 2.0:
        log_tp += 0.5
        log_eb -= 0.4
    elif odd_even > 3.0:
        pen = min(6.0, 0.9 * (odd_even - 2.0))
        log_tp -= pen
        log_eb += pen * 0.7
        log_beb += pen * 0.3
        notes.append(f"Odd/even mismatch ({odd_even:.1f} sigma) penalizes TP")

    # 3. Secondary eclipse or sinusoidal starspot modulation
    if abs(secondary) <= 2.2:
        log_tp += 0.5
        log_eb -= 0.6
    elif secondary > 3.0:
        pen = min(7.0, 1.1 * (secondary - 2.0))
        log_tp -= pen
        log_eb += pen * 0.8
        notes.append(f"Secondary eclipse ({secondary:.1f} sigma) strongly favors EB")
    elif secondary < -3.0:
        pen = min(8.0, 1.0 * (abs(secondary) - 2.0))
        log_tp -= pen
        log_eb += pen * 0.5
        log_beb += pen * 0.5
        notes.append(f"Anti-phase brightening ({secondary:.1f} sigma) indicates stellar spot modulation")

    # 4. V-vs-U ingress shape
    if v_shape <= 1.22:
        log_tp += 0.7
        log_eb -= 0.5
    elif v_shape >= 1.40:
        log_tp -= 1.6
        log_eb += 1.0
        log_beb += 0.6
        notes.append(f"V-shaped profile (ratio={v_shape:.2f}) favors grazing EB/blend")

    # 5. TLS limb-darkened transit confirmation
    if tls_sde is not None:
        if float(tls_sde) >= 12.0:
            log_tp += 1.0
            notes.append(f"Strong TLS limb-darkened confirmation (SDE={float(tls_sde):.1f})")
        elif float(tls_sde) < 6.0:
            log_tp -= 1.2

    # 6. TPF pixel-level difference image (highest-weight spatial evidence!)
    if tpf and tpf.get("verdict") in ("on_target", "off_target_blend", "ambiguous_offset"):
        off_px = float(tpf.get("offset_px") or 0.0)
        peak_snr = float(tpf.get("peak_snr") or 0.0)
        if tpf["verdict"] == "on_target" and peak_snr >= 4.0:
            log_tp += 1.8
            log_neb -= 3.2
            log_beb -= 0.8
            notes.append(f"TPF difference image ON-TARGET ({off_px:.2f} px, SNR={peak_snr:.1f}) rules out NEB")
        elif tpf["verdict"] == "off_target_blend":
            log_tp -= 5.0
            log_eb -= 2.5
            log_neb += 4.5
            notes.append(f"TPF difference image OFF-TARGET ({off_px:.2f} px = {tpf.get('offset_arcsec')}\") indicates NEB")
    elif c_sigma is not None and c_px is not None:
        if float(c_sigma) > 4.0 and float(c_px) > 0.05:
            log_tp -= 3.0
            log_neb += 2.8
            notes.append(f"Centroid shift ({float(c_px):.3f} px, {float(c_sigma):.1f} sigma) favors NEB")
        elif float(c_sigma) < 2.0:
            log_tp += 0.4
            log_neb -= 0.6

    # 7. Gaia DR3 resolved neighbor contaminants & RUWE astrometric binary indicator
    if contams:
        # Closer and brighter contaminants increase NEB probability
        nearest_sep = min(float(c["sep_arcsec"]) for c in contams)
        neb_boost = 1.6 if nearest_sep < 21.0 else 0.9
        log_neb += neb_boost
        log_tp -= 0.4
        notes.append(f"{len(contams)} Gaia DR3 neighbor(s) bright enough to mimic dip (nearest {nearest_sep:.1f}\")")
    elif vet.get("gaia_neighbors_42arcsec") is not None:
        log_neb -= 2.4
        log_tp += 0.6
        notes.append("Gaia DR3 field clean of bright blend contaminants within 42\"")

    if gaia_ruwe is not None:
        if float(gaia_ruwe) > 1.4:
            log_beb += 1.3
            log_eb += 0.6
            log_tp -= 0.6
            notes.append(f"Elevated Gaia RUWE ({float(gaia_ruwe):.2f}) suggests unresolved companion")
        else:
            log_tp += 0.3
            log_beb -= 0.4

    # 8. Crowding metric (CROWDSAP)
    if crowdsap is not None:
        if float(crowdsap) < 0.75:
            log_neb += 1.0
            log_beb += 0.5
        elif float(crowdsap) >= 0.92:
            log_neb -= 0.7
            log_tp += 0.3

    # Softmax normalization in log space
    raw_logs = [log_tp, log_eb, log_beb, log_neb]
    m_log = max(raw_logs)
    exps = [math.exp(x - m_log) for x in raw_logs]
    z = sum(exps)
    p_tp, p_eb, p_beb, p_neb = [v / z for v in exps]
    fpp = max(0.0, min(1.0, 1.0 - p_tp))
    nfpp = max(0.0, min(1.0, p_neb))

    if fpp < 0.015 and nfpp < 0.005:
        disp = "validated_planet_like"
    elif fpp < 0.10 and nfpp < 0.05:
        disp = "promising_candidate"
    elif fpp < 0.50:
        disp = "needs_followup"
    else:
        disp = "likely_false_positive"

    return FppReport(
        detection_id=det_id,
        tic=tic,
        engine="rhexas-bayesian",
        p_tp=round(p_tp, 5),
        p_eb=round(p_eb, 5),
        p_beb=round(p_beb, 5),
        p_neb=round(p_neb, 5),
        fpp=round(fpp, 5),
        nfpp=round(nfpp, 5),
        disposition=disp,
        evidence_notes=notes,
    )


def run_fpp_for_detection(db: Database, detection_id: int) -> FppReport:
    """Compute Bayesian FPP/NFPP for one detection and persist it in vet_json."""
    det = db.get_detection(detection_id)
    if det is None:
        raise KeyError(f"Detection #{detection_id} not found")
    tic = int(det["tic"])
    target = db.get_targets_map([tic]).get(tic)
    report = compute_bayesian_fpp(det, target=target)

    extra = json.loads(det["vet_json"]) if det.get("vet_json") else {}
    extra["fpp"] = asdict(report)
    db.update_detection_vetting(
        detection_id=detection_id,
        vet_status=det["vet_status"],
        vet_json=json.dumps(extra, sort_keys=True),
    )
    return report
