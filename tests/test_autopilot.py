"""Tests for continuous Autopilot progress tracking, sector progression, and dedup."""
from __future__ import annotations

from pathlib import Path

from rhexas.archive import save_lightcurve
from rhexas.autopilot import pick_next_unscanned_sector, run_autopilot
from rhexas.config import ArchiveConfig, AutopilotConfig, Config, SearchConfig
from rhexas.db import Database, TargetRow
from tests.test_search_and_vetting import _make_synthetic_sector


def test_sector_progression_spoc_then_qlp(tmp_path: Path) -> None:
    db = Database(tmp_path / "rhexas.db")
    assert pick_next_unscanned_sector(db, start_sector=108, min_sector=106) == (108, "spoc")
    db.record_sector_scan(sector=108, product="spoc", sampled_count=500, targets_saved=90)
    assert pick_next_unscanned_sector(db, start_sector=108, min_sector=106) == (107, "spoc")
    db.record_sector_scan(sector=107, product="spoc", sampled_count=500, targets_saved=80)
    db.record_sector_scan(sector=106, product="spoc", sampled_count=500, targets_saved=70)
    # Once SPOC range (98..97) is finished, falls through seamlessly to QLP (98)
    db.record_sector_scan(sector=98, product="spoc", sampled_count=500, targets_saved=60)
    db.record_sector_scan(sector=97, product="spoc", sampled_count=500, targets_saved=50)
    assert pick_next_unscanned_sector(db, start_sector=98, min_sector=97) == (98, "qlp")


def test_autopilot_processes_unsearched_archived_targets_without_rescanning(tmp_path: Path) -> None:
    cfg = Config(
        root=tmp_path,
        archive=ArchiveConfig(data_dir=tmp_path / "data"),
        search=SearchConfig(procs=1, period_min_days=1.0, period_max_days=10.0, n_periods=5000, enable_tls=False),
        autopilot=AutopilotConfig(
            cohort="mdwarf", batch_size=5, pause_between_cycles_s=0.0,
            run_single_transit=True, auto_tpf_clean_candidates=False,
        ),
    )
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    db.upsert_targets([TargetRow(tic=666001, ra=40.0, dec=-25.0, tmag=10.5, teff=3400.0, rad=0.38, cohort="mdwarf")])

    rec = _make_synthetic_sector(
        tic=666001, sector=107, t_start=3500.0, period=3.5, t0=3501.2,
        duration=0.08, depth=0.003, seed=42,
    )
    dest, b_arch, sha = save_lightcurve(rec, cfg.lightcurves_dir)
    db.record_lightcurve(
        tic=666001, sector=107, product="spoc", status="ok",
        rel_path=dest.relative_to(cfg.lightcurves_dir).as_posix(),
        source="s3", cadence_s=120.0, n_points=rec.n_points,
        bytes_archive=b_arch, bytes_raw_fits=b_arch * 5, sha256=sha,
    )

    assert db.list_unsearched_archived_tics(cohort="mdwarf", mode="bls") == [666001]

    s1 = run_autopilot(cfg, db, max_cycles=1, with_gaia=False, enable_tls=False, auto_tpf=False)
    assert s1.cycles_completed == 1
    assert s1.stars_searched_bls == 1
    assert s1.stars_searched_single == 1
    assert s1.hits_total >= 1

    # Already searched with 1 sector -> won't be re-searched until a new sector arrives!
    assert db.list_unsearched_archived_tics(cohort="mdwarf", mode="bls") == []
    assert db.list_unsearched_archived_tics(cohort="mdwarf", mode="single") == []

    # Add a 2nd sector for the same star -> autopilot automatically flags it for multi-sector re-search!
    db.record_lightcurve(
        tic=666001, sector=108, product="spoc", status="ok",
        rel_path=dest.relative_to(cfg.lightcurves_dir).as_posix(),
        source="s3", cadence_s=120.0, n_points=rec.n_points,
        bytes_archive=b_arch, bytes_raw_fits=b_arch * 5, sha256=sha,
    )
    assert db.list_unsearched_archived_tics(cohort="mdwarf", mode="bls") == [666001]
