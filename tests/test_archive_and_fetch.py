"""Tests for compact .npz archive roundtrip, multi-sector stitching, and S3/MAST fetcher."""
from __future__ import annotations

import io
from pathlib import Path

import numpy as np
from astropy.io import fits
from botocore.exceptions import ClientError

from rhexas.archive import (
    extract_from_fits_bytes,
    load_lightcurve,
    save_lightcurve,
    stitch_records,
)
from rhexas.config import ArchiveConfig, Config, FetchConfig
from rhexas.db import Database
from rhexas.fetch import ArchiveFetcher, FetchItem, mast_uri_to_s3_key, qlp_s3_key


def _make_spoc_fits(tic: int = 589445, sector: int = 107, n: int = 400) -> bytes:
    rng = np.random.default_rng(42)
    t = 3500.0 + np.arange(n, dtype=np.float64) * (120.0 / 86400.0)
    flux = 10000.0 + rng.normal(0.0, 5.0, size=n).astype(np.float32)
    err = np.full(n, 5.0, dtype=np.float32)
    sap = (flux * 1.02).astype(np.float32)
    qual = np.zeros(n, dtype=np.int32)
    qual[10] = 16
    c1 = np.full(n, 512.25, dtype=np.float32)
    c2 = np.full(n, 256.75, dtype=np.float32)

    primary = fits.PrimaryHDU()
    primary.header["TICID"] = tic
    primary.header["SECTOR"] = sector
    primary.header["CAMERA"] = 3
    primary.header["CCD"] = 2
    primary.header["RA_OBJ"] = 71.65
    primary.header["DEC_OBJ"] = -29.52
    primary.header["TESSMAG"] = 10.55
    primary.header["TEFF"] = 4293.0
    primary.header["RADIUS"] = 0.62

    cols = [
        fits.Column(name="TIME", format="D", array=t),
        fits.Column(name="PDCSAP_FLUX", format="E", array=flux),
        fits.Column(name="PDCSAP_FLUX_ERR", format="E", array=err),
        fits.Column(name="SAP_FLUX", format="E", array=sap),
        fits.Column(name="QUALITY", format="J", array=qual),
        fits.Column(name="MOM_CENTR1", format="E", array=c1),
        fits.Column(name="MOM_CENTR2", format="E", array=c2),
    ]
    tbl = fits.BinTableHDU.from_columns(cols, name="LIGHTCURVE")
    tbl.header["CROWDSAP"] = 0.91
    tbl.header["FLFRCSAP"] = 0.85
    tbl.header["TIMEDEL"] = 120.0 / 86400.0

    ap_data = np.zeros((11, 11), dtype=np.uint8)
    ap_data[4:7, 4:7] = 3
    ap = fits.ImageHDU(data=ap_data, name="APERTURE")

    buf = io.BytesIO()
    fits.HDUList([primary, tbl, ap]).writeto(buf)
    return buf.getvalue()


def _make_qlp_fits(tic: int = 8195168, sector: int = 5, n: int = 200) -> bytes:
    t = 1440.0 + np.arange(n, dtype=np.float64) * (1800.0 / 86400.0)
    flux = np.ones(n, dtype=np.float32)
    err = np.full(n, 0.0005, dtype=np.float32)
    sap = np.ones(n, dtype=np.float32)
    qual = np.zeros(n, dtype=np.int32)
    x = np.full(n, 100.5, dtype=np.float32)
    y = np.full(n, 200.5, dtype=np.float32)

    primary = fits.PrimaryHDU()
    primary.header["TICID"] = tic
    primary.header["SECTOR"] = sector
    primary.header["CAMERA"] = 1
    primary.header["CCD"] = 4
    primary.header["RA_OBJ"] = 311.4
    primary.header["DEC_OBJ"] = -40.25
    primary.header["TESSMAG"] = 11.75
    primary.header["TEFF"] = 4355.0
    primary.header["RADIUS"] = -1.0  # Sentinel for unknown radius in QLP

    cols = [
        fits.Column(name="TIME", format="D", array=t),
        fits.Column(name="KSPSAP_FLUX", format="E", array=flux),
        fits.Column(name="KSPSAP_FLUX_ERR", format="E", array=err),
        fits.Column(name="SAP_FLUX", format="E", array=sap),
        fits.Column(name="QUALITY", format="J", array=qual),
        fits.Column(name="SAP_X", format="E", array=x),
        fits.Column(name="SAP_Y", format="E", array=y),
        fits.Column(name="KSPSAP_FLUX_SML", format="E", array=flux),
        fits.Column(name="KSPSAP_FLUX_LAG", format="E", array=flux),
    ]
    tbl = fits.BinTableHDU.from_columns(cols, name="LIGHTCURVE")
    tbl.header["TIMEDEL"] = 1800.0 / 86400.0

    buf = io.BytesIO()
    fits.HDUList([primary, tbl]).writeto(buf)
    return buf.getvalue()


def test_spoc_and_qlp_archive_roundtrip_and_stitch(tmp_path: Path) -> None:
    spoc_bytes = _make_spoc_fits(tic=589445, sector=107, n=300)
    rec_spoc = extract_from_fits_bytes(spoc_bytes, product="spoc", origin_file="test_s_lc.fits")
    dest_s, size_s, sha_s = save_lightcurve(rec_spoc, tmp_path)
    assert dest_s.is_file()
    assert size_s < len(spoc_bytes)
    assert len(sha_s) == 64

    loaded_s = load_lightcurve(dest_s)
    assert loaded_s.tic == 589445
    assert loaded_s.sector == 107
    assert loaded_s.product == "spoc"
    assert loaded_s.n_points == 300
    assert loaded_s.centr1 is not None and loaded_s.aperture_mask is not None
    assert loaded_s.aperture_mask.shape == (11, 11)
    assert loaded_s.meta["cadence_s"] == 120.0
    assert loaded_s.meta["crowdsap"] == 0.91

    qlp_bytes = _make_qlp_fits(tic=589445, sector=5, n=150)
    rec_qlp = extract_from_fits_bytes(qlp_bytes, product="qlp")
    dest_q, _size_q, _sha_q = save_lightcurve(rec_qlp, tmp_path)
    loaded_q = load_lightcurve(dest_q)
    assert loaded_q.meta["rad"] is None  # -1.0 sentinel cleaned to None
    assert loaded_q.flux_sml is not None and loaded_q.flux_lag is not None
    assert loaded_q.centr1 is not None

    t, f, e, secs = stitch_records([loaded_s, loaded_q])
    # 150 QLP + 299 good-quality SPOC (1 row had quality=16)
    assert len(t) == 449
    assert np.all(np.diff(t) >= 0)
    assert np.isclose(np.median(f), 1.0, atol=1e-2)
    assert np.all(e > 0)
    assert set(secs.tolist()) == {5, 107}

    # Same-sector overlap: SPOC should be preferred over QLP (no double-counting)
    qlp_same = extract_from_fits_bytes(_make_qlp_fits(tic=589445, sector=107, n=100), product="qlp")
    t2, _, _, _ = stitch_records([loaded_s, qlp_same])
    assert len(t2) == 299


def test_uri_and_s3_key_mapping() -> None:
    assert (
        mast_uri_to_s3_key("mast:TESS/product/tess2020324010417-s0032-0000000000589445-0200-s_lc.fits")
        == "tess/public/tid/s0032/0000/0000/0058/9445/tess2020324010417-s0032-0000000000589445-0200-s_lc.fits"
    )
    assert (
        mast_uri_to_s3_key("mast:HLSP/qlp/s0005/0000/0000/0058/9445/hlsp_qlp_tess_ffi_s0005-0000000000589445_tess_v01_llc.fits")
        == qlp_s3_key(589445, 5)
    )


class _FakeS3:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects
        self.calls = 0

    def get_object(self, Bucket: str, Key: str):
        self.calls += 1
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Not found"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


def test_fetcher_downloads_skips_cached_and_records_missing(tmp_path: Path) -> None:
    cfg = Config(
        root=tmp_path,
        archive=ArchiveConfig(data_dir=tmp_path / "data", min_free_gb=0.0, max_archive_gb=50.0),
        fetch=FetchConfig(source="s3", concurrency=4, retries=0),
    )
    cfg.ensure_dirs()
    db = Database(cfg.db_path)

    spoc_key = "tess/public/tid/s0107/0000/0000/0058/9445/tess2026221103959-s0107-0000000000589445-0309-s_lc.fits"
    qlp_key = qlp_s3_key(589445, 5)
    missing_key = qlp_s3_key(999999, 1)

    fake_s3 = _FakeS3(
        {
            spoc_key: _make_spoc_fits(tic=589445, sector=107, n=120),
            qlp_key: _make_qlp_fits(tic=589445, sector=5, n=80),
        }
    )

    items = [
        FetchItem(tic=589445, sector=107, product="spoc", s3_key=spoc_key),
        FetchItem(tic=589445, sector=5, product="qlp", s3_key=qlp_key),
        FetchItem(tic=999999, sector=1, product="qlp", s3_key=missing_key),
    ]

    fetcher = ArchiveFetcher(cfg, db, s3_client=fake_s3)
    s1 = fetcher.fetch_items(items)
    assert s1.downloaded == 2
    assert s1.missing == 1
    assert s1.errors == 0
    assert s1.skipped_cached == 0

    # Second run skips the 2 already-archived items without hitting S3 again for them
    calls_before = fake_s3.calls
    s2 = fetcher.fetch_items(items[:2])
    assert s2.downloaded == 0
    assert s2.skipped_cached == 2
    assert fake_s3.calls == calls_before
