"""Multi-sector detrending and two-stage BLS -> TLS transit search engine.

Designed for Mega Rhexas v2:
1. Per-sector, gap-aware iterative Tukey biweight detrending (preserves transits
   while removing M/K-dwarf rotational spot modulation and TESS momentum ramps).
2. Multi-sector stitching (preferring 2-min SPOC, seamlessly filling with QLP FFI).
3. Two-pass Box Least Squares (global screen + fine multi-year baseline zoom).
4. Automatic Transit Least Squares (TLS) limb-darkened refinement on survivors.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import time
import warnings
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

import numpy as np
from astropy.timeseries import BoxLeastSquares
from scipy.ndimage import median_filter

from . import __version__
from .archive import LightCurveRecord, load_lightcurve
from .config import Config, SearchConfig
from .db import Database


@dataclass
class DetectionCandidate:
    tic: int
    sectors: list[int]
    product: str  # "spoc", "qlp", or "mixed"
    period: float
    t0: float
    duration: float
    depth: float
    depth_err: float
    snr: float
    sde: float
    n_transits: int
    odd_even_sigma: float
    secondary_sigma: float
    v_shape_ratio: float
    n_points: int
    baseline_days: float
    # Optional TLS refinement outputs
    tls_sde: float | None = None
    tls_period: float | None = None
    tls_t0: float | None = None
    tls_duration: float | None = None
    tls_depth: float | None = None
    tls_snr: float | None = None
    tls_odd_even: float | None = None
    # Centroid shift computed directly from archived centr1/centr2 when present
    centroid_shift_px: float | None = None
    centroid_sigma: float | None = None
    # Aperture-size depth ratio (QLP small vs large aperture) when available
    qlp_aperture_ratio: float | None = None
    crowdsap: float | None = None
    # Compact live-UI telemetry (not stored in main numeric columns)
    passed: bool = False
    error: str | None = None
    preview: dict[str, Any] | None = None


@dataclass
class SearchSummary:
    run_id: int
    targets_total: int
    targets_searched: int
    targets_skipped: int
    candidates_found: int
    errors: int
    elapsed_s: float


def _split_segments(t: np.ndarray, gap_days: float = 0.5) -> list[slice]:
    if len(t) == 0:
        return []
    breaks = np.where(np.diff(t) > gap_days)[0] + 1
    starts = np.concatenate(([0], breaks))
    ends = np.concatenate((breaks, [len(t)]))
    return [slice(int(s), int(e)) for s, e in zip(starts, ends)]


def _biweight_trend(t: np.ndarray, y: np.ndarray, window_days: float, c_val: float = 5.0) -> np.ndarray:
    """Fast sliding Tukey biweight location estimator (Wotan-style) in pure NumPy.

    Evaluates on a uniformly spaced grid (~window/10 spacing) and linearly
    interpolates back to ``t`` so even 20,000-point 2-minute sectors run in ~10 ms.
    """
    n = len(t)
    if n < 10:
        return np.full(n, float(np.nanmedian(y)), dtype=np.float64)

    t0, t1 = float(t[0]), float(t[-1])
    span = t1 - t0
    if span <= 0:
        return np.full(n, float(np.nanmedian(y)), dtype=np.float64)

    half_w = 0.5 * window_days
    step = max(window_days / 10.0, 0.02)
    n_knots = max(3, int(np.ceil(span / step)) + 1)
    knots = np.linspace(t0, t1, n_knots)
    left = np.searchsorted(t, knots - half_w, side="left")
    right = np.searchsorted(t, knots + half_w, side="right")

    knot_vals = np.empty(n_knots, dtype=np.float64)
    for k in range(n_knots):
        lo, hi = int(left[k]), int(right[k])
        if hi - lo < 5:
            lo = max(0, min(lo, n - 5))
            hi = min(n, max(hi, lo + 5))
        seg = y[lo:hi]
        med = float(np.median(seg))
        mad = float(np.median(np.abs(seg - med)))
        if mad <= 1e-12:
            knot_vals[k] = med
            continue
        u = (seg - med) / (c_val * mad)
        mask = np.abs(u) < 1.0
        if not np.any(mask):
            knot_vals[k] = med
            continue
        w = (1.0 - u[mask] ** 2) ** 2
        w_sum = float(np.sum(w))
        knot_vals[k] = float(np.sum(w * seg[mask]) / w_sum) if w_sum > 0 else med

    return np.interp(t, knots, knot_vals)


def detrend_sector(
    time: np.ndarray,
    flux: np.ndarray,
    flux_err: np.ndarray,
    *,
    window_days: float = 0.75,
    gap_days: float = 0.5,
    edge_trim_days: float = 0.06,
    sigma_upper: float = 4.0,
    sigma_lower: float = 25.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Gap-aware two-pass biweight detrending for a single TESS sector.

    Returns ``(t_out, f_out, e_out, keep_indices)`` where ``keep_indices`` maps
    back into the input arrays (useful for aligning centroid arrays).
    """
    n = len(time)
    if n < 20:
        empty = np.array([], dtype=np.float64)
        return empty, empty, empty, np.array([], dtype=np.int64)

    med0 = float(np.nanmedian(flux))
    if not np.isfinite(med0) or med0 <= 0:
        empty = np.array([], dtype=np.float64)
        return empty, empty, empty, np.array([], dtype=np.int64)

    f_norm = flux.astype(np.float64) / med0
    e_norm = flux_err.astype(np.float64) / med0

    out_idx: list[np.ndarray] = []
    out_t: list[np.ndarray] = []
    out_f: list[np.ndarray] = []
    out_e: list[np.ndarray] = []

    for sl in _split_segments(time, gap_days=gap_days):
        idx = np.arange(sl.start, sl.stop, dtype=np.int64)
        ts = time[idx]
        fs = f_norm[idx]
        es = e_norm[idx]

        # Trim short momentum-dump ramps at segment edges (only if segment is long enough)
        if edge_trim_days > 0 and (ts[-1] - ts[0]) > 4.0 * edge_trim_days:
            inner = (ts >= ts[0] + edge_trim_days) & (ts <= ts[-1] - edge_trim_days)
            if int(np.sum(inner)) >= 20:
                idx, ts, fs, es = idx[inner], ts[inner], fs[inner], es[inner]

        if len(ts) < 15:
            continue

        # Pass 1: initial biweight trend
        trend1 = _biweight_trend(ts, fs, window_days=window_days)
        resid1 = fs / np.where(trend1 > 0, trend1, 1.0) - 1.0
        mad1 = float(np.median(np.abs(resid1 - np.median(resid1))))
        sig1 = max(1.4826 * mad1, 1e-5)

        # Mask obvious upward flares and deep downward transits when fitting Pass 2 trend
        clean_for_fit = (resid1 < sigma_upper * sig1) & (resid1 > -3.0 * sig1)
        if int(np.sum(clean_for_fit)) >= 15:
            trend2_knots = _biweight_trend(ts[clean_for_fit], fs[clean_for_fit], window_days=window_days)
            trend = np.interp(ts, ts[clean_for_fit], trend2_knots)
        else:
            trend = trend1

        safe_trend = np.where(trend > 0, trend, 1.0)
        det = fs / safe_trend
        det_err = es / safe_trend

        # Gentle outlier removal: clip upward flares tightly, preserve deep transits
        med_d = float(np.median(det))
        mad_d = float(np.median(np.abs(det - med_d)))
        sig_d = max(1.4826 * mad_d, 1e-5)
        keep = (det <= med_d + sigma_upper * sig_d) & (det >= med_d - sigma_lower * sig_d)
        if int(np.sum(keep)) < 10:
            continue

        det_err = np.where((~np.isfinite(det_err)) | (det_err <= 0), sig_d, det_err)
        out_idx.append(idx[keep])
        out_t.append(ts[keep])
        out_f.append(det[keep])
        out_e.append(det_err[keep])

    if not out_t:
        empty = np.array([], dtype=np.float64)
        return empty, empty, empty, np.array([], dtype=np.int64)

    return (
        np.concatenate(out_t),
        np.concatenate(out_f),
        np.concatenate(out_e),
        np.concatenate(out_idx),
    )


def bin_lightcurve(
    t: np.ndarray,
    f: np.ndarray,
    e: np.ndarray,
    *,
    bin_minutes: float = 10.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Fast weighted/mean binning in time for rapid initial BLS screening."""
    if len(t) == 0 or bin_minutes <= 0:
        return t, f, e
    dt = bin_minutes / 1440.0
    # Skip binning if cadence is already coarser than bin size (e.g. 30-min QLP)
    diffs = np.diff(t)
    pos = diffs[diffs > 0]
    if len(pos) and float(np.median(pos)) >= 0.85 * dt:
        return t, f, e

    bins = np.floor((t - t[0]) / dt).astype(np.int64)
    uniq, first_idx, counts = np.unique(bins, return_index=True, return_counts=True)
    # Fast vectorized sum via np.add.reduceat
    t_b = np.add.reduceat(t, first_idx) / counts
    f_b = np.add.reduceat(f, first_idx) / counts
    e_b = np.sqrt(np.add.reduceat(e ** 2, first_idx)) / counts
    return t_b, f_b, e_b


def _phase_distance(t: np.ndarray, period: float, t0: float) -> np.ndarray:
    """Signed phase in [-0.5, 0.5) centered on t0."""
    return ((t - t0 + 0.5 * period) % period) / period - 0.5


def compute_transit_diagnostics(
    t: np.ndarray,
    f: np.ndarray,
    e: np.ndarray,
    *,
    period: float,
    t0: float,
    duration: float,
) -> dict[str, float | int]:
    """Compute exact transit count, depth, SNR, odd/even, secondary eclipse, and V-shape."""
    phase = _phase_distance(t, period, t0)
    half_dur_phase = 0.5 * duration / period
    in_tr = np.abs(phase) <= half_dur_phase
    out_tr = (np.abs(phase) >= 1.5 * half_dur_phase) & (np.abs(phase - 0.5) >= half_dur_phase) & (
        np.abs(phase + 0.5) >= half_dur_phase
    )

    if int(np.sum(in_tr)) < 3 or int(np.sum(out_tr)) < 10:
        return {
            "n_transits": 0,
            "depth": 0.0,
            "depth_err": 1.0,
            "snr": 0.0,
            "odd_even_sigma": 0.0,
            "secondary_sigma": 0.0,
            "v_shape_ratio": 1.0,
        }

    # Count distinct observed transit epochs with >= 2 in-transit points
    epochs = np.floor((t[in_tr] - t0 + 0.5 * period) / period).astype(np.int64)
    uniq_ep, ep_counts = np.unique(epochs, return_counts=True)
    n_transits = int(np.sum(ep_counts >= 2))

    # Empirical out-of-transit scatter (more realistic than formal pipeline flux_err on active stars)
    out_med = float(np.median(f[out_tr]))
    out_mad = float(np.median(np.abs(f[out_tr] - out_med)))
    sigma_pt = max(1.4826 * out_mad, float(np.median(e[out_tr])), 1e-6)

    in_vals = f[in_tr]
    depth = float(out_med - np.mean(in_vals))
    depth_err = float(sigma_pt / np.sqrt(len(in_vals)))
    snr = float(depth / depth_err) if depth_err > 0 else 0.0

    # Odd vs even transit depth mismatch
    all_epochs = np.floor((t - t0 + 0.5 * period) / period).astype(np.int64)
    odd_mask = in_tr & ((all_epochs & 1) == 1)
    even_mask = in_tr & ((all_epochs & 1) == 0)
    if int(np.sum(odd_mask)) >= 2 and int(np.sum(even_mask)) >= 2:
        d_odd = float(out_med - np.mean(f[odd_mask]))
        d_even = float(out_med - np.mean(f[even_mask]))
        err_oe = sigma_pt * np.sqrt(1.0 / np.sum(odd_mask) + 1.0 / np.sum(even_mask))
        odd_even_sigma = float(abs(d_odd - d_even) / err_oe) if err_oe > 0 else 0.0
    else:
        odd_even_sigma = 0.0

    # Secondary eclipse around phase +/- 0.5
    sec_mask = np.abs(np.abs(phase) - 0.5) <= half_dur_phase
    if int(np.sum(sec_mask)) >= 3:
        d_sec = float(out_med - np.mean(f[sec_mask]))
        err_sec = sigma_pt / np.sqrt(np.sum(sec_mask))
        secondary_sigma = float(d_sec / err_sec) if err_sec > 0 else 0.0
    else:
        secondary_sigma = 0.0

    # V-vs-U shape ratio: core (inner 40% of transit) vs full box depth.
    # Flat-bottomed U-shaped planet -> ~1.0-1.15; sharp V-shaped grazing EB -> ~1.4-2.0.
    core_mask = np.abs(phase) <= 0.4 * half_dur_phase
    if int(np.sum(core_mask)) >= 2 and depth > 0:
        d_core = float(out_med - np.mean(f[core_mask]))
        v_shape_ratio = float(np.clip(d_core / depth, 0.2, 3.0))
    else:
        v_shape_ratio = 1.0

    return {
        "n_transits": n_transits,
        "depth": depth,
        "depth_err": depth_err,
        "snr": snr,
        "odd_even_sigma": odd_even_sigma,
        "secondary_sigma": secondary_sigma,
        "v_shape_ratio": v_shape_ratio,
    }


def compute_centroid_shift(
    t: np.ndarray,
    c1: np.ndarray | None,
    c2: np.ndarray | None,
    *,
    period: float,
    t0: float,
    duration: float,
) -> tuple[float | None, float | None]:
    """In-transit vs out-of-transit centroid shift in pixels and sigma."""
    if c1 is None or c2 is None or len(t) == 0:
        return None, None
    valid = np.isfinite(c1) & np.isfinite(c2)
    if int(np.sum(valid)) < 30:
        return None, None

    tv = t[valid]
    x = c1[valid].astype(np.float64)
    y = c2[valid].astype(np.float64)
    phase = _phase_distance(tv, period, t0)
    half_dur = 0.5 * duration / period
    in_tr = np.abs(phase) <= half_dur
    out_tr = (np.abs(phase) > 1.5 * half_dur) & (np.abs(phase) < 3.5 * half_dur)

    if int(np.sum(in_tr)) < 4 or int(np.sum(out_tr)) < 12:
        return None, None

    dx = float(np.median(x[in_tr]) - np.median(x[out_tr]))
    dy = float(np.median(y[in_tr]) - np.median(y[out_tr]))
    shift = float(np.hypot(dx, dy))

    sx = max(1.4826 * float(np.median(np.abs(x[out_tr] - np.median(x[out_tr])))), 1e-6)
    sy = max(1.4826 * float(np.median(np.abs(y[out_tr] - np.median(y[out_tr])))), 1e-6)
    n_eff = np.sqrt(1.0 / np.sum(in_tr) + 1.0 / np.sum(out_tr))
    sig_x = sx * n_eff
    sig_y = sy * n_eff
    sigma = float(np.hypot(dx / sig_x, dy / sig_y))
    return round(shift, 5), round(sigma, 2)


def _compute_sde(power: np.ndarray) -> float:
    finite = power[np.isfinite(power)]
    if len(finite) < 10:
        return 0.0
    # Smooth baseline trend in periodogram power so period-dependent noise doesn't inflate SDE
    win = max(15, min(201, (len(finite) // 25) | 1))
    baseline = median_filter(finite, size=win, mode="nearest")
    resid = finite - baseline
    med = float(np.median(resid))
    mad = float(np.median(np.abs(resid - med)))
    std = max(1.4826 * mad, float(np.std(resid)) * 0.5, 1e-9)
    return float((float(np.max(resid)) - med) / std)


def _run_bls_two_pass(
    t_bin: np.ndarray,
    f_bin: np.ndarray,
    e_bin: np.ndarray,
    cfg: SearchConfig,
    *,
    include_pgram: bool = False,
) -> dict[str, float | Any] | None:
    """Global BLS screen followed by fine local frequency zoom around top peaks."""
    span = float(t_bin[-1] - t_bin[0])
    if span <= 1.0 or len(t_bin) < cfg.min_points:
        return None

    p_min = max(0.3, float(cfg.period_min_days))
    # For single sector (~27d), cap at ~span/2; for multi-sector, allow up to cfg.period_max_days
    p_max = min(float(cfg.period_max_days), span / 2.0)
    if p_max <= p_min * 1.05:
        return None

    durations = np.array([d for d in cfg.durations_days if d < 0.25 * p_min], dtype=np.float64)
    if len(durations) == 0:
        durations = np.array([0.04, 0.06, 0.08], dtype=np.float64)

    bls = BoxLeastSquares(t_bin, f_bin, e_bin)

    # Smart frequency grid: uniform in frequency, capped cleanly so multi-year spans stay fast
    f_min = 1.0 / p_max
    f_max = 1.0 / p_min
    d_min = float(np.min(durations))
    # Cap effective span used for initial grid spacing to 45d (fine zoom recovers multi-year coherence)
    df_coarse = d_min / (2.0 * min(span, 45.0))
    n_coarse = int(np.clip(np.ceil((f_max - f_min) / df_coarse), 2000, cfg.n_periods))
    freqs = np.linspace(f_min, f_max, n_coarse)
    periods = 1.0 / freqs[::-1]

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = bls.power(periods, durations, objective="snr")

    power = np.asarray(res.power, dtype=np.float64)
    if not np.any(np.isfinite(power)):
        return None

    sde = _compute_sde(power)

    pgram_p: list[float] | None = None
    pgram_w: list[float] | None = None
    if include_pgram and len(periods) > 0:
        n_p = len(periods)
        step = max(1, n_p // 160)
        idx_list = list(range(0, n_p, step))
        imax_all = int(np.nanargmax(np.nan_to_num(power, nan=-np.inf)))
        if imax_all not in idx_list:
            idx_list.append(imax_all)
            idx_list.sort()
        pgram_p = [round(float(periods[i]), 4) for i in idx_list]
        pgram_w = [round(float(power[i]), 3) if np.isfinite(power[i]) else 0.0 for i in idx_list]

    # Fine zoom around top 3 well-separated peaks to lock phase across multi-year baselines
    order = np.argsort(np.nan_to_num(power, nan=-np.inf))[::-1]
    peak_periods: list[float] = []
    for idx in order:
        cand_p = float(periods[idx])
        if all(abs(cand_p - p) / p > 0.015 for p in peak_periods):
            peak_periods.append(cand_p)
            if len(peak_periods) >= 3:
                break

    best_power = -np.inf
    best = None
    for p_peak in peak_periods:
        half_df = max(3.0 / max(span, 27.0), 0.004 / p_peak)
        f0 = 1.0 / p_peak
        lo_f = max(f_min, f0 - half_df)
        hi_f = min(f_max, f0 + half_df)
        df_fine = d_min / (6.0 * max(span, 27.0))
        n_fine = int(np.clip(np.ceil((hi_f - lo_f) / df_fine), 150, 1500))
        zoom_periods = 1.0 / np.linspace(lo_f, hi_f, n_fine)[::-1]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            z = bls.power(zoom_periods, durations, objective="snr")
        zp = np.asarray(z.power, dtype=np.float64)
        if not np.any(np.isfinite(zp)):
            continue
        imax = int(np.nanargmax(zp))
        if float(zp[imax]) > best_power:
            best_power = float(zp[imax])
            best = {
                "period": float(z.period[imax]),
                "t0": float(z.transit_time[imax]),
                "duration": float(z.duration[imax]),
                "depth": float(z.depth[imax]),
                "snr_bls": float(zp[imax]),
                "sde": sde,
                "pgram_p": pgram_p,
                "pgram_w": pgram_w,
            }

    return best


def _run_tls_refinement(
    t: np.ndarray,
    f: np.ndarray,
    e: np.ndarray,
    *,
    period_guess: float,
    stellar_rad: float | None = None,
    stellar_mass: float | None = None,
) -> dict[str, float | None]:
    """Run focused Transit Least Squares refinement around a BLS candidate period."""
    try:
        from transitleastsquares import transitleastsquares
    except ImportError:
        return {}

    span = float(t[-1] - t[0])
    p_min = max(0.25, period_guess * 0.94)
    p_max = min(span / 2.0, period_guess * 1.06)
    if p_max <= p_min * 1.005:
        return {}

    r_star = float(stellar_rad) if stellar_rad and 0.08 <= stellar_rad <= 5.0 else 0.5
    m_star = float(stellar_mass) if stellar_mass and 0.08 <= stellar_mass <= 5.0 else 0.5

    # Bin to 5 minutes if very large (> 60k points) so TLS stays snappy (~1-3s)
    if len(t) > 60_000:
        t_use, f_use, e_use = bin_lightcurve(t, f, e, bin_minutes=5.0)
    else:
        t_use, f_use, e_use = t, f, e

    with warnings.catch_warnings(), contextlib.redirect_stdout(io.StringIO()):
        warnings.simplefilter("ignore")
        model = transitleastsquares(t_use, f_use, e_use, verbose=False)
        res = model.power(
            period_min=p_min,
            period_max=p_max,
            R_star=r_star,
            M_star=m_star,
            n_transits_min=2,
            use_threads=1,
            show_progress_bar=False,
        )

    def _safe_float(val: Any) -> float | None:
        try:
            v = float(val)
            return v if np.isfinite(v) else None
        except (TypeError, ValueError):
            return None

    depth_raw = _safe_float(getattr(res, "depth", None))
    # TLS reports `depth` as relative bottom flux (e.g. 0.998 -> transit depth 0.002)
    tls_depth = (1.0 - depth_raw) if (depth_raw is not None and 0.0 < depth_raw <= 1.0) else depth_raw

    return {
        "tls_sde": _safe_float(getattr(res, "SDE", None)),
        "tls_period": _safe_float(getattr(res, "period", None)),
        "tls_t0": _safe_float(getattr(res, "T0", None)),
        "tls_duration": _safe_float(getattr(res, "duration", None)),
        "tls_depth": tls_depth,
        "tls_snr": _safe_float(getattr(res, "snr", None)),
        "tls_odd_even": _safe_float(getattr(res, "odd_even_mismatch", None)),
    }


def _build_live_preview(
    t_bin: np.ndarray,
    f_bin: np.ndarray,
    *,
    period: float,
    t0: float,
    duration: float,
    pgram_p: list[float] | None,
    pgram_w: list[float] | None,
) -> dict[str, Any]:
    """Tiny downsampled payload for real-time Mission Console visualization."""
    n = len(t_bin)
    step = max(1, n // 220)
    lc_t = [round(float(x), 4) for x in t_bin[::step]]
    lc_f = [round(float(x), 6) for x in f_bin[::step]]

    fold_h: list[float] = []
    fold_f: list[float] = []
    if period > 0 and duration > 0 and n > 0:
        phase_h = _phase_distance(t_bin, period, t0) * period * 24.0
        win_h = max(duration * 24.0 * 3.5, 4.0)
        sel = np.abs(phase_h) <= win_h
        if int(np.sum(sel)) >= 8:
            ph = phase_h[sel]
            pf = f_bin[sel]
            order = np.argsort(ph)
            ph, pf = ph[order], pf[order]
            f_step = max(1, len(ph) // 160)
            fold_h = [round(float(x), 3) for x in ph[::f_step]]
            fold_f = [round(float(x), 6) for x in pf[::f_step]]

    return {
        "lc_t": lc_t,
        "lc_f": lc_f,
        "pgram_p": pgram_p or [],
        "pgram_w": pgram_w or [],
        "fold_h": fold_h,
        "fold_f": fold_f,
    }


def search_records(
    tic: int,
    records: list[LightCurveRecord],
    search_cfg: SearchConfig,
    *,
    stellar_rad: float | None = None,
    stellar_mass: float | None = None,
    prefer_product: str = "spoc",
    include_preview: bool = False,
) -> DetectionCandidate:
    """Run full multi-sector detrend -> BLS -> diagnostics -> TLS search on loaded records."""
    # Deduplicate overlapping sectors (prefer 2-min SPOC, fill missing sectors with QLP)
    by_sector: dict[int, LightCurveRecord] = {}
    pref = prefer_product.strip().lower()
    for rec in records:
        existing = by_sector.get(rec.sector)
        if existing is None or (rec.product == pref and existing.product != pref):
            by_sector[rec.sector] = rec

    chosen = sorted(by_sector.values(), key=lambda r: (r.sector, r.time_min or 0.0))
    sectors_used: list[int] = []
    products_used: set[str] = set()
    crowdsaps: list[float] = []

    t_parts: list[np.ndarray] = []
    f_parts: list[np.ndarray] = []
    e_parts: list[np.ndarray] = []
    c1_parts: list[np.ndarray] = []
    c2_parts: list[np.ndarray] = []
    have_centroids = True

    for rec in chosen:
        mask = np.isfinite(rec.time) & np.isfinite(rec.flux) & (rec.flux > 0) & (rec.quality == 0)
        if int(np.sum(mask)) < 30:
            continue
        ts = rec.time[mask]
        fs = rec.flux[mask]
        es = rec.flux_err[mask]

        td, fd, ed, keep_idx = detrend_sector(
            ts,
            fs,
            es,
            window_days=search_cfg.detrend_window_days,
            sigma_upper=search_cfg.outlier_sigma_upper,
            sigma_lower=search_cfg.outlier_sigma_lower,
        )
        if len(td) < 20:
            continue
        t_parts.append(td)
        f_parts.append(fd)
        e_parts.append(ed)
        sectors_used.append(rec.sector)
        products_used.add(rec.product)
        if rec.meta.get("crowdsap") is not None:
            crowdsaps.append(float(rec.meta["crowdsap"]))

        if rec.centr1 is not None and rec.centr2 is not None:
            c1_parts.append(rec.centr1[mask][keep_idx].astype(np.float64))
            c2_parts.append(rec.centr2[mask][keep_idx].astype(np.float64))
        else:
            have_centroids = False

    if not t_parts:
        return DetectionCandidate(
            tic=tic, sectors=[], product="none", period=0.0, t0=0.0, duration=0.0,
            depth=0.0, depth_err=0.0, snr=0.0, sde=0.0, n_transits=0,
            odd_even_sigma=0.0, secondary_sigma=0.0, v_shape_ratio=1.0,
            n_points=0, baseline_days=0.0, passed=False, error="no_valid_points",
        )

    t_all = np.concatenate(t_parts)
    f_all = np.concatenate(f_parts)
    e_all = np.concatenate(e_parts)
    order = np.argsort(t_all, kind="mergesort")
    t_all, f_all, e_all = t_all[order], f_all[order], e_all[order]

    c1_all = np.concatenate(c1_parts)[order] if (have_centroids and c1_parts) else None
    c2_all = np.concatenate(c2_parts)[order] if (have_centroids and c2_parts) else None

    prod_label = next(iter(products_used)) if len(products_used) == 1 else "mixed"
    baseline = float(t_all[-1] - t_all[0]) if len(t_all) > 1 else 0.0
    crowdsap_med = float(np.median(crowdsaps)) if crowdsaps else None

    t_bin, f_bin, e_bin = bin_lightcurve(t_all, f_all, e_all, bin_minutes=search_cfg.bin_minutes)
    bls_hit = _run_bls_two_pass(t_bin, f_bin, e_bin, search_cfg, include_pgram=include_preview)
    if bls_hit is None:
        return DetectionCandidate(
            tic=tic, sectors=sectors_used, product=prod_label, period=0.0, t0=0.0, duration=0.0,
            depth=0.0, depth_err=0.0, snr=0.0, sde=0.0, n_transits=0,
            odd_even_sigma=0.0, secondary_sigma=0.0, v_shape_ratio=1.0,
            n_points=len(t_all), baseline_days=baseline, crowdsap=crowdsap_med,
            passed=False, error="insufficient_data",
        )

    # Measure exact transit diagnostics on full unbinned detrended light curve
    diag = compute_transit_diagnostics(
        t_all,
        f_all,
        e_all,
        period=bls_hit["period"],
        t0=bls_hit["t0"],
        duration=bls_hit["duration"],
    )

    passed = (
        bls_hit["sde"] >= search_cfg.sde_min
        and diag["snr"] >= search_cfg.snr_min
        and diag["n_transits"] >= search_cfg.min_transits
        and 0.0 < diag["depth"] <= search_cfg.max_depth
        and (bls_hit["duration"] / bls_hit["period"]) <= search_cfg.max_duration_fraction
    )

    c_shift, c_sigma = (None, None)
    tls_info: dict[str, float | None] = {}
    if passed:
        c_shift, c_sigma = compute_centroid_shift(
            t_all,
            c1_all,
            c2_all,
            period=bls_hit["period"],
            t0=bls_hit["t0"],
            duration=bls_hit["duration"],
        )
        if search_cfg.enable_tls:
            tls_info = _run_tls_refinement(
                t_all,
                f_all,
                e_all,
                period_guess=bls_hit["period"],
                stellar_rad=stellar_rad,
                stellar_mass=stellar_mass,
            )

    preview = (
        _build_live_preview(
            t_bin,
            f_bin,
            period=bls_hit["period"],
            t0=bls_hit["t0"],
            duration=bls_hit["duration"],
            pgram_p=bls_hit.get("pgram_p"),
            pgram_w=bls_hit.get("pgram_w"),
        )
        if include_preview
        else None
    )

    return DetectionCandidate(
        tic=tic,
        sectors=sectors_used,
        product=prod_label,
        period=bls_hit["period"],
        t0=bls_hit["t0"],
        duration=bls_hit["duration"],
        depth=float(diag["depth"]),
        depth_err=float(diag["depth_err"]),
        snr=float(diag["snr"]),
        sde=float(bls_hit["sde"]),
        n_transits=int(diag["n_transits"]),
        odd_even_sigma=float(diag["odd_even_sigma"]),
        secondary_sigma=float(diag["secondary_sigma"]),
        v_shape_ratio=float(diag["v_shape_ratio"]),
        n_points=len(t_all),
        baseline_days=round(baseline, 2),
        tls_sde=tls_info.get("tls_sde"),
        tls_period=tls_info.get("tls_period"),
        tls_t0=tls_info.get("tls_t0"),
        tls_duration=tls_info.get("tls_duration"),
        tls_depth=tls_info.get("tls_depth"),
        tls_snr=tls_info.get("tls_snr"),
        tls_odd_even=tls_info.get("tls_odd_even"),
        centroid_shift_px=c_shift,
        centroid_sigma=c_sigma,
        crowdsap=crowdsap_med,
        passed=passed,
        preview=preview,
    )


def _worker_search_tic(
    task: tuple[int, list[str], SearchConfig, float | None, float | None, str, bool]
) -> DetectionCandidate:
    """Spawn-safe top-level worker function for ProcessPoolExecutor on Windows."""
    tic, paths, search_cfg, rad, mass, prefer, include_preview = task
    try:
        records = [load_lightcurve(Path(p)) for p in paths]
        return search_records(
            tic,
            records,
            search_cfg,
            stellar_rad=rad,
            stellar_mass=mass,
            prefer_product=prefer,
            include_preview=include_preview,
        )
    except Exception as exc:
        return DetectionCandidate(
            tic=tic, sectors=[], product="error", period=0.0, t0=0.0, duration=0.0,
            depth=0.0, depth_err=0.0, snr=0.0, sde=0.0, n_transits=0,
            odd_even_sigma=0.0, secondary_sigma=0.0, v_shape_ratio=1.0,
            n_points=0, baseline_days=0.0, passed=False,
            error=f"{type(exc).__name__}: {exc}"[:300],
        )


def run_search(
    cfg: Config,
    db: Database,
    *,
    tics: list[int] | None = None,
    cohort: str | None = None,
    limit: int | None = None,
    procs: int | None = None,
    run_name: str | None = None,
    prefer_product: str = "spoc",
    include_preview: bool = False,
    stop_check: Callable[[], bool] | None = None,
    on_result: Callable[[DetectionCandidate, int, int], None] | None = None,
) -> SearchSummary:
    """Run multi-sector BLS -> TLS search across archived targets and persist hits in SQLite."""
    t0 = time.perf_counter()
    if tics is None:
        tics = db.list_archived_tics(cohort=cohort, limit=limit)
    elif limit is not None:
        tics = tics[:limit]

    target_meta = db.get_targets_map(tics)
    tasks: list[tuple[int, list[str], SearchConfig, float | None, float | None, str, bool]] = []
    skipped = 0

    for tic in tics:
        rows = db.list_lightcurves_for_tic(tic)
        paths = [str(cfg.lightcurves_dir / r["rel_path"]) for r in rows if r.get("rel_path")]
        paths = [p for p in paths if Path(p).is_file()]
        if not paths:
            skipped += 1
            continue
        meta = target_meta.get(tic, {})
        tasks.append(
            (
                tic,
                paths,
                cfg.search,
                meta.get("rad"),
                meta.get("mass"),
                prefer_product,
                include_preview,
            )
        )

    n_procs = procs if procs is not None else cfg.search.procs
    if n_procs <= 0:
        n_procs = max(1, min((os.cpu_count() or 4) - 2, 16))
    n_procs = min(n_procs, max(1, len(tasks)))

    params = asdict(cfg.search)
    params["cohort"] = cohort
    params["prefer_product"] = prefer_product
    run_id = db.create_search_run(
        name=run_name or f"search-{cohort or 'all'}",
        pipeline_version=__version__,
        params=params,
        targets_total=len(tasks),
    )

    searched = 0
    found = 0
    errors = 0
    cancelled = False

    def _handle(cand: DetectionCandidate) -> None:
        nonlocal searched, found, errors
        searched += 1
        if cand.error and cand.error not in ("no_valid_points", "insufficient_data"):
            errors += 1
        if cand.passed:
            found += 1
            db.insert_detection(run_id=run_id, cand=cand)
        if on_result is not None:
            on_result(cand, searched, len(tasks))

    if len(tasks) <= 1 or n_procs == 1:
        for task in tasks:
            if stop_check is not None and stop_check():
                cancelled = True
                break
            _handle(_worker_search_tic(task))
    else:
        with ProcessPoolExecutor(max_workers=n_procs) as pool:
            futures = [pool.submit(_worker_search_tic, task) for task in tasks]
            for fut in as_completed(futures):
                if stop_check is not None and stop_check():
                    cancelled = True
                    for pending in futures:
                        pending.cancel()
                    break
                _handle(fut.result())

    db.finish_search_run(run_id, status="stopped" if cancelled else "completed", targets_done=searched)
    return SearchSummary(
        run_id=run_id,
        targets_total=len(tasks),
        targets_searched=searched,
        targets_skipped=skipped,
        candidates_found=found,
        errors=errors,
        elapsed_s=time.perf_counter() - t0,
    )
