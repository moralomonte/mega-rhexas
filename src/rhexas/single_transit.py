"""Single- and duo-transit long-period exoplanet hunter.

TESS sectors span ~27 days, so planets with orbital periods > 13.5 days often
produce only 1 or 2 transits per sector and are missed by standard BLS
(n_transits >= 3). This module scans archived multi-sector light curves with a
multi-duration matched-filter boxcar, rejects thruster ramps and asymmetric
glitches, matches recurring dips across sectors (duo-transits), and eliminates
period aliases that collide with observed out-of-transit TESS data.
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np

from . import __version__
from .archive import LightCurveRecord, load_lightcurve
from .config import Config, SearchConfig, SingleTransitConfig
from .db import Database
from .search import DetectionCandidate, _split_segments, detrend_sector


@dataclass
class DipEvent:
    t0: float
    duration: float
    depth: float
    depth_err: float
    snr: float
    sector: int
    n_in_points: int
    symmetry_ratio: float
    v_shape_ratio: float


@dataclass
class SingleTransitResult:
    tic: int
    sectors: list[int]
    kind: str  # "none", "single_transit", "duo_transit"
    dips: list[DipEvent] = field(default_factory=list)
    allowed_periods: list[float] = field(default_factory=list)
    best_period: float = 0.0
    baseline_days: float = 0.0
    n_points: int = 0
    crowdsap: float | None = None
    passed: bool = False
    error: str | None = None


@dataclass
class SingleTransitSummary:
    run_id: int
    targets_total: int
    targets_searched: int
    targets_skipped: int
    single_found: int
    duo_found: int
    errors: int
    elapsed_s: float


def _scan_segment_for_dips(
    t: np.ndarray,
    f: np.ndarray,
    e: np.ndarray,
    sector: int,
    cfg: SingleTransitConfig,
) -> list[DipEvent]:
    """Matched-filter boxcar scan across one continuous orbit segment."""
    if len(t) < 40:
        return []
    span = float(t[-1] - t[0])
    if span < 2.0 * cfg.edge_buffer_days + 0.5:
        return []

    # Empirical segment scatter (robust against active M-dwarf red noise)
    seg_med = float(np.median(f))
    seg_mad = float(np.median(np.abs(f - seg_med)))
    seg_sigma = max(1.4826 * seg_mad, float(np.median(e)), 1e-5)

    # Candidate centers safely inside segment edges (avoids momentum-dump ramps)
    t_lo = float(t[0]) + cfg.edge_buffer_days
    t_hi = float(t[-1]) - cfg.edge_buffer_days
    if t_hi <= t_lo:
        return []

    step_days = 0.015  # ~21 min evaluation grid
    centers = np.arange(t_lo, t_hi, step_days, dtype=np.float64)
    if len(centers) == 0:
        return []

    best_snr = np.zeros(len(centers), dtype=np.float64)
    best_dur = np.zeros(len(centers), dtype=np.float64)
    best_depth = np.zeros(len(centers), dtype=np.float64)
    best_npts = np.zeros(len(centers), dtype=np.int32)

    # Vectorized prefix sums for O(N) boxcar mean across all trial durations
    csum_f = np.concatenate(([0.0], np.cumsum(f - 1.0)))
    for dur in cfg.durations_days:
        half_d = 0.5 * dur
        left = np.searchsorted(t, centers - half_d, side="left")
        right = np.searchsorted(t, centers + half_d, side="right")
        cnt = right - left
        valid = cnt >= cfg.min_in_points
        if not np.any(valid):
            continue
        dip_mean = (csum_f[right[valid]] - csum_f[left[valid]]) / cnt[valid]
        depth = -dip_mean
        snr = depth / (seg_sigma / np.sqrt(cnt[valid]))
        better = snr > best_snr[valid]
        if np.any(better):
            idx_v = np.where(valid)[0][better]
            best_snr[idx_v] = snr[better]
            best_dur[idx_v] = dur
            best_depth[idx_v] = depth[better]
            best_npts[idx_v] = cnt[valid][better]

    # Greedy peak extraction with non-maximum suppression
    events: list[DipEvent] = []
    working = best_snr.copy()
    while True:
        imax = int(np.argmax(working))
        peak_snr = float(working[imax])
        if peak_snr < cfg.snr_min:
            break
        tc = float(centers[imax])
        dur = float(best_dur[imax])
        # Suppress neighborhood (+/- max(2*dur, 0.5d))
        suppress = np.abs(centers - tc) <= max(2.0 * dur, 0.5)
        working[suppress] = 0.0

        # Local red-noise & symmetry verification in +/- 1.5d window around dip
        half_d = 0.5 * dur
        in_m = np.abs(t - tc) <= half_d
        out_m = (np.abs(t - tc) > 1.8 * half_d) & (np.abs(t - tc) <= max(1.5, 6.0 * dur))
        n_in = int(np.sum(in_m))
        if n_in < cfg.min_in_points or int(np.sum(out_m)) < 15:
            continue

        # Require actual time coverage across the dip (prevents 1-point gap artifacts)
        t_in = t[in_m]
        if float(t_in[-1] - t_in[0]) < 0.45 * dur:
            continue

        out_med = float(np.median(f[out_m]))
        out_mad = float(np.median(np.abs(f[out_m] - out_med)))
        local_sig = max(1.4826 * out_mad, seg_sigma, 1e-5)

        depth = float(out_med - np.mean(f[in_m]))
        if not (cfg.depth_min <= depth <= cfg.depth_max):
            continue
        depth_err = float(local_sig / np.sqrt(n_in))
        local_snr = float(depth / depth_err) if depth_err > 0 else 0.0
        if local_snr < cfg.snr_min:
            continue

        # Left vs right half symmetry check (rejects step/ramp discontinuities)
        left_m = in_m & (t < tc)
        right_m = in_m & (t >= tc)
        if int(np.sum(left_m)) < 2 or int(np.sum(right_m)) < 2:
            continue
        d_left = float(out_med - np.mean(f[left_m]))
        d_right = float(out_med - np.mean(f[right_m]))
        if d_left <= 0 or d_right <= 0:
            continue
        sym = float(min(d_left, d_right) / max(d_left, d_right))
        if sym < cfg.min_symmetry:
            continue

        # V-vs-U shape ratio
        core_m = np.abs(t - tc) <= 0.4 * half_d
        if int(np.sum(core_m)) >= 2:
            v_ratio = float(np.clip((out_med - float(np.mean(f[core_m]))) / depth, 0.2, 3.0))
        else:
            v_ratio = 1.0

        events.append(
            DipEvent(
                t0=round(tc, 5),
                duration=round(dur, 4),
                depth=round(depth, 6),
                depth_err=round(depth_err, 6),
                snr=round(local_snr, 2),
                sector=int(sector),
                n_in_points=n_in,
                symmetry_ratio=round(sym, 3),
                v_shape_ratio=round(v_ratio, 3),
            )
        )

    events.sort(key=lambda d: d.t0)
    return events


def allowed_duo_periods(
    t_all: np.ndarray,
    t1: float,
    t2: float,
    duration: float,
    *,
    p_min: float = 10.0,
    max_aliases: int = 12,
) -> list[float]:
    """Compute candidate periods P_k = (t2 - t1) / k that do NOT collide with observed data.

    For each integer divisor k >= 1 where P_k >= p_min, checks every predicted intermediate
    transit epoch t1 + m*P_k (0 < m < k). If TESS was actively observing at that time
    (data points within +/- 0.4 * duration) without a dip, that alias P_k is ruled out!
    """
    dt = abs(t2 - t1)
    if dt < p_min:
        return []
    t_start = min(t1, t2)
    k_max = min(int(dt // p_min), 120)
    half_check = max(0.35 * duration, 0.03)
    allowed: list[float] = []

    for k in range(1, k_max + 1):
        p = dt / k
        if p < p_min:
            break
        ruled_out = False
        for m in range(1, k):
            t_pred = t_start + m * p
            idx = int(np.searchsorted(t_all, t_pred))
            # Check if there are observations right across the predicted mid-transit
            lo = max(0, idx - 3)
            hi = min(len(t_all), idx + 3)
            nearby = t_all[lo:hi]
            if len(nearby) and int(np.sum(np.abs(nearby - t_pred) <= half_check)) >= 2:
                ruled_out = True
                break
        if not ruled_out:
            allowed.append(round(p, 5))
            if len(allowed) >= max_aliases:
                break
    return allowed


def search_single_transits(
    tic: int,
    records: list[LightCurveRecord],
    st_cfg: SingleTransitConfig,
    search_cfg: SearchConfig,
    *,
    prefer_product: str = "spoc",
) -> SingleTransitResult:
    """Scan all archived sectors of a star for clean long-period single or duo transits."""
    by_sector: dict[int, LightCurveRecord] = {}
    pref = prefer_product.strip().lower()
    for rec in records:
        existing = by_sector.get(rec.sector)
        if existing is None or (rec.product == pref and existing.product != pref):
            by_sector[rec.sector] = rec

    chosen = sorted(by_sector.values(), key=lambda r: (r.sector, r.time_min or 0.0))
    all_t: list[np.ndarray] = []
    all_dips: list[DipEvent] = []
    sectors_used: list[int] = []
    crowdsaps: list[float] = []

    for rec in chosen:
        mask = np.isfinite(rec.time) & np.isfinite(rec.flux) & (rec.flux > 0) & (rec.quality == 0)
        if int(np.sum(mask)) < 40:
            continue
        # Use a wider detrending window (1.5d) so long-duration (6-10h) long-period transits stay intact!
        td, fd, ed, _ = detrend_sector(
            rec.time[mask],
            rec.flux[mask],
            rec.flux_err[mask],
            window_days=max(1.5, search_cfg.detrend_window_days * 2.0),
            sigma_upper=search_cfg.outlier_sigma_upper,
            sigma_lower=search_cfg.outlier_sigma_lower,
        )
        if len(td) < 40:
            continue
        all_t.append(td)
        sectors_used.append(rec.sector)
        if rec.meta.get("crowdsap") is not None:
            crowdsaps.append(float(rec.meta["crowdsap"]))

        for sl in _split_segments(td, gap_days=0.35):
            seg_dips = _scan_segment_for_dips(td[sl], fd[sl], ed[sl], rec.sector, st_cfg)
            all_dips.extend(seg_dips)

    if not all_t:
        return SingleTransitResult(tic=tic, sectors=[], kind="none", error="no_valid_points")

    t_cat = np.sort(np.concatenate(all_t))
    baseline = float(t_cat[-1] - t_cat[0]) if len(t_cat) > 1 else 0.0
    crowdsap_med = float(np.median(crowdsaps)) if crowdsaps else None

    # Ignore short-period periodic stars that produce >= 4 dips (standard BLS handles those!)
    if len(all_dips) == 0 or len(all_dips) > st_cfg.max_dips_per_star:
        return SingleTransitResult(
            tic=tic,
            sectors=sectors_used,
            kind="none",
            dips=all_dips[:4],
            baseline_days=round(baseline, 2),
            n_points=len(t_cat),
            crowdsap=crowdsap_med,
            passed=False,
        )

    # Check for a depth- & duration-consistent duo-transit pair separated by >= p_min
    best_pair: tuple[DipEvent, DipEvent, list[float]] | None = None
    if len(all_dips) >= 2:
        for i in range(len(all_dips)):
            for j in range(i + 1, len(all_dips)):
                d1, d2 = all_dips[i], all_dips[j]
                dt = d2.t0 - d1.t0
                if dt < st_cfg.min_duo_period_days:
                    continue
                depth_rel = abs(d1.depth - d2.depth) / max(d1.depth, d2.depth)
                dur_rel = abs(d1.duration - d2.duration) / max(d1.duration, d2.duration)
                if depth_rel <= 0.35 and dur_rel <= 0.5:
                    aliases = allowed_duo_periods(
                        t_cat, d1.t0, d2.t0, 0.5 * (d1.duration + d2.duration),
                        p_min=st_cfg.min_duo_period_days,
                    )
                    if aliases:
                        if best_pair is None or (d1.snr + d2.snr) > (best_pair[0].snr + best_pair[1].snr):
                            best_pair = (d1, d2, aliases)

    if best_pair is not None:
        d1, d2, aliases = best_pair
        return SingleTransitResult(
            tic=tic,
            sectors=sectors_used,
            kind="duo_transit",
            dips=[d1, d2],
            allowed_periods=aliases,
            best_period=aliases[0],
            baseline_days=round(baseline, 2),
            n_points=len(t_cat),
            crowdsap=crowdsap_med,
            passed=True,
        )

    # Otherwise keep strongest clean isolated single-transit event
    best_dip = max(all_dips, key=lambda d: d.snr)
    return SingleTransitResult(
        tic=tic,
        sectors=sectors_used,
        kind="single_transit",
        dips=[best_dip],
        allowed_periods=[],
        best_period=0.0,
        baseline_days=round(baseline, 2),
        n_points=len(t_cat),
        crowdsap=crowdsap_med,
        passed=True,
    )


def _worker_single_transit(
    task: tuple[int, list[str], SingleTransitConfig, SearchConfig, str]
) -> SingleTransitResult:
    tic, paths, st_cfg, s_cfg, prefer = task
    try:
        records = [load_lightcurve(Path(p)) for p in paths]
        return search_single_transits(tic, records, st_cfg, s_cfg, prefer_product=prefer)
    except Exception as exc:
        return SingleTransitResult(
            tic=tic, sectors=[], kind="none", passed=False,
            error=f"{type(exc).__name__}: {exc}"[:300],
        )


def _to_detection_candidate(res: SingleTransitResult) -> DetectionCandidate:
    d0 = res.dips[0]
    depth = float(np.mean([d.depth for d in res.dips]))
    depth_err = float(np.mean([d.depth_err for d in res.dips]))
    dur = float(np.mean([d.duration for d in res.dips]))
    snr = float(np.sqrt(sum(d.snr ** 2 for d in res.dips)))
    v_shape = float(np.mean([d.v_shape_ratio for d in res.dips]))
    return DetectionCandidate(
        tic=res.tic,
        sectors=res.sectors,
        product=res.kind,  # "single_transit" or "duo_transit"
        period=res.best_period,
        t0=d0.t0,
        duration=dur,
        depth=depth,
        depth_err=depth_err,
        snr=round(snr, 2),
        sde=round(snr, 2),  # For single/duo events, local matched-filter SNR serves as significance
        n_transits=len(res.dips),
        odd_even_sigma=0.0,
        secondary_sigma=0.0,
        v_shape_ratio=round(v_shape, 3),
        n_points=res.n_points,
        baseline_days=res.baseline_days,
        crowdsap=res.crowdsap,
        passed=True,
    )


def run_single_transit_search(
    cfg: Config,
    db: Database,
    *,
    tics: list[int] | None = None,
    cohort: str | None = None,
    limit: int | None = None,
    procs: int | None = None,
    prefer_product: str = "spoc",
    stop_check: Callable[[], bool] | None = None,
    on_result: Callable[[SingleTransitResult, int, int], None] | None = None,
) -> SingleTransitSummary:
    """Run the long-period single/duo-transit hunter across archived targets and save hits."""
    t0 = time.perf_counter()
    if tics is None:
        tics = db.list_archived_tics(cohort=cohort, limit=limit)
    elif limit is not None:
        tics = tics[:limit]

    tasks: list[tuple[int, list[str], SingleTransitConfig, SearchConfig, str]] = []
    skipped = 0
    for tic in tics:
        rows = db.list_lightcurves_for_tic(tic)
        paths = [str(cfg.lightcurves_dir / r["rel_path"]) for r in rows if r.get("rel_path")]
        paths = [p for p in paths if Path(p).is_file()]
        if not paths:
            skipped += 1
            continue
        tasks.append((tic, paths, cfg.single_transit, cfg.search, prefer_product))

    n_procs = procs if procs is not None else cfg.search.procs
    if n_procs <= 0:
        n_procs = max(1, min((os.cpu_count() or 4) - 2, 16))
    n_procs = min(n_procs, max(1, len(tasks)))

    params = asdict(cfg.single_transit)
    params["cohort"] = cohort
    params["mode"] = "single_transit"
    run_id = db.create_search_run(
        name=f"single-transit-{cohort or 'all'}",
        pipeline_version=__version__,
        params=params,
        targets_total=len(tasks),
    )

    searched = 0
    single_n = 0
    duo_n = 0
    errors = 0
    cancelled = False

    def _handle(res: SingleTransitResult) -> None:
        nonlocal searched, single_n, duo_n, errors
        searched += 1
        if res.error and res.error != "no_valid_points":
            errors += 1
        if res.passed and res.dips:
            if res.kind == "duo_transit":
                duo_n += 1
            else:
                single_n += 1
            cand = _to_detection_candidate(res)
            det_id = db.insert_detection(run_id=run_id, cand=cand)
            # Attach single/duo dip metadata + allowed period aliases into vet_json
            det = db.get_detection(det_id)
            extra = json.loads(det["vet_json"]) if det and det.get("vet_json") else {}
            extra["single_transit"] = {
                "kind": res.kind,
                "dips": [asdict(d) for d in res.dips],
                "allowed_periods": res.allowed_periods,
            }
            db.update_detection_vetting(
                detection_id=det_id,
                vet_status="pending",
                vet_json=json.dumps(extra, sort_keys=True),
            )
        if on_result is not None:
            on_result(res, searched, len(tasks))

    if len(tasks) <= 1 or n_procs == 1:
        for task in tasks:
            if stop_check is not None and stop_check():
                cancelled = True
                break
            _handle(_worker_single_transit(task))
    else:
        with ProcessPoolExecutor(max_workers=n_procs) as pool:
            futures = [pool.submit(_worker_single_transit, task) for task in tasks]
            for fut in as_completed(futures):
                if stop_check is not None and stop_check():
                    cancelled = True
                    for pending in futures:
                        pending.cancel()
                    break
                _handle(fut.result())

    db.finish_search_run(run_id, status="stopped" if cancelled else "completed", targets_done=searched)
    return SingleTransitSummary(
        run_id=run_id,
        targets_total=len(tasks),
        targets_searched=searched,
        targets_skipped=skipped,
        single_found=single_n,
        duo_found=duo_n,
        errors=errors,
        elapsed_s=time.perf_counter() - t0,
    )
