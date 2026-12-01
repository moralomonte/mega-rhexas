"""Clean CLI for Mega Rhexas v2."""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from . import __version__
from .archive import load_lightcurve, stitch_records
from .autopilot import run_autopilot
from .config import Config, load_config
from .db import Database
from .fetch import (
    ArchiveFetcher,
    FetchItem,
    FetchSummary,
    discover_observations_for_tics,
    free_gb,
    list_sector_items_from_s3,
)
from .fpp import run_fpp_for_detection
from .search import DetectionCandidate, run_search
from .single_transit import SingleTransitResult, run_single_transit_search
from .targets import (
    add_custom_tics,
    discover_mk_dwarfs_in_sector,
    parse_tics_file,
    parse_tics_text,
)
from .tpf_vet import run_tpf_vetting_for_detection
from .vetting import run_vetting


def _fmt_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


def _parse_int_set(text: str | None) -> set[int] | None:
    if not text:
        return None
    return set(parse_tics_text(text))


def _parse_products(text: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if not text:
        return default
    out: list[str] = []
    for part in text.split(","):
        p = part.strip().lower()
        if not p:
            continue
        if p not in ("spoc", "qlp"):
            raise SystemExit(f"Unsupported product {p!r}; expected spoc and/or qlp")
        if p not in out:
            out.append(p)
    return tuple(out) or default


def _cmd_status(cfg: Config, db: Database, _args: argparse.Namespace) -> int:
    stats = db.archive_stats()
    fg = free_gb(cfg.data_dir)
    raw_b = stats["bytes_raw_fits"]
    arch_b = stats["bytes_archive"]
    ratio = (raw_b / arch_b) if arch_b > 0 else 0.0

    print(f"Mega Rhexas v{__version__}")
    print(f"  Data directory : {cfg.data_dir}")
    print(f"  Database       : {cfg.db_path}")
    print(f"  Disk free      : {fg:.1f} GB (guard: min {cfg.archive.min_free_gb:.0f} GB, cap {cfg.archive.max_archive_gb:.0f} GB)")
    print(f"  Targets        : {stats['targets_total']} total {stats['targets_by_cohort']}")
    print(
        f"  Light curves   : {stats['lightcurves_ok']} archived "
        f"({stats['unique_tics_archived']} unique TICs, {stats['multi_sector_tics']} multi-sector, "
        f"{stats['unique_sectors']} sectors)"
    )
    if stats["lightcurves_missing"] or stats["lightcurves_error"]:
        print(f"  Not archived   : {stats['lightcurves_missing']} missing, {stats['lightcurves_error']} errors")
    for prod, info in sorted(stats["by_product"].items()):
        pr = (info["bytes_raw_fits"] / info["bytes_archive"]) if info["bytes_archive"] > 0 else 0.0
        print(
            f"    - {prod.upper():<4}: {info['count']} files ({info['unique_tics']} TICs), "
            f"{_fmt_bytes(info['bytes_archive'])} archive vs {_fmt_bytes(info['bytes_raw_fits'])} raw ({pr:.1f}x)"
        )
    if arch_b > 0:
        print(f"  Total archive  : {_fmt_bytes(arch_b)} (from {_fmt_bytes(raw_b)} raw FITS, {ratio:.1f}x compression)")
    if stats.get("search_runs") or stats.get("detections_by_status"):
        print(f"  Search runs    : {stats['search_runs']}  detections={stats['detections_by_status']}")
    return 0


def _cmd_targets_discover(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    res = discover_mk_dwarfs_in_sector(
        cfg,
        db,
        sector=args.sector,
        product=args.product,
        scan_limit=args.scan_limit,
    )
    print(
        f"Sector {args.sector} ({args.product.upper()}): sampled {res['sector_sampled']} TICs, "
        f"enriched {res['tic_enriched']}, saved {res['saved']} targets "
        f"({res['mdwarf']} M-dwarfs, {res['kdwarf']} K-dwarfs)."
    )
    return 0


def _cmd_targets_add(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    tics: list[int] = []
    if args.tics:
        tics.extend(parse_tics_text(args.tics))
    if args.tics_file:
        tics.extend(parse_tics_file(args.tics_file))
    if not tics:
        print("No TIC IDs provided (use --tics or --tics-file).", file=sys.stderr)
        return 2
    n = add_custom_tics(db, tics, enrich=not args.no_enrich, cohort=args.cohort)
    print(f"Saved {n} target(s) into cohort '{args.cohort}'.")
    return 0


def _cmd_targets_list(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_targets(cohort=args.cohort, limit=args.limit)
    if not rows:
        print("No targets in database yet. Try: rhexas targets discover --sector 107")
        return 0
    print(f"{'TIC':>12}  {'COHORT':<7}  {'PRIO':>6}  {'TMAG':>6}  {'TEFF':>6}  {'RAD':>5}  {'DIST(pc)':>8}")
    for r in rows:
        tmag = f"{r['tmag']:.2f}" if r["tmag"] is not None else "-"
        teff = f"{r['teff']:.0f}" if r["teff"] is not None else "-"
        rad = f"{r['rad']:.2f}" if r["rad"] is not None else "-"
        dist = f"{r['dist']:.1f}" if r["dist"] is not None else "-"
        print(
            f"{r['tic']:>12}  {r['cohort']:<7}  {r['priority']:>6.1f}  "
            f"{tmag:>6}  {teff:>6}  {rad:>5}  {dist:>8}"
        )
    return 0


def _cmd_fetch(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    products = _parse_products(args.products, cfg.fetch.products)
    items: list[FetchItem] = []

    if args.sector is not None and not args.cohort and not args.all_sectors:
        # Direct S3 sector fetch
        tics_filter = _parse_int_set(args.tics)
        if args.tics_file:
            from_file = set(parse_tics_file(args.tics_file))
            tics_filter = (tics_filter | from_file) if tics_filter else from_file
        for prod in products:
            found = list_sector_items_from_s3(
                args.sector,
                product=prod,
                limit=args.limit,
                tics=tics_filter,
            )
            items.extend(found)
    else:
        # Target-centric multi-sector discovery via MAST CAOM -> S3 download
        tics: list[int] = []
        if args.tics:
            tics.extend(parse_tics_text(args.tics))
        if args.tics_file:
            tics.extend(parse_tics_file(args.tics_file))
        if not tics:
            tics = db.get_target_tics(cohort=args.cohort, limit=args.limit)
        if not tics:
            print("No targets selected. Add targets first or pass --sector / --tics.", file=sys.stderr)
            return 2

        sector_filter = _parse_int_set(args.sectors)
        if args.sector is not None:
            sector_filter = (sector_filter or set()) | {int(args.sector)}

        print(f"Resolving available {', '.join(p.upper() for p in products)} sectors for {len(tics)} target(s)...")
        items = discover_observations_for_tics(
            tics,
            products=products,
            sectors=sector_filter,
        )

    if not items:
        print("No matching light curves found to fetch.")
        return 0

    print(f"Fetching {len(items)} light curve(s) with concurrency={args.concurrency or cfg.fetch.concurrency} (source={cfg.fetch.source})...")
    if args.concurrency:
        from dataclasses import replace
        cfg = replace(cfg, fetch=replace(cfg.fetch, concurrency=max(1, int(args.concurrency))))

    last_print = [0]

    def _progress(s: FetchSummary) -> None:
        done = s.downloaded + s.missing + s.errors
        total = s.requested - s.skipped_cached
        if done == total or done - last_print[0] >= 10:
            last_print[0] = done
            rate = (s.downloaded / s.elapsed_s) if s.elapsed_s > 0 else 0.0
            print(
                f"  [{done}/{total}] ok={s.downloaded} missing={s.missing} err={s.errors} "
                f"({_fmt_bytes(s.bytes_archive)} archived, {rate:.1f} files/s)",
                flush=True,
            )

    fetcher = ArchiveFetcher(cfg, db)
    summary = fetcher.fetch_items(items, on_progress=_progress)

    ratio = (summary.bytes_raw_fits / summary.bytes_archive) if summary.bytes_archive > 0 else 0.0
    rate = (summary.downloaded / summary.elapsed_s) if summary.elapsed_s > 0 else 0.0
    print(
        f"Done in {summary.elapsed_s:.2f}s: downloaded={summary.downloaded}, "
        f"cached={summary.skipped_cached}, missing={summary.missing}, errors={summary.errors} "
        f"({rate:.1f} files/s)"
    )
    if summary.bytes_archive > 0:
        print(
            f"  Storage: {_fmt_bytes(summary.bytes_archive)} compressed archive "
            f"(from {_fmt_bytes(summary.bytes_raw_fits)} raw FITS, {ratio:.1f}x reduction)"
        )
    if summary.stopped_disk_limit:
        print("Stopped early: disk space or archive cap reached.", file=sys.stderr)
        return 2
    return 0


def _cmd_inspect(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_lightcurves_for_tic(args.tic, product=args.product)
    if not rows:
        print(f"No archived light curves for TIC {args.tic}.")
        return 1

    print(f"TIC {args.tic}: {len(rows)} archived light curve(s)")
    records = []
    for r in rows:
        full = cfg.lightcurves_dir / r["rel_path"]
        rec = load_lightcurve(full)
        records.append(rec)
        print(
            f"  S{rec.sector:04d} {rec.product.upper():<4}  pts={rec.n_points:>6}  "
            f"cadence={rec.meta.get('cadence_s')}s  "
            f"Tmag={rec.meta.get('tmag')}  Teff={rec.meta.get('teff')}  "
            f"archive={_fmt_bytes(r['bytes_archive'])} (raw {_fmt_bytes(r['bytes_raw_fits'])})"
        )

    t, f, _e, s = stitch_records(records)
    if len(t):
        span_days = float(t[-1] - t[0])
        unique_secs = sorted(set(int(x) for x in s))
        print(
            f"  Stitched: {len(t)} good points across {len(unique_secs)} sector(s) "
            f"{unique_secs}, baseline={span_days:.1f} days"
        )
    return 0


def _cmd_search(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    tics: list[int] | None = None
    if args.tics or args.tics_file:
        tics = []
        if args.tics:
            tics.extend(parse_tics_text(args.tics))
        if args.tics_file:
            tics.extend(parse_tics_file(args.tics_file))

    if args.no_tls:
        cfg = replace(cfg, search=replace(cfg.search, enable_tls=False))

    def _on_result(cand: DetectionCandidate, done: int, total: int) -> None:
        if cand.passed:
            tls_txt = f" TLS_SDE={cand.tls_sde:.1f}" if cand.tls_sde is not None else ""
            print(
                f"  [HIT {done}/{total}] TIC {cand.tic} ({len(cand.sectors)} sec, {cand.product}): "
                f"P={cand.period:.4f}d depth={cand.depth * 1e6:.0f}ppm SNR={cand.snr:.1f} "
                f"SDE={cand.sde:.1f} Ntr={cand.n_transits}{tls_txt}",
                flush=True,
            )
        elif done == total or done % 10 == 0:
            print(f"  [{done}/{total}] searched (last TIC {cand.tic})", flush=True)

    summary = run_search(
        cfg,
        db,
        tics=tics,
        cohort=args.cohort,
        limit=args.limit,
        procs=args.procs,
        run_name=args.name,
        prefer_product=args.prefer,
        on_result=_on_result,
    )
    print(
        f"Search run #{summary.run_id} finished in {summary.elapsed_s:.2f}s: "
        f"searched={summary.targets_searched}, skipped={summary.targets_skipped}, "
        f"hits={summary.candidates_found}, errors={summary.errors}"
    )

    if args.auto_vet and summary.candidates_found > 0:
        print("Running automated vetting on new detections...")
        reports = run_vetting(cfg, db, run_id=summary.run_id, only_pending=True, with_gaia=not args.no_gaia)
        for rep in reports:
            rp = f"{rep.rp_earth:.2f} R_e" if rep.rp_earth is not None else "?"
            flags = ", ".join(rep.hard_flags + rep.soft_flags) or "clean"
            print(
                f"  det#{rep.detection_id} TIC {rep.tic}: [{rep.verdict}] "
                f"score={rep.score:.1f} Rp={rp} ({flags})"
            )
    return 0


def _cmd_vet(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    reports = run_vetting(
        cfg,
        db,
        run_id=args.run_id,
        only_pending=not args.all,
        with_gaia=not args.no_gaia,
        refresh_catalogs=args.refresh_catalogs,
    )
    if not reports:
        print("No detections to vet.")
        return 0
    print(f"Vetted {len(reports)} detection(s):")
    for rep in reports:
        rp = f"{rep.rp_earth:.2f} R_e" if rep.rp_earth is not None else "-"
        flags = "; ".join(rep.hard_flags + rep.soft_flags) or "clean"
        print(
            f"  #{rep.detection_id:<4} TIC {rep.tic:<10}  {rep.verdict:<15}  "
            f"score={rep.score:>6.1f}  Rp={rp:<9}  {flags}"
        )
    return 0


def _cmd_candidates(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    rows = db.list_detections(run_id=args.run_id, vet_status=args.verdict, limit=args.limit)
    if not rows:
        print("No matching detections yet.")
        return 0
    print(
        f"{'ID':>4}  {'TIC':>10}  {'VERDICT':<15}  {'P(d)':>8}  {'DEPTH(ppm)':>10}  "
        f"{'SNR':>6}  {'SDE':>5}  {'TLS':>5}  {'RP(Re)':>6}  {'SECS':>4}  FLAGS"
    )
    for r in rows:
        secs = json.loads(r["sectors_json"]) if r.get("sectors_json") else []
        extra = json.loads(r["vet_json"]) if r.get("vet_json") else {}
        vet_info = extra.get("vetting") or {}
        rp = vet_info.get("rp_earth")
        rp_txt = f"{rp:.2f}" if rp is not None else "-"
        tls_txt = f"{r['tls_sde']:.1f}" if r.get("tls_sde") is not None else "-"
        flags = ", ".join((vet_info.get("hard_flags") or []) + (vet_info.get("soft_flags") or []))
        print(
            f"{r['id']:>4}  {r['tic']:>10}  {r['vet_status']:<15}  {r['period']:>8.4f}  "
            f"{r['depth'] * 1e6:>10.0f}  {r['snr']:>6.1f}  {r['sde']:>5.1f}  "
            f"{tls_txt:>5}  {rp_txt:>6}  {len(secs):>4}  {flags}"
        )
    return 0


def _cmd_ui(cfg: Config, _db: Database, args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit(
            'UI dependencies missing. Install with: pip install -e ".[ui]"'
        ) from exc

    from .web.app import create_app

    url = f"http://{args.host}:{args.port}"
    print(f"Starting Mega Rhexas v{__version__} Mission Console at {url}")
    if not args.no_browser:
        import threading
        import webbrowser

        def _open() -> None:
            import time
            time.sleep(1.0)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    app = create_app(cfg)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def _cmd_single_transit(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    tics: list[int] | None = None
    if args.tics or args.tics_file:
        tics = []
        if args.tics:
            tics.extend(parse_tics_text(args.tics))
        if args.tics_file:
            tics.extend(parse_tics_file(args.tics_file))

    def _on_res(res: SingleTransitResult, done: int, total: int) -> None:
        if res.passed and res.dips:
            d0 = res.dips[0]
            alias_txt = f" aliases={res.allowed_periods[:4]}" if res.allowed_periods else ""
            print(
                f"  [{res.kind.upper()} {done}/{total}] TIC {res.tic} S{d0.sector}: "
                f"t0={d0.t0:.4f} dur={d0.duration*24:.1f}h depth={d0.depth*1e6:.0f}ppm "
                f"SNR={d0.snr:.1f} sym={d0.symmetry_ratio:.2f}{alias_txt}",
                flush=True,
            )

    summary = run_single_transit_search(
        cfg,
        db,
        tics=tics,
        cohort=args.cohort,
        limit=args.limit,
        procs=args.procs,
        on_result=_on_res,
    )
    print(
        f"Single/duo-transit run #{summary.run_id} finished in {summary.elapsed_s:.2f}s: "
        f"searched={summary.targets_searched}, single={summary.single_found}, "
        f"duo={summary.duo_found}, errors={summary.errors}"
    )
    if args.auto_vet and (summary.single_found + summary.duo_found) > 0:
        reports = run_vetting(cfg, db, run_id=summary.run_id, only_pending=True, with_gaia=not args.no_gaia)
        for rep in reports:
            print(f"  det#{rep.detection_id} TIC {rep.tic}: [{rep.verdict}] score={rep.score:.1f}")
    return 0


def _cmd_tpf_vet(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    res = run_tpf_vetting_for_detection(cfg, db, args.detection_id, sector=args.sector)
    print(
        f"TPF Difference Image — TIC {res.tic} Sector {res.sector} ({res.tpf_file}):\n"
        f"  Verdict       : {res.verdict}\n"
        f"  Frames        : {res.n_in_frames} in-transit, {res.n_out_frames} out-of-transit\n"
        f"  Peak Diff SNR : {res.peak_snr:.2f}\n"
        f"  Target PSF    : row={res.target_row:.2f}, col={res.target_col:.2f}\n"
        f"  Diff Peak     : row={res.diff_row:.2f}, col={res.diff_col:.2f}\n"
        f"  Offset        : {res.offset_px:.3f} px ({res.offset_arcsec:.1f}\")"
    )
    return 0


def _cmd_fpp(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    rep = run_fpp_for_detection(db, args.detection_id)
    print(
        f"Bayesian FPP Report ({rep.engine}) — det#{rep.detection_id} TIC {rep.tic}:\n"
        f"  Disposition : {rep.disposition}\n"
        f"  P(Planet)   : {rep.p_tp*100:.2f}%\n"
        f"  FPP         : {rep.fpp*100:.3f}%  (EB={rep.p_eb*100:.2f}%, BEB={rep.p_beb*100:.2f}%, NEB={rep.p_neb*100:.2f}%)\n"
        f"  NFPP        : {rep.nfpp*100:.3f}%"
    )
    for note in rep.evidence_notes:
        print(f"    - {note}")
    return 0


def _cmd_autopilot(cfg: Config, db: Database, args: argparse.Namespace) -> int:
    import signal

    stop_flag = [False]

    def _on_sigint(_sig, _frame) -> None:
        if not stop_flag[0]:
            print("\nCtrl+C received — finishing current step cleanly...", flush=True)
            stop_flag[0] = True

    prev = signal.signal(signal.SIGINT, _on_sigint)
    try:
        summary = run_autopilot(
            cfg,
            db,
            cohort=args.cohort,
            batch_size=args.batch_size,
            max_cycles=args.max_cycles,
            run_single_transit=not args.no_single_transit,
            auto_tpf=not args.no_tpf,
            with_gaia=not args.no_gaia,
            enable_tls=not args.no_tls,
            stop_check=lambda: stop_flag[0],
            on_log=lambda msg, lvl: print(f"[{lvl.upper()}] {msg}", flush=True),
        )
    finally:
        signal.signal(signal.SIGINT, prev)

    print(
        f"Autopilot finished ({summary.stopped_reason}) in {summary.elapsed_s:.1f}s: "
        f"cycles={summary.cycles_completed}, sectors={summary.sectors_discovered}, "
        f"archived={summary.files_archived}, searched_bls={summary.stars_searched_bls}, "
        f"hits={summary.hits_total}, clean_new={summary.clean_candidates}, tpf={summary.tpf_verified}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rhexas",
        description="Mega Rhexas v2 — personal TESS exoplanet discovery system.",
    )
    p.add_argument("--version", action="version", version=f"mega-rhexas {__version__}")
    p.add_argument("--config", type=Path, default=None, help="Path to rhexas.toml")

    sub = p.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Show local archive, target catalog, and disk stats")
    p_status.set_defaults(handler=_cmd_status)

    # targets subcommands
    p_tgt = sub.add_parser("targets", help="Manage prioritized M/K-dwarf and custom targets")
    tgt_sub = p_tgt.add_subparsers(dest="targets_cmd", required=True)

    p_disc = tgt_sub.add_parser("discover", help="Discover M/K-dwarfs from an S3 sector + MAST TIC")
    p_disc.add_argument("--sector", type=int, required=True, help="TESS sector number (e.g. 107)")
    p_disc.add_argument("--product", choices=("spoc", "qlp"), default="spoc")
    p_disc.add_argument("--scan-limit", type=int, default=1000, help="Max sector TICs to sample & enrich")
    p_disc.set_defaults(handler=_cmd_targets_discover)

    p_add = tgt_sub.add_parser("add", help="Add custom TIC IDs to the catalog")
    p_add.add_argument("--tics", help="Comma/space-separated TIC IDs")
    p_add.add_argument("--tics-file", type=Path, help="File with TIC IDs")
    p_add.add_argument("--cohort", default="auto", help="Cohort label (default: auto-classify mdwarf/kdwarf/other)")
    p_add.add_argument("--no-enrich", action="store_true", help="Skip MAST TIC stellar metadata lookup")
    p_add.set_defaults(handler=_cmd_targets_add)

    p_list = tgt_sub.add_parser("list", help="List prioritized targets in the database")
    p_list.add_argument("--cohort", default=None, help="Filter by cohort (mdwarf, kdwarf, custom, other)")
    p_list.add_argument("--limit", type=int, default=25)
    p_list.set_defaults(handler=_cmd_targets_list)

    # fetch
    p_fetch = sub.add_parser("fetch", help="Download and archive light curves from AWS S3 (with MAST fallback)")
    p_fetch.add_argument("--sector", type=int, default=None, help="Single TESS sector (direct S3 mode)")
    p_fetch.add_argument("--sectors", default=None, help="Comma-separated sector filter for target mode")
    p_fetch.add_argument("--cohort", default=None, help="Fetch targets from cohort (e.g. mdwarf, kdwarf)")
    p_fetch.add_argument("--all-sectors", action="store_true", help="Discover all sectors for selected TICs")
    p_fetch.add_argument("--tics", default=None, help="Comma/space-separated TIC IDs")
    p_fetch.add_argument("--tics-file", type=Path, default=None, help="File with TIC IDs")
    p_fetch.add_argument("--products", default=None, help="Comma-separated products: spoc,qlp")
    p_fetch.add_argument("--limit", type=int, default=None, help="Max targets or files to fetch")
    p_fetch.add_argument("--concurrency", type=int, default=None, help="Override concurrent download workers")
    p_fetch.set_defaults(handler=_cmd_fetch)

    # inspect
    p_insp = sub.add_parser("inspect", help="Inspect archived light curves and stitched baseline for a TIC")
    p_insp.add_argument("tic", type=int, help="TIC ID")
    p_insp.add_argument("--product", choices=("spoc", "qlp"), default=None)
    p_insp.set_defaults(handler=_cmd_inspect)

    # search
    p_srch = sub.add_parser("search", help="Run multi-sector BLS -> TLS transit search on archived targets")
    p_srch.add_argument("--cohort", default=None, help="Filter archived targets by cohort (e.g. mdwarf, kdwarf)")
    p_srch.add_argument("--tics", default=None, help="Comma/space-separated TIC IDs to search")
    p_srch.add_argument("--tics-file", type=Path, default=None, help="File with TIC IDs to search")
    p_srch.add_argument("--limit", type=int, default=None, help="Max targets to search")
    p_srch.add_argument("--procs", type=int, default=None, help="Worker processes (default: auto)")
    p_srch.add_argument("--prefer", choices=("spoc", "qlp"), default="spoc", help="Preferred product on overlapping sectors")
    p_srch.add_argument("--name", default=None, help="Optional label for this search run")
    p_srch.add_argument("--no-tls", action="store_true", help="Skip TLS refinement on BLS hits")
    p_srch.add_argument("--auto-vet", action="store_true", help="Automatically run vetting after search completes")
    p_srch.add_argument("--no-gaia", action="store_true", help="Skip Gaia DR3 query when --auto-vet is used")
    p_srch.set_defaults(handler=_cmd_search)

    # vet
    p_vet = sub.add_parser("vet", help="Run automated vetting (TOI/CTOI/Confirmed + Gaia DR3 + EB/centroid checks)")
    p_vet.add_argument("--run-id", type=int, default=None, help="Limit to a specific search run ID")
    p_vet.add_argument("--all", action="store_true", help="Re-vet already vetted detections too")
    p_vet.add_argument("--no-gaia", action="store_true", help="Skip online Gaia DR3 cone lookup")
    p_vet.add_argument("--refresh-catalogs", action="store_true", help="Force refresh of TOI/CTOI/Confirmed catalogs")
    p_vet.set_defaults(handler=_cmd_vet)

    # candidates
    p_cand = sub.add_parser("candidates", help="List detected transit candidates and vetting verdicts")
    p_cand.add_argument("--run-id", type=int, default=None, help="Filter by search run ID")
    p_cand.add_argument("--verdict", default=None, help="Filter by vet_status (candidate, ambiguous, likely_fp, known_confirmed, ...)")
    p_cand.add_argument("--limit", type=int, default=25)
    p_cand.set_defaults(handler=_cmd_candidates)

    # ui
    p_ui = sub.add_parser("ui", help="Launch the real-time Mission Console and Candidate Workbench web app")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8080, help="Port (default: 8080)")
    p_ui.add_argument("--no-browser", action="store_true", help="Do not auto-open browser window")
    p_ui.set_defaults(handler=_cmd_ui)

    # single-transit
    p_st = sub.add_parser("single-transit", help="Hunt long-period single- and duo-transit events across archived stars")
    p_st.add_argument("--cohort", default=None, help="Filter archived targets by cohort")
    p_st.add_argument("--tics", default=None, help="Comma/space-separated TIC IDs")
    p_st.add_argument("--tics-file", type=Path, default=None, help="File with TIC IDs")
    p_st.add_argument("--limit", type=int, default=None, help="Max targets to scan")
    p_st.add_argument("--procs", type=int, default=None, help="Worker processes")
    p_st.add_argument("--auto-vet", action="store_true", help="Automatically vet single/duo detections")
    p_st.add_argument("--no-gaia", action="store_true", help="Skip Gaia DR3 query during --auto-vet")
    p_st.set_defaults(handler=_cmd_single_transit)

    # tpf-vet
    p_tpf = sub.add_parser("tpf-vet", help="On-demand SPOC Target Pixel File (TPF) difference imaging for a detection")
    p_tpf.add_argument("detection_id", type=int, help="Detection ID from `rhexas candidates`")
    p_tpf.add_argument("--sector", type=int, default=None, help="Specific SPOC sector (default: latest SPOC sector)")
    p_tpf.set_defaults(handler=_cmd_tpf_vet)

    # fpp
    p_fpp = sub.add_parser("fpp", help="Compute Bayesian False-Positive Probability (FPP/NFPP) for a detection")
    p_fpp.add_argument("detection_id", type=int, help="Detection ID from `rhexas candidates`")
    p_fpp.set_defaults(handler=_cmd_fpp)

    # autopilot
    p_ap = sub.add_parser(
        "autopilot",
        help="Continuous autonomous observatory loop: discover -> S3 fetch -> BLS+TLS -> single/duo -> vet -> FPP -> TPF",
    )
    p_ap.add_argument("--cohort", default=None, help="Target cohort (default from rhexas.toml, e.g. mdwarf; '' for all)")
    p_ap.add_argument("--batch-size", type=int, default=None, help="Targets per cycle (default: 20)")
    p_ap.add_argument("--max-cycles", type=int, default=None, help="Stop after N cycles (default: run continuously)")
    p_ap.add_argument("--no-single-transit", action="store_true", help="Skip long-period single/duo-transit pass")
    p_ap.add_argument("--no-tpf", action="store_true", help="Skip auto-TPF pixel diff on clean NEW candidates")
    p_ap.add_argument("--no-gaia", action="store_true", help="Skip Gaia DR3 cone lookup during auto-vet")
    p_ap.add_argument("--no-tls", action="store_true", help="Skip TLS refinement")
    p_ap.set_defaults(handler=_cmd_autopilot)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    return int(args.handler(cfg, db, args))
