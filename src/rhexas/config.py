"""Clean TOML + environment configuration for Mega Rhexas v2."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ArchiveConfig:
    data_dir: Path = Path("data")
    min_free_gb: float = 50.0
    max_archive_gb: float = 200.0


@dataclass(frozen=True)
class FetchConfig:
    source: str = "s3"
    concurrency: int = 16
    timeout_s: float = 60.0
    retries: int = 3
    products: tuple[str, ...] = ("spoc", "qlp")


@dataclass(frozen=True)
class TargetFilterConfig:
    teff_min: float = 2500.0
    teff_max: float = 5300.0
    tmag_max: float = 13.5
    radius_max: float = 0.85


@dataclass(frozen=True)
class Config:
    root: Path
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    fetch: FetchConfig = field(default_factory=FetchConfig)
    targets: TargetFilterConfig = field(default_factory=TargetFilterConfig)

    @property
    def data_dir(self) -> Path:
        p = self.archive.data_dir
        return p if p.is_absolute() else (self.root / p).resolve()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "rhexas.db"

    @property
    def lightcurves_dir(self) -> Path:
        return self.data_dir / "lightcurves"

    @property
    def catalogs_dir(self) -> Path:
        return self.data_dir / "catalogs"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.lightcurves_dir.mkdir(parents=True, exist_ok=True)
        self.catalogs_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)


def _find_config_path(explicit: Path | str | None = None) -> Path | None:
    if explicit is not None:
        p = Path(explicit)
        if not p.is_file():
            raise FileNotFoundError(f"Config file not found: {p}")
        return p.resolve()

    env_path = os.environ.get("RHEXAS_CONFIG")
    if env_path:
        p = Path(env_path)
        if not p.is_file():
            raise FileNotFoundError(f"RHEXAS_CONFIG not found: {p}")
        return p.resolve()

    cwd_toml = Path.cwd() / "rhexas.toml"
    if cwd_toml.is_file():
        return cwd_toml.resolve()

    # Fallback: walk up from package directory to project root
    pkg_root = Path(__file__).resolve().parents[2]
    root_toml = pkg_root / "rhexas.toml"
    if root_toml.is_file():
        return root_toml.resolve()
    return None


def _valid_products(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ("spoc", "qlp")
    out: list[str] = []
    for item in raw:
        val = str(item).strip().lower()
        if val not in ("spoc", "qlp"):
            raise ValueError(f"Unsupported light-curve product: {val!r} (expected 'spoc' or 'qlp')")
        if val not in out:
            out.append(val)
    return tuple(out) or ("spoc", "qlp")


def load_config(config_path: Path | str | None = None) -> Config:
    """Load configuration from rhexas.toml with optional env overrides."""
    path = _find_config_path(config_path)
    raw: dict[str, Any] = {}
    if path is not None:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        root = path.parent
    else:
        root = Path.cwd().resolve()

    arch_raw = raw.get("archive", {})
    fetch_raw = raw.get("fetch", {})
    tgt_raw = raw.get("targets", {})

    data_dir_str = os.environ.get("RHEXAS_DATA_DIR") or str(arch_raw.get("data_dir", "data"))
    archive = ArchiveConfig(
        data_dir=Path(data_dir_str),
        min_free_gb=float(arch_raw.get("min_free_gb", 50.0)),
        max_archive_gb=float(arch_raw.get("max_archive_gb", 200.0)),
    )

    source = str(fetch_raw.get("source", "s3")).strip().lower()
    if source not in ("s3", "mast"):
        raise ValueError(f"Unsupported fetch.source: {source!r} (expected 's3' or 'mast')")
    fetch = FetchConfig(
        source=source,
        concurrency=max(1, int(fetch_raw.get("concurrency", 16))),
        timeout_s=max(5.0, float(fetch_raw.get("timeout_s", 60.0))),
        retries=max(0, int(fetch_raw.get("retries", 3))),
        products=_valid_products(fetch_raw.get("products")),
    )

    targets = TargetFilterConfig(
        teff_min=float(tgt_raw.get("teff_min", 2500.0)),
        teff_max=float(tgt_raw.get("teff_max", 5300.0)),
        tmag_max=float(tgt_raw.get("tmag_max", 13.5)),
        radius_max=float(tgt_raw.get("radius_max", 0.85)),
    )

    return Config(root=root, archive=archive, fetch=fetch, targets=targets)
