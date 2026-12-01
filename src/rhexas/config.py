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
class SearchConfig:
    procs: int = 0
    detrend_window_days: float = 0.75
    bin_minutes: float = 10.0
    min_points: int = 120
    outlier_sigma_upper: float = 4.0
    outlier_sigma_lower: float = 25.0
    period_min_days: float = 0.4
    period_max_days: float = 45.0
    n_periods: int = 40000
    durations_days: tuple[float, ...] = (0.03, 0.05, 0.08, 0.12, 0.18, 0.25)
    sde_min: float = 6.5
    snr_min: float = 7.0
    min_transits: int = 3
    max_depth: float = 0.08
    max_duration_fraction: float = 0.14
    enable_tls: bool = True


@dataclass(frozen=True)
class VetConfig:
    eb_depth_max: float = 0.03
    max_planet_rjup: float = 2.2
    odd_even_max_sigma: float = 3.0
    secondary_max_sigma: float = 3.0
    v_shape_max_ratio: float = 1.38
    tls_sde_min: float = 6.0
    centroid_max_sigma: float = 4.0
    centroid_max_px: float = 0.05
    crowdsap_min: float = 0.80
    gaia_radius_arcsec: float = 42.0
    gaia_ruwe_max: float = 1.4


@dataclass(frozen=True)
class SingleTransitConfig:
    durations_days: tuple[float, ...] = (0.06, 0.10, 0.15, 0.22, 0.32, 0.45)
    snr_min: float = 9.0
    depth_min: float = 0.0008
    depth_max: float = 0.06
    min_in_points: int = 5
    edge_buffer_days: float = 0.25
    min_symmetry: float = 0.45
    min_duo_period_days: float = 10.0
    max_dips_per_star: int = 3


@dataclass(frozen=True)
class AutopilotConfig:
    cohort: str = "mdwarf"
    batch_size: int = 20
    start_sector: int = 108
    min_sector: int = 1
    discover_scan_limit: int = 1000
    run_single_transit: bool = True
    auto_tpf_clean_candidates: bool = True
    pause_between_cycles_s: float = 2.0


@dataclass(frozen=True)
class Config:
    root: Path
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    fetch: FetchConfig = field(default_factory=FetchConfig)
    targets: TargetFilterConfig = field(default_factory=TargetFilterConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    vet: VetConfig = field(default_factory=VetConfig)
    single_transit: SingleTransitConfig = field(default_factory=SingleTransitConfig)
    autopilot: AutopilotConfig = field(default_factory=AutopilotConfig)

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
    srch_raw = raw.get("search", {})
    vet_raw = raw.get("vet", {})
    st_raw = raw.get("single_transit", {})
    ap_raw = raw.get("autopilot", {})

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

    durs_raw = srch_raw.get("durations_days")
    durations = tuple(float(x) for x in durs_raw) if durs_raw else SearchConfig.durations_days
    search = SearchConfig(
        procs=int(srch_raw.get("procs", 0)),
        detrend_window_days=float(srch_raw.get("detrend_window_days", 0.75)),
        bin_minutes=float(srch_raw.get("bin_minutes", 10.0)),
        min_points=int(srch_raw.get("min_points", 120)),
        outlier_sigma_upper=float(srch_raw.get("outlier_sigma_upper", 4.0)),
        outlier_sigma_lower=float(srch_raw.get("outlier_sigma_lower", 25.0)),
        period_min_days=float(srch_raw.get("period_min_days", 0.4)),
        period_max_days=float(srch_raw.get("period_max_days", 45.0)),
        n_periods=int(srch_raw.get("n_periods", 40000)),
        durations_days=durations,
        sde_min=float(srch_raw.get("sde_min", 6.5)),
        snr_min=float(srch_raw.get("snr_min", 7.0)),
        min_transits=int(srch_raw.get("min_transits", 3)),
        max_depth=float(srch_raw.get("max_depth", 0.08)),
        max_duration_fraction=float(srch_raw.get("max_duration_fraction", 0.14)),
        enable_tls=bool(srch_raw.get("enable_tls", True)),
    )

    vet = VetConfig(
        eb_depth_max=float(vet_raw.get("eb_depth_max", 0.03)),
        max_planet_rjup=float(vet_raw.get("max_planet_rjup", 2.2)),
        odd_even_max_sigma=float(vet_raw.get("odd_even_max_sigma", 3.0)),
        secondary_max_sigma=float(vet_raw.get("secondary_max_sigma", 3.0)),
        v_shape_max_ratio=float(vet_raw.get("v_shape_max_ratio", 1.38)),
        tls_sde_min=float(vet_raw.get("tls_sde_min", 6.0)),
        centroid_max_sigma=float(vet_raw.get("centroid_max_sigma", 4.0)),
        centroid_max_px=float(vet_raw.get("centroid_max_px", 0.05)),
        crowdsap_min=float(vet_raw.get("crowdsap_min", 0.80)),
        gaia_radius_arcsec=float(vet_raw.get("gaia_radius_arcsec", 42.0)),
        gaia_ruwe_max=float(vet_raw.get("gaia_ruwe_max", 1.4)),
    )

    st_durs_raw = st_raw.get("durations_days")
    st_durs = tuple(float(x) for x in st_durs_raw) if st_durs_raw else SingleTransitConfig.durations_days
    single_transit = SingleTransitConfig(
        durations_days=st_durs,
        snr_min=float(st_raw.get("snr_min", 9.0)),
        depth_min=float(st_raw.get("depth_min", 0.0008)),
        depth_max=float(st_raw.get("depth_max", 0.06)),
        min_in_points=int(st_raw.get("min_in_points", 5)),
        edge_buffer_days=float(st_raw.get("edge_buffer_days", 0.25)),
        min_symmetry=float(st_raw.get("min_symmetry", 0.45)),
        min_duo_period_days=float(st_raw.get("min_duo_period_days", 10.0)),
        max_dips_per_star=int(st_raw.get("max_dips_per_star", 3)),
    )

    autopilot = AutopilotConfig(
        cohort=str(ap_raw.get("cohort", "mdwarf")).strip(),
        batch_size=max(1, int(ap_raw.get("batch_size", 20))),
        start_sector=int(ap_raw.get("start_sector", 108)),
        min_sector=int(ap_raw.get("min_sector", 1)),
        discover_scan_limit=max(50, int(ap_raw.get("discover_scan_limit", 1000))),
        run_single_transit=bool(ap_raw.get("run_single_transit", True)),
        auto_tpf_clean_candidates=bool(ap_raw.get("auto_tpf_clean_candidates", True)),
        pause_between_cycles_s=max(0.0, float(ap_raw.get("pause_between_cycles_s", 2.0))),
    )

    return Config(
        root=root,
        archive=archive,
        fetch=fetch,
        targets=targets,
        search=search,
        vet=vet,
        single_transit=single_transit,
        autopilot=autopilot,
    )
