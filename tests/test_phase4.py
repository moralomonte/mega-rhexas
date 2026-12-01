"""Phase 4 tests: single/duo-transit hunter, TPF pixel difference imaging, and Bayesian FPP."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from rhexas.archive import LightCurveRecord, save_lightcurve
from rhexas.config import ArchiveConfig, Config, SearchConfig, SingleTransitConfig
from rhexas.db import Database, TargetRow
from rhexas.fpp import compute_bayesian_fpp, run_fpp_for_detection
from rhexas.single_transit import allowed_duo_periods, run_single_transit_search, search_single_transits
from rhexas.tpf_vet import compute_tpf_difference_image
from rhexas.web.app import create_app


def _make_single_dip_sector(
    *,
    tic: int,
    sector: int,
    t_start: float,
    dip_t0: float | None,
    dip_dur: float = 0.18,
    dip_depth: float = 0.0035,
    seed: int = 1,
) -> LightCurveRecord:
    rng = np.random.default_rng(seed)
    dt = 120.0 / 86400.0
    t1 = t_start + np.arange(0, 12.5, dt, dtype=np.float64)
    t2 = t_start + 13.7 + np.arange(0, 12.5, dt, dtype=np.float64)
    t = np.concatenate([t1, t2])
    n = len(t)
    flux = 1.0 + 0.002 * np.sin(2.0 * np.pi * t / 9.5) + rng.normal(0.0, 0.0004, size=n)
    if dip_t0 is not None:
        in_d = np.abs(t - dip_t0) <= 0.5 * dip_dur
        flux[in_d] -= dip_depth
    return LightCurveRecord(
        tic=tic, sector=sector, product="spoc",
        time=t,
        flux=(flux * 10000.0).astype(np.float32),
        flux_err=np.full(n, 4.0, dtype=np.float32),
        sap_flux=(flux * 10000.0).astype(np.float32),
        quality=np.zeros(n, dtype=np.int32),
        centr1=None, centr2=None, flux_sml=None, flux_lag=None, aperture_mask=None,
        meta={"tic": tic, "sector": sector, "product": "spoc", "cadence_s": 120.0, "crowdsap": 0.97},
    )


def test_single_and_duo_transit_recovery_and_alias_elimination() -> None:
    # Two matching dips 80.0 days apart (Sector 10: 1500..1526, Sector 25: 1575..1601)
    r1 = _make_single_dip_sector(tic=9001, sector=10, t_start=1500.0, dip_t0=1506.0, seed=1)
    r2 = _make_single_dip_sector(tic=9001, sector=25, t_start=1575.0, dip_t0=1586.0, seed=2)

    st_cfg = SingleTransitConfig()
    res_duo = search_single_transits(9001, [r1, r2], st_cfg, SearchConfig())
    assert res_duo.passed is True
    assert res_duo.kind == "duo_transit"
    assert len(res_duo.dips) == 2
    assert abs(res_duo.dips[0].t0 - 1506.0) < 0.03
    assert abs(res_duo.dips[1].t0 - 1586.0) < 0.03
    # 80.0d and 40.0d fall in the unobserved gap -> allowed!
    assert any(abs(p - 80.0) < 0.1 for p in res_duo.allowed_periods)
    assert any(abs(p - 40.0) < 0.1 for p in res_duo.allowed_periods)
    # 80 / 5 = 16.0d would predict a transit at 1522.0 inside Sector 10 -> MUST be eliminated!
    assert not any(abs(p - 16.0) < 0.2 for p in res_duo.allowed_periods)

    # Single-sector isolated transit
    res_single = search_single_transits(9001, [r1], st_cfg, SearchConfig())
    assert res_single.passed is True
    assert res_single.kind == "single_transit"
    assert len(res_single.dips) == 1
    assert abs(res_single.dips[0].t0 - 1506.0) < 0.03


def test_tpf_difference_image_on_target_vs_off_target_blend() -> None:
    rng = np.random.default_rng(7)
    n_frames = 300
    t = 2000.0 + np.arange(n_frames, dtype=np.float64) * 0.02
    period, t0, dur = 2.0, 2001.0, 0.12
    phase = ((t - t0 + 0.5 * period) % period) / period - 0.5
    in_tr = np.abs(phase) <= 0.5 * dur / period

    rr, cc = np.indices((11, 11), dtype=np.float64)
    psf_target = 1000.0 * np.exp(-0.5 * ((rr - 5.0) ** 2 + (cc - 5.0) ** 2) / 1.1 ** 2)
    psf_bg = 350.0 * np.exp(-0.5 * ((rr - 2.0) ** 2 + (cc - 8.0) ** 2) / 1.1 ** 2)
    ap = np.zeros((11, 11), dtype=np.int32)
    ap[4:7, 4:7] = 3

    # Case A: True planet dims target star at (5, 5)
    cube_on = np.broadcast_to(psf_target + psf_bg, (n_frames, 11, 11)).copy()
    cube_on += rng.normal(0.0, 1.5, size=cube_on.shape)
    cube_on[in_tr] -= 0.04 * psf_target[None, :, :]
    res_on = compute_tpf_difference_image(
        t, cube_on, np.zeros(n_frames, dtype=np.int32), ap,
        tic=101, sector=98, t0=t0, duration=dur, period=period,
    )
    assert res_on.verdict == "on_target"
    assert res_on.offset_px < 0.35
    assert res_on.peak_snr > 10.0

    # Case B: Background EB dims neighbor star at (2, 8)
    cube_off = np.broadcast_to(psf_target + psf_bg, (n_frames, 11, 11)).copy()
    cube_off += rng.normal(0.0, 1.5, size=cube_off.shape)
    cube_off[in_tr] -= 0.25 * psf_bg[None, :, :]
    res_off = compute_tpf_difference_image(
        t, cube_off, np.zeros(n_frames, dtype=np.int32), ap,
        tic=102, sector=98, t0=t0, duration=dur, period=period,
    )
    assert res_off.verdict == "off_target_blend"
    assert res_off.offset_px > 3.0
    assert res_off.offset_arcsec > 60.0


def test_bayesian_fpp_separates_planet_eb_and_neb() -> None:
    # 1. Clean sub-Neptune confirmed ON-TARGET by TPF + clean Gaia field
    det_planet = {
        "id": 1, "tic": 259377017, "depth": 0.0034, "period": 5.66,
        "odd_even_sigma": 0.3, "secondary_sigma": -0.5, "tls_sde": 60.0,
        "vet_json": json.dumps({
            "v_shape_ratio": 1.07, "crowdsap": 0.99,
            "vetting": {"rp_earth": 2.41, "rp_jup": 0.215, "gaia_ruwe": 0.99, "gaia_neighbors_42arcsec": 3, "blend_contaminants": []},
            "tpf": {"verdict": "on_target", "offset_px": 0.14, "offset_arcsec": 2.9, "peak_snr": 22.0},
        }),
    }
    rep_p = compute_bayesian_fpp(det_planet)
    assert rep_p.fpp < 0.015
    assert rep_p.nfpp < 0.005
    assert rep_p.disposition == "validated_planet_like"

    # 2. Off-target TPF blend + bright nearby Gaia neighbor -> high NFPP
    det_neb = {
        "id": 2, "tic": 999002, "depth": 0.004, "period": 3.1,
        "odd_even_sigma": 0.8, "secondary_sigma": 0.4, "tls_sde": 10.0,
        "vet_json": json.dumps({
            "v_shape_ratio": 1.35, "crowdsap": 0.65,
            "vetting": {
                "rp_earth": 3.5, "rp_jup": 0.31, "gaia_ruwe": 1.1, "gaia_neighbors_42arcsec": 4,
                "blend_contaminants": [{"source_id": "1", "sep_arcsec": 18.0, "g_mag": 12.0, "delta_mag": 1.0, "max_blend_depth": 0.28, "can_explain_dip": True}],
            },
            "tpf": {"verdict": "off_target_blend", "offset_px": 2.4, "offset_arcsec": 50.4, "peak_snr": 15.0},
        }),
    }
    rep_n = compute_bayesian_fpp(det_neb)
    assert rep_n.nfpp > 0.70
    assert rep_n.disposition == "likely_false_positive"

    # 3. Deep eclipsing binary with secondary eclipse & odd/even mismatch -> high P(EB)
    det_eb = {
        "id": 3, "tic": 999003, "depth": 0.055, "period": 1.8,
        "odd_even_sigma": 6.5, "secondary_sigma": 9.0, "tls_sde": 12.0,
        "vet_json": json.dumps({
            "v_shape_ratio": 1.55, "crowdsap": 0.96,
            "vetting": {"rp_earth": 35.0, "rp_jup": 3.12, "gaia_ruwe": 1.05, "gaia_neighbors_42arcsec": 0, "blend_contaminants": []},
        }),
    }
    rep_e = compute_bayesian_fpp(det_eb)
    assert rep_e.p_eb > 0.80
    assert rep_e.disposition == "likely_false_positive"


def test_single_transit_db_and_fpp_web_endpoint(tmp_path: Path) -> None:
    cfg = Config(
        root=tmp_path,
        archive=ArchiveConfig(data_dir=tmp_path / "data"),
        search=SearchConfig(procs=1),
    )
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    db.upsert_targets([TargetRow(tic=888001, ra=20.0, dec=-15.0, tmag=10.8, teff=3400.0, rad=0.38, cohort="mdwarf")])

    rec = _make_single_dip_sector(tic=888001, sector=10, t_start=1500.0, dip_t0=1506.0, seed=5)
    dest, b_arch, sha = save_lightcurve(rec, cfg.lightcurves_dir)
    db.record_lightcurve(
        tic=888001, sector=10, product="spoc", status="ok",
        rel_path=dest.relative_to(cfg.lightcurves_dir).as_posix(),
        source="s3", cadence_s=120.0, n_points=rec.n_points,
        bytes_archive=b_arch, bytes_raw_fits=b_arch * 5, sha256=sha,
    )

    summary = run_single_transit_search(cfg, db, cohort="mdwarf", procs=1)
    assert summary.single_found == 1
    det_id = db.list_detections(run_id=summary.run_id)[0]["id"]

    app = create_app(cfg)
    with TestClient(app) as client:
        r_det = client.get(f"/api/candidates/{det_id}")
        assert r_det.status_code == 200
        payload = r_det.json()
        assert payload["single_transit"]["kind"] == "single_transit"
        assert len(payload["plots"]["fold"]["odd_h"]) > 10

        r_fpp = client.post(f"/api/candidates/{det_id}/fpp")
        assert r_fpp.status_code == 200
        assert r_fpp.json()["fpp"]["engine"] == "rhexas-bayesian"
