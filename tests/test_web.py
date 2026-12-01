"""Tests for Phase 3 FastAPI Mission Console, Workbench payloads, WebSocket, and packet export."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from rhexas.archive import save_lightcurve
from rhexas.config import ArchiveConfig, Config, SearchConfig
from rhexas.db import Database, TargetRow
from rhexas.search import run_search
from rhexas.vetting import run_vetting
from rhexas.web.app import create_app
from tests.test_search_and_vetting import _make_synthetic_sector


def _seed_app_env(tmp_path: Path) -> tuple[Config, int]:
    cfg = Config(
        root=tmp_path,
        archive=ArchiveConfig(data_dir=tmp_path / "data"),
        search=SearchConfig(procs=1, period_min_days=1.0, period_max_days=10.0, n_periods=5000, enable_tls=False),
    )
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    db.upsert_targets(
        [
            TargetRow(
                tic=777001, ra=72.5, dec=-28.1, tmag=10.4, teff=3420.0,
                rad=0.39, mass=0.39, dist=22.4, priority=91.0, cohort="mdwarf",
            )
        ]
    )
    rec = _make_synthetic_sector(
        tic=777001, sector=107, t_start=3500.0, period=3.5, t0=3501.2,
        duration=0.08, depth=0.003, seed=99,
    )
    dest, b_arch, sha = save_lightcurve(rec, cfg.lightcurves_dir)
    db.record_lightcurve(
        tic=777001, sector=107, product="spoc", status="ok",
        rel_path=dest.relative_to(cfg.lightcurves_dir).as_posix(),
        source="s3", cadence_s=120.0, n_points=rec.n_points,
        bytes_archive=b_arch, bytes_raw_fits=b_arch * 6, sha256=sha,
    )
    summary = run_search(cfg, db, cohort="mdwarf", procs=1, include_preview=True)
    assert summary.candidates_found == 1
    run_vetting(cfg, db, run_id=summary.run_id, with_gaia=False, allow_network=False)
    det_id = db.list_detections(run_id=summary.run_id)[0]["id"]
    return cfg, det_id


def test_web_api_workbench_verdict_export_and_ws(tmp_path: Path) -> None:
    cfg, det_id = _seed_app_env(tmp_path)
    app = create_app(cfg)

    with TestClient(app) as client:
        # 1. Index HTML & status
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "MEGA RHEXAS" in r_idx.text

        r_status = client.get("/api/status")
        assert r_status.status_code == 200
        s = r_status.json()
        assert s["stats"]["lightcurves_ok"] == 1
        assert s["compression_ratio"] == 6.0

        # 2. Sky & targets endpoints
        r_sky = client.get("/api/sky")
        assert r_sky.status_code == 200
        pts = r_sky.json()["points"]
        assert len(pts) == 1
        assert pts[0]["tic"] == 777001
        assert pts[0]["latest_det_id"] == det_id

        r_tgts = client.get("/api/targets?cohort=mdwarf")
        assert r_tgts.status_code == 200
        assert r_tgts.json()["targets"][0]["archived_sectors"] == 1

        # 3. Candidates list & interactive Workbench detail with 1x and 2x period fold
        r_cands = client.get("/api/candidates")
        assert r_cands.status_code == 200
        cands = r_cands.json()["candidates"]
        assert len(cands) == 1
        assert cands[0]["vet_status"] == "candidate"

        r_det1 = client.get(f"/api/candidates/{det_id}?period_mult=1.0")
        assert r_det1.status_code == 200
        d1 = r_det1.json()
        assert len(d1["plots"]["fold"]["bin_h"]) > 5
        assert len(d1["plots"]["transits"]) >= 3
        assert len(d1["plots"]["timeline"]["sectors"]) == 1

        r_det2 = client.get(f"/api/candidates/{det_id}?period_mult=2.0")
        assert r_det2.status_code == 200
        assert abs(r_det2.json()["detection"]["period_display"] - 2.0 * d1["detection"]["period"]) < 1e-4

        # 4. Save personal verdict + notes
        r_v = client.post(
            f"/api/candidates/{det_id}/verdict",
            json={"verdict": "interesting", "notes": "Clean U-shaped dip across all transits"},
        )
        assert r_v.status_code == 200
        assert client.get(f"/api/candidates/{det_id}").json()["detection"]["user_verdict"] == "interesting"

        # 5. Export discovery packet (Markdown + JSON + PNG)
        r_exp = client.post(f"/api/candidates/{det_id}/export")
        assert r_exp.status_code == 200
        exp = r_exp.json()
        assert Path(exp["summary_md"]).is_file()
        assert Path(exp["detection_json"]).is_file()
        assert Path(exp["diagnostic_png"]).is_file()
        assert Path(exp["diagnostic_png"]).stat().st_size > 5000
        assert "Clean U-shaped dip" in Path(exp["summary_md"]).read_text(encoding="utf-8")

        # 6. WebSocket hello handshake
        with client.websocket_connect("/ws/live") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"
            assert hello["job"]["status"] == "idle"
