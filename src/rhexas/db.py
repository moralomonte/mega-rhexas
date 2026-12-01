"""Single SQLite (WAL) database for Mega Rhexas v2.

Stores target catalogs, archived light-curve inventory, search runs,
and candidate detections/verdicts in one local database.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS targets (
    tic INTEGER PRIMARY KEY,
    ra REAL,
    dec REAL,
    tmag REAL,
    teff REAL,
    rad REAL,
    mass REAL,
    dist REAL,
    priority REAL NOT NULL DEFAULT 0.0,
    cohort TEXT NOT NULL DEFAULT 'custom',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_targets_cohort_priority
    ON targets (cohort, priority DESC);

CREATE TABLE IF NOT EXISTS lightcurves (
    tic INTEGER NOT NULL,
    sector INTEGER NOT NULL,
    product TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok',
    rel_path TEXT,
    source TEXT,
    s3_key TEXT,
    cadence_s REAL,
    n_points INTEGER,
    time_min REAL,
    time_max REAL,
    crowdsap REAL,
    camera INTEGER,
    ccd INTEGER,
    bytes_archive INTEGER NOT NULL DEFAULT 0,
    bytes_raw_fits INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT,
    error TEXT,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (tic, sector, product)
);

CREATE INDEX IF NOT EXISTS idx_lightcurves_sector_product
    ON lightcurves (sector, product, status);
CREATE INDEX IF NOT EXISTS idx_lightcurves_tic_status
    ON lightcurves (tic, status);

CREATE TABLE IF NOT EXISTS search_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    pipeline_version TEXT NOT NULL,
    params_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    targets_total INTEGER NOT NULL DEFAULT 0,
    targets_done INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS detections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES search_runs(id) ON DELETE CASCADE,
    tic INTEGER NOT NULL,
    sectors_json TEXT NOT NULL,
    product TEXT NOT NULL,
    period REAL NOT NULL,
    t0 REAL NOT NULL,
    duration REAL NOT NULL,
    depth REAL NOT NULL,
    snr REAL NOT NULL,
    sde REAL NOT NULL,
    n_transits INTEGER NOT NULL,
    tls_sde REAL,
    tls_period REAL,
    tls_depth REAL,
    odd_even_sigma REAL,
    secondary_sigma REAL,
    vet_status TEXT NOT NULL DEFAULT 'pending',
    vet_json TEXT,
    user_verdict TEXT NOT NULL DEFAULT 'unreviewed',
    user_notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_detections_run_snr
    ON detections (run_id, snr DESC);
CREATE INDEX IF NOT EXISTS idx_detections_tic
    ON detections (tic);

CREATE TABLE IF NOT EXISTS sector_scans (
    sector INTEGER NOT NULL,
    product TEXT NOT NULL,
    sampled_count INTEGER NOT NULL DEFAULT 0,
    targets_saved INTEGER NOT NULL DEFAULT 0,
    scanned_at TEXT NOT NULL,
    PRIMARY KEY (sector, product)
);

CREATE TABLE IF NOT EXISTS target_scans (
    tic INTEGER PRIMARY KEY,
    bls_sectors_count INTEGER NOT NULL DEFAULT 0,
    bls_scanned_at TEXT,
    single_sectors_count INTEGER NOT NULL DEFAULT 0,
    single_scanned_at TEXT,
    fetch_attempted_at TEXT
);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class TargetRow:
    tic: int
    ra: float | None = None
    dec: float | None = None
    tmag: float | None = None
    teff: float | None = None
    rad: float | None = None
    mass: float | None = None
    dist: float | None = None
    priority: float = 0.0
    cohort: str = "custom"
    notes: str = ""


class Database:
    """Thin, thread-safe wrapper around the local SQLite WAL database."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)",
                (str(SCHEMA_VERSION),),
            )

    # ---- Targets ----

    def upsert_targets(self, targets: Iterable[TargetRow]) -> int:
        now = utcnow_iso()
        rows = [
            (
                int(t.tic),
                t.ra,
                t.dec,
                t.tmag,
                t.teff,
                t.rad,
                t.mass,
                t.dist,
                float(t.priority),
                t.cohort,
                t.notes,
                now,
                now,
            )
            for t in targets
        ]
        if not rows:
            return 0
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO targets (
                    tic, ra, dec, tmag, teff, rad, mass, dist,
                    priority, cohort, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tic) DO UPDATE SET
                    ra = COALESCE(excluded.ra, targets.ra),
                    dec = COALESCE(excluded.dec, targets.dec),
                    tmag = COALESCE(excluded.tmag, targets.tmag),
                    teff = COALESCE(excluded.teff, targets.teff),
                    rad = COALESCE(excluded.rad, targets.rad),
                    mass = COALESCE(excluded.mass, targets.mass),
                    dist = COALESCE(excluded.dist, targets.dist),
                    priority = MAX(targets.priority, excluded.priority),
                    cohort = CASE WHEN targets.cohort = 'custom' THEN excluded.cohort ELSE targets.cohort END,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def list_targets(
        self,
        *,
        cohort: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM targets"
        params: list[Any] = []
        if cohort:
            sql += " WHERE cohort = ?"
            params.append(cohort)
        sql += " ORDER BY priority DESC, tic ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_target_tics(
        self,
        *,
        cohort: str | None = None,
        limit: int | None = None,
    ) -> list[int]:
        sql = "SELECT tic FROM targets"
        params: list[Any] = []
        if cohort:
            sql += " WHERE cohort = ?"
            params.append(cohort)
        sql += " ORDER BY priority DESC, tic ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self.connect() as conn:
            return [int(r["tic"]) for r in conn.execute(sql, params).fetchall()]

    def list_archived_tics(
        self,
        *,
        cohort: str | None = None,
        limit: int | None = None,
    ) -> list[int]:
        """Return unique TICs that have at least one archived light curve on disk."""
        if cohort:
            sql = """
                SELECT DISTINCT l.tic
                FROM lightcurves l
                JOIN targets t ON t.tic = l.tic
                WHERE l.status = 'ok' AND t.cohort = ?
                ORDER BY t.priority DESC, l.tic ASC
            """
            params: list[Any] = [cohort]
        else:
            sql = """
                SELECT l.tic
                FROM lightcurves l
                LEFT JOIN targets t ON t.tic = l.tic
                WHERE l.status = 'ok'
                GROUP BY l.tic
                ORDER BY COALESCE(MAX(t.priority), 0.0) DESC, l.tic ASC
            """
            params = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self.connect() as conn:
            return [int(r["tic"]) for r in conn.execute(sql, params).fetchall()]

    def get_targets_map(self, tics: Iterable[int]) -> dict[int, dict[str, Any]]:
        tic_list = [int(t) for t in dict.fromkeys(tics)]
        if not tic_list:
            return {}
        out: dict[int, dict[str, Any]] = {}
        with self.connect() as conn:
            for i in range(0, len(tic_list), 500):
                chunk = tic_list[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM targets WHERE tic IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    out[int(r["tic"])] = dict(r)
        return out

    # ---- Light curves ----

    def record_lightcurve(
        self,
        *,
        tic: int,
        sector: int,
        product: str,
        status: str,
        rel_path: str | None = None,
        source: str | None = None,
        s3_key: str | None = None,
        cadence_s: float | None = None,
        n_points: int | None = None,
        time_min: float | None = None,
        time_max: float | None = None,
        crowdsap: float | None = None,
        camera: int | None = None,
        ccd: int | None = None,
        bytes_archive: int = 0,
        bytes_raw_fits: int = 0,
        sha256: str | None = None,
        error: str | None = None,
    ) -> None:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO lightcurves (
                    tic, sector, product, status, rel_path, source, s3_key,
                    cadence_s, n_points, time_min, time_max, crowdsap,
                    camera, ccd, bytes_archive, bytes_raw_fits, sha256,
                    error, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tic, sector, product) DO UPDATE SET
                    status = excluded.status,
                    rel_path = excluded.rel_path,
                    source = excluded.source,
                    s3_key = excluded.s3_key,
                    cadence_s = excluded.cadence_s,
                    n_points = excluded.n_points,
                    time_min = excluded.time_min,
                    time_max = excluded.time_max,
                    crowdsap = excluded.crowdsap,
                    camera = excluded.camera,
                    ccd = excluded.ccd,
                    bytes_archive = excluded.bytes_archive,
                    bytes_raw_fits = excluded.bytes_raw_fits,
                    sha256 = excluded.sha256,
                    error = excluded.error,
                    fetched_at = excluded.fetched_at
                """,
                (
                    int(tic),
                    int(sector),
                    str(product),
                    str(status),
                    rel_path,
                    source,
                    s3_key,
                    cadence_s,
                    n_points,
                    time_min,
                    time_max,
                    crowdsap,
                    camera,
                    ccd,
                    int(bytes_archive),
                    int(bytes_raw_fits),
                    sha256,
                    error,
                    now,
                ),
            )

    def get_archived_keys(self, *, status: str = "ok") -> set[tuple[int, int, str]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT tic, sector, product FROM lightcurves WHERE status = ?",
                (status,),
            ).fetchall()
        return {(int(r["tic"]), int(r["sector"]), str(r["product"])) for r in rows}

    def list_lightcurves_for_tic(
        self,
        tic: int,
        *,
        product: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM lightcurves WHERE tic = ? AND status = 'ok'"
        params: list[Any] = [int(tic)]
        if product:
            sql += " AND product = ?"
            params.append(product)
        sql += " ORDER BY sector ASC, product ASC"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def archive_stats(self) -> dict[str, Any]:
        with self.connect() as conn:
            targets_total = conn.execute("SELECT COUNT(*) FROM targets").fetchone()[0]
            cohorts = {
                str(r["cohort"]): int(r["n"])
                for r in conn.execute(
                    "SELECT cohort, COUNT(*) AS n FROM targets GROUP BY cohort"
                ).fetchall()
            }
            lc_summary = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_rows,
                    SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_rows,
                    SUM(CASE WHEN status = 'missing' THEN 1 ELSE 0 END) AS missing_rows,
                    SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_rows,
                    COUNT(DISTINCT CASE WHEN status = 'ok' THEN tic END) AS unique_tics,
                    COUNT(DISTINCT CASE WHEN status = 'ok' THEN sector END) AS unique_sectors,
                    COALESCE(SUM(CASE WHEN status = 'ok' THEN bytes_archive ELSE 0 END), 0) AS bytes_archive,
                    COALESCE(SUM(CASE WHEN status = 'ok' THEN bytes_raw_fits ELSE 0 END), 0) AS bytes_raw_fits
                FROM lightcurves
                """
            ).fetchone()
            by_product = {
                str(r["product"]): {
                    "count": int(r["n"]),
                    "unique_tics": int(r["tics"]),
                    "bytes_archive": int(r["bytes_archive"]),
                    "bytes_raw_fits": int(r["bytes_raw_fits"]),
                }
                for r in conn.execute(
                    """
                    SELECT product,
                           COUNT(*) AS n,
                           COUNT(DISTINCT tic) AS tics,
                           COALESCE(SUM(bytes_archive), 0) AS bytes_archive,
                           COALESCE(SUM(bytes_raw_fits), 0) AS bytes_raw_fits
                    FROM lightcurves
                    WHERE status = 'ok'
                    GROUP BY product
                    """
                ).fetchall()
            }
            multi_sector_tics = conn.execute(
                """
                SELECT COUNT(*) FROM (
                    SELECT tic FROM lightcurves
                    WHERE status = 'ok'
                    GROUP BY tic
                    HAVING COUNT(DISTINCT sector) >= 2
                )
                """
            ).fetchone()[0]
            det_counts = {
                str(r["vet_status"]): int(r["n"])
                for r in conn.execute(
                    "SELECT vet_status, COUNT(*) AS n FROM detections GROUP BY vet_status"
                ).fetchall()
            }
            runs_total = conn.execute("SELECT COUNT(*) FROM search_runs").fetchone()[0]

        return {
            "targets_total": int(targets_total),
            "targets_by_cohort": cohorts,
            "lightcurves_ok": int(lc_summary["ok_rows"] or 0),
            "lightcurves_missing": int(lc_summary["missing_rows"] or 0),
            "lightcurves_error": int(lc_summary["error_rows"] or 0),
            "unique_tics_archived": int(lc_summary["unique_tics"] or 0),
            "multi_sector_tics": int(multi_sector_tics),
            "unique_sectors": int(lc_summary["unique_sectors"] or 0),
            "bytes_archive": int(lc_summary["bytes_archive"] or 0),
            "bytes_raw_fits": int(lc_summary["bytes_raw_fits"] or 0),
            "by_product": by_product,
            "search_runs": int(runs_total),
            "detections_by_status": det_counts,
        }

    # ---- Search runs & detections ----

    def create_search_run(
        self,
        name: str,
        pipeline_version: str,
        params: dict[str, Any],
        *,
        targets_total: int = 0,
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO search_runs (name, pipeline_version, params_json, targets_total, started_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, pipeline_version, json.dumps(params, sort_keys=True), int(targets_total), utcnow_iso()),
            )
            return int(cur.lastrowid)

    def finish_search_run(self, run_id: int, *, status: str = "completed", targets_done: int = 0) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE search_runs
                SET status = ?, targets_done = ?, finished_at = ?
                WHERE id = ?
                """,
                (status, int(targets_done), utcnow_iso(), int(run_id)),
            )

    def insert_detection(self, *, run_id: int, cand: Any) -> int:
        now = utcnow_iso()
        extra_json = json.dumps(
            {
                "v_shape_ratio": cand.v_shape_ratio,
                "centroid_shift_px": cand.centroid_shift_px,
                "centroid_sigma": cand.centroid_sigma,
                "crowdsap": cand.crowdsap,
                "baseline_days": cand.baseline_days,
                "n_points": cand.n_points,
                "depth_err": cand.depth_err,
                "tls_t0": cand.tls_t0,
                "tls_duration": cand.tls_duration,
                "tls_snr": cand.tls_snr,
                "tls_odd_even": cand.tls_odd_even,
            },
            sort_keys=True,
        )
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO detections (
                    run_id, tic, sectors_json, product, period, t0, duration, depth,
                    snr, sde, n_transits, tls_sde, tls_period, tls_depth,
                    odd_even_sigma, secondary_sigma, vet_status, vet_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (
                    int(run_id),
                    int(cand.tic),
                    json.dumps(list(cand.sectors)),
                    str(cand.product),
                    float(cand.period),
                    float(cand.t0),
                    float(cand.duration),
                    float(cand.depth),
                    float(cand.snr),
                    float(cand.sde),
                    int(cand.n_transits),
                    cand.tls_sde,
                    cand.tls_period,
                    cand.tls_depth,
                    float(cand.odd_even_sigma),
                    float(cand.secondary_sigma),
                    extra_json,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def list_detections(
        self,
        *,
        run_id: int | None = None,
        vet_status: str | None = None,
        only_pending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM detections WHERE 1=1"
        params: list[Any] = []
        if run_id is not None:
            sql += " AND run_id = ?"
            params.append(int(run_id))
        if only_pending:
            sql += " AND vet_status = 'pending'"
        elif vet_status:
            sql += " AND vet_status = ?"
            params.append(str(vet_status))
        sql += " ORDER BY snr DESC, sde DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def update_detection_vetting(self, *, detection_id: int, vet_status: str, vet_json: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE detections
                SET vet_status = ?, vet_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (str(vet_status), vet_json, utcnow_iso(), int(detection_id)),
            )

    def set_user_verdict(self, *, detection_id: int, verdict: str, notes: str = "") -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE detections
                SET user_verdict = ?, user_notes = ?, updated_at = ?
                WHERE id = ?
                """,
                (str(verdict), str(notes), utcnow_iso(), int(detection_id)),
            )

    def get_detection(self, detection_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM detections WHERE id = ?", (int(detection_id),)).fetchone()
        return dict(row) if row is not None else None

    def list_search_runs(self, *, limit: int = 15) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM search_runs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_sky_points(self, *, limit: int = 2000) -> list[dict[str, Any]]:
        """Compact celestial coordinates + archive/detection state for the live sky map."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    t.tic, t.ra, t.dec, t.tmag, t.teff, t.rad, t.cohort, t.priority,
                    COUNT(DISTINCT CASE WHEN l.status = 'ok' THEN l.sector END) AS n_sectors,
                    MAX(d.id) AS latest_det_id,
                    (
                        SELECT d2.vet_status FROM detections d2
                        WHERE d2.tic = t.tic
                        ORDER BY d2.snr DESC, d2.id DESC
                        LIMIT 1
                    ) AS best_verdict
                FROM targets t
                LEFT JOIN lightcurves l ON l.tic = t.tic AND l.status = 'ok'
                LEFT JOIN detections d ON d.tic = t.tic
                WHERE t.ra IS NOT NULL AND t.dec IS NOT NULL
                GROUP BY t.tic
                ORDER BY n_sectors DESC, t.priority DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- Autopilot progress tracking ----

    def record_sector_scan(self, *, sector: int, product: str, sampled_count: int, targets_saved: int) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO sector_scans (sector, product, sampled_count, targets_saved, scanned_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(sector, product) DO UPDATE SET
                    sampled_count = excluded.sampled_count,
                    targets_saved = excluded.targets_saved,
                    scanned_at = excluded.scanned_at
                """,
                (int(sector), str(product), int(sampled_count), int(targets_saved), utcnow_iso()),
            )

    def get_scanned_sectors(self, *, product: str = "spoc") -> set[int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT sector FROM sector_scans WHERE product = ?",
                (str(product),),
            ).fetchall()
        return {int(r["sector"]) for r in rows}

    def mark_fetch_attempted(self, tics: Iterable[int]) -> None:
        now = utcnow_iso()
        rows = [(int(t), now) for t in dict.fromkeys(tics)]
        if not rows:
            return
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO target_scans (tic, fetch_attempted_at)
                VALUES (?, ?)
                ON CONFLICT(tic) DO UPDATE SET fetch_attempted_at = excluded.fetch_attempted_at
                """,
                rows,
            )

    def mark_targets_searched(self, tics_sectors: Iterable[tuple[int, int]], *, mode: str = "bls") -> None:
        now = utcnow_iso()
        rows = [(int(t), int(n_sec), now) for t, n_sec in tics_sectors]
        if not rows:
            return
        with self.connect() as conn:
            if mode == "single":
                conn.executemany(
                    """
                    INSERT INTO target_scans (tic, single_sectors_count, single_scanned_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(tic) DO UPDATE SET
                        single_sectors_count = excluded.single_sectors_count,
                        single_scanned_at = excluded.single_scanned_at
                    """,
                    rows,
                )
            else:
                conn.executemany(
                    """
                    INSERT INTO target_scans (tic, bls_sectors_count, bls_scanned_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(tic) DO UPDATE SET
                        bls_sectors_count = excluded.bls_sectors_count,
                        bls_scanned_at = excluded.bls_scanned_at
                    """,
                    rows,
                )

    def list_unfetched_targets(self, *, cohort: str | None = None, limit: int = 20) -> list[int]:
        """Prioritized targets that have not yet been fetched into the local archive."""
        sql = """
            SELECT t.tic
            FROM targets t
            LEFT JOIN target_scans ts ON ts.tic = t.tic
            WHERE ts.fetch_attempted_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM lightcurves l WHERE l.tic = t.tic AND l.status = 'ok'
              )
        """
        params: list[Any] = []
        if cohort:
            sql += " AND t.cohort = ?"
            params.append(cohort)
        sql += " ORDER BY t.priority DESC, t.tic ASC LIMIT ?"
        params.append(int(limit))
        with self.connect() as conn:
            return [int(r["tic"]) for r in conn.execute(sql, params).fetchall()]

    def list_unsearched_archived_tics(
        self,
        *,
        cohort: str | None = None,
        mode: str = "bls",
        limit: int = 50,
    ) -> list[int]:
        """Archived targets that haven't been searched yet (or gained new sectors since last scan)."""
        count_col = "single_sectors_count" if mode == "single" else "bls_sectors_count"
        sql = f"""
            SELECT l.tic, COUNT(DISTINCT l.sector) AS cur_sectors
            FROM lightcurves l
            LEFT JOIN targets t ON t.tic = l.tic
            LEFT JOIN target_scans ts ON ts.tic = l.tic
            WHERE l.status = 'ok'
        """
        params: list[Any] = []
        if cohort:
            sql += " AND t.cohort = ?"
            params.append(cohort)
        sql += f"""
            GROUP BY l.tic
            HAVING cur_sectors > COALESCE(MAX(ts.{count_col}), 0)
            ORDER BY COALESCE(MAX(t.priority), 0.0) DESC, l.tic ASC
            LIMIT ?
        """
        params.append(int(limit))
        with self.connect() as conn:
            return [int(r["tic"]) for r in conn.execute(sql, params).fetchall()]
