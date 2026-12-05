"""Simulated ABHA (Ayushman Bharat Health Account) lookup for the MaternalCare prototype."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

PROTOTYPE_ABHA_NOTICE = (
    "Prototype simulation only: looks up fictional mock ABHA records locally. "
    "Not connected to live ABDM / NHA services."
)

_DIGITS_RE = re.compile(r"\D+")


def normalize_abha_number(raw: str | None) -> str | None:
    """
    Validate and format a 14-digit ABHA number as XX-XXXX-XXXX-XXXX.

    Returns None if empty; raises ValueError if non-empty and invalid.
    """
    if not raw or not raw.strip():
        return None
    digits = _DIGITS_RE.sub("", raw.strip())
    if len(digits) != 14:
        raise ValueError("ABHA number must contain exactly 14 digits (XX-XXXX-XXXX-XXXX).")
    return f"{digits[0:2]}-{digits[2:6]}-{digits[6:10]}-{digits[10:14]}"


def fetch_patient_summary_by_query(conn: sqlite3.Connection, query: str) -> dict[str, Any] | None:
    """Find a registered patient by project registration ID or formatted/raw ABHA number."""
    cleaned = query.strip()
    if not cleaned:
        return None

    abha_formatted: str | None = None
    try:
        abha_formatted = normalize_abha_number(cleaned)
    except ValueError:
        abha_formatted = None

    row = conn.execute(
        """
        SELECT p.*, h.code AS hospital_code, h.name AS hospital_name, h.district AS hospital_district,
               u.full_name AS worker_name, u.phone AS worker_phone
        FROM patients p
        JOIN hospitals h ON h.id = p.hospital_id
        LEFT JOIN users u ON u.id = p.assigned_worker_id
        WHERE UPPER(p.registration_id) = UPPER(?)
           OR (? IS NOT NULL AND p.abha_number = ?)
        LIMIT 1
        """,
        (cleaned, abha_formatted, abha_formatted),
    ).fetchone()

    if row is None:
        return None

    latest_checkup = conn.execute(
        """
        SELECT id, checkup_date, bp_systolic, bp_diastolic, weight_kg, hb_level,
               notes, next_checkup_date, verified
        FROM checkups
        WHERE patient_id = ?
        ORDER BY checkup_date DESC, id DESC
        LIMIT 1
        """,
        (row["id"],),
    ).fetchone()

    recent_followups = conn.execute(
        """
        SELECT f.followup_date, f.outcome, f.remarks, u.full_name AS worker_name
        FROM followups f
        LEFT JOIN users u ON u.id = f.worker_id
        WHERE f.patient_id = ?
        ORDER BY f.followup_date DESC, f.id DESC
        LIMIT 5
        """,
        (row["id"],),
    ).fetchall()

    result = dict(row)
    result["latest_checkup"] = dict(latest_checkup) if latest_checkup else None
    result["recent_followups"] = [dict(f) for f in recent_followups]
    return result


def lookup_abha_prototype(conn: sqlite3.Connection, abha_raw: str) -> dict[str, Any]:
    """
    Simulate fetching a maternal record or demographic profile using an ABHA number.

    Checks registered patients first, then falls back to the local mock ABHA directory.
    """
    formatted = normalize_abha_number(abha_raw)
    if not formatted:
        raise ValueError("Please enter a 14-digit ABHA number.")

    patient = fetch_patient_summary_by_query(conn, formatted)
    if patient:
        return {
            "status": "registered_patient",
            "abha_number": formatted,
            "registered": True,
            "patient": patient,
            "prototype_notice": PROTOTYPE_ABHA_NOTICE,
        }

    mock_row = conn.execute(
        """
        SELECT m.*, h.id AS hospital_id, h.name AS hospital_name, h.district AS hospital_district
        FROM mock_abha_registry m
        LEFT JOIN hospitals h ON h.code = m.linked_hospital_code
        WHERE m.abha_number = ?
        """,
        (formatted,),
    ).fetchone()

    if mock_row:
        return {
            "status": "mock_abha_found",
            "abha_number": formatted,
            "registered": False,
            "profile": dict(mock_row),
            "prototype_notice": PROTOTYPE_ABHA_NOTICE,
        }

    return {
        "status": "not_found",
        "abha_number": formatted,
        "registered": False,
        "prototype_notice": PROTOTYPE_ABHA_NOTICE,
    }
