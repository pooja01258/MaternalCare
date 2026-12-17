"""Compact SQLite database layer and overdue/escalation engine for MaternalCare."""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import date, datetime
from typing import Any

from werkzeug.security import generate_password_hash

try:
    import psycopg  # type: ignore
except ImportError:  # pragma: no cover - optional for local SQLite runs
    psycopg = None

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "maternal_healthcare.db")


def get_database_url() -> str:
    """Return managed Postgres URL from env if configured."""
    return (
        os.environ.get("DATABASE_URL", "").strip()
        or os.environ.get("POSTGRES_URL", "").strip()
    )


def is_postgres(db_path: str | None = None) -> bool:
    """Use Postgres when DATABASE_URL/POSTGRES_URL is set and no explicit SQLite file is requested."""
    if db_path or os.environ.get("MATERNALCARE_DB"):
        return False
    url = get_database_url()
    return url.startswith("postgres://") or url.startswith("postgresql://")


class PgRow(dict):
    """Row supporting both dict key lookup (`row['col']`) and index lookup (`row[0]`)."""

    def __init__(self, columns: list[str], values: tuple[Any, ...]):
        super().__init__(zip(columns, values))
        self._values = values

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


def _translate_sql(sql: str) -> str:
    translated = sql.replace("?", "%s")
    if re.match(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+", translated, re.I):
        translated = re.sub(
            r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+",
            "INSERT INTO ",
            translated,
            count=1,
            flags=re.I,
        ).rstrip().rstrip(";")
        translated = f"{translated} ON CONFLICT DO NOTHING"
    return translated


class PgCursorWrapper:
    """Minimal sqlite3.Cursor-compatible wrapper around a psycopg cursor."""

    def __init__(self, cur: Any, lastrowid: int | None = None):
        self._cur = cur
        self.lastrowid = lastrowid

    def _wrap(self, row: tuple[Any, ...] | None) -> PgRow | None:
        if row is None:
            return None
        cols = [d.name for d in self._cur.description]
        return PgRow(cols, row)

    def fetchone(self) -> PgRow | None:
        return self._wrap(self._cur.fetchone())

    def fetchall(self) -> list[PgRow]:
        rows = self._cur.fetchall()
        if not rows:
            return []
        cols = [d.name for d in self._cur.description]
        return [PgRow(cols, r) for r in rows]


class PgConnectionWrapper:
    """Minimal sqlite3.Connection-compatible wrapper around a psycopg connection."""

    def __init__(self, raw_conn: Any):
        self._conn = raw_conn

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> PgCursorWrapper:
        translated = _translate_sql(sql)
        cur = self._conn.cursor()
        is_insert = bool(re.match(r"^\s*INSERT\s+INTO\s+", translated, re.I))
        has_returning = "RETURNING" in translated.upper()
        has_conflict = "ON CONFLICT" in translated.upper()
        lastrowid: int | None = None

        if is_insert and not has_returning and not has_conflict:
            try:
                cur.execute("SAVEPOINT mc_insert_sp")
                cur.execute(translated.rstrip().rstrip(";") + " RETURNING id", params)
                row = cur.fetchone()
                cur.execute("RELEASE SAVEPOINT mc_insert_sp")
                if row:
                    lastrowid = int(row[0])
                return PgCursorWrapper(cur, lastrowid=lastrowid)
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT mc_insert_sp")
                cur.execute(translated, params)
                return PgCursorWrapper(cur, lastrowid=None)

        cur.execute(translated, params)
        return PgCursorWrapper(cur, lastrowid=lastrowid)

    def executemany(self, sql: str, seq_of_params: Any) -> None:
        translated = _translate_sql(sql)
        cur = self._conn.cursor()
        cur.executemany(translated, seq_of_params)

    def executescript(self, script: str) -> None:
        cur = self._conn.cursor()
        for stmt in script.split(";"):
            if stmt.strip():
                cur.execute(stmt)

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


def get_db_path() -> str:
    """Return active SQLite database path (overrideable via MATERNALCARE_DB env var)."""
    if os.environ.get("MATERNALCARE_DB"):
        return os.environ["MATERNALCARE_DB"]
    if os.environ.get("VERCEL"):
        return "/tmp/maternal_healthcare.db"
    return DEFAULT_DB_PATH


def get_connection(db_path: str | None = None) -> Any:
    """Open a configured database connection (Postgres if DATABASE_URL is set, else SQLite)."""
    if is_postgres(db_path):
        if psycopg is None:
            raise RuntimeError("psycopg is required when DATABASE_URL is set.")
        return PgConnectionWrapper(psycopg.connect(get_database_url()))

    path = db_path or get_db_path()
    conn = sqlite3.connect(path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    return conn


def _init_postgres_db(conn: PgConnectionWrapper) -> None:
    """Create PostgreSQL tables and indexes if they do not exist."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS hospitals (
            id SERIAL PRIMARY KEY,
            code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            district TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            full_name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('staff', 'asha', 'authority')),
            hospital_id INTEGER REFERENCES hospitals(id) ON DELETE SET NULL,
            phone TEXT,
            last_lat DOUBLE PRECISION,
            last_lng DOUBLE PRECISION,
            location_updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS mock_abha_registry (
            abha_number TEXT PRIMARY KEY,
            full_name TEXT NOT NULL,
            age INTEGER NOT NULL,
            phone TEXT NOT NULL,
            address TEXT NOT NULL,
            blood_group TEXT NOT NULL,
            linked_hospital_code TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS patients (
            id SERIAL PRIMARY KEY,
            registration_id TEXT NOT NULL UNIQUE,
            abha_number TEXT UNIQUE,
            full_name TEXT NOT NULL,
            age INTEGER NOT NULL CHECK(age BETWEEN 12 AND 65),
            phone TEXT NOT NULL,
            address TEXT NOT NULL,
            hospital_id INTEGER NOT NULL REFERENCES hospitals(id),
            assigned_worker_id INTEGER REFERENCES users(id),
            lmp_date TEXT,
            latitude DOUBLE PRECISION,
            longitude DOUBLE PRECISION,
            location_updated_at TEXT,
            overdue_since TEXT,
            case_status TEXT NOT NULL DEFAULT 'active'
                CHECK(case_status IN ('active', 'overdue', 'escalated', 'resolved')),
            last_resolved_at TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS checkups (
            id SERIAL PRIMARY KEY,
            patient_id INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
            checkup_date TEXT NOT NULL,
            bp_systolic INTEGER CHECK(bp_systolic IS NULL OR bp_systolic BETWEEN 50 AND 260),
            bp_diastolic INTEGER CHECK(bp_diastolic IS NULL OR bp_diastolic BETWEEN 30 AND 160),
            weight_kg DOUBLE PRECISION CHECK(weight_kg IS NULL OR weight_kg BETWEEN 25 AND 200),
            hb_level DOUBLE PRECISION CHECK(hb_level IS NULL OR hb_level BETWEEN 2 AND 22),
            notes TEXT,
            next_checkup_date TEXT,
            verified INTEGER NOT NULL DEFAULT 1 CHECK(verified IN (0, 1)),
            recorded_by_id INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS followups (
            id SERIAL PRIMARY KEY,
            patient_id INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
            worker_id INTEGER REFERENCES users(id),
            followup_date TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK(
                outcome IN ('contacted', 'visited', 'rescheduled', 'unreachable', 'resolved')
            ),
            remarks TEXT,
            visit_lat DOUBLE PRECISION,
            visit_lng DOUBLE PRECISION,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS alerts (
            id SERIAL PRIMARY KEY,
            patient_id INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
            target_role TEXT NOT NULL CHECK(target_role IN ('staff', 'asha', 'authority')),
            target_user_id INTEGER REFERENCES users(id),
            alert_type TEXT NOT NULL CHECK(alert_type IN ('overdue_first', 'escalation_14d')),
            episode_key TEXT NOT NULL,
            message TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0 CHECK(is_read IN (0, 1)),
            created_at TEXT NOT NULL,
            UNIQUE(patient_id, target_role, alert_type, episode_key)
        );

        CREATE TABLE IF NOT EXISTS audit_logs (
            id SERIAL PRIMARY KEY,
            actor_user_id INTEGER REFERENCES users(id),
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id INTEGER,
            details TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS hindsight_memories (
            id SERIAL PRIMARY KEY,
            bank_id TEXT NOT NULL,
            memory_type TEXT NOT NULL DEFAULT 'experience',
            content TEXT NOT NULL,
            entities TEXT NOT NULL DEFAULT '[]',
            metadata TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_patients_reg ON patients(registration_id);
        CREATE INDEX IF NOT EXISTS idx_patients_abha ON patients(abha_number);
        CREATE INDEX IF NOT EXISTS idx_patients_status ON patients(case_status, hospital_id);
        CREATE INDEX IF NOT EXISTS idx_patients_worker ON patients(assigned_worker_id, case_status);
        CREATE INDEX IF NOT EXISTS idx_checkups_patient_latest ON checkups(patient_id, checkup_date DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_followups_patient ON followups(patient_id, followup_date DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_alerts_unread ON alerts(target_role, target_user_id, is_read);
        CREATE INDEX IF NOT EXISTS idx_hindsight_bank ON hindsight_memories(bank_id, created_at DESC);
        """
    )
    conn.commit()


def init_db(db_path: str | None = None) -> None:
    """Create normalized tables and indexes if they do not exist."""
    if is_postgres(db_path):
        conn = get_connection(db_path)
        try:
            _init_postgres_db(conn)
        finally:
            conn.close()
        return

    path = db_path or get_db_path()
    is_new_file = not os.path.exists(path) or os.path.getsize(path) == 0

    conn = sqlite3.connect(path, timeout=15.0)
    try:
        if is_new_file:
            # Must be set before any table creation for SQLite to enable incremental auto_vacuum
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS hospitals (
                id INTEGER PRIMARY KEY,
                code TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                district TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('staff', 'asha', 'authority')),
                hospital_id INTEGER REFERENCES hospitals(id) ON DELETE SET NULL,
                phone TEXT,
                last_lat REAL,
                last_lng REAL,
                location_updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS mock_abha_registry (
                abha_number TEXT PRIMARY KEY,
                full_name TEXT NOT NULL,
                age INTEGER NOT NULL,
                phone TEXT NOT NULL,
                address TEXT NOT NULL,
                blood_group TEXT NOT NULL,
                linked_hospital_code TEXT NOT NULL
            ) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS patients (
                id INTEGER PRIMARY KEY,
                registration_id TEXT NOT NULL UNIQUE,
                abha_number TEXT UNIQUE,
                full_name TEXT NOT NULL,
                age INTEGER NOT NULL CHECK(age BETWEEN 12 AND 65),
                phone TEXT NOT NULL,
                address TEXT NOT NULL,
                hospital_id INTEGER NOT NULL REFERENCES hospitals(id),
                assigned_worker_id INTEGER REFERENCES users(id),
                lmp_date TEXT,
                latitude REAL,
                longitude REAL,
                location_updated_at TEXT,
                overdue_since TEXT,
                case_status TEXT NOT NULL DEFAULT 'active'
                    CHECK(case_status IN ('active', 'overdue', 'escalated', 'resolved')),
                last_resolved_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS checkups (
                id INTEGER PRIMARY KEY,
                patient_id INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
                checkup_date TEXT NOT NULL,
                bp_systolic INTEGER CHECK(bp_systolic IS NULL OR bp_systolic BETWEEN 50 AND 260),
                bp_diastolic INTEGER CHECK(bp_diastolic IS NULL OR bp_diastolic BETWEEN 30 AND 160),
                weight_kg REAL CHECK(weight_kg IS NULL OR weight_kg BETWEEN 25 AND 200),
                hb_level REAL CHECK(hb_level IS NULL OR hb_level BETWEEN 2 AND 22),
                notes TEXT,
                next_checkup_date TEXT,
                verified INTEGER NOT NULL DEFAULT 1 CHECK(verified IN (0, 1)),
                recorded_by_id INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS followups (
                id INTEGER PRIMARY KEY,
                patient_id INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
                worker_id INTEGER REFERENCES users(id),
                followup_date TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK(
                    outcome IN ('contacted', 'visited', 'rescheduled', 'unreachable', 'resolved')
                ),
                remarks TEXT,
                visit_lat REAL,
                visit_lng REAL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY,
                patient_id INTEGER NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
                target_role TEXT NOT NULL CHECK(target_role IN ('staff', 'asha', 'authority')),
                target_user_id INTEGER REFERENCES users(id),
                alert_type TEXT NOT NULL CHECK(alert_type IN ('overdue_first', 'escalation_14d')),
                episode_key TEXT NOT NULL,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0 CHECK(is_read IN (0, 1)),
                created_at TEXT NOT NULL,
                UNIQUE(patient_id, target_role, alert_type, episode_key)
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY,
                actor_user_id INTEGER REFERENCES users(id),
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id INTEGER,
                details TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS hindsight_memories (
                id INTEGER PRIMARY KEY,
                bank_id TEXT NOT NULL,
                memory_type TEXT NOT NULL DEFAULT 'experience',
                content TEXT NOT NULL,
                entities TEXT NOT NULL DEFAULT '[]',
                metadata TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_patients_reg ON patients(registration_id);
            CREATE INDEX IF NOT EXISTS idx_patients_abha ON patients(abha_number);
            CREATE INDEX IF NOT EXISTS idx_patients_status ON patients(case_status, hospital_id);
            CREATE INDEX IF NOT EXISTS idx_patients_worker ON patients(assigned_worker_id, case_status);
            CREATE INDEX IF NOT EXISTS idx_checkups_patient_latest ON checkups(patient_id, checkup_date DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_followups_patient ON followups(patient_id, followup_date DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_alerts_unread ON alerts(target_role, target_user_id, is_read);
            CREATE INDEX IF NOT EXISTS idx_hindsight_bank ON hindsight_memories(bank_id, created_at DESC);
            """
        )

        # Safe additive column guards if upgrading an existing database without duplicating ALTER TABLE
        _ensure_columns(conn, "checkups", {"next_checkup_date": "TEXT"})
        _ensure_columns(
            conn,
            "users",
            {"last_lat": "REAL", "last_lng": "REAL", "location_updated_at": "TEXT"},
        )
        _ensure_columns(
            conn,
            "patients",
            {"latitude": "REAL", "longitude": "REAL", "location_updated_at": "TEXT"},
        )
        _ensure_columns(conn, "followups", {"visit_lat": "REAL", "visit_lng": "REAL"})

        conn.commit()
    finally:
        conn.close()


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """Add missing columns safely without repeating ALTER TABLE."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col_name, col_type in columns.items():
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type};")


def ensure_default_users_and_hospitals(conn: sqlite3.Connection) -> None:
    """Create minimal demo hospitals and accounts if the database has no users."""
    count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if count > 0:
        return

    hospitals = [
        ("PHC-HYD-01", "Charminar Community Health Centre", "Hyderabad"),
        ("PHC-HYD-02", "Secunderabad Urban PHC", "Hyderabad"),
        ("PHC-RNG-01", "Rajendranagar Maternal Clinic", "Rangareddy"),
        ("PHC-MED-01", "Medchal Primary Health Centre", "Medchal-Malkajgiri"),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO hospitals (code, name, district) VALUES (?, ?, ?)",
        hospitals,
    )
    hosp_map = {
        row["code"]: row["id"]
        for row in conn.execute("SELECT id, code FROM hospitals").fetchall()
    }

    demo_pw = generate_password_hash("demo123")
    users = [
        ("staff_charminar", demo_pw, "Dr. Kavitha Rao", "staff", hosp_map["PHC-HYD-01"], "9000100001"),
        ("staff_secbad", demo_pw, "Nurse Swapna Reddy", "staff", hosp_map["PHC-HYD-02"], "9000100002"),
        ("asha_anita", demo_pw, "Anita Devi (ASHA)", "asha", hosp_map["PHC-HYD-01"], "9000200001"),
        ("asha_lakshmi", demo_pw, "Lakshmi Bai (ANM)", "asha", hosp_map["PHC-HYD-01"], "9000200002"),
        ("asha_meena", demo_pw, "Meena Kumari (ASHA)", "asha", hosp_map["PHC-HYD-02"], "9000200003"),
        ("asha_padma", demo_pw, "Padma Goud (ASHA)", "asha", hosp_map["PHC-RNG-01"], "9000200004"),
        ("authority_dmo", demo_pw, "Dr. Ramesh Chandra (DMO)", "authority", None, "9000300001"),
    ]
    conn.executemany(
        """
        INSERT OR IGNORE INTO users (username, password_hash, full_name, role, hospital_id, phone)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        users,
    )
    conn.commit()


def generate_registration_id(conn: sqlite3.Connection) -> str:
    """Generate unique project registration ID (e.g., MC-2026-0001)."""
    year = date.today().year
    row = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM patients").fetchone()
    seq = int(row["next_id"])
    candidate = f"MC-{year}-{seq:04d}"
    while conn.execute(
        "SELECT 1 FROM patients WHERE registration_id = ?", (candidate,)
    ).fetchone():
        seq += 1
        candidate = f"MC-{year}-{seq:04d}"
    return candidate


def log_audit(
    conn: sqlite3.Connection,
    actor_user_id: int | None,
    action: str,
    entity_type: str,
    entity_id: int | None,
    details: str = "",
) -> None:
    """Append an audit trail record."""
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO audit_logs (actor_user_id, action, entity_type, entity_id, details, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (actor_user_id, action, entity_type, entity_id, details, now),
    )


def _create_alert_once(
    conn: sqlite3.Connection,
    patient_id: int,
    target_role: str,
    target_user_id: int | None,
    alert_type: str,
    episode_key: str,
    message: str,
) -> None:
    """Insert an in-app alert if it has not already been raised for this overdue episode."""
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT OR IGNORE INTO alerts
            (patient_id, target_role, target_user_id, alert_type, episode_key, message, is_read, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (patient_id, target_role, target_user_id, alert_type, episode_key, message, now),
    )


def refresh_overdue_statuses(
    conn: sqlite3.Connection, as_of_date: str | None = None
) -> dict[str, int]:
    """
    Evaluate all patients against their latest checkup's next_checkup_date.

    Rules from MaternalCare Project Brief:
    - Identify latest checkup for each pregnancy.
    - Mark overdue only when next_checkup_date has passed and no later checkup exists.
    - Persist overdue_since when first marked overdue (do not recompute 14 days from due date).
    - First alert: notify assigned ASHA worker and healthcare staff.
    - Escalate to government authority when >= 14 days from overdue_since.
    """
    today_str = as_of_date or date.today().isoformat()
    today_dt = date.fromisoformat(today_str)

    patients = conn.execute(
        """
        SELECT p.id, p.registration_id, p.full_name, p.hospital_id,
               p.assigned_worker_id, p.overdue_since, p.case_status
        FROM patients p
        """
    ).fetchall()

    counts = {"active": 0, "overdue": 0, "escalated": 0, "resolved": 0}

    for patient in patients:
        latest = conn.execute(
            """
            SELECT id, checkup_date, next_checkup_date, verified
            FROM checkups
            WHERE patient_id = ?
            ORDER BY checkup_date DESC, id DESC
            LIMIT 1
            """,
            (patient["id"],),
        ).fetchone()

        if latest is None or not latest["next_checkup_date"]:
            # No due date recorded yet; remain active/resolved as stored
            status = patient["case_status"] if patient["case_status"] == "resolved" else "active"
            counts[status] = counts.get(status, 0) + 1
            continue

        due_dt = date.fromisoformat(latest["next_checkup_date"])

        if today_dt > due_dt:
            overdue_since = patient["overdue_since"] or today_str
            overdue_dt = date.fromisoformat(overdue_since)
            days_overdue = (today_dt - overdue_dt).days
            episode_key = f"{latest['id']}:{overdue_since}"

            if days_overdue >= 14:
                new_status = "escalated"
                _create_alert_once(
                    conn,
                    patient["id"],
                    "authority",
                    None,
                    "escalation_14d",
                    episode_key,
                    (
                        f"14-day Escalation: {patient['full_name']} ({patient['registration_id']}) "
                        f"overdue since {overdue_since} ({days_overdue} days unresolved)."
                    ),
                )
            else:
                new_status = "overdue"

            # Ensure first alerts exist for assigned ASHA worker and hospital staff
            _create_alert_once(
                conn,
                patient["id"],
                "asha",
                patient["assigned_worker_id"],
                "overdue_first",
                episode_key,
                (
                    f"Overdue Follow-up: {patient['full_name']} ({patient['registration_id']}) "
                    f"missed checkup due {latest['next_checkup_date']}."
                ),
            )
            _create_alert_once(
                conn,
                patient["id"],
                "staff",
                None,
                "overdue_first",
                episode_key,
                (
                    f"Overdue Alert: {patient['full_name']} ({patient['registration_id']}) "
                    f"missed checkup due {latest['next_checkup_date']}."
                ),
            )

            if patient["case_status"] != new_status or patient["overdue_since"] != overdue_since:
                conn.execute(
                    """
                    UPDATE patients
                    SET case_status = ?, overdue_since = ?
                    WHERE id = ?
                    """,
                    (new_status, overdue_since, patient["id"]),
                )
            counts[new_status] += 1
        else:
            # Due date has not passed yet
            if patient["overdue_since"] is not None or patient["case_status"] in ("overdue", "escalated"):
                conn.execute(
                    """
                    UPDATE patients
                    SET case_status = 'active', overdue_since = NULL
                    WHERE id = ?
                    """,
                    (patient["id"],),
                )
                counts["active"] += 1
            else:
                status = patient["case_status"] if patient["case_status"] == "resolved" else "active"
                counts[status] += 1

    conn.commit()
    return counts


def record_checkup(
    conn: sqlite3.Connection,
    patient_id: int,
    checkup_date: str,
    bp_systolic: int | None,
    bp_diastolic: int | None,
    weight_kg: float | None,
    hb_level: float | None,
    notes: str,
    next_checkup_date: str | None,
    recorded_by_id: int | None,
    verified: int = 1,
    as_of_date: str | None = None,
) -> int:
    """Insert a checkup and resolve open overdue/escalation state if verified."""
    clean_next = next_checkup_date.strip() if next_checkup_date else None
    if clean_next == "":
        clean_next = None

    now = datetime.now().isoformat(timespec="seconds")
    patient_before = conn.execute(
        "SELECT case_status, overdue_since FROM patients WHERE id = ?",
        (patient_id,),
    ).fetchone()

    cur = conn.execute(
        """
        INSERT INTO checkups (
            patient_id, checkup_date, bp_systolic, bp_diastolic, weight_kg,
            hb_level, notes, next_checkup_date, verified, recorded_by_id, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            patient_id,
            checkup_date,
            bp_systolic,
            bp_diastolic,
            weight_kg,
            hb_level,
            notes.strip(),
            clean_next,
            1 if verified else 0,
            recorded_by_id,
            now,
        ),
    )
    checkup_id = int(cur.lastrowid)

    if verified and patient_before and patient_before["case_status"] in ("overdue", "escalated"):
        # Verified checkup resolves the overdue/escalated episode and stops further escalation
        new_status = "active" if clean_next else "resolved"
        conn.execute(
            """
            UPDATE patients
            SET case_status = ?, overdue_since = NULL, last_resolved_at = ?
            WHERE id = ?
            """,
            (new_status, now, patient_id),
        )
        conn.execute(
            "UPDATE alerts SET is_read = 1 WHERE patient_id = ? AND is_read = 0",
            (patient_id,),
        )
        log_audit(
            conn,
            recorded_by_id,
            "resolve_overdue_case",
            "patient",
            patient_id,
            f"Resolved via verified checkup #{checkup_id} on {checkup_date}",
        )
    else:
        log_audit(
            conn,
            recorded_by_id,
            "add_checkup",
            "checkup",
            checkup_id,
            f"Checkup recorded on {checkup_date}; next_due={clean_next or 'none'}",
        )

    conn.commit()
    refresh_overdue_statuses(conn, as_of_date=as_of_date)
    return checkup_id


def get_storage_stats(conn: Any, db_path: str | None = None) -> dict[str, Any]:
    """Return database storage statistics and table row counts."""
    tables = [
        "hospitals",
        "users",
        "mock_abha_registry",
        "patients",
        "checkups",
        "followups",
        "alerts",
        "audit_logs",
    ]
    if isinstance(conn, PgConnectionWrapper) or is_postgres(db_path):
        row_counts = {
            tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            for tbl in tables
        }
        return {
            "db_path": "postgresql (managed)",
            "file_bytes": 0,
            "file_kb": 0.0,
            "wal_bytes": 0,
            "page_size": 8192,
            "page_count": 0,
            "freelist_count": 0,
            "auto_vacuum": "POSTGRES_AUTOVACUUM",
            "journal_mode": "WAL (PG)",
            "row_counts": row_counts,
            "total_rows": sum(row_counts.values()),
        }

    path = db_path or get_db_path()
    # Flush WAL pages so file size reflects actual compact state accurately
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    page_size = conn.execute("PRAGMA page_size;").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count;").fetchone()[0]
    freelist_count = conn.execute("PRAGMA freelist_count;").fetchone()[0]
    auto_vacuum = conn.execute("PRAGMA auto_vacuum;").fetchone()[0]
    journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]

    file_bytes = os.path.getsize(path) if os.path.exists(path) else 0
    wal_path = f"{path}-wal"
    wal_bytes = os.path.getsize(wal_path) if os.path.exists(wal_path) else 0

    row_counts = {
        tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        for tbl in tables
    }

    auto_vacuum_labels = {0: "NONE", 1: "FULL", 2: "INCREMENTAL"}
    return {
        "db_path": path,
        "file_bytes": file_bytes,
        "file_kb": round(file_bytes / 1024, 2),
        "wal_bytes": wal_bytes,
        "page_size": page_size,
        "page_count": page_count,
        "freelist_count": freelist_count,
        "auto_vacuum": auto_vacuum_labels.get(auto_vacuum, str(auto_vacuum)),
        "journal_mode": str(journal_mode).upper(),
        "row_counts": row_counts,
        "total_rows": sum(row_counts.values()),
    }


def compact_database(db_path: str | None = None) -> dict[str, Any]:
    """
    Shrink the SQLite database using VACUUM + ANALYZE + WAL checkpoint,
    returning before/after storage metrics.
    """
    if is_postgres(db_path):
        conn = get_connection(db_path)
        try:
            stats = get_storage_stats(conn, db_path)
        finally:
            conn.close()
        return {"before": stats, "after": stats, "saved_bytes": 0, "saved_kb": 0.0}

    path = db_path or get_db_path()
    conn = get_connection(path)
    try:
        before = get_storage_stats(conn, path)
        conn.execute("PRAGMA incremental_vacuum;")
        conn.execute("ANALYZE;")
        conn.execute("VACUUM;")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        after = get_storage_stats(conn, path)
    finally:
        conn.close()

    saved_bytes = max(0, before["file_bytes"] - after["file_bytes"])
    return {
        "before": before,
        "after": after,
        "saved_bytes": saved_bytes,
        "saved_kb": round(saved_bytes / 1024, 2),
    }
