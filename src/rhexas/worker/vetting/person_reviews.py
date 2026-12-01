"""Human verdict overrides for vetting candidates. Separate from automated ``vetting.verdict``."""
from __future__ import annotations

import json
import time
from importlib import resources
from pathlib import Path

META_SEED_KEY = "person_review_seed_applied"
DEFAULT_REVIEWER = "Rhexas review 2026-11-29"

VERDICT_KEYS = frozenset({"known", "binary", "blend", "instrument", "follow_up"})

VERDICT_LABELS = {
    "known": "Reviewed: known object",
    "binary": "Reviewed: binary",
    "blend": "Reviewed: blend",
    "instrument": "Reviewed: instrument effect",
    "follow_up": "Worth follow-up",
}

_TABLE = """
CREATE TABLE IF NOT EXISTS person_reviews (
    tic INTEGER NOT NULL,
    sector INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (tic, sector)
);
CREATE INDEX IF NOT EXISTS person_reviews_by_verdict ON person_reviews(verdict);
"""


def normalize_verdict(raw) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text or text in {"clear", "null", "none"}:
        return None
    if text not in VERDICT_KEYS:
        raise ValueError(f"verdict must be one of: {', '.join(sorted(VERDICT_KEYS))}")
    return text


def label_for(verdict: str | None) -> str | None:
    if not verdict:
        return None
    return VERDICT_LABELS.get(str(verdict).strip().lower())


def migrate(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    conn.executescript(_TABLE)
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)")
    conn.execute("INSERT OR IGNORE INTO schema_migrations (name) VALUES ('person-reviews-v1')")
    _apply_seed_once(conn)


def _seed_applied(conn) -> bool:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (META_SEED_KEY,)).fetchone()
    if row is None:
        return False
    try:
        payload = json.loads(row[0] if not hasattr(row, "keys") else row["value"])
    except (TypeError, json.JSONDecodeError):
        return str(row[0] if not hasattr(row, "keys") else row["value"]).strip() == "1"
    return bool(payload) if isinstance(payload, bool) else str(payload).strip() == "1"


def _mark_seed_applied(conn) -> None:
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (META_SEED_KEY, json.dumps(True)),
    )


def _load_seed_rows() -> list[dict]:
    path = Path(__file__).resolve().parent / "person_review_seed.json"
    try:
        ref = resources.files("rhexas.worker.vetting").joinpath("person_review_seed.json")
        raw = ref.read_text(encoding="utf-8")
    except Exception:
        raw = path.read_text(encoding="utf-8")
    payload = json.loads(raw)
    if not isinstance(payload, list):
        raise ValueError("person_review_seed.json must be a list")
    return payload


def _apply_seed_once(conn) -> None:
    if _seed_applied(conn):
        return
    now = time.time()
    try:
        rows = _load_seed_rows()
    except Exception:
        _mark_seed_applied(conn)
        return
    for item in rows:
        if not isinstance(item, dict):
            continue
        try:
            tic = int(item["tic"])
            sector = int(item["sector"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            verdict = normalize_verdict(item.get("verdict"))
        except ValueError:
            continue
        if verdict is None:
            continue
        note = str(item.get("note") or "").strip()
        exists = conn.execute(
            "SELECT 1 FROM vetting WHERE tic=? AND sector=?",
            (tic, sector),
        ).fetchone()
        if exists is None:
            continue
        prior = conn.execute(
            "SELECT 1 FROM person_reviews WHERE tic=? AND sector=?",
            (tic, sector),
        ).fetchone()
        if prior is not None:
            continue
        conn.execute(
            """INSERT INTO person_reviews (tic, sector, verdict, note, reviewer, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (tic, sector, verdict, note, DEFAULT_REVIEWER, now),
        )
    _mark_seed_applied(conn)


def public_fields(row) -> dict:
    if row is None:
        return {
            "person_verdict": None,
            "person_note": None,
            "person_updated_at": None,
            "person_label": None,
        }
    keys = row.keys() if hasattr(row, "keys") else row
    verdict = row["verdict"] if "verdict" in keys else None
    return {
        "person_verdict": verdict,
        "person_note": row["note"] if "note" in keys else None,
        "person_updated_at": row["updated_at"] if "updated_at" in keys else None,
        "person_label": label_for(verdict),
    }


def map_for_vetting(conn) -> dict[tuple[int, int], dict]:
    migrate(conn)
    rows = conn.execute("SELECT tic, sector, verdict, note, updated_at FROM person_reviews").fetchall()
    out: dict[tuple[int, int], dict] = {}
    for row in rows:
        tic, sector = int(row["tic"]), int(row["sector"])
        out[(tic, sector)] = public_fields(row)
    return out


def get(conn, tic: int, sector: int) -> dict:
    migrate(conn)
    row = conn.execute(
        "SELECT tic, sector, verdict, note, reviewer, updated_at FROM person_reviews WHERE tic=? AND sector=?",
        (int(tic), int(sector)),
    ).fetchone()
    return public_fields(row)


def list_rows(conn) -> list[dict]:
    migrate(conn)
    rows = conn.execute(
        """SELECT tic, sector, verdict, note, reviewer, updated_at
           FROM person_reviews ORDER BY updated_at DESC"""
    ).fetchall()
    out = []
    for row in rows:
        item = {
            "tic": int(row["tic"]),
            "sector": int(row["sector"]),
            "verdict": row["verdict"],
            "note": row["note"] or "",
            "reviewer": row["reviewer"] or "",
            "updated_at": row["updated_at"],
            "label": label_for(row["verdict"]),
        }
        out.append(item)
    return out


def set_review(
    conn,
    tic: int,
    sector: int,
    verdict: str,
    note: str = "",
    reviewer: str = "",
    now: float | None = None,
) -> dict:
    migrate(conn)
    tic_i, sector_i = int(tic), int(sector)
    verdict_n = normalize_verdict(verdict)
    if verdict_n is None:
        raise ValueError("verdict is required to set a person review")
    exists = conn.execute(
        "SELECT 1 FROM vetting WHERE tic=? AND sector=?",
        (tic_i, sector_i),
    ).fetchone()
    if exists is None:
        raise LookupError("That tic and sector are not in the vetting table.")
    stamp = time.time() if now is None else float(now)
    note_s = str(note or "").strip()
    reviewer_s = str(reviewer or "").strip() or "local"
    conn.execute(
        """INSERT INTO person_reviews (tic, sector, verdict, note, reviewer, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(tic, sector) DO UPDATE SET
               verdict=excluded.verdict,
               note=excluded.note,
               reviewer=excluded.reviewer,
               updated_at=excluded.updated_at""",
        (tic_i, sector_i, verdict_n, note_s, reviewer_s, stamp),
    )
    return get(conn, tic_i, sector_i)


def clear_review(conn, tic: int, sector: int) -> bool:
    migrate(conn)
    cur = conn.execute(
        "DELETE FROM person_reviews WHERE tic=? AND sector=?",
        (int(tic), int(sector)),
    )
    return cur.rowcount > 0


def import_rows(
    conn,
    items: list[dict],
    reviewer: str = "",
    now: float | None = None,
) -> int:
    migrate(conn)
    stamp = time.time() if now is None else float(now)
    reviewer_s = str(reviewer or "").strip() or "import"
    count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            tic = int(item["tic"])
            sector = int(item["sector"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            verdict = normalize_verdict(item.get("verdict"))
        except ValueError:
            continue
        if verdict is None:
            clear_review(conn, tic, sector)
            continue
        exists = conn.execute(
            "SELECT 1 FROM vetting WHERE tic=? AND sector=?",
            (tic, sector),
        ).fetchone()
        if exists is None:
            continue
        note = str(item.get("note") or "").strip()
        conn.execute(
            """INSERT INTO person_reviews (tic, sector, verdict, note, reviewer, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(tic, sector) DO UPDATE SET
                   verdict=excluded.verdict,
                   note=excluded.note,
                   reviewer=excluded.reviewer,
                   updated_at=excluded.updated_at""",
            (tic, sector, verdict, note, reviewer_s, stamp),
        )
        count += 1
    return count


def merge_person(item: dict, person: dict | None) -> dict:
    out = dict(item)
    fields = public_fields(None) if person is None else person
    out.update(fields)
    return out


def load_json_file(path: Path) -> list[dict]:
    raw = Path(path).expanduser().read_text(encoding="utf-8")
    payload = json.loads(raw)
    if not isinstance(payload, list):
        raise ValueError("import file must be a JSON list")
    return payload