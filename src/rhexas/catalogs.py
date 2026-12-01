"""Cached catalog downloads and period-aware cross-matching (TOI, CTOI, Confirmed Planets)."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from .config import Config
from .fetch import make_http_session

NASA_TOI_URL = (
    "https://exoplanetarchive.ipac.caltech.edu/TAP/sync?"
    "query=select+tid,toi,tfopwg_disp,pl_orbper,pl_trandep+from+toi&format=csv"
)
EXOFOP_TOI_FALLBACK_URL = "https://exofop.ipac.caltech.edu/tess/download_toi.php?sort=toi&output=csv"
EXOFOP_CTOI_URL = "https://exofop.ipac.caltech.edu/tess/download_ctoi.php?sort=ctoi&output=csv"
NASA_CONFIRMED_URL = (
    "https://exoplanetarchive.ipac.caltech.edu/TAP/sync?"
    "query=select+distinct+tic_id,pl_name,pl_orbper+from+pscomppars+where+tic_id+is+not+null&format=csv"
)


@dataclass(frozen=True)
class CatalogMatch:
    status: str  # "NEW", "known_confirmed", "known_toi", "known_ctoi", "known_fp", "new_in_known_system"
    confirmed_names: list[str] = field(default_factory=list)
    tois: list[str] = field(default_factory=list)
    ctois: list[str] = field(default_factory=list)
    tfopwg_dispositions: list[str] = field(default_factory=list)
    matched_periods: list[float] = field(default_factory=list)


def _is_fresh(path: Path, max_age_days: float) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    age_days = (time.time() - path.stat().st_mtime) / 86400.0
    return age_days <= max_age_days


def _download_file(
    urls: list[str],
    dest: Path,
    *,
    session: requests.Session,
    timeout_s: float = 45.0,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for url in urls:
        try:
            resp = session.get(url, timeout=timeout_s)
            resp.raise_for_status()
            if resp.content and b"<html" not in resp.content[:300].lower():
                tmp = dest.with_suffix(".tmp")
                tmp.write_bytes(resp.content)
                tmp.replace(dest)
                return dest
        except Exception as exc:
            last_err = exc
    if dest.is_file():
        return dest
    raise RuntimeError(f"Failed to download {dest.name}: {last_err}")


def _opt_float(val: Any) -> float | None:
    try:
        v = float(val)
        return v if v == v and v > 0 else None
    except (TypeError, ValueError):
        return None


def _period_matches(p_det: float, p_known: float | None, tol: float = 0.05) -> bool:
    """True if detected period matches known period or its 2x / 0.5x / 3x / 1/3x harmonic."""
    if p_known is None or p_det <= 0 or p_known <= 0:
        return False
    for mult in (1.0, 2.0, 0.5, 3.0, 1.0 / 3.0):
        target = p_known * mult
        if abs(p_det - target) / target <= tol:
            return True
    return False


class CatalogIndex:
    """Fast in-memory TIC + period cross-matcher for Confirmed Planets, TOIs, and CTOIs."""

    def __init__(
        self,
        *,
        confirmed: dict[int, list[dict[str, Any]]] | None = None,
        tois: dict[int, list[dict[str, Any]]] | None = None,
        ctois: dict[int, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.confirmed = confirmed or {}
        self.tois = tois or {}
        self.ctois = ctois or {}

    @classmethod
    def load(
        cls,
        cfg: Config,
        *,
        refresh: bool = False,
        allow_network: bool = True,
        max_age_days: float = 7.0,
        session: requests.Session | None = None,
    ) -> CatalogIndex:
        cfg.ensure_dirs()
        sess = session or make_http_session()

        toi_path = cfg.catalogs_dir / "toi_catalog.csv"
        ctoi_path = cfg.catalogs_dir / "ctoi_catalog.csv"
        conf_path = cfg.catalogs_dir / "confirmed_planets.csv"

        if allow_network:
            if refresh or not _is_fresh(toi_path, max_age_days):
                _download_file([NASA_TOI_URL, EXOFOP_TOI_FALLBACK_URL], toi_path, session=sess)
            if refresh or not _is_fresh(ctoi_path, max_age_days):
                try:
                    _download_file([EXOFOP_CTOI_URL], ctoi_path, session=sess)
                except Exception:
                    pass  # CTOI is optional if ExoFOP is temporarily slow
            if refresh or not _is_fresh(conf_path, max_age_days):
                _download_file([NASA_CONFIRMED_URL], conf_path, session=sess)

        confirmed_map: dict[int, list[dict[str, Any]]] = {}
        if conf_path.is_file():
            df = pd.read_csv(conf_path, comment="#")
            if "tic_id" in df.columns:
                for row in df.itertuples(index=False):
                    raw_id = str(getattr(row, "tic_id", "")).replace("TIC", "").strip()
                    if not raw_id.isdigit():
                        continue
                    tic = int(raw_id)
                    confirmed_map.setdefault(tic, []).append(
                        {
                            "name": str(getattr(row, "pl_name", "")).strip(),
                            "period": _opt_float(getattr(row, "pl_orbper", None)),
                        }
                    )

        toi_map: dict[int, list[dict[str, Any]]] = {}
        if toi_path.is_file():
            df = pd.read_csv(toi_path, comment="#")
            # Support both NASA TAP columns (tid, toi, tfopwg_disp, pl_orbper) and ExoFOP CSV columns
            tic_col = "tid" if "tid" in df.columns else ("TIC ID" if "TIC ID" in df.columns else None)
            toi_col = "toi" if "toi" in df.columns else ("TOI" if "TOI" in df.columns else None)
            disp_col = "tfopwg_disp" if "tfopwg_disp" in df.columns else (
                "TFOPWG Disposition" if "TFOPWG Disposition" in df.columns else None
            )
            per_col = "pl_orbper" if "pl_orbper" in df.columns else (
                "Period (days)" if "Period (days)" in df.columns else None
            )
            if tic_col and toi_col:
                for _, r in df.iterrows():
                    try:
                        tic = int(r[tic_col])
                    except (TypeError, ValueError):
                        continue
                    toi_map.setdefault(tic, []).append(
                        {
                            "toi": str(r[toi_col]).strip(),
                            "disp": str(r[disp_col]).strip() if disp_col and pd.notna(r[disp_col]) else "",
                            "period": _opt_float(r[per_col]) if per_col else None,
                        }
                    )

        ctoi_map: dict[int, list[dict[str, Any]]] = {}
        if ctoi_path.is_file():
            df = pd.read_csv(ctoi_path, comment="#")
            if "TIC ID" in df.columns and "CTOI" in df.columns:
                per_col = "Period (days)" if "Period (days)" in df.columns else None
                disp_col = "TFOPWG Disposition" if "TFOPWG Disposition" in df.columns else None
                for _, r in df.iterrows():
                    try:
                        tic = int(r["TIC ID"])
                    except (TypeError, ValueError):
                        continue
                    ctoi_map.setdefault(tic, []).append(
                        {
                            "ctoi": str(r["CTOI"]).strip(),
                            "disp": str(r[disp_col]).strip() if disp_col and pd.notna(r[disp_col]) else "",
                            "period": _opt_float(r[per_col]) if per_col else None,
                        }
                    )

        return cls(confirmed=confirmed_map, tois=toi_map, ctois=ctoi_map)

    def match(self, tic: int, period: float) -> CatalogMatch:
        """Cross-match a TIC and period against confirmed planets, TOIs, and CTOIs."""
        t = int(tic)
        confs = self.confirmed.get(t, [])
        tois = self.tois.get(t, [])
        ctois = self.ctois.get(t, [])

        conf_names = [c["name"] for c in confs if c.get("name")]
        toi_ids = [x["toi"] for x in tois if x.get("toi")]
        ctoi_ids = [x["ctoi"] for x in ctois if x.get("ctoi")]
        disps = [x["disp"] for x in tois + ctois if x.get("disp")]

        if not confs and not tois and not ctois:
            return CatalogMatch(status="NEW")

        # Check whether the detected period actually matches an already-known signal on this star
        matched_p: list[float] = []
        conf_hit = False
        for c in confs:
            if c["period"] is None or _period_matches(period, c["period"]):
                conf_hit = True
                if c["period"] is not None:
                    matched_p.append(c["period"])

        toi_hit = False
        toi_fp = False
        for x in tois:
            if x["period"] is None or _period_matches(period, x["period"]):
                toi_hit = True
                if x["period"] is not None:
                    matched_p.append(x["period"])
                if x["disp"].upper() in ("FP", "FA"):
                    toi_fp = True

        ctoi_hit = False
        for x in ctois:
            if x["period"] is None or _period_matches(period, x["period"]):
                ctoi_hit = True
                if x["period"] is not None:
                    matched_p.append(x["period"])

        if conf_hit:
            status = "known_confirmed"
        elif toi_fp:
            status = "known_fp"
        elif toi_hit:
            status = "known_toi"
        elif ctoi_hit:
            status = "known_ctoi"
        else:
            # Known host star, but at an UNMATCHED period -> potential new sibling planet!
            status = "new_in_known_system"

        return CatalogMatch(
            status=status,
            confirmed_names=conf_names,
            tois=toi_ids,
            ctois=ctoi_ids,
            tfopwg_dispositions=disps,
            matched_periods=matched_p,
        )
