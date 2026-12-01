<p align="center"><img src="assets/triskelion.svg" width="110" alt="Mega Rhexas triskelion"></p>

# Mega Rhexas v2

Personal TESS exoplanet discovery system built from scratch for speed, scientific yield, and full local data ownership.

> The previous v0.9 codebase (including the old multi-user coordinator and desktop installer) is preserved on the `legacy-v0.9` branch.

## Architecture (v2)

- **Fast AWS S3 Open Data Archiver (`s3://stpubdata`)**: Pulls SPOC 2-minute (Sectors 1–108) and QLP FFI (Sectors 1–98) light curves directly from NASA/MAST's anonymous public S3 bucket with concurrent pooled downloads and automatic MAST HTTP fallback.
- **Compact Lossless Local Archive (`data/lightcurves/`)**: Distills raw FITS files in memory into atomic compressed `.npz` science files (~10× smaller on disk, ~20–50× faster to load) while preserving `TIME`, `PDCSAP`/`KSPSAP`, `SAP_FLUX`, `QUALITY`, centroids (`MOM_CENTR1/2` or `SAP_X/Y`), QLP multi-aperture flux, SPOC aperture masks, and stellar metadata. Everything stays local in `C:\mega-rhexas\data\` so future workflows can reprocess offline without re-downloading.
- **Single SQLite WAL Database (`data/rhexas.db`)**: Tracks prioritized M- and K-dwarf target cohorts, archived light-curve inventory, compression ratios, search runs, and candidate verdicts.

## Quick Start

```powershell
# Reinstall editable package if needed
venv\Scripts\pip.exe install -e ".[dev]"

# Check local archive status
venv\Scripts\rhexas.exe status

# Discover & prioritize M- and K-dwarfs from a TESS sector
venv\Scripts\rhexas.exe targets discover --sector 107 --scan-limit 500
venv\Scripts\rhexas.exe targets list --cohort mdwarf --limit 20

# Archive ALL available SPOC + QLP sectors for your top M-dwarfs
venv\Scripts\rhexas.exe fetch --cohort mdwarf --limit 25 --products spoc,qlp

# Inspect multi-sector stitched coverage for a star
venv\Scripts\rhexas.exe inspect 7723060

# Run multi-sector BLS -> TLS search + automatic vetting (TOI/CTOI/Confirmed + Gaia DR3)
venv\Scripts\rhexas.exe search --cohort mdwarf --auto-vet
venv\Scripts\rhexas.exe candidates

# Launch the real-time Mission Console & Candidate Workbench in your browser
venv\Scripts\rhexas.exe ui

# Deep hunting upgrades (long-period single/duo transits, TPF pixel diff, Bayesian FPP)
venv\Scripts\rhexas.exe single-transit --cohort mdwarf --auto-vet
venv\Scripts\rhexas.exe tpf-vet 3
venv\Scripts\rhexas.exe fpp 3

# Continuous Autopilot mode (hands-free discover -> S3 archive -> BLS+TLS -> single/duo -> vet -> FPP -> TPF)
venv\Scripts\rhexas.exe autopilot --cohort mdwarf --batch-size 20
```

## Roadmap

- **Phase 1 (Done)**: Clean v2 core, SQLite WAL inventory, M/K-dwarf target catalog builder, and fast S3/MAST compact local archive (SPOC + QLP).
- **Phase 2 (Done)**: Multi-sector gap-aware biweight detrending, multiprocessing two-pass BLS → TLS search engine, and automated vetting (NASA Confirmed/TOI + ExoFOP CTOI + Gaia DR3 blend/RUWE + EB/starspot/centroid checks).
- **Phase 3 (Done)**: FastAPI + WebSocket live Mission Console, interactive Candidate Workbench (odd/even phase fold, `0.5×/1×/2×P` toggle, individual transit stack, SPOC aperture & Gaia DR3 radar, keyboard triage, one-click discovery packet export), and Archive browser.
- **Phase 4 (Done)**: Single/duo-transit long-period hunter with multi-sector period-alias elimination, on-demand SPOC Target Pixel File (TPF) pixel-level difference imaging, and Bayesian FPP/NFPP scoring.
