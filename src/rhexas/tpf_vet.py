"""On-demand TESS Target Pixel File (TPF) pixel-level difference imaging.

Downloads a 2-minute SPOC TPF (`s_tp.fits`) directly from AWS S3 (`stpubdata`)
ONLY when requested for a specific candidate, caches it under `data/tpf/`, and
computes the in-transit vs. out-of-transit pixel difference image + photocenter
offset to definitively separate on-target planets from background eclipsing binaries.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
from astropy.io import fits

from .config import Config
from .db import Database
from .fetch import S3_BUCKET, make_s3_client, spoc_s3_prefix
from .search import _phase_distance

TESS_PIXEL_ARCSEC = 21.0
_TPF_RE = re.compile(r"tess\d+-s(\d{4})-(\d{16})-\d+-s_tp\.fits$")


@dataclass
class TpfDiffResult:
    tic: int
    sector: int
    verdict: str  # "on_target", "ambiguous_offset", "off_target_blend", "insufficient_transits"
    n_in_frames: int
    n_out_frames: int
    peak_snr: float
    target_row: float
    target_col: float
    diff_row: float
    diff_col: float
    offset_px: float
    offset_arcsec: float
    aperture_grid: list[list[int]]
    oob_image: list[list[float]]
    diff_image: list[list[float]]
    snr_image: list[list[float]]
    tpf_file: str


def tpf_cache_path(cfg: Config, tic: int, sector: int) -> Path:
    return cfg.data_dir / "tpf" / f"s{int(sector):04d}" / f"{int(tic):016d}_tp.fits"


def fetch_tpf_from_s3(
    cfg: Config,
    tic: int,
    sector: int,
    *,
    s3_client=None,
) -> Path:
    """Download and locally cache a SPOC 2-min Target Pixel File from s3://stpubdata."""
    dest = tpf_cache_path(cfg, tic, sector)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest

    s3 = s3_client or make_s3_client(timeout_s=cfg.fetch.timeout_s)
    prefix = spoc_s3_prefix(tic, sector)
    resp = s3.list_objects_v2(Bucket=S3_BUCKET, Prefix=prefix)
    tpf_key: str | None = None
    for obj in resp.get("Contents", []):
        key = obj["Key"]
        if _TPF_RE.match(key.rsplit("/", 1)[-1]):
            tpf_key = key
            break
    if tpf_key is None:
        raise FileNotFoundError(f"No SPOC 2-min TPF found on S3 for TIC {tic} Sector {sector}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = s3.get_object(Bucket=S3_BUCKET, Key=tpf_key)["Body"].read()
    tmp = dest.with_suffix(f".tmp.{os.getpid()}.fits")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return dest


def _weighted_centroid(img: np.ndarray, mask: np.ndarray | None = None) -> tuple[float, float]:
    """Positive-flux-weighted (row, col) centroid."""
    work = np.where(np.isfinite(img) & (img > 0), img, 0.0)
    if mask is not None:
        work = np.where(mask, work, 0.0)
    total = float(np.sum(work))
    if total <= 0:
        return (img.shape[0] - 1) / 2.0, (img.shape[1] - 1) / 2.0
    rr, cc = np.indices(img.shape, dtype=np.float64)
    return float(np.sum(rr * work) / total), float(np.sum(cc * work) / total)


def compute_tpf_difference_image(
    time: np.ndarray,
    flux_cube: np.ndarray,
    quality: np.ndarray,
    aperture: np.ndarray,
    *,
    tic: int,
    sector: int,
    t0: float,
    duration: float,
    period: float = 0.0,
    tpf_file: str = "",
) -> TpfDiffResult:
    """Compute out-of-transit, difference, and SNR pixel images + photocenter offset.

    Supports both periodic signals (`period > 0`) and isolated single-transit events
    (`period <= 0`, centered directly on `t0`).
    """
    good_q = np.isfinite(time) & (quality == 0)
    t = time[good_q]
    cube = flux_cube[good_q].astype(np.float64)

    if period > 0:
        phase = _phase_distance(t, period, t0)
        half_dur = 0.5 * duration / period
        in_m = np.abs(phase) <= half_dur
        out_m = (np.abs(phase) >= 1.5 * half_dur) & (np.abs(phase) <= max(4.0 * half_dur, 0.08))
    else:
        half_d = 0.5 * duration
        in_m = np.abs(t - t0) <= half_d
        out_m = (np.abs(t - t0) >= 1.5 * half_d) & (np.abs(t - t0) <= max(5.0 * half_d, 0.5))

    n_in = int(np.sum(in_m))
    n_out = int(np.sum(out_m))
    ap_arr = np.asarray(aperture, dtype=np.int32)
    in_ap = (ap_arr & 2) != 0
    if not np.any(in_ap):
        in_ap = np.ones(ap_arr.shape, dtype=bool)

    if n_in < 4 or n_out < 12:
        zeros = np.zeros(ap_arr.shape, dtype=np.float64)
        return TpfDiffResult(
            tic=tic, sector=sector, verdict="insufficient_transits",
            n_in_frames=n_in, n_out_frames=n_out, peak_snr=0.0,
            target_row=ap_arr.shape[0] / 2.0, target_col=ap_arr.shape[1] / 2.0,
            diff_row=ap_arr.shape[0] / 2.0, diff_col=ap_arr.shape[1] / 2.0,
            offset_px=0.0, offset_arcsec=0.0,
            aperture_grid=ap_arr.tolist(),
            oob_image=zeros.tolist(), diff_image=zeros.tolist(), snr_image=zeros.tolist(),
            tpf_file=tpf_file,
        )

    oob_img = np.nanmedian(cube[out_m], axis=0)
    in_img = np.nanmedian(cube[in_m], axis=0)
    diff_img = oob_img - in_img

    # Per-pixel robust error on difference image
    oob_mad = np.nanmedian(np.abs(cube[out_m] - oob_img[None, :, :]), axis=0)
    pix_sigma = np.maximum(1.4826 * oob_mad, 1e-3)
    diff_err = pix_sigma * np.sqrt(1.0 / n_in + 1.0 / n_out)
    snr_img = np.where(np.isfinite(diff_img), diff_img / diff_err, 0.0)

    # Target PSF centroid (inside pipeline aperture on out-of-transit image)
    t_row, t_col = _weighted_centroid(oob_img, mask=in_ap)

    # Difference-image centroid around the strongest positive SNR pixel (3x3 box)
    peak_idx = np.unravel_index(int(np.nanargmax(snr_img)), snr_img.shape)
    pr, pc = int(peak_idx[0]), int(peak_idx[1])
    peak_snr = float(snr_img[pr, pc])

    box_mask = np.zeros(snr_img.shape, dtype=bool)
    r0, r1 = max(0, pr - 1), min(snr_img.shape[0], pr + 2)
    c0, c1 = max(0, pc - 1), min(snr_img.shape[1], pc + 2)
    box_mask[r0:r1, c0:c1] = True
    d_row, d_col = _weighted_centroid(np.maximum(diff_img, 0.0), mask=box_mask)

    offset_px = float(np.hypot(d_row - t_row, d_col - t_col))
    offset_arcsec = offset_px * TESS_PIXEL_ARCSEC

    if peak_snr < 3.0:
        verdict = "ambiguous_offset"
    elif offset_px <= 0.75:
        verdict = "on_target"
    elif offset_px >= 1.25:
        verdict = "off_target_blend"
    else:
        verdict = "ambiguous_offset"

    def _clean_2d(arr: np.ndarray, decimals: int = 3) -> list[list[float]]:
        clean = np.where(np.isfinite(arr), arr, 0.0)
        return [[round(float(v), decimals) for v in row] for row in clean.tolist()]

    return TpfDiffResult(
        tic=int(tic),
        sector=int(sector),
        verdict=verdict,
        n_in_frames=n_in,
        n_out_frames=n_out,
        peak_snr=round(peak_snr, 2),
        target_row=round(t_row, 3),
        target_col=round(t_col, 3),
        diff_row=round(d_row, 3),
        diff_col=round(d_col, 3),
        offset_px=round(offset_px, 3),
        offset_arcsec=round(offset_arcsec, 1),
        aperture_grid=ap_arr.tolist(),
        oob_image=_clean_2d(oob_img, 2),
        diff_image=_clean_2d(diff_img, 2),
        snr_image=_clean_2d(snr_img, 2),
        tpf_file=tpf_file,
    )


def analyze_tpf_file(
    tpf_path: Path,
    *,
    tic: int,
    sector: int,
    t0: float,
    duration: float,
    period: float = 0.0,
) -> TpfDiffResult:
    """Open a SPOC TPF FITS file and compute its transit difference image."""
    with fits.open(tpf_path, memmap=False) as hdul:
        tbl = hdul["PIXELS"].data
        time = np.asarray(tbl["TIME"], dtype=np.float64)
        flux_cube = np.asarray(tbl["FLUX"], dtype=np.float32)
        quality = np.asarray(tbl["QUALITY"], dtype=np.int32)
        aperture = np.asarray(hdul["APERTURE"].data, dtype=np.int32)
    return compute_tpf_difference_image(
        time,
        flux_cube,
        quality,
        aperture,
        tic=tic,
        sector=sector,
        t0=t0,
        duration=duration,
        period=period,
        tpf_file=tpf_path.name,
    )


def run_tpf_vetting_for_detection(
    cfg: Config,
    db: Database,
    detection_id: int,
    *,
    sector: int | None = None,
    s3_client=None,
) -> TpfDiffResult:
    """Fetch TPF on demand for one detection, compute difference image, and persist in SQLite."""
    det = db.get_detection(detection_id)
    if det is None:
        raise KeyError(f"Detection #{detection_id} not found")

    tic = int(det["tic"])
    period = float(det["period"])
    t0 = float(det["t0"])
    duration = float(det["duration"])
    extra = json.loads(det["vet_json"]) if det.get("vet_json") else {}

    # Pick the best SPOC sector containing transits
    chosen_sector = sector
    if chosen_sector is None:
        st_info = extra.get("single_transit") or {}
        if st_info.get("dips"):
            chosen_sector = int(st_info["dips"][0]["sector"])
        else:
            spoc_rows = db.list_lightcurves_for_tic(tic, product="spoc")
            if not spoc_rows:
                raise FileNotFoundError(f"TIC {tic} has no archived SPOC 2-min sectors for TPF imaging")
            chosen_sector = int(spoc_rows[-1]["sector"])  # Most recent SPOC sector

    tpf_path = fetch_tpf_from_s3(cfg, tic, chosen_sector, s3_client=s3_client)
    res = analyze_tpf_file(
        tpf_path,
        tic=tic,
        sector=chosen_sector,
        t0=t0,
        duration=duration,
        period=period,
    )

    extra["tpf"] = asdict(res)
    new_status = det["vet_status"]
    if res.verdict == "off_target_blend" and new_status in ("candidate", "ambiguous", "pending"):
        new_status = "likely_fp"
    db.update_detection_vetting(
        detection_id=detection_id,
        vet_status=new_status,
        vet_json=json.dumps(extra, sort_keys=True),
    )
    return res
