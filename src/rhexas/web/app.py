"""FastAPI application for Mega Rhexas v2 Mission Console & Candidate Workbench."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__
from ..config import Config, load_config
from ..db import Database
from ..fetch import free_gb
from ..fpp import run_fpp_for_detection
from ..tpf_vet import run_tpf_vetting_for_detection
from ..vetting import run_vetting
from .plots import build_workbench_payload, export_discovery_packet
from .telemetry import EventHub, JobManager

STATIC_DIR = Path(__file__).resolve().parent / "static"


class VerdictRequest(BaseModel):
    verdict: str = Field(pattern="^(unreviewed|interesting|candidate|false_positive|known)$")
    notes: str = ""


class DiscoverJobRequest(BaseModel):
    sector: int = Field(ge=1, le=200)
    product: str = Field(default="spoc", pattern="^(spoc|qlp)$")
    scan_limit: int = Field(default=500, ge=10, le=20000)


class FetchJobRequest(BaseModel):
    cohort: str | None = "mdwarf"
    limit: int = Field(default=20, ge=1, le=5000)
    products: list[str] = Field(default_factory=lambda: ["spoc", "qlp"])
    sector: int | None = None
    tics_text: str | None = None


class SearchJobRequest(BaseModel):
    cohort: str | None = None
    limit: int | None = Field(default=None, ge=1, le=10000)
    auto_vet: bool = True
    with_gaia: bool = True
    enable_tls: bool = True


class SingleTransitJobRequest(BaseModel):
    cohort: str | None = None
    limit: int | None = Field(default=None, ge=1, le=10000)
    auto_vet: bool = True
    with_gaia: bool = True


class AutopilotJobRequest(BaseModel):
    cohort: str | None = "mdwarf"
    batch_size: int = Field(default=20, ge=1, le=200)
    max_cycles: int | None = Field(default=None, ge=1, le=10000)
    run_single_transit: bool = True
    auto_tpf: bool = True
    with_gaia: bool = True
    enable_tls: bool = True


def _serialize_detection_row(row: dict[str, Any], target: dict[str, Any] | None) -> dict[str, Any]:
    extra = json.loads(row["vet_json"]) if row.get("vet_json") else {}
    vet = extra.get("vetting") or {}
    sectors = json.loads(row["sectors_json"]) if row.get("sectors_json") else []
    return {
        "id": int(row["id"]),
        "run_id": int(row["run_id"]),
        "tic": int(row["tic"]),
        "sectors": sectors,
        "n_sectors": len(sectors),
        "product": row["product"],
        "period": round(float(row["period"]), 5),
        "t0": round(float(row["t0"]), 5),
        "duration_hr": round(float(row["duration"]) * 24.0, 2),
        "depth_ppm": round(float(row["depth"]) * 1e6, 1),
        "snr": round(float(row["snr"]), 1),
        "sde": round(float(row["sde"]), 1),
        "n_transits": int(row["n_transits"]),
        "tls_sde": round(float(row["tls_sde"]), 1) if row.get("tls_sde") is not None else None,
        "vet_status": row["vet_status"],
        "user_verdict": row["user_verdict"],
        "user_notes": row.get("user_notes") or "",
        "score": vet.get("score"),
        "rp_earth": vet.get("rp_earth"),
        "hard_flags": vet.get("hard_flags") or [],
        "soft_flags": vet.get("soft_flags") or [],
        "catalog_status": vet.get("catalog_status"),
        "tmag": target.get("tmag") if target else None,
        "teff": target.get("teff") if target else None,
        "cohort": target.get("cohort") if target else None,
        "created_at": row["created_at"],
    }


def create_app(cfg: Config | None = None) -> FastAPI:
    active_cfg = cfg or load_config()
    active_cfg.ensure_dirs()
    db = Database(active_cfg.db_path)
    hub = EventHub()
    jobs = JobManager(active_cfg, db, hub)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        hub.bind_loop(asyncio.get_running_loop())
        yield
        jobs.stop()

    app = FastAPI(title="Mega Rhexas v2", version=__version__, lifespan=lifespan)
    app.state.cfg = active_cfg
    app.state.db = db
    app.state.hub = hub
    app.state.jobs = jobs

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    assets_dir = active_cfg.root / "assets"

    @app.get("/", response_class=HTMLResponse)
    async def index():
        idx = STATIC_DIR / "index.html"
        if not idx.is_file():
            raise HTTPException(status_code=500, detail="Frontend static/index.html missing")
        return HTMLResponse(idx.read_text(encoding="utf-8"))

    @app.get("/assets/{filename}")
    async def get_asset(filename: str):
        safe = Path(filename).name
        p = assets_dir / safe
        if not p.is_file():
            raise HTTPException(status_code=404, detail="Asset not found")
        return FileResponse(p)

    # ---- Status, Sky & Archive APIs ----

    @app.get("/api/status")
    async def api_status():
        stats = db.archive_stats()
        raw_b = stats["bytes_raw_fits"]
        arch_b = stats["bytes_archive"]
        return {
            "version": __version__,
            "data_dir": str(active_cfg.data_dir),
            "disk_free_gb": round(free_gb(active_cfg.data_dir), 1),
            "disk_min_free_gb": active_cfg.archive.min_free_gb,
            "disk_max_archive_gb": active_cfg.archive.max_archive_gb,
            "compression_ratio": round(raw_b / arch_b, 2) if arch_b > 0 else 0.0,
            "stats": stats,
            "job": jobs.get_state(),
            "recent_runs": db.list_search_runs(limit=10),
            "telemetry": hub.snapshot(),
        }

    @app.get("/api/sky")
    async def api_sky(limit: int = Query(default=2000, ge=10, le=10000)):
        return {"points": db.list_sky_points(limit=limit)}

    @app.get("/api/targets")
    async def api_targets(
        cohort: str | None = None,
        limit: int = Query(default=100, ge=1, le=2000),
    ):
        rows = db.list_targets(cohort=cohort or None, limit=limit)
        archived_counts: dict[int, int] = {}
        with db.connect() as conn:
            for r in conn.execute(
                "SELECT tic, COUNT(DISTINCT sector) AS n FROM lightcurves WHERE status = 'ok' GROUP BY tic"
            ).fetchall():
                archived_counts[int(r["tic"])] = int(r["n"])
        for row in rows:
            row["archived_sectors"] = archived_counts.get(int(row["tic"]), 0)
        return {"targets": rows}

    # ---- Candidates & Workbench APIs ----

    @app.get("/api/candidates")
    async def api_candidates(
        verdict: str | None = None,
        user_verdict: str | None = None,
        run_id: int | None = None,
        limit: int = Query(default=200, ge=1, le=2000),
    ):
        rows = db.list_detections(run_id=run_id, vet_status=verdict or None, limit=limit)
        if user_verdict:
            rows = [r for r in rows if r.get("user_verdict") == user_verdict]
        tmap = db.get_targets_map([int(r["tic"]) for r in rows])
        items = [_serialize_detection_row(r, tmap.get(int(r["tic"]))) for r in rows]
        items.sort(key=lambda x: (x["score"] if x["score"] is not None else x["snr"]), reverse=True)
        return {"candidates": items}

    @app.get("/api/candidates/{detection_id}")
    async def api_candidate_detail(
        detection_id: int,
        period_mult: float = Query(default=1.0),
    ):
        try:
            return build_workbench_payload(active_cfg, db, detection_id, period_mult=period_mult)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/candidates/{detection_id}/verdict")
    async def api_set_verdict(detection_id: int, req: VerdictRequest):
        if db.get_detection(detection_id) is None:
            raise HTTPException(status_code=404, detail=f"Detection #{detection_id} not found")
        db.set_user_verdict(detection_id=detection_id, verdict=req.verdict, notes=req.notes)
        hub.log(f"Updated detection #{detection_id} verdict -> {req.verdict}")
        return {"ok": True, "id": detection_id, "user_verdict": req.verdict, "user_notes": req.notes}

    @app.post("/api/candidates/{detection_id}/vet")
    async def api_revet_candidate(detection_id: int, with_gaia: bool = True):
        det = db.get_detection(detection_id)
        if det is None:
            raise HTTPException(status_code=404, detail=f"Detection #{detection_id} not found")
        # Mark single detection pending and run vetting cleanly
        db.update_detection_vetting(
            detection_id=detection_id,
            vet_status="pending",
            vet_json=det.get("vet_json") or "{}",
        )
        await asyncio.to_thread(
            run_vetting,
            active_cfg,
            db,
            run_id=int(det["run_id"]),
            only_pending=True,
            with_gaia=with_gaia,
        )
        return build_workbench_payload(active_cfg, db, detection_id, period_mult=1.0)

    @app.post("/api/candidates/{detection_id}/export")
    async def api_export_candidate(detection_id: int):
        try:
            paths = await asyncio.to_thread(export_discovery_packet, active_cfg, db, detection_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        hub.log(f"Exported discovery packet for detection #{detection_id} -> {paths['export_dir']}")
        return {"ok": True, **paths}

    @app.post("/api/candidates/{detection_id}/tpf")
    async def api_tpf_candidate(detection_id: int, sector: int | None = None):
        try:
            res = await asyncio.to_thread(
                run_tpf_vetting_for_detection,
                active_cfg,
                db,
                detection_id,
                sector=sector,
            )
            # Refresh FPP automatically using the new pixel-level evidence
            await asyncio.to_thread(run_fpp_for_detection, db, detection_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        hub.log(
            f"TPF pixel diff det#{detection_id} TIC {res.tic} S{res.sector}: "
            f"{res.verdict} (offset={res.offset_px}px / {res.offset_arcsec}\", SNR={res.peak_snr})"
        )
        return build_workbench_payload(active_cfg, db, detection_id, period_mult=1.0)

    @app.post("/api/candidates/{detection_id}/fpp")
    async def api_fpp_candidate(detection_id: int):
        try:
            rep = await asyncio.to_thread(run_fpp_for_detection, db, detection_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        hub.log(
            f"FPP det#{detection_id} TIC {rep.tic}: P(Planet)={rep.p_tp*100:.2f}% "
            f"FPP={rep.fpp*100:.3f}% ({rep.disposition})"
        )
        return build_workbench_payload(active_cfg, db, detection_id, period_mult=1.0)

    # ---- Job Control APIs ----

    @app.post("/api/jobs/discover")
    async def api_job_discover(req: DiscoverJobRequest):
        try:
            return jobs.start_discover(sector=req.sector, product=req.product, scan_limit=req.scan_limit)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/jobs/fetch")
    async def api_job_fetch(req: FetchJobRequest):
        prods = tuple(p for p in req.products if p in ("spoc", "qlp")) or ("spoc", "qlp")
        try:
            return jobs.start_fetch(
                cohort=req.cohort or None,
                limit=req.limit,
                products=prods,
                sector=req.sector,
                tics_text=req.tics_text,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/jobs/search")
    async def api_job_search(req: SearchJobRequest):
        try:
            return jobs.start_search(
                cohort=req.cohort or None,
                limit=req.limit,
                auto_vet=req.auto_vet,
                with_gaia=req.with_gaia,
                enable_tls=req.enable_tls,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/jobs/vet")
    async def api_job_vet(only_pending: bool = False, with_gaia: bool = True):
        try:
            return jobs.start_vet(only_pending=only_pending, with_gaia=with_gaia)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/jobs/single-transit")
    async def api_job_single_transit(req: SingleTransitJobRequest):
        try:
            return jobs.start_single_transit(
                cohort=req.cohort or None,
                limit=req.limit,
                auto_vet=req.auto_vet,
                with_gaia=req.with_gaia,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/jobs/autopilot")
    async def api_job_autopilot(req: AutopilotJobRequest):
        try:
            return jobs.start_autopilot(
                cohort=req.cohort or None,
                batch_size=req.batch_size,
                max_cycles=req.max_cycles,
                run_single_transit=req.run_single_transit,
                auto_tpf=req.auto_tpf,
                with_gaia=req.with_gaia,
                enable_tls=req.enable_tls,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/jobs/stop")
    async def api_job_stop():
        return jobs.stop()

    # ---- Real-Time WebSocket Telemetry ----

    @app.websocket("/ws/live")
    async def ws_live(websocket: WebSocket):
        await websocket.accept()
        hub.bind_loop(asyncio.get_running_loop())
        q = hub.subscribe()
        try:
            # Send immediate initial state snapshot
            await websocket.send_json(
                {
                    "type": "hello",
                    "job": jobs.get_state(),
                    **hub.snapshot(),
                }
            )
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=20.0)
                    await websocket.send_json(event)
                except asyncio.TimeoutError:
                    await websocket.send_json({"type": "ping", "job": jobs.get_state()})
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            hub.unsubscribe(q)

    return app
