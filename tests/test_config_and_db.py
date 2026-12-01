"""Tests for v2 config loading, SQLite WAL database, and target filtering."""
from __future__ import annotations

from pathlib import Path

from rhexas.config import TargetFilterConfig, load_config
from rhexas.db import Database, TargetRow
from rhexas.targets import classify_cohort, compute_priority, filter_mk_dwarfs, parse_tics_text


def test_load_config_from_toml_and_env(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "rhexas.toml"
    cfg_file.write_text(
        """
[archive]
data_dir = "custom_data"
min_free_gb = 25.0
max_archive_gb = 150.0

[fetch]
source = "s3"
concurrency = 12
products = ["spoc", "qlp"]
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.data_dir == (tmp_path / "custom_data").resolve()
    assert cfg.archive.min_free_gb == 25.0
    assert cfg.fetch.concurrency == 12
    assert cfg.fetch.products == ("spoc", "qlp")

    override = tmp_path / "env_override"
    monkeypatch.setenv("RHEXAS_DATA_DIR", str(override))
    cfg2 = load_config(cfg_file)
    assert cfg2.data_dir == override.resolve()


def test_database_targets_and_archive_stats(tmp_path: Path) -> None:
    db = Database(tmp_path / "rhexas.db")
    n = db.upsert_targets(
        [
            TargetRow(tic=1001, ra=10.0, dec=-20.0, tmag=9.5, teff=3300.0, rad=0.35, priority=95.0, cohort="mdwarf"),
            TargetRow(tic=1002, ra=11.0, dec=-21.0, tmag=11.0, teff=4600.0, rad=0.72, priority=55.0, cohort="kdwarf"),
        ]
    )
    assert n == 2
    assert db.get_target_tics() == [1001, 1002]
    assert db.get_target_tics(cohort="mdwarf") == [1001]

    db.record_lightcurve(
        tic=1001,
        sector=5,
        product="spoc",
        status="ok",
        rel_path="spoc/s0005/0000000000001001.npz",
        source="s3",
        cadence_s=120.0,
        n_points=18000,
        bytes_archive=150_000,
        bytes_raw_fits=2_000_000,
        sha256="abc",
    )
    db.record_lightcurve(
        tic=1001,
        sector=32,
        product="qlp",
        status="ok",
        rel_path="qlp/s0032/0000000000001001.npz",
        source="s3",
        cadence_s=600.0,
        n_points=3500,
        bytes_archive=40_000,
        bytes_raw_fits=180_000,
        sha256="def",
    )

    stats = db.archive_stats()
    assert stats["targets_total"] == 2
    assert stats["lightcurves_ok"] == 2
    assert stats["unique_tics_archived"] == 1
    assert stats["multi_sector_tics"] == 1
    assert stats["unique_sectors"] == 2
    assert stats["bytes_archive"] == 190_000
    assert stats["bytes_raw_fits"] == 2_180_000
    assert db.get_archived_keys() == {(1001, 5, "spoc"), (1001, 32, "qlp")}


def test_parse_tics_and_filter_mk_dwarfs() -> None:
    text = """
    # comment line
    589445, 8195168
    589445  # duplicate ignored
    12345678
    """
    assert parse_tics_text(text) == [589445, 8195168, 12345678]

    assert classify_cohort(3400.0, 0.35) == "mdwarf"
    assert classify_cohort(4600.0, 0.75) == "kdwarf"
    assert classify_cohort(6100.0, 1.1) == "other"
    assert compute_priority(tmag=9.5, teff=3300.0, rad=0.35) > compute_priority(tmag=12.5, teff=5000.0, rad=0.8)

    rows = [
        {"ID": 1, "ra": 10.0, "dec": -10.0, "Tmag": 10.2, "Teff": 3450, "rad": 0.38, "objType": "STAR"},
        {"ID": 2, "ra": 11.0, "dec": -11.0, "Tmag": 11.5, "Teff": 4700, "rad": 0.72, "objType": "STAR"},
        # Giant star (rad > 0.85) -> rejected
        {"ID": 3, "ra": 12.0, "dec": -12.0, "Tmag": 9.0, "Teff": 4500, "rad": 15.0, "objType": "STAR"},
        # Duplicate disposition -> rejected
        {"ID": 4, "ra": 13.0, "dec": -13.0, "Tmag": 10.0, "Teff": 3500, "rad": 0.4, "objType": "STAR", "disposition": "DUPLICATE"},
        # Too faint -> rejected
        {"ID": 5, "ra": 14.0, "dec": -14.0, "Tmag": 15.0, "Teff": 3500, "rad": 0.4, "objType": "STAR"},
    ]
    selected = filter_mk_dwarfs(rows, TargetFilterConfig())
    assert [t.tic for t in selected] == [1, 2]
    assert [t.cohort for t in selected] == ["mdwarf", "kdwarf"]
