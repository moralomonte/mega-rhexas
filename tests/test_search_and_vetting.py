"""Phase 2 tests: multi-sector injection/recovery, BLS+TLS, catalogs, and vetting."""
from __future__ import annotations

from pathlib import Path

import numpy as np

from rhexas.archive import LightCurveRecord, save_lightcurve
from rhexas.catalogs import CatalogIndex
from rhexas.config import ArchiveConfig, Config, SearchConfig, VetConfig
from rhexas.db import Database, TargetRow
from rhexas.search import compute_centroid_shift, run_search, search_records
from rhexas.vetting import analyze_gaia_field, compute_planet_radius, evaluate_detection, run_vetting


def _make_synthetic_sector(
    *,
    tic: int,
    sector: int,
    t_start: float,
    period: float,
    t0: float,
    duration: float,
    depth: float,
    secondary_depth: float = 0.0,
    odd_depth_scale: float = 1.0,
    centroid_shift_px: float = 0.0,
    cadence_s: float = 120.0,
    seed: int = 1,
) -> LightCurveRecord:
    rng = np.random.default_rng(seed)
    dt = cadence_s / 86400.0
    # Two 12.5-day orbits with a 1.2-day downlink gap in the middle
    t1 = t_start + np.arange(0, 12.5, dt, dtype=np.float64)
    t2 = t_start + 13.7 + np.arange(0, 12.5, dt, dtype=np.float64)
    t = np.concatenate([t1, t2])
    n = len(t)

    # Realistic M-dwarf rotational spot modulation (0.4% amplitude, 6.2d rotation period)
    rot = 1.0 + 0.004 * np.sin(2.0 * np.pi * t / 6.2 + 0.4) + 0.0015 * np.cos(4.0 * np.pi * t / 6.2)
    noise = rng.normal(0.0, 0.00045, size=n)
    flux = (rot + noise).astype(np.float64)

    # Inject primary transits (smooth U-shaped box with soft ingress/egress)
    phase = ((t - t0 + 0.5 * period) % period) / period - 0.5
    half_dur_p = 0.5 * duration / period
    epochs = np.floor((t - t0 + 0.5 * period) / period).astype(np.int64)
    in_tr = np.abs(phase) <= half_dur_p
    for is_odd in (False, True):
        m = in_tr & ((epochs & 1) == (1 if is_odd else 0))
        d = depth * (odd_depth_scale if is_odd else 1.0)
        flux[m] -= d

    # Optional secondary eclipse at phase 0.5
    if secondary_depth > 0:
        in_sec = np.abs(np.abs(phase) - 0.5) <= half_dur_p
        flux[in_sec] -= secondary_depth

    # Inject a couple positive flares to verify outlier resilience
    flux[50] += 0.03
    flux[250] += 0.02

    c1 = rng.normal(500.0, 0.008, size=n)
    c2 = rng.normal(300.0, 0.008, size=n)
    if centroid_shift_px != 0.0:
        c1[in_tr] += centroid_shift_px

    return LightCurveRecord(
        tic=tic,
        sector=sector,
        product="spoc",
        time=t,
        flux=(flux * 10000.0).astype(np.float32),
        flux_err=np.full(n, 4.5, dtype=np.float32),
        sap_flux=(flux * 10000.0).astype(np.float32),
        quality=np.zeros(n, dtype=np.int32),
        centr1=c1.astype(np.float32),
        centr2=c2.astype(np.float32),
        flux_sml=None,
        flux_lag=None,
        aperture_mask=None,
        meta={"tic": tic, "sector": sector, "product": "spoc", "cadence_s": cadence_s, "crowdsap": 0.96},
    )


def test_multisector_planet_injection_recovery_bls_and_tls() -> None:
    """Inject a 2500 ppm planet across two sectors separated by 350 days and recover it cleanly."""
    true_p = 4.3210
    true_t0 = 1501.25
    rec1 = _make_synthetic_sector(
        tic=420001, sector=10, t_start=1500.0, period=true_p, t0=true_t0,
        duration=0.09, depth=0.0025, seed=11,
    )
    rec2 = _make_synthetic_sector(
        tic=420001, sector=24, t_start=1850.0, period=true_p, t0=true_t0,
        duration=0.09, depth=0.0025, seed=22,
    )

    scfg = SearchConfig(period_min_days=1.0, period_max_days=15.0, n_periods=8000, enable_tls=True)
    cand = search_records(420001, [rec1, rec2], scfg, stellar_rad=0.40, stellar_mass=0.40)

    assert cand.passed is True
    assert cand.sectors == [10, 24]
    assert abs(cand.period - true_p) < 0.003
    assert 0.0018 <= cand.depth <= 0.0032
    assert cand.snr > 12.0
    assert cand.sde > 7.0
    assert cand.n_transits >= 8
    assert cand.odd_even_sigma < 3.0
    assert abs(cand.secondary_sigma) < 3.0
    assert cand.tls_sde is not None and cand.tls_sde > 8.0
    assert cand.tls_period is not None and abs(cand.tls_period - true_p) < 0.003


def test_centroid_shift_and_eb_vetting_rejection() -> None:
    # 1. Centroid offset check catches blended background EB
    rec = _make_synthetic_sector(
        tic=420002, sector=10, t_start=1500.0, period=3.2, t0=1501.0,
        duration=0.08, depth=0.004, centroid_shift_px=0.12, seed=33,
    )
    shift, sigma = compute_centroid_shift(
        rec.time, rec.centr1, rec.centr2, period=3.2, t0=1501.0, duration=0.08
    )
    assert shift is not None and shift > 0.08
    assert sigma is not None and sigma > 10.0

    # 2. Vetting flags secondary eclipse + non-planetary radius + centroid shift as likely_fp
    cat = CatalogIndex()
    det = {
        "id": 1, "tic": 420002, "period": 3.2, "depth": 0.045, "snr": 25.0, "sde": 18.0,
        "odd_even_sigma": 4.5, "secondary_sigma": 6.2, "tls_sde": 15.0,
        "vet_json": '{"centroid_shift_px": 0.12, "centroid_sigma": 12.0, "crowdsap": 0.95}',
    }
    rep = evaluate_detection(det, target={"rad": 1.2, "ra": 10.0, "dec": -10.0}, catalogs=cat, vet_cfg=VetConfig())
    assert rep.verdict == "likely_fp"
    assert any("deep_eb_transit" in f for f in rep.hard_flags)
    assert any("odd_even_mismatch" in f for f in rep.hard_flags)
    assert any("secondary_eclipse" in f for f in rep.hard_flags)
    assert any("centroid_offset" in f for f in rep.hard_flags)


def test_catalog_crossmatch_and_gaia_blend_analysis() -> None:
    cat = CatalogIndex(
        confirmed={100: [{"name": "TOI-700 d", "period": 37.42}]},
        tois={
            200: [{"toi": "200.01", "disp": "PC", "period": 5.0}],
            300: [{"toi": "300.01", "disp": "FP", "period": 2.5}],
        },
        ctois={400: [{"ctoi": "400.01", "disp": "", "period": 8.0}]},
    )

    assert cat.match(100, 37.40).status == "known_confirmed"
    assert cat.match(100, 37.42 / 3.0).status == "known_confirmed"  # 1/3 harmonic
    # Non-harmonic period around a known host star (e.g. TOI-700 c at 16.05d) -> sibling planet!
    assert cat.match(100, 16.05).status == "new_in_known_system"
    assert cat.match(200, 10.0).status == "known_toi"  # 2x harmonic matches
    assert cat.match(300, 2.50).status == "known_fp"
    assert cat.match(400, 8.02).status == "known_ctoi"
    assert cat.match(999, 4.50).status == "NEW"

    # Implied planet radius sanity check: 0.4 R_sun star, 0.25% dip -> ~2.18 R_earth
    rp_re, rp_rj = compute_planet_radius(0.0025, 0.40)
    assert rp_re is not None and 2.0 < rp_re < 2.4
    assert rp_rj is not None and rp_rj < 0.25

    # Gaia nearby-star blend check
    gaia_rows = [
        {"source_id": "1", "ra": 10.0000, "dec": -20.0000, "phot_g_mean_mag": 11.0, "ruwe": 1.05},
        # Bright neighbor 15" away (dG = +2 -> flux ratio ~0.16, easily explains 0.2% dip)
        {"source_id": "2", "ra": 10.0044, "dec": -20.0000, "phot_g_mean_mag": 13.0, "ruwe": 1.0},
        # Very faint neighbor 20" away (dG = +9 -> flux ratio ~0.00025, cannot explain 0.2% dip)
        {"source_id": "3", "ra": 10.0000, "dec": -20.0055, "phot_g_mean_mag": 20.0, "ruwe": 1.0},
    ]
    ruwe, n_nb, contams = analyze_gaia_field(10.0, -20.0, 0.002, gaia_rows)
    assert ruwe == 1.05
    assert n_nb == 2
    assert len(contams) == 1
    assert contams[0].source_id == "2"


def test_end_to_end_run_search_and_vet_db(tmp_path: Path) -> None:
    cfg = Config(
        root=tmp_path,
        archive=ArchiveConfig(data_dir=tmp_path / "data"),
        search=SearchConfig(procs=1, period_min_days=1.0, period_max_days=10.0, n_periods=5000, enable_tls=False),
    )
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    db.upsert_targets([TargetRow(tic=555001, ra=50.0, dec=-30.0, tmag=10.5, teff=3400.0, rad=0.38, mass=0.38, cohort="mdwarf")])

    rec = _make_synthetic_sector(
        tic=555001, sector=107, t_start=3500.0, period=3.50, t0=3501.2,
        duration=0.08, depth=0.003, seed=77,
    )
    dest, b_arch, sha = save_lightcurve(rec, cfg.lightcurves_dir)
    db.record_lightcurve(
        tic=555001, sector=107, product="spoc", status="ok",
        rel_path=dest.relative_to(cfg.lightcurves_dir).as_posix(),
        source="s3", cadence_s=120.0, n_points=rec.n_points,
        bytes_archive=b_arch, bytes_raw_fits=b_arch * 5, sha256=sha,
    )

    summary = run_search(cfg, db, cohort="mdwarf", procs=1)
    assert summary.targets_searched == 1
    assert summary.candidates_found == 1

    reports = run_vetting(cfg, db, run_id=summary.run_id, with_gaia=False, allow_network=False)
    assert len(reports) == 1
    assert reports[0].verdict == "candidate"
    assert reports[0].rp_earth is not None and 1.8 < reports[0].rp_earth < 2.6
