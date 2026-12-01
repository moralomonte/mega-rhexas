"""Fast AWS S3 (stpubdata) + MAST HTTP fallback light-curve fetcher and archiver.

Pulls SPOC 2-minute and QLP FFI FITS light curves straight into memory from
NASA/MAST's anonymous public AWS S3 bucket (s3://stpubdata), distills them
into the compact local .npz archive, and records inventory in SQLite.
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import botocore.session
import requests
from botocore import UNSIGNED
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from .archive import archive_rel_path, extract_from_fits_bytes, save_lightcurve
from .config import Config
from .db import Database

S3_BUCKET = "stpubdata"
MAST_INVOKE_URL = "https://mast.stsci.edu/api/v0/invoke"
MAST_DOWNLOAD_URL = "https://mast.stsci.edu/api/v0.1/Download/file"

_SPOC_FILENAME_RE = re.compile(r"tess\d+-s(\d{4})-(\d{16})-\d+-s_lc\.fits$")
_QLP_FILENAME_RE = re.compile(r"hlsp_qlp_tess_ffi_s(\d{4})-(\d{16})_tess_v\d+_llc\.fits$")


@dataclass(frozen=True)
class FetchItem:
    tic: int
    sector: int
    product: str  # "spoc" or "qlp"
    s3_key: str | None = None
    data_uri: str | None = None


@dataclass
class FetchSummary:
    requested: int = 0
    downloaded: int = 0
    skipped_cached: int = 0
    missing: int = 0
    errors: int = 0
    stopped_disk_limit: bool = False
    bytes_raw_fits: int = 0
    bytes_archive: int = 0
    elapsed_s: float = 0.0


def tic_path_parts(tic: int) -> tuple[str, str, str, str]:
    s = f"{int(tic):016d}"
    return s[0:4], s[4:8], s[8:12], s[12:16]


def qlp_s3_key(tic: int, sector: int) -> str:
    p0, p1, p2, p3 = tic_path_parts(tic)
    return (
        f"mast/hlsp/qlp/s{int(sector):04d}/{p0}/{p1}/{p2}/{p3}/"
        f"hlsp_qlp_tess_ffi_s{int(sector):04d}-{int(tic):016d}_tess_v01_llc.fits"
    )


def spoc_s3_prefix(tic: int, sector: int) -> str:
    p0, p1, p2, p3 = tic_path_parts(tic)
    return f"tess/public/tid/s{int(sector):04d}/{p0}/{p1}/{p2}/{p3}/"


def mast_uri_to_s3_key(data_uri: str) -> str | None:
    """Map a MAST CAOM dataURL (mast:TESS/product/... or mast:HLSP/qlp/...) to its S3 key."""
    uri = (data_uri or "").strip()
    if uri.startswith("mast:HLSP/qlp/"):
        return "mast/hlsp/qlp/" + uri[len("mast:HLSP/qlp/"):]
    if uri.startswith("mast:TESS/product/"):
        fname = uri[len("mast:TESS/product/"):]
        m = _SPOC_FILENAME_RE.match(fname)
        if m:
            sector = int(m.group(1))
            tic = int(m.group(2))
            return spoc_s3_prefix(tic, sector) + fname
    return None


def make_s3_client(*, max_pool: int = 32, timeout_s: float = 60.0):
    cfg = BotoConfig(
        signature_version=UNSIGNED,
        max_pool_connections=max(10, int(max_pool)),
        connect_timeout=min(20.0, float(timeout_s)),
        read_timeout=float(timeout_s),
        retries={"max_attempts": 3, "mode": "standard"},
    )
    return botocore.session.get_session().create_client("s3", config=cfg)


def make_http_session(*, pool_size: int = 32) -> requests.Session:
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=pool_size,
        pool_maxsize=pool_size,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers["User-Agent"] = "mega-rhexas/2.0"
    return session


def free_gb(path: Path) -> float:
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    usage = shutil.disk_usage(target)
    return usage.free / (1024 ** 3)


def list_sector_items_from_s3(
    sector: int,
    *,
    product: str = "spoc",
    limit: int | None = None,
    tics: set[int] | None = None,
    s3_client=None,
) -> list[FetchItem]:
    """List SPOC 2-min or QLP FFI light-curve keys for a sector directly from AWS S3."""
    prod = product.strip().lower()
    if prod not in ("spoc", "qlp"):
        raise ValueError(f"Unsupported product: {product!r}")

    s3 = s3_client or make_s3_client()
    items: list[FetchItem] = []

    if prod == "spoc":
        prefix = f"tess/public/tid/s{int(sector):04d}/"
        pattern = _SPOC_FILENAME_RE
        # Targeted prefix lookups are much faster when filtering a small set of TICs
        if tics is not None and len(tics) <= 200:
            for tic in sorted(tics):
                resp = s3.list_objects_v2(Bucket=S3_BUCKET, Prefix=spoc_s3_prefix(tic, sector))
                for obj in resp.get("Contents", []):
                    key = obj["Key"]
                    fname = key.rsplit("/", 1)[-1]
                    if pattern.match(fname):
                        items.append(FetchItem(tic=tic, sector=sector, product="spoc", s3_key=key))
                        break
                if limit and len(items) >= limit:
                    break
            return items
    else:
        # For QLP with explicit TICs, keys are 100% deterministic — no S3 listing needed!
        if tics is not None:
            out = [
                FetchItem(tic=int(t), sector=int(sector), product="qlp", s3_key=qlp_s3_key(int(t), sector))
                for t in sorted(tics)
            ]
            return out[:limit] if limit else out
        prefix = f"mast/hlsp/qlp/s{int(sector):04d}/"
        pattern = _QLP_FILENAME_RE

    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            fname = key.rsplit("/", 1)[-1]
            m = pattern.match(fname)
            if not m:
                continue
            tic = int(m.group(2))
            if tics is not None and tic not in tics:
                continue
            items.append(FetchItem(tic=tic, sector=int(sector), product=prod, s3_key=key))
            if limit and len(items) >= limit:
                return items
    return items


def discover_observations_for_tics(
    tics: Iterable[int],
    *,
    products: tuple[str, ...] = ("spoc", "qlp"),
    sectors: set[int] | None = None,
    batch_size: int = 100,
    timeout_s: float = 30.0,
    session: requests.Session | None = None,
) -> list[FetchItem]:
    """Query MAST CAOM by TIC ID to discover every available SPOC and QLP sector."""
    tic_list = [int(t) for t in dict.fromkeys(tics)]
    if not tic_list:
        return []

    prov_map = {"spoc": "SPOC", "qlp": "QLP"}
    provs = [prov_map[p] for p in products if p in prov_map]
    if not provs:
        return []

    sess = session or make_http_session()
    seen: set[tuple[int, int, str]] = set()
    items: list[FetchItem] = []

    for i in range(0, len(tic_list), batch_size):
        chunk = [str(t) for t in tic_list[i : i + batch_size]]
        page = 1
        while True:
            req = {
                "service": "Mast.Caom.Filtered",
                "format": "json",
                "params": {
                    "columns": "target_name,provenance_name,sequence_number,dataURL,t_exptime",
                    "filters": [
                        {"paramName": "target_name", "values": chunk},
                        {"paramName": "dataproduct_type", "values": ["timeseries"]},
                        {"paramName": "provenance_name", "values": provs},
                    ],
                },
                "pagesize": 1000,
                "page": page,
            }
            resp = sess.post(MAST_INVOKE_URL, data={"request": json.dumps(req)}, timeout=timeout_s)
            resp.raise_for_status()
            payload = resp.json()
            rows = payload.get("data") or []
            for row in rows:
                uri = str(row.get("dataURL") or "")
                prov = str(row.get("provenance_name") or "").upper()
                sec_raw = row.get("sequence_number")
                tic_raw = row.get("target_name")
                if sec_raw is None or tic_raw is None:
                    continue
                try:
                    sec = int(sec_raw)
                    tic = int(tic_raw)
                except (TypeError, ValueError):
                    continue
                if sectors is not None and sec not in sectors:
                    continue

                if prov == "SPOC":
                    # Only 2-minute s_lc.fits (skip 20-sec a_fast-lc.fits)
                    if not uri.endswith("-s_lc.fits"):
                        continue
                    prod = "spoc"
                elif prov == "QLP":
                    if not uri.endswith("_llc.fits"):
                        continue
                    prod = "qlp"
                else:
                    continue

                key_tuple = (tic, sec, prod)
                if key_tuple in seen:
                    continue
                seen.add(key_tuple)
                s3_key = mast_uri_to_s3_key(uri)
                if s3_key is None and prod == "qlp":
                    s3_key = qlp_s3_key(tic, sec)
                items.append(FetchItem(tic=tic, sector=sec, product=prod, s3_key=s3_key, data_uri=uri))

            paging = payload.get("paging") or {}
            total_pages = int(paging.get("pagesFiltered", 1) or 1)
            if page >= total_pages or not rows:
                break
            page += 1

    items.sort(key=lambda it: (it.tic, it.sector, it.product))
    return items


class ArchiveFetcher:
    """Concurrent S3-first light-curve downloader with MAST HTTP fallback and disk guard."""

    def __init__(
        self,
        cfg: Config,
        db: Database,
        *,
        s3_client=None,
        http_session: requests.Session | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self._external_s3 = s3_client
        self._http = http_session or make_http_session(pool_size=cfg.fetch.concurrency + 8)
        self._thread_local = threading.local()
        self._stop_event = threading.Event()
        self._lock = threading.Lock()

    def _s3(self):
        if self._external_s3 is not None:
            return self._external_s3
        client = getattr(self._thread_local, "s3", None)
        if client is None:
            client = make_s3_client(
                max_pool=max(16, self.cfg.fetch.concurrency + 4),
                timeout_s=self.cfg.fetch.timeout_s,
            )
            self._thread_local.s3 = client
        return client

    def _resolve_s3_key(self, item: FetchItem) -> str | None:
        if item.s3_key:
            return item.s3_key
        if item.data_uri:
            mapped = mast_uri_to_s3_key(item.data_uri)
            if mapped:
                return mapped
        if item.product == "qlp":
            return qlp_s3_key(item.tic, item.sector)
        # SPOC fallback: list single TIC prefix
        resp = self._s3().list_objects_v2(
            Bucket=S3_BUCKET,
            Prefix=spoc_s3_prefix(item.tic, item.sector),
        )
        for obj in resp.get("Contents", []):
            key = obj["Key"]
            if _SPOC_FILENAME_RE.match(key.rsplit("/", 1)[-1]):
                return key
        return None

    def _download_bytes(self, item: FetchItem) -> tuple[bytes | None, str, str | None]:
        """Download raw FITS bytes. Returns (bytes_or_none, source, resolved_s3_key)."""
        s3_key = self._resolve_s3_key(item)
        if self.cfg.fetch.source == "s3" and s3_key:
            for attempt in range(self.cfg.fetch.retries + 1):
                try:
                    obj = self._s3().get_object(Bucket=S3_BUCKET, Key=s3_key)
                    return obj["Body"].read(), "s3", s3_key
                except ClientError as exc:
                    code = str(exc.response.get("Error", {}).get("Code", ""))
                    if code in ("NoSuchKey", "404", "NotFound"):
                        break  # Try MAST HTTP fallback if we have a data_uri
                    if attempt >= self.cfg.fetch.retries:
                        raise
                    time.sleep(min(10.0, 0.75 * (2 ** attempt)))
                except Exception:
                    if attempt >= self.cfg.fetch.retries:
                        raise
                    time.sleep(min(10.0, 0.75 * (2 ** attempt)))

        # MAST HTTP fallback (when data_uri is known or source == "mast")
        if item.data_uri:
            for attempt in range(self.cfg.fetch.retries + 1):
                resp = self._http.get(
                    MAST_DOWNLOAD_URL,
                    params={"uri": item.data_uri},
                    timeout=self.cfg.fetch.timeout_s,
                )
                if resp.status_code == 200 and resp.content:
                    return resp.content, "mast", s3_key
                if resp.status_code == 404:
                    return None, "mast", s3_key
                if attempt >= self.cfg.fetch.retries:
                    resp.raise_for_status()
                time.sleep(min(15.0, 1.5 * (2 ** attempt)))

        return None, "s3", s3_key

    def _fetch_one(self, item: FetchItem) -> tuple[str, int, int, str | None]:
        if self._stop_event.is_set():
            return "stopped", 0, 0, None

        raw_bytes, source, s3_key = self._download_bytes(item)
        if raw_bytes is None:
            self.db.record_lightcurve(
                tic=item.tic,
                sector=item.sector,
                product=item.product,
                status="missing",
                source=source,
                s3_key=s3_key,
            )
            return "missing", 0, 0, None

        origin = (s3_key or item.data_uri or "").rsplit("/", 1)[-1]
        record = extract_from_fits_bytes(
            raw_bytes,
            product=item.product,
            tic=item.tic,
            sector=item.sector,
            origin_file=origin,
        )
        dest, bytes_arch, sha256 = save_lightcurve(record, self.cfg.lightcurves_dir)
        rel = dest.relative_to(self.cfg.lightcurves_dir).as_posix()

        self.db.record_lightcurve(
            tic=record.tic,
            sector=record.sector,
            product=record.product,
            status="ok",
            rel_path=rel,
            source=source,
            s3_key=s3_key,
            cadence_s=record.meta.get("cadence_s"),
            n_points=record.n_points,
            time_min=record.time_min,
            time_max=record.time_max,
            crowdsap=record.meta.get("crowdsap"),
            camera=record.meta.get("camera"),
            ccd=record.meta.get("ccd"),
            bytes_archive=bytes_arch,
            bytes_raw_fits=len(raw_bytes),
            sha256=sha256,
        )
        return "ok", len(raw_bytes), bytes_arch, None

    def fetch_items(
        self,
        items: list[FetchItem],
        *,
        on_progress: Callable[[FetchSummary], None] | None = None,
    ) -> FetchSummary:
        """Download and archive a list of FetchItems concurrently, skipping cached files."""
        self.cfg.ensure_dirs()
        self._stop_event.clear()
        t0 = time.perf_counter()

        summary = FetchSummary(requested=len(items))
        if not items:
            return summary

        archived = self.db.get_archived_keys(status="ok")
        pending: list[FetchItem] = []
        for it in items:
            rel = archive_rel_path(it.tic, it.sector, it.product)
            if (it.tic, it.sector, it.product) in archived and (self.cfg.lightcurves_dir / rel).is_file():
                summary.skipped_cached += 1
            else:
                pending.append(it)

        if not pending:
            summary.elapsed_s = time.perf_counter() - t0
            return summary

        # Check disk limits upfront
        existing_bytes = self.db.archive_stats()["bytes_archive"]
        max_bytes = int(self.cfg.archive.max_archive_gb * (1024 ** 3))
        if free_gb(self.cfg.data_dir) < self.cfg.archive.min_free_gb or existing_bytes >= max_bytes:
            summary.stopped_disk_limit = True
            summary.elapsed_s = time.perf_counter() - t0
            return summary

        completed_since_disk_check = 0
        workers = min(self.cfg.fetch.concurrency, len(pending))

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self._fetch_one, it): it for it in pending}
            for fut in as_completed(futures):
                it = futures[fut]
                try:
                    status, raw_b, arch_b, _ = fut.result()
                except Exception as exc:
                    summary.errors += 1
                    self.db.record_lightcurve(
                        tic=it.tic,
                        sector=it.sector,
                        product=it.product,
                        status="error",
                        s3_key=it.s3_key,
                        error=f"{type(exc).__name__}: {exc}"[:300],
                    )
                else:
                    if status == "ok":
                        summary.downloaded += 1
                        summary.bytes_raw_fits += raw_b
                        summary.bytes_archive += arch_b
                    elif status == "missing":
                        summary.missing += 1

                completed_since_disk_check += 1
                if completed_since_disk_check >= 25 and not self._stop_event.is_set():
                    completed_since_disk_check = 0
                    if (
                        free_gb(self.cfg.data_dir) < self.cfg.archive.min_free_gb
                        or (existing_bytes + summary.bytes_archive) >= max_bytes
                    ):
                        summary.stopped_disk_limit = True
                        self._stop_event.set()

                if on_progress is not None:
                    summary.elapsed_s = time.perf_counter() - t0
                    on_progress(summary)

        summary.elapsed_s = time.perf_counter() - t0
        return summary
