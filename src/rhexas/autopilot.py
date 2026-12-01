"""Continuous autonomous observatory loop (Autopilot) for Mega Rhexas v2.

Self-feeds through:
  1. Discover fresh M/K-dwarfs from the next unscanned TESS sector (SPOC -> QLP FFI)
     whenever the local catalog runs low on unfetched targets.
  2. Archive the top prioritized batch (all available SPOC + QLP sectors) straight
     from AWS S3 into the compact local .npz archive (respecting disk guards).
  3. Run multi-sector BLS -> TLS search on newly archived / unsearched targets.
  4. Optionally run the long-period single/duo-transit hunter.
  5. Automatically vet new hits (NASA Confirmed/TOI/CTOI + Gaia DR3), score
     Bayesian FPP/NFPP, and run on-demand TPF Pixel Difference Imaging on any
     clean NEW planet candidate!
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from .config import Config
from .db import Database
from .fetch import ArchiveFetcher, FetchSummary, discover_observations_for_tics
from .fpp import run_fpp_for_detection
from .search import DetectionCandidate, run_search
from .single_transit import SingleTransitResult, run_single_transit_search
from .targets import discover_mk_dwarfs_in_sector
from .tpf_vet import run_tpf_vetting_for_detection
from .vetting import run_vetting

QLP_MAX_SECTOR = 98


@dataclass
class AutopilotSummary:
    cycles_completed: int = 0
    sectors_discovered: int = 0
    targets_discovered: int = 0
    files_archived: int = 0
    stars_searched_bls: int = 0
    stars_searched_single: int = 0
    hits_total: int = 0
    clean_candidates: int = 0
    tpf_verified: int = 0
    stopped_reason: str = "completed"
    elapsed_s: float = 0.0


def pick_next_unscanned_sector(
    db: Database,
    *,
    start_sector: int = 108,
    min_sector: int = 1,
) -> tuple[int, str] | None:
    """Walk backwards through SPOC sectors (start -> min), then QLP FFI sectors (98 -> min)."""
    spoc_done = db.get_scanned_sectors(product="spoc")
    for sec in range(start_sector, min_sector - 1, -1):
        if sec not in spoc_done:
            return sec, "spoc"

    qlp_done = db.get_scanned_sectors(product="qlp")
    qlp_start = min(start_sector, QLP_MAX_SECTOR)
    for sec in range(qlp_start, min_sector - 1, -1):
        if sec not in qlp_done:
            return sec, "qlp"
    return None


def run_autopilot(
    cfg: Config,
    db: Database,
    *,
    cohort: str | None = None,
    batch_size: int | None = None,
    max_cycles: int | None = None,
    run_single_transit: bool | None = None,
    auto_tpf: bool | None = None,
    with_gaia: bool = True,
    enable_tls: bool = True,
    stop_check: Callable[[], bool] | None = None,
    on_status: Callable[[str, int, int, int], None] | None = None,
    on_log: Callable[[str, str], None] | None = None,
    on_star: Callable[[DetectionCandidate, int, int], None] | None = None,
    on_stage: Callable[[str, str, str], None] | None = None,
    on_check: Callable[[dict[str, Any]], None] | None = None,
) -> AutopilotSummary:
    """Run the self-feeding discover -> fetch -> search -> vet -> FPP -> TPF loop."""
    t0 = time.perf_counter()
    ap = cfg.autopilot
    eff_cohort = ap.cohort if cohort is None else cohort
    eff_cohort = eff_cohort or None
    eff_batch = batch_size if batch_size is not None else ap.batch_size
    eff_single = ap.run_single_transit if run_single_transit is None else run_single_transit
    eff_tpf = ap.auto_tpf_clean_candidates if auto_tpf is None else auto_tpf

    summary = AutopilotSummary()

    def _stopped() -> bool:
        return stop_check is not None and stop_check()

    def _log(msg: str, level: str = "info") -> None:
        if on_log is not None:
            on_log(msg, level)

    def _status(msg: str, done: int = 0, total: int = 0) -> None:
        if on_status is not None:
            on_status(msg, done, total, summary.hits_total)

    def _stage(stage: str, state: str, detail: str = "") -> None:
        if on_stage is not None:
            on_stage(stage, state, detail)

    def _check(kind: str, target: str, detail: str, outcome: str, *, det_id: int | None = None) -> None:
        if on_check is not None:
            on_check({"kind": kind, "target": target, "detail": detail, "outcome": outcome, "det_id": det_id})

    while not _stopped():
        if max_cycles is not None and summary.cycles_completed >= max_cycles:
            summary.stopped_reason = "max_cycles"
            break

        cycle_num = summary.cycles_completed + 1
        _log(f"Autopilot cycle #{cycle_num} starting (cohort={eff_cohort or 'all'}, batch={eff_batch})")
        for st_name in ("discover", "fetch", "bls", "single", "vet", "tpf"):
            _stage(st_name, "pending", f"Cycle #{cycle_num}")

        # 1. Check if we already have unsearched archived stars before downloading more
        pending_bls = db.list_unsearched_archived_tics(cohort=eff_cohort, mode="bls", limit=eff_batch)

        if pending_bls:
            _stage("discover", "done", "Catalog ready")
            _stage("fetch", "done", f"{len(pending_bls)} archived ready")
        else:
            # 2. Ensure we have unfetched targets in the catalog; discover from next unscanned S3 sector if needed
            unfetched = db.list_unfetched_targets(cohort=eff_cohort, limit=eff_batch)
            discover_attempts = 0
            while len(unfetched) < eff_batch and not _stopped() and discover_attempts < 5:
                nxt = pick_next_unscanned_sector(
                    db,
                    start_sector=ap.start_sector,
                    min_sector=ap.min_sector,
                )
                if nxt is None:
                    break
                sec, prod = nxt
                discover_attempts += 1
                _stage("discover", "active", f"Sector {sec} ({prod.upper()})")
                _status(f"Cycle #{cycle_num}: discovering M/K-dwarfs in Sector {sec} ({prod.upper()})...", 0, 1)
                _log(f"Discovering targets in Sector {sec} ({prod.upper()}, limit={ap.discover_scan_limit})...")
                res_disc = discover_mk_dwarfs_in_sector(
                    cfg,
                    db,
                    sector=sec,
                    product=prod,
                    scan_limit=ap.discover_scan_limit,
                )
                db.record_sector_scan(
                    sector=sec,
                    product=prod,
                    sampled_count=res_disc["sector_sampled"],
                    targets_saved=res_disc["saved"],
                )
                summary.sectors_discovered += 1
                summary.targets_discovered += res_disc["saved"]
                _check(
                    "DISCOVER",
                    f"Sector {sec} ({prod.upper()})",
                    f"Sampled {res_disc['sector_sampled']} TICs -> {res_disc['mdwarf']} M-dwarfs, {res_disc['kdwarf']} K-dwarfs",
                    "done",
                )
                _log(
                    f"Sector {sec} ({prod.upper()}): saved {res_disc['saved']} targets "
                    f"({res_disc['mdwarf']} M-dwarfs, {res_disc['kdwarf']} K-dwarfs)"
                )
                unfetched = db.list_unfetched_targets(cohort=eff_cohort, limit=eff_batch)

            _stage("discover", "done", f"{len(unfetched)} queued")

            if _stopped():
                summary.stopped_reason = "stopped"
                break

            if not unfetched:
                summary.stopped_reason = "catalog_exhausted"
                _log("No unfetched targets remaining across scanned sectors.", level="warn")
                break

            # 3. Fetch all SPOC + QLP sectors for this batch from AWS S3
            _stage("fetch", "active", f"Resolving {len(unfetched)} stars")
            _status(f"Cycle #{cycle_num}: resolving S3 sectors for {len(unfetched)} targets...", 0, len(unfetched))
            items = discover_observations_for_tics(unfetched, products=cfg.fetch.products)
            db.mark_fetch_attempted(unfetched)

            if items and not _stopped():
                fetcher = ArchiveFetcher(cfg, db)

                def _on_fetch(fs: FetchSummary) -> None:
                    if _stopped():
                        fetcher._stop_event.set()
                    done = fs.downloaded + fs.skipped_cached + fs.missing + fs.errors
                    _stage("fetch", "active", f"{done}/{fs.requested} files")
                    _status(
                        f"Cycle #{cycle_num}: S3 archiving {done}/{fs.requested} ({fs.downloaded} new)",
                        done,
                        fs.requested,
                    )

                fsum = fetcher.fetch_items(items, on_progress=_on_fetch)
                summary.files_archived += fsum.downloaded
                _stage("fetch", "done", f"+{fsum.downloaded} files ({fsum.elapsed_s:.1f}s)")
                _check(
                    "S3 FETCH",
                    f"{len(unfetched)} targets",
                    f"{fsum.downloaded} new, {fsum.skipped_cached} cached, {fsum.missing} missing ({fsum.elapsed_s:.1f}s)",
                    "done",
                )
                _log(
                    f"Cycle #{cycle_num} S3 fetch: {fsum.downloaded} new, {fsum.skipped_cached} cached, "
                    f"{fsum.missing} missing in {fsum.elapsed_s:.1f}s"
                )
                if fsum.stopped_disk_limit:
                    summary.stopped_reason = "disk_limit"
                    _log("Autopilot paused: local disk space or archive cap reached.", level="warn")
                    break
            else:
                _stage("fetch", "done", "0 new files")

            pending_bls = db.list_unsearched_archived_tics(cohort=eff_cohort, mode="bls", limit=eff_batch)

        if _stopped():
            summary.stopped_reason = "stopped"
            break

        # 4. Run multi-sector BLS -> TLS search on the batch
        if pending_bls:
            from dataclasses import replace

            _stage("bls", "active", f"0/{len(pending_bls)} stars")
            run_cfg = replace(cfg, search=replace(cfg.search, enable_tls=enable_tls))
            scanned_pairs: list[tuple[int, int]] = []

            def _on_bls(cand: DetectionCandidate, done: int, total: int) -> None:
                scanned_pairs.append((cand.tic, max(1, len(cand.sectors))))
                _stage("bls", "active", f"{done}/{total} · TIC {cand.tic}")
                tls_str = f" · TLS {cand.tls_sde:.1f}" if cand.tls_sde is not None else ""
                if cand.passed:
                    summary.hits_total += 1
                    _check(
                        "BLS→TLS",
                        f"TIC {cand.tic}",
                        f"{len(cand.sectors)} sec · P={cand.period:.4f}d · {cand.depth*1e6:.0f}ppm · SNR {cand.snr:.1f} · SDE {cand.sde:.1f}{tls_str}",
                        "hit",
                    )
                    _log(
                        f"BLS HIT: TIC {cand.tic} P={cand.period:.4f}d depth={cand.depth*1e6:.0f}ppm "
                        f"SNR={cand.snr:.1f} SDE={cand.sde:.1f}"
                        + (f" TLS={cand.tls_sde:.1f}" if cand.tls_sde is not None else ""),
                        level="hit",
                    )
                else:
                    _check(
                        "BLS→TLS",
                        f"TIC {cand.tic}",
                        f"{len(cand.sectors)} sec ({cand.baseline_days:.0f}d) · max SNR {cand.snr:.1f} · SDE {cand.sde:.1f}",
                        "quiet",
                    )
                _status(f"Cycle #{cycle_num}: BLS→TLS searching TIC {cand.tic} ({done}/{total})", done, total)
                if on_star is not None:
                    on_star(cand, done, total)

            s_bls = run_search(
                run_cfg,
                db,
                tics=pending_bls,
                run_name=f"autopilot-bls-c{cycle_num}",
                include_preview=on_star is not None,
                stop_check=_stopped,
                on_result=_on_bls,
            )
            db.mark_targets_searched(scanned_pairs, mode="bls")
            summary.stars_searched_bls += s_bls.targets_searched
            _stage("bls", "done", f"{s_bls.targets_searched} stars · {s_bls.candidates_found} hit(s)")
            _log(
                f"Cycle #{cycle_num} BLS→TLS: searched {s_bls.targets_searched} stars in "
                f"{s_bls.elapsed_s:.1f}s ({s_bls.candidates_found} hit(s))"
            )
        else:
            _stage("bls", "done", "0 pending")

        if _stopped():
            summary.stopped_reason = "stopped"
            break

        # 5. Optional long-period Single/Duo-Transit pass
        if eff_single:
            pending_st = db.list_unsearched_archived_tics(cohort=eff_cohort, mode="single", limit=eff_batch)
            if pending_st:
                _stage("single", "active", f"0/{len(pending_st)} stars")
                st_pairs: list[tuple[int, int]] = []

                def _on_st(res: SingleTransitResult, done: int, total: int) -> None:
                    st_pairs.append((res.tic, max(1, len(res.sectors))))
                    _stage("single", "active", f"{done}/{total} · TIC {res.tic}")
                    if res.passed and res.dips:
                        summary.hits_total += 1
                        d0 = res.dips[0]
                        _check(
                            "SINGLE/DUO",
                            f"TIC {res.tic}",
                            f"{res.kind} S{d0.sector} · dur {d0.duration*24:.1f}h · {d0.depth*1e6:.0f}ppm · SNR {d0.snr:.1f}",
                            "hit",
                        )
                        _log(
                            f"{res.kind.upper()} HIT: TIC {res.tic} S{d0.sector} "
                            f"dur={d0.duration*24:.1f}h depth={d0.depth*1e6:.0f}ppm SNR={d0.snr:.1f}",
                            level="hit",
                        )
                    else:
                        _check(
                            "SINGLE/DUO",
                            f"TIC {res.tic}",
                            f"{len(res.sectors)} sec · no isolated long-period dip",
                            "quiet",
                        )
                    _status(f"Cycle #{cycle_num}: Single/Duo hunt TIC {res.tic} ({done}/{total})", done, total)

                s_st = run_single_transit_search(
                    cfg,
                    db,
                    tics=pending_st,
                    stop_check=_stopped,
                    on_result=_on_st,
                )
                db.mark_targets_searched(st_pairs, mode="single")
                summary.stars_searched_single += s_st.targets_searched
                _stage("single", "done", f"{s_st.targets_searched} stars · {s_st.single_found + s_st.duo_found} dip(s)")
            else:
                _stage("single", "done", "0 pending")
        else:
            _stage("single", "skipped", "Disabled")

        if _stopped():
            summary.stopped_reason = "stopped"
            break

        # 6. Auto-Vet + Bayesian FPP + On-Demand TPF Pixel Difference Imaging for clean NEW candidates
        pending_dets = db.list_detections(only_pending=True)
        if pending_dets:
            _stage("vet", "active", f"{len(pending_dets)} detection(s)")
            _status(f"Cycle #{cycle_num}: vetting {len(pending_dets)} new detection(s)...", 0, len(pending_dets))
            reps = run_vetting(cfg, db, only_pending=True, with_gaia=with_gaia)
            n_tpf_ran = 0
            for idx_r, rep in enumerate(reps, start=1):
                if _stopped():
                    break
                fpp_rep = run_fpp_for_detection(db, rep.detection_id)
                rp_txt = f"Rp={rep.rp_earth:.2f} R⊕ · " if rep.rp_earth is not None else ""
                _check(
                    "VET+FPP",
                    f"TIC {rep.tic}",
                    f"{rp_txt}P(Planet)={fpp_rep.p_tp*100:.1f}% · FPP={fpp_rep.fpp*100:.2f}% · {rep.catalog_status}",
                    rep.verdict,
                    det_id=rep.detection_id,
                )
                if rep.verdict == "candidate":
                    summary.clean_candidates += 1
                    _log(
                        f"NEW CANDIDATE: det#{rep.detection_id} TIC {rep.tic} "
                        f"Rp={rep.rp_earth} R_e, P(Planet)={fpp_rep.p_tp*100:.1f}%",
                        level="hit",
                    )
                    if eff_tpf:
                        try:
                            _stage("tpf", "active", f"TIC {rep.tic}")
                            _status(
                                f"Cycle #{cycle_num}: TPF pixel diff on NEW candidate TIC {rep.tic}...",
                                idx_r,
                                len(reps),
                            )
                            tpf_res = run_tpf_vetting_for_detection(cfg, db, rep.detection_id)
                            fpp_rep = run_fpp_for_detection(db, rep.detection_id)
                            summary.tpf_verified += 1
                            n_tpf_ran += 1
                            _check(
                                "TPF DIFF",
                                f"TIC {rep.tic}",
                                f"S{tpf_res.sector} · offset {tpf_res.offset_px}px ({tpf_res.offset_arcsec}\") · SNR {tpf_res.peak_snr} · FPP {fpp_rep.fpp*100:.2f}%",
                                tpf_res.verdict,
                                det_id=rep.detection_id,
                            )
                            _log(
                                f"TPF AUTO-CHECK TIC {rep.tic} S{tpf_res.sector}: {tpf_res.verdict} "
                                f"(offset={tpf_res.offset_px}px) -> FPP={fpp_rep.fpp*100:.2f}%",
                                level="hit" if tpf_res.verdict == "on_target" else "warn",
                            )
                        except Exception as exc:
                            _log(f"TPF skipped for TIC {rep.tic}: {exc}", level="warn")
            _stage("vet", "done", f"{len(reps)} vetted")
            _stage("tpf", "done" if n_tpf_ran else "skipped", f"{n_tpf_ran} verified" if n_tpf_ran else "No clean NEW hits")
        else:
            _stage("vet", "done", "0 hits to vet")
            _stage("tpf", "skipped", "No clean NEW hits")

        summary.cycles_completed += 1
        if max_cycles is not None and summary.cycles_completed >= max_cycles:
            summary.stopped_reason = "max_cycles"
            break

        if ap.pause_between_cycles_s > 0 and not _stopped():
            deadline = time.monotonic() + ap.pause_between_cycles_s
            while time.monotonic() < deadline and not _stopped():
                time.sleep(0.25)

    if _stopped() and summary.stopped_reason == "completed":
        summary.stopped_reason = "stopped"
    summary.elapsed_s = time.perf_counter() - t0
    return summary
