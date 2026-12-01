"""Decoupled background job manager and WebSocket live event hub.

Guarantees that UI rendering or slow browser tabs NEVER backpressure or stall
the science workers: each subscriber gets a small bounded asyncio queue and
oldest visual frames are dropped if a client falls behind.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

from ..autopilot import run_autopilot
from ..config import Config
from ..db import Database, utcnow_iso
from ..fetch import (
    ArchiveFetcher,
    FetchSummary,
    discover_observations_for_tics,
    list_sector_items_from_s3,
)
from ..search import DetectionCandidate, run_search
from ..single_transit import SingleTransitResult, run_single_transit_search
from ..targets import discover_mk_dwarfs_in_sector, parse_tics_text
from ..vetting import run_vetting


@dataclass
class JobState:
    status: str = "idle"  # "idle", "running", "stopping", "completed", "stopped", "error"
    kind: str | None = None  # "discover", "fetch", "search", "vet"
    label: str = ""
    done: int = 0
    total: int = 0
    hits: int = 0
    rate: float = 0.0
    started_at: str | None = None
    finished_at: str | None = None
    message: str = ""
    error: str | None = None


class EventHub:
    """Thread-safe pub/sub hub bridging worker threads to FastAPI WebSockets."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._logs: deque[dict[str, Any]] = deque(maxlen=120)
        self._checks: deque[dict[str, Any]] = deque(maxlen=80)
        self._stages: dict[str, dict[str, str]] = {
            k: {"state": "pending", "detail": ""}
            for k in ("discover", "fetch", "bls", "single", "vet", "tpf")
        }
        self._latest_star: dict[str, Any] | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event: dict[str, Any]) -> None:
        event.setdefault("ts", utcnow_iso())
        etype = event.get("type")
        with self._lock:
            if etype == "log":
                self._logs.append(event)
            elif etype == "check":
                self._checks.append(event)
            elif etype == "stage":
                sname = str(event.get("stage") or "")
                if sname in self._stages:
                    self._stages[sname] = {
                        "state": str(event.get("state") or "pending"),
                        "detail": str(event.get("detail") or ""),
                    }
            elif etype == "star_scanned":
                self._latest_star = event
            loop = self._loop
            subs = list(self._subscribers)

        if loop is None or loop.is_closed() or not subs:
            return

        def _deliver() -> None:
            for q in subs:
                if q.full():
                    try:
                        q.get_nowait()  # Drop oldest visual frame rather than stalling
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    pass

        try:
            loop.call_soon_threadsafe(_deliver)
        except RuntimeError:
            pass

    def log(self, text: str, *, level: str = "info") -> None:
        self.publish({"type": "log", "level": level, "text": text})

    def set_stage(self, stage: str, state: str, detail: str = "") -> None:
        self.publish({"type": "stage", "stage": stage, "state": state, "detail": detail})

    def reset_stages(self, active: str | None = None, detail: str = "") -> None:
        for k in ("discover", "fetch", "bls", "single", "vet", "tpf"):
            if k == active:
                self.set_stage(k, "active", detail)
            else:
                self.set_stage(k, "pending", "")

    def check(self, kind: str, target: str, detail: str, outcome: str, *, det_id: int | None = None) -> None:
        self.publish(
            {
                "type": "check",
                "kind": kind,
                "target": target,
                "detail": detail,
                "outcome": outcome,
                "det_id": det_id,
            }
        )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "logs": list(self._logs)[-50:],
                "checks": list(self._checks)[-50:],
                "stages": {k: dict(v) for k, v in self._stages.items()},
                "latest_star": self._latest_star,
            }


class JobManager:
    """Runs one background science/archive job at a time with clean cooperative stop."""

    def __init__(self, cfg: Config, db: Database, hub: EventHub) -> None:
        self.cfg = cfg
        self.db = db
        self.hub = hub
        self._lock = threading.Lock()
        self._state = JobState()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return asdict(self._state)

    def _update(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self._state, k, v)
            snap = asdict(self._state)
        self.hub.publish({"type": "job_state", "job": snap})

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        if self.is_running():
            self._update(status="stopping", message="Stopping after active unit finishes...")
            self.hub.log("Stop requested — finishing in-flight work cleanly.", level="warn")
        return self.get_state()

    def _start_thread(self, kind: str, label: str, target_fn) -> dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError(f"Another job is already running ({self._state.label})")
            self._stop_event.clear()
            self._state = JobState(
                status="running",
                kind=kind,
                label=label,
                started_at=utcnow_iso(),
                message=f"Starting {label}...",
            )
            t = threading.Thread(target=self._run_wrapper, args=(target_fn,), name=f"rhexas-{kind}", daemon=True)
            self._thread = t
            snap = asdict(self._state)

        self.hub.publish({"type": "job_state", "job": snap})
        self.hub.log(f"Started job: {label}")
        t.start()
        return snap

    def _run_wrapper(self, target_fn) -> None:
        try:
            msg = target_fn()
            final = "stopped" if self._stop_event.is_set() else "completed"
            self._update(status=final, finished_at=utcnow_iso(), message=msg or final)
            self.hub.log(f"Job {final}: {msg or self._state.label}")
        except Exception as exc:
            self._update(
                status="error",
                finished_at=utcnow_iso(),
                error=f"{type(exc).__name__}: {exc}",
                message=f"Error: {exc}",
            )
            self.hub.log(f"Job failed: {type(exc).__name__}: {exc}", level="error")

    # ---- Concrete jobs ----

    def start_discover(self, *, sector: int, product: str = "spoc", scan_limit: int = 500) -> dict[str, Any]:
        label = f"Discover M/K-dwarfs (Sector {sector} {product.upper()})"

        def _work() -> str:
            self.hub.reset_stages("discover", f"Sector {sector} ({product.upper()})")
            self._update(total=scan_limit, message=f"Listing Sector {sector} ({product.upper()}) on AWS S3...")
            res = discover_mk_dwarfs_in_sector(
                self.cfg,
                self.db,
                sector=sector,
                product=product,
                scan_limit=scan_limit,
            )
            self._update(done=res["sector_sampled"], total=res["sector_sampled"], hits=res["saved"])
            self.hub.set_stage("discover", "done", f"{res['saved']} saved")
            self.hub.check(
                "DISCOVER",
                f"Sector {sector} ({product.upper()})",
                f"Sampled {res['sector_sampled']} TICs -> {res['mdwarf']} M-dwarfs, {res['kdwarf']} K-dwarfs",
                "done",
            )
            return (
                f"Sampled {res['sector_sampled']} TICs in S{sector}: "
                f"saved {res['saved']} ({res['mdwarf']} M-dwarfs, {res['kdwarf']} K-dwarfs)"
            )

        return self._start_thread("discover", label, _work)

    def start_fetch(
        self,
        *,
        cohort: str | None = "mdwarf",
        limit: int = 20,
        products: tuple[str, ...] = ("spoc", "qlp"),
        sector: int | None = None,
        tics_text: str | None = None,
    ) -> dict[str, Any]:
        label = f"Archive S3 light curves ({cohort or f'S{sector}' or 'custom'})"

        def _work() -> str:
            if tics_text:
                tics = parse_tics_text(tics_text)
                self._update(message=f"Resolving sectors for {len(tics)} custom TIC(s)...")
                items = discover_observations_for_tics(tics, products=products)
            elif sector is not None and not cohort:
                items = []
                for prod in products:
                    items.extend(list_sector_items_from_s3(sector, product=prod, limit=limit))
            else:
                tics = self.db.get_target_tics(cohort=cohort, limit=limit)
                self._update(message=f"Resolving all sectors for {len(tics)} {cohort or ''} target(s)...")
                items = discover_observations_for_tics(tics, products=products)

            if not items:
                self.hub.set_stage("fetch", "done", "0 files")
                return "No matching light curves found."

            self.hub.reset_stages("fetch", f"0/{len(items)} files")
            self._update(total=len(items), done=0, message=f"Fetching {len(items)} files from AWS S3...")
            fetcher = ArchiveFetcher(self.cfg, self.db)

            def _on_prog(s: FetchSummary) -> None:
                if self._stop_event.is_set():
                    fetcher._stop_event.set()
                done = s.downloaded + s.skipped_cached + s.missing + s.errors
                rate = (s.downloaded / s.elapsed_s) if s.elapsed_s > 0 else 0.0
                self.hub.set_stage("fetch", "active", f"{done}/{s.requested} files")
                self._update(
                    done=done,
                    total=s.requested,
                    hits=s.downloaded,
                    rate=round(rate, 2),
                    message=f"S3 archiving {done}/{s.requested} ({s.downloaded} new, {s.skipped_cached} cached)",
                )

            summary = fetcher.fetch_items(items, on_progress=_on_prog)
            ratio = (summary.bytes_raw_fits / summary.bytes_archive) if summary.bytes_archive > 0 else 0.0
            self.hub.set_stage("fetch", "done", f"+{summary.downloaded} files")
            self.hub.check(
                "S3 FETCH",
                f"{len(items)} light curves",
                f"{summary.downloaded} new, {summary.skipped_cached} cached, {summary.missing} missing ({ratio:.1f}x compression)",
                "done",
            )
            return (
                f"Downloaded {summary.downloaded}, cached {summary.skipped_cached}, "
                f"missing {summary.missing} in {summary.elapsed_s:.1f}s ({ratio:.1f}x compression)"
            )

        return self._start_thread("fetch", label, _work)

    def start_search(
        self,
        *,
        cohort: str | None = None,
        limit: int | None = None,
        auto_vet: bool = True,
        with_gaia: bool = True,
        enable_tls: bool = True,
    ) -> dict[str, Any]:
        label = f"Multi-sector BLS+TLS search ({cohort or 'all archived'})"

        def _work() -> str:
            from dataclasses import replace

            self.hub.reset_stages("bls", "Starting…")
            run_cfg = replace(self.cfg, search=replace(self.cfg.search, enable_tls=enable_tls))
            t0 = time.perf_counter()
            targets_map = self.db.get_targets_map(self.db.list_archived_tics(cohort=cohort, limit=limit))

            def _on_res(cand: DetectionCandidate, done: int, total: int) -> None:
                elapsed = max(time.perf_counter() - t0, 0.01)
                self.hub.set_stage("bls", "active", f"{done}/{total} · TIC {cand.tic}")
                self._update(
                    done=done,
                    total=total,
                    hits=self._state.hits + (1 if cand.passed else 0),
                    rate=round(done / elapsed, 2),
                    message=f"Scanned TIC {cand.tic} ({done}/{total}) — {len(cand.sectors)} sector(s)",
                )
                tinfo = targets_map.get(cand.tic) or {}
                self.hub.publish(
                    {
                        "type": "star_scanned",
                        "tic": cand.tic,
                        "ra": tinfo.get("ra"),
                        "dec": tinfo.get("dec"),
                        "tmag": tinfo.get("tmag"),
                        "teff": tinfo.get("teff"),
                        "sectors": cand.sectors,
                        "product": cand.product,
                        "period": round(cand.period, 5),
                        "depth_ppm": round(cand.depth * 1e6, 1),
                        "snr": round(cand.snr, 2),
                        "sde": round(cand.sde, 2),
                        "tls_sde": round(cand.tls_sde, 2) if cand.tls_sde is not None else None,
                        "passed": cand.passed,
                        "preview": cand.preview,
                        "done": done,
                        "total": total,
                    }
                )
                tls_str = f" · TLS {cand.tls_sde:.1f}" if cand.tls_sde is not None else ""
                if cand.passed:
                    self.hub.check(
                        "BLS→TLS",
                        f"TIC {cand.tic}",
                        f"{len(cand.sectors)} sec · P={cand.period:.4f}d · {cand.depth*1e6:.0f}ppm · SNR {cand.snr:.1f} · SDE {cand.sde:.1f}{tls_str}",
                        "hit",
                    )
                    self.hub.log(
                        f"HIT: TIC {cand.tic} P={cand.period:.4f}d depth={cand.depth*1e6:.0f}ppm "
                        f"SNR={cand.snr:.1f} SDE={cand.sde:.1f}"
                        + (f" TLS={cand.tls_sde:.1f}" if cand.tls_sde is not None else ""),
                        level="hit",
                    )
                else:
                    self.hub.check(
                        "BLS→TLS",
                        f"TIC {cand.tic}",
                        f"{len(cand.sectors)} sec ({cand.baseline_days:.0f}d) · max SNR {cand.snr:.1f} · SDE {cand.sde:.1f}",
                        "quiet",
                    )

            summary = run_search(
                run_cfg,
                self.db,
                cohort=cohort,
                limit=limit,
                include_preview=True,
                stop_check=self._stop_event.is_set,
                on_result=_on_res,
            )
            self.hub.set_stage("bls", "done", f"{summary.targets_searched} stars · {summary.candidates_found} hit(s)")

            vet_note = ""
            if auto_vet and summary.candidates_found > 0 and not self._stop_event.is_set():
                self.hub.set_stage("vet", "active", f"{summary.candidates_found} hit(s)")
                self._update(message=f"Auto-vetting {summary.candidates_found} detection(s)...")
                reps = run_vetting(
                    self.cfg,
                    self.db,
                    run_id=summary.run_id,
                    only_pending=True,
                    with_gaia=with_gaia,
                )
                for r in reps:
                    self.hub.check(
                        "VET+GAIA",
                        f"TIC {r.tic}",
                        f"score={r.score:.1f} · Rp={r.rp_earth} R⊕ · {r.catalog_status}",
                        r.verdict,
                        det_id=r.detection_id,
                    )
                n_clean = sum(1 for r in reps if r.verdict == "candidate")
                self.hub.set_stage("vet", "done", f"{len(reps)} vetted ({n_clean} new)")
                vet_note = f"; vetted {len(reps)} ({n_clean} clean candidate(s))"

            return (
                f"Run #{summary.run_id}: searched {summary.targets_searched} stars in "
                f"{summary.elapsed_s:.1f}s, {summary.candidates_found} hit(s){vet_note}"
            )

        return self._start_thread("search", label, _work)

    def start_vet(self, *, only_pending: bool = False, with_gaia: bool = True) -> dict[str, Any]:
        label = "Automated vetting (TOI/CTOI/Confirmed + Gaia DR3)"

        def _work() -> str:
            reps = run_vetting(
                self.cfg,
                self.db,
                only_pending=only_pending,
                with_gaia=with_gaia,
            )
            self._update(done=len(reps), total=len(reps), hits=sum(1 for r in reps if r.verdict == "candidate"))
            return f"Vetted {len(reps)} detection(s)"

        return self._start_thread("vet", label, _work)

    def start_single_transit(
        self,
        *,
        cohort: str | None = None,
        limit: int | None = None,
        auto_vet: bool = True,
        with_gaia: bool = True,
    ) -> dict[str, Any]:
        label = f"Long-period single/duo-transit hunt ({cohort or 'all archived'})"

        def _work() -> str:
            self.hub.reset_stages("single", "Starting…")
            t0 = time.perf_counter()

            def _on_res(res: SingleTransitResult, done: int, total: int) -> None:
                elapsed = max(time.perf_counter() - t0, 0.01)
                self.hub.set_stage("single", "active", f"{done}/{total} · TIC {res.tic}")
                self._update(
                    done=done,
                    total=total,
                    hits=self._state.hits + (1 if res.passed else 0),
                    rate=round(done / elapsed, 2),
                    message=f"Single/duo scan TIC {res.tic} ({done}/{total})",
                )
                if res.passed and res.dips:
                    d0 = res.dips[0]
                    self.hub.check(
                        "SINGLE/DUO",
                        f"TIC {res.tic}",
                        f"{res.kind} S{d0.sector} · dur {d0.duration*24:.1f}h · {d0.depth*1e6:.0f}ppm · SNR {d0.snr:.1f}",
                        "hit",
                    )
                    self.hub.log(
                        f"{res.kind.upper()}: TIC {res.tic} S{d0.sector} t0={d0.t0:.3f} "
                        f"dur={d0.duration*24:.1f}h depth={d0.depth*1e6:.0f}ppm SNR={d0.snr:.1f}",
                        level="hit",
                    )
                else:
                    self.hub.check(
                        "SINGLE/DUO",
                        f"TIC {res.tic}",
                        f"{len(res.sectors)} sec · no isolated long-period dip",
                        "quiet",
                    )

            summary = run_single_transit_search(
                self.cfg,
                self.db,
                cohort=cohort,
                limit=limit,
                stop_check=self._stop_event.is_set,
                on_result=_on_res,
            )
            total_hits = summary.single_found + summary.duo_found
            self.hub.set_stage("single", "done", f"{summary.targets_searched} stars · {total_hits} dip(s)")
            vet_note = ""
            if auto_vet and total_hits > 0 and not self._stop_event.is_set():
                reps = run_vetting(
                    self.cfg,
                    self.db,
                    run_id=summary.run_id,
                    only_pending=True,
                    with_gaia=with_gaia,
                )
                vet_note = f"; vetted {len(reps)}"
            return (
                f"Run #{summary.run_id}: scanned {summary.targets_searched} stars in {summary.elapsed_s:.1f}s — "
                f"{summary.single_found} single, {summary.duo_found} duo{vet_note}"
            )

        return self._start_thread("single_transit", label, _work)

    def start_autopilot(
        self,
        *,
        cohort: str | None = None,
        batch_size: int = 20,
        max_cycles: int | None = None,
        run_single_transit: bool = True,
        auto_tpf: bool = True,
        with_gaia: bool = True,
        enable_tls: bool = True,
    ) -> dict[str, Any]:
        label = f"Autopilot ({cohort or 'all M/K-dwarfs'}, batch={batch_size})"

        def _work() -> str:
            t_cache: dict[int, dict[str, Any]] = {}

            def _on_star(cand: DetectionCandidate, done: int, total: int) -> None:
                if cand.tic not in t_cache:
                    t_cache.update(self.db.get_targets_map([cand.tic]))
                tinfo = t_cache.get(cand.tic) or {}
                self.hub.publish(
                    {
                        "type": "star_scanned",
                        "tic": cand.tic,
                        "ra": tinfo.get("ra"),
                        "dec": tinfo.get("dec"),
                        "tmag": tinfo.get("tmag"),
                        "teff": tinfo.get("teff"),
                        "sectors": cand.sectors,
                        "product": cand.product,
                        "period": round(cand.period, 5),
                        "depth_ppm": round(cand.depth * 1e6, 1),
                        "snr": round(cand.snr, 2),
                        "sde": round(cand.sde, 2),
                        "tls_sde": round(cand.tls_sde, 2) if cand.tls_sde is not None else None,
                        "passed": cand.passed,
                        "preview": cand.preview,
                        "done": done,
                        "total": total,
                    }
                )

            summary = run_autopilot(
                self.cfg,
                self.db,
                cohort=cohort,
                batch_size=batch_size,
                max_cycles=max_cycles,
                run_single_transit=run_single_transit,
                auto_tpf=auto_tpf,
                with_gaia=with_gaia,
                enable_tls=enable_tls,
                stop_check=self._stop_event.is_set,
                on_status=lambda msg, d, tot, h: self._update(done=d, total=tot, hits=h, message=msg),
                on_log=lambda msg, lvl: self.hub.log(msg, level=lvl),
                on_star=_on_star,
                on_stage=self.hub.set_stage,
                on_check=lambda row: self.hub.check(
                    row["kind"], row["target"], row["detail"], row["outcome"], det_id=row.get("det_id")
                ),
            )
            return (
                f"Autopilot {summary.stopped_reason}: {summary.cycles_completed} cycle(s), "
                f"{summary.files_archived} files archived, {summary.stars_searched_bls} searched, "
                f"{summary.clean_candidates} clean new candidate(s)"
            )

        return self._start_thread("autopilot", label, _work)
