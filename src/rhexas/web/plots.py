"""Interactive plot payloads and discovery-packet export for the Candidate Workbench."""
from __future__ import annotations

import json
import math
from collections import OrderedDict
from pathlib import Path
from typing import Any

import numpy as np

from ..archive import LightCurveRecord, load_lightcurve
from ..config import Config
from ..db import Database, utcnow_iso
from ..search import _phase_distance, detrend_sector

# Small in-memory LRU cache so toggling 0.5x/1x/2xP or stepping J/K back is instant
_DETRENDED_CACHE: OrderedDict[tuple[str, int, str, float], tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[LightCurveRecord]]] = OrderedDict()
_DETRENDED_CACHE_MAX = 16


def _load_detrended_for_tic(
    cfg: Config,
    db: Database,
    tic: int,
    *,
    prefer_product: str = "spoc",
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[LightCurveRecord]]:
    rows = db.list_lightcurves_for_tic(tic)
    sig = "|".join(f"{r['sector']}:{r['product']}:{r.get('sha256') or ''}" for r in rows)
    cache_key = (str(cfg.lightcurves_dir), int(tic), f"{prefer_product}:{sig}", cfg.search.detrend_window_days)
    cached = _DETRENDED_CACHE.get(cache_key)
    if cached is not None:
        _DETRENDED_CACHE.move_to_end(cache_key)
        return cached

    records: list[LightCurveRecord] = []
    for r in rows:
        rel = r.get("rel_path")
        if not rel:
            continue
        p = cfg.lightcurves_dir / rel
        if p.is_file():
            records.append(load_lightcurve(p))

    by_sector: dict[int, LightCurveRecord] = {}
    pref = prefer_product.strip().lower()
    for rec in records:
        cur = by_sector.get(rec.sector)
        if cur is None or (rec.product == pref and cur.product != pref):
            by_sector[rec.sector] = rec

    chosen = sorted(by_sector.values(), key=lambda r: (r.sector, r.time_min or 0.0))
    t_parts, f_parts, e_parts, s_parts = [], [], [], []
    for rec in chosen:
        mask = np.isfinite(rec.time) & np.isfinite(rec.flux) & (rec.flux > 0) & (rec.quality == 0)
        if int(np.sum(mask)) < 20:
            continue
        td, fd, ed, _ = detrend_sector(
            rec.time[mask],
            rec.flux[mask],
            rec.flux_err[mask],
            window_days=cfg.search.detrend_window_days,
            sigma_upper=cfg.search.outlier_sigma_upper,
            sigma_lower=cfg.search.outlier_sigma_lower,
        )
        if len(td) < 10:
            continue
        t_parts.append(td)
        f_parts.append(fd)
        e_parts.append(ed)
        s_parts.append(np.full(len(td), rec.sector, dtype=np.int32))

    if not t_parts:
        empty = np.array([], dtype=np.float64)
        res = (empty, empty, empty, np.array([], dtype=np.int32), chosen)
    else:
        t_all = np.concatenate(t_parts)
        f_all = np.concatenate(f_parts)
        e_all = np.concatenate(e_parts)
        s_all = np.concatenate(s_parts)
        order = np.argsort(t_all, kind="mergesort")
        res = (t_all[order], f_all[order], e_all[order], s_all[order], chosen)

    _DETRENDED_CACHE[cache_key] = res
    while len(_DETRENDED_CACHE) > _DETRENDED_CACHE_MAX:
        _DETRENDED_CACHE.popitem(last=False)
    return res


def _compute_binned_fold(
    phase_h: np.ndarray,
    flux: np.ndarray,
    win_h: float,
    n_bins: int = 44,
) -> tuple[list[float], list[float]]:
    if len(phase_h) < 6:
        return [], []
    edges = np.linspace(-win_h, win_h, n_bins + 1)
    bx, by = [], []
    for i in range(n_bins):
        m = (phase_h >= edges[i]) & (phase_h < edges[i + 1])
        if int(np.sum(m)) >= 2:
            bx.append(round(float(0.5 * (edges[i] + edges[i + 1])), 3))
            by.append(round(float(np.median(flux[m])), 6))
    return bx, by


def build_workbench_payload(
    cfg: Config,
    db: Database,
    detection_id: int,
    *,
    period_mult: float = 1.0,
) -> dict[str, Any]:
    """Build complete interactive plot & vetting payload for one detection."""
    det = db.get_detection(detection_id)
    if det is None:
        raise KeyError(f"Detection #{detection_id} not found")

    tic = int(det["tic"])
    target = db.get_targets_map([tic]).get(tic) or {"tic": tic}
    extra = json.loads(det["vet_json"]) if det.get("vet_json") else {}
    vet_report = extra.get("vetting") or {}
    sectors = json.loads(det["sectors_json"]) if det.get("sectors_json") else []

    mult = float(period_mult) if period_mult in (0.5, 1.0, 2.0) else 1.0
    base_period = float(det["period"])
    period = base_period * mult
    t0 = float(det["t0"])
    duration = float(det["duration"])
    depth = float(det["depth"])

    t_all, f_all, _e_all, s_all, records = _load_detrended_for_tic(cfg, db, tic)

    # 1. Full multi-sector timeline (downsampled cleanly per sector for snappy Canvas rendering)
    st_info = extra.get("single_transit") or {}
    timeline_sectors: list[dict[str, Any]] = []
    transit_times: list[float] = []
    if len(t_all) > 0:
        uniq_secs = sorted(set(int(x) for x in s_all))
        per_sec_cap = max(80, min(260, 1200 // max(1, len(uniq_secs))))
        for sec in uniq_secs:
            m = s_all == sec
            ts, fs = t_all[m], f_all[m]
            step = max(1, len(ts) // per_sec_cap)
            timeline_sectors.append(
                {
                    "sector": sec,
                    "t_min": round(float(ts[0]), 3),
                    "t_max": round(float(ts[-1]), 3),
                    "t": [round(float(x), 4) for x in ts[::step]],
                    "f": [round(float(x), 6) for x in fs[::step]],
                }
            )
            if period > 0:
                ep_lo = int(math.floor((float(ts[0]) - t0) / period))
                ep_hi = int(math.ceil((float(ts[-1]) - t0) / period))
                for ep in range(ep_lo, ep_hi + 1):
                    tm = t0 + ep * period
                    if float(ts[0]) <= tm <= float(ts[-1]):
                        transit_times.append(round(tm, 4))
        if period <= 0:
            dips = st_info.get("dips") or [{"t0": t0}]
            transit_times = [round(float(d["t0"]), 4) for d in dips]

    # 2. Interactive phase-folded curve (or single-transit zoom when period == 0)
    win_h = max(duration * 24.0 * 3.5, 3.5)
    if period > 0:
        win_h = min(win_h, period * 12.0)
    odd_h: list[float] = []
    odd_f: list[float] = []
    even_h: list[float] = []
    even_f: list[float] = []
    bin_h: list[float] = []
    bin_f: list[float] = []
    secondary_bin_h: list[float] = []
    secondary_bin_f: list[float] = []

    if len(t_all) > 0 and period > 0:
        phase = _phase_distance(t_all, period, t0)
        phase_h = phase * period * 24.0
        epochs = np.floor((t_all - t0 + 0.5 * period) / period).astype(np.int64)
        in_win = np.abs(phase_h) <= win_h
        if int(np.sum(in_win)) > 0:
            ph_w = phase_h[in_win]
            fl_w = f_all[in_win]
            ep_w = epochs[in_win]

            bin_h, bin_f = _compute_binned_fold(ph_w, fl_w, win_h, n_bins=46)

            for mask_oe, target_h, target_f in (
                ((ep_w & 1) == 1, odd_h, odd_f),
                ((ep_w & 1) == 0, even_h, even_f),
            ):
                if int(np.sum(mask_oe)) == 0:
                    continue
                xh = ph_w[mask_oe]
                yf = fl_w[mask_oe]
                step = max(1, len(xh) // 450)
                target_h.extend(round(float(x), 3) for x in xh[::step])
                target_f.extend(round(float(x), 6) for x in yf[::step])

        # Secondary eclipse region (phase +/- 0.5)
        sec_phase_h = (((t_all - t0) % period) / period - 0.5) * period * 24.0
        in_sec = np.abs(sec_phase_h) <= win_h
        if int(np.sum(in_sec)) >= 6:
            secondary_bin_h, secondary_bin_f = _compute_binned_fold(
                sec_phase_h[in_sec], f_all[in_sec], win_h, n_bins=24
            )
    elif len(t_all) > 0:
        # Isolated single-transit zoom directly centered on t0
        phase_h = (t_all - t0) * 24.0
        in_win = np.abs(phase_h) <= win_h
        if int(np.sum(in_win)) > 0:
            ph_w, fl_w = phase_h[in_win], f_all[in_win]
            bin_h, bin_f = _compute_binned_fold(ph_w, fl_w, win_h, n_bins=40)
            step = max(1, len(ph_w) // 500)
            odd_h = [round(float(x), 3) for x in ph_w[::step]]
            odd_f = [round(float(x), 6) for x in fl_w[::step]]

    # 3. Individual transit cutout gallery (up to 8 well-sampled transits across sectors)
    transits: list[dict[str, Any]] = []
    if len(t_all) > 0 and transit_times:
        half_w_days = max(duration * 2.5, 0.12)
        ep_candidates: list[tuple[int, float, int]] = []
        for idx_tm, tm in enumerate(transit_times):
            idx_lo = int(np.searchsorted(t_all, tm - half_w_days))
            idx_hi = int(np.searchsorted(t_all, tm + half_w_days))
            cnt = idx_hi - idx_lo
            if cnt >= 10:
                ep_num = int(round((tm - t0) / period)) if period > 0 else idx_tm
                ep_candidates.append((ep_num, tm, cnt))
        # Spread evenly across all available transits if > 8
        if len(ep_candidates) > 8:
            picks = np.linspace(0, len(ep_candidates) - 1, 8, dtype=int)
            ep_candidates = [ep_candidates[i] for i in picks]
        for ep_num, tm, _ in ep_candidates:
            m = np.abs(t_all - tm) <= half_w_days
            ts, fs, ss = t_all[m], f_all[m], s_all[m]
            step = max(1, len(ts) // 90)
            transits.append(
                {
                    "epoch": ep_num,
                    "t_mid": round(tm, 4),
                    "sector": int(ss[len(ss) // 2]) if len(ss) else 0,
                    "is_odd": bool(ep_num & 1),
                    "hours": [round(float((x - tm) * 24.0), 3) for x in ts[::step]],
                    "flux": [round(float(x), 6) for x in fs[::step]],
                }
            )

    # 4. SPOC Aperture pixel mask (take most recent SPOC record that has one)
    aperture_grid: list[list[int]] | None = None
    aperture_sector: int | None = None
    for rec in reversed(records):
        if rec.aperture_mask is not None and rec.aperture_mask.ndim == 2:
            aperture_grid = [[int(v) for v in row] for row in rec.aperture_mask.tolist()]
            aperture_sector = rec.sector
            break

    return {
        "detection": {
            "id": int(det["id"]),
            "run_id": int(det["run_id"]),
            "tic": tic,
            "sectors": sectors,
            "product": det["product"],
            "period": base_period,
            "period_display": period,
            "period_mult": mult,
            "t0": t0,
            "duration_hr": round(duration * 24.0, 3),
            "depth_ppm": round(depth * 1e6, 1),
            "snr": round(float(det["snr"]), 2),
            "sde": round(float(det["sde"]), 2),
            "n_transits": int(det["n_transits"]),
            "tls_sde": round(float(det["tls_sde"]), 2) if det.get("tls_sde") is not None else None,
            "tls_period": round(float(det["tls_period"]), 6) if det.get("tls_period") is not None else None,
            "tls_depth_ppm": round(float(det["tls_depth"]) * 1e6, 1) if det.get("tls_depth") is not None else None,
            "odd_even_sigma": round(float(det.get("odd_even_sigma") or 0.0), 2),
            "secondary_sigma": round(float(det.get("secondary_sigma") or 0.0), 2),
            "v_shape_ratio": round(float(extra.get("v_shape_ratio") or 1.0), 2),
            "centroid_shift_px": extra.get("centroid_shift_px"),
            "centroid_sigma": extra.get("centroid_sigma"),
            "crowdsap": extra.get("crowdsap"),
            "baseline_days": extra.get("baseline_days"),
            "vet_status": det["vet_status"],
            "user_verdict": det["user_verdict"],
            "user_notes": det.get("user_notes") or "",
            "created_at": det["created_at"],
        },
        "target": {
            "tic": tic,
            "ra": target.get("ra"),
            "dec": target.get("dec"),
            "tmag": target.get("tmag"),
            "teff": target.get("teff"),
            "rad": target.get("rad"),
            "mass": target.get("mass"),
            "dist": target.get("dist"),
            "cohort": target.get("cohort", "custom"),
        },
        "vetting": vet_report,
        "tpf": extra.get("tpf"),
        "fpp": extra.get("fpp"),
        "single_transit": st_info or None,
        "plots": {
            "win_hours": round(win_h, 2),
            "duration_hours": round(duration * 24.0, 3),
            "fold": {
                "odd_h": odd_h,
                "odd_f": odd_f,
                "even_h": even_h,
                "even_f": even_f,
                "bin_h": bin_h,
                "bin_f": bin_f,
                "sec_h": secondary_bin_h,
                "sec_f": secondary_bin_f,
            },
            "timeline": {
                "sectors": timeline_sectors,
                "transit_times": transit_times,
            },
            "transits": transits,
            "aperture": {
                "sector": aperture_sector,
                "grid": aperture_grid,
            },
        },
    }


def export_discovery_packet(cfg: Config, db: Database, detection_id: int) -> dict[str, Any]:
    """Export a clean Markdown report, JSON payload, and 3-panel PNG diagnostic chart."""
    payload = build_workbench_payload(cfg, db, detection_id, period_mult=1.0)
    d = payload["detection"]
    t = payload["target"]
    v = payload["vetting"]
    tic = d["tic"]

    out_dir = cfg.exports_dir / f"TIC_{tic}_det{detection_id}"
    out_dir.mkdir(parents=True, exist_ok=True)

    json_path = out_dir / "detection.json"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Render publication-style dark/scientific diagnostic PNG
    png_path = out_dir / "diagnostic.png"
    _render_diagnostic_png(payload, png_path)

    # Render ExoFOP-friendly Markdown summary
    rp_e = v.get("rp_earth")
    rp_j = v.get("rp_jup")
    rp_str = f"{rp_e:.2f} R_earth ({rp_j:.3f} R_jup)" if rp_e is not None and rp_j is not None else "unknown"
    hard = v.get("hard_flags") or []
    soft = v.get("soft_flags") or []
    contams = v.get("blend_contaminants") or []
    cat = v.get("catalog_match") or {}

    lines = [
        f"# Mega Rhexas v2 — Candidate Packet: TIC {tic} (Detection #{detection_id})",
        "",
        f"Exported: `{utcnow_iso()}`",
        "",
        "## Ephemeris & Transit Signal",
        f"- **TIC ID**: `{tic}`",
        f"- **Automated Verdict**: `{d['vet_status']}` | **Personal Verdict**: `{d['user_verdict']}`",
        f"- **Period (BLS)**: `{d['period']:.6f} d`"
        + (f" | **TLS Period**: `{d['tls_period']:.6f} d`" if d.get("tls_period") else ""),
        f"- **Epoch T0 (BTJD)**: `{d['t0']:.6f}`",
        f"- **Duration**: `{d['duration_hr']:.2f} hours`",
        f"- **Depth**: `{d['depth_ppm']:.0f} ppm`",
        f"- **Implied Planet Radius**: `{rp_str}`",
        f"- **Signal Quality**: SNR=`{d['snr']:.1f}`, BLS SDE=`{d['sde']:.1f}`, TLS SDE=`{d.get('tls_sde')}`, Transits=`{d['n_transits']}`",
        f"- **Coverage**: Sectors `{d['sectors']}` (`{d['product']}`, baseline `{d.get('baseline_days')} d`)",
        "",
        "## Host Star (TIC v8.2)",
        f"- **Coordinates (ICRS)**: RA=`{t.get('ra')}`, Dec=`{t.get('dec')}`",
        f"- **Tmag**: `{t.get('tmag')}` | **Teff**: `{t.get('teff')} K` | **Radius**: `{t.get('rad')} R_sun` | **Mass**: `{t.get('mass')} M_sun` | **Distance**: `{t.get('dist')} pc`",
        "",
        "## Automated Vetting Summary",
        f"- **Catalog Status**: `{v.get('catalog_status', 'unvetted')}`"
        + (f" (Confirmed: {cat.get('confirmed_names')})" if cat.get("confirmed_names") else "")
        + (f" (TOIs: {cat.get('tois')})" if cat.get("tois") else ""),
        f"- **Odd/Even**: `{d['odd_even_sigma']:.2f} sigma` | **Secondary**: `{d['secondary_sigma']:.2f} sigma` | **V-shape**: `{d['v_shape_ratio']:.2f}`",
        f"- **Centroid Shift**: `{d.get('centroid_shift_px')} px` (`{d.get('centroid_sigma')} sigma`) | **CROWDSAP**: `{d.get('crowdsap')}`",
        f"- **Gaia DR3 RUWE**: `{v.get('gaia_ruwe')}` | **Neighbors within 42\"**: `{v.get('gaia_neighbors_42arcsec', 0)}`",
        f"- **Hard Flags**: {', '.join(hard) if hard else 'None'}",
        f"- **Soft Flags**: {', '.join(soft) if soft else 'None'}",
    ]
    if contams:
        lines.append("")
        lines.append("### Potential Gaia DR3 Blend Neighbors")
        for c in contams:
            lines.append(
                f"- Gaia DR3 `{c['source_id']}`: sep `{c['sep_arcsec']}\"`, G=`{c['g_mag']}` (dG=`{c['delta_mag']:+.2f}`), max blend depth `{c['max_blend_depth']*1e6:.0f} ppm`"
            )
    if payload.get("tpf"):
        tpf = payload["tpf"]
        lines.extend([
            "",
            "## Pixel-Level TPF Difference Image",
            f"- **Verdict**: `{tpf['verdict']}` (Sector {tpf['sector']}, Peak Diff SNR=`{tpf['peak_snr']}`)",
            f"- **Photocenter Offset**: `{tpf['offset_px']} px` (`{tpf['offset_arcsec']}\"`) from target PSF",
        ])
    if payload.get("fpp"):
        fpp = payload["fpp"]
        lines.extend([
            "",
            f"## Bayesian False-Positive Probability (`{fpp['engine']}`)",
            f"- **Disposition**: `{fpp['disposition']}`",
            f"- **P(Planet)**: `{fpp['p_tp']*100:.2f}%` | **FPP**: `{fpp['fpp']*100:.3f}%` | **NFPP**: `{fpp['nfpp']*100:.3f}%`",
            f"- Breakdown: EB=`{fpp['p_eb']*100:.2f}%`, BEB=`{fpp['p_beb']*100:.2f}%`, NEB=`{fpp['p_neb']*100:.2f}%`",
        ])
    if d.get("user_notes"):
        lines.extend(["", "## Personal Notes", d["user_notes"]])

    lines.extend(["", "![Diagnostic Plot](diagnostic.png)", ""])
    md_path = out_dir / "summary.md"
    md_path.write_text("\n".join(lines), encoding="utf-8")

    return {
        "export_dir": str(out_dir),
        "summary_md": str(md_path),
        "detection_json": str(json_path),
        "diagnostic_png": str(png_path),
    }


def _render_diagnostic_png(payload: dict[str, Any], dest: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    d = payload["detection"]
    fold = payload["plots"]["fold"]
    timeline = payload["plots"]["timeline"]
    transits = payload["plots"]["transits"]

    fig, axes = plt.subplots(3, 1, figsize=(10.5, 9.5), facecolor="#0b1020")
    for ax in axes:
        ax.set_facecolor("#11192e")
        ax.tick_params(colors="#cbd5e1", labelsize=8)
        for sp in ax.spines.values():
            sp.set_color("#293548")
        ax.grid(color="#1e293b", alpha=0.6, lw=0.6)

    # Panel 1: Multi-sector stitched light curve
    ax0 = axes[0]
    for sec in timeline["sectors"]:
        ax0.plot(sec["t"], sec["f"], ".", ms=1.6, alpha=0.7, color="#38bdf8")
    for tm in timeline["transit_times"]:
        ax0.axvline(tm, color="#f43f5e", alpha=0.25, lw=0.7)
    ax0.set_title(
        f"TIC {d['tic']}  |  P={d['period']:.5f} d  |  Depth={d['depth_ppm']:.0f} ppm  |  "
        f"SNR={d['snr']:.1f}  SDE={d['sde']:.1f}  TLS={d.get('tls_sde')}",
        color="#f8fafc",
        fontsize=10.5,
        fontweight="bold",
    )
    ax0.set_xlabel("Time (BTJD)", color="#94a3b8", fontsize=8.5)
    ax0.set_ylabel("Rel. Flux", color="#94a3b8", fontsize=8.5)

    # Panel 2: Phase-folded odd/even + binned curve
    ax1 = axes[1]
    dur_h = d["duration_hr"]
    ax1.axvspan(-0.5 * dur_h, 0.5 * dur_h, color="#38bdf8", alpha=0.10)
    if fold["odd_h"]:
        ax1.plot(fold["odd_h"], fold["odd_f"], ".", ms=2.2, alpha=0.45, color="#38bdf8", label="Odd transits")
    if fold["even_h"]:
        ax1.plot(fold["even_h"], fold["even_f"], ".", ms=2.2, alpha=0.45, color="#fbbf24", label="Even transits")
    if fold["bin_h"]:
        ax1.plot(fold["bin_h"], fold["bin_f"], "-o", ms=3.2, lw=1.6, color="#34d399", label="Binned median")
    ax1.set_title("Phase-Folded Transit (Odd vs Even)", color="#e2e8f0", fontsize=9.5)
    ax1.set_xlabel("Hours from Mid-Transit", color="#94a3b8", fontsize=8.5)
    ax1.set_ylabel("Rel. Flux", color="#94a3b8", fontsize=8.5)
    ax1.legend(loc="lower right", frameon=False, labelcolor="#e2e8f0", fontsize=8)

    # Panel 3: Individual transit stack
    ax2 = axes[2]
    if transits:
        depth_val = max(d["depth_ppm"] * 1e-6, 0.001)
        offset_step = max(depth_val * 2.2, 0.003)
        for i, tr in enumerate(transits):
            off = -i * offset_step
            y_shifted = [y + off for y in tr["flux"]]
            col = "#38bdf8" if tr["is_odd"] else "#fbbf24"
            ax2.plot(tr["hours"], y_shifted, ".", ms=2.5, alpha=0.8, color=col)
            ax2.text(
                min(tr["hours"]) if tr["hours"] else -2.0,
                1.0 + off + 0.15 * offset_step,
                f"S{tr['sector']} ep#{tr['epoch']}",
                color="#94a3b8",
                fontsize=7.5,
            )
    ax2.axvline(0.0, color="#f43f5e", alpha=0.4, lw=0.8, ls="--")
    ax2.set_title(f"Individual Transits ({len(transits)} shown)", color="#e2e8f0", fontsize=9.5)
    ax2.set_xlabel("Hours from Mid-Transit", color="#94a3b8", fontsize=8.5)
    ax2.set_ylabel("Shifted Flux", color="#94a3b8", fontsize=8.5)

    fig.tight_layout()
    fig.savefig(dest, dpi=120, facecolor=fig.get_facecolor())
    plt.close(fig)
