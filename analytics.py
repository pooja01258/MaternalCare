"""Data analysis engine over synthetic & live MaternalCare SQLite records."""

from __future__ import annotations

import sqlite3
from typing import Any

from database import get_storage_stats


def compute_analytics(conn: sqlite3.Connection, db_path: str | None = None) -> dict[str, Any]:
    """Analyze patient checkups, overdue rates, 14-day escalations, clinical risks, and workload."""
    total_patients = conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
    total_checkups = conn.execute("SELECT COUNT(*) FROM checkups").fetchone()[0]
    total_followups = conn.execute("SELECT COUNT(*) FROM followups").fetchone()[0]
    unread_alerts = conn.execute("SELECT COUNT(*) FROM alerts WHERE is_read = 0").fetchone()[0]
    resolved_history_count = conn.execute(
        "SELECT COUNT(DISTINCT entity_id) FROM audit_logs WHERE action = 'resolve_overdue_case'"
    ).fetchone()[0]

    status_rows = conn.execute(
        "SELECT case_status, COUNT(*) AS cnt FROM patients GROUP BY case_status"
    ).fetchall()
    status_counts = {"active": 0, "overdue": 0, "escalated": 0, "resolved": 0}
    for row in status_rows:
        status_counts[row["case_status"]] = row["cnt"]

    overdue_total = status_counts["overdue"] + status_counts["escalated"]
    overdue_pct = round((overdue_total / total_patients) * 100, 1) if total_patients else 0.0
    escalation_pct = (
        round((status_counts["escalated"] / total_patients) * 100, 1) if total_patients else 0.0
    )

    # Latest checkup clinical risk scan per patient
    latest_clinical = conn.execute(
        """
        SELECT p.id, p.registration_id, p.abha_number, p.full_name, p.age,
               p.case_status, p.overdue_since, h.name AS hospital_name,
               u.full_name AS worker_name,
               c.checkup_date, c.next_checkup_date, c.bp_systolic, c.bp_diastolic,
               c.weight_kg, c.hb_level
        FROM patients p
        JOIN hospitals h ON h.id = p.hospital_id
        LEFT JOIN users u ON u.id = p.assigned_worker_id
        LEFT JOIN checkups c ON c.id = (
            SELECT c2.id FROM checkups c2
            WHERE c2.patient_id = p.id
            ORDER BY c2.checkup_date DESC, c2.id DESC
            LIMIT 1
        )
        """
    ).fetchall()

    high_bp_count = 0
    low_hb_count = 0
    dual_risk_count = 0
    bp_sys_vals = []
    hb_vals = []
    high_risk_patients = []

    for r in latest_clinical:
        sys_bp = r["bp_systolic"]
        dia_bp = r["bp_diastolic"]
        hb = r["hb_level"]
        if sys_bp is not None:
            bp_sys_vals.append(sys_bp)
        if hb is not None:
            hb_vals.append(hb)

        is_high_bp = (sys_bp is not None and sys_bp >= 140) or (dia_bp is not None and dia_bp >= 90)
        is_low_hb = hb is not None and hb < 10.0

        if is_high_bp:
            high_bp_count += 1
        if is_low_hb:
            low_hb_count += 1
        if is_high_bp and is_low_hb:
            dual_risk_count += 1

        if is_high_bp or is_low_hb or r["case_status"] == "escalated":
            flags = []
            if r["case_status"] == "escalated":
                flags.append("14d Escalated")
            elif r["case_status"] == "overdue":
                flags.append("Overdue")
            if is_high_bp:
                flags.append(f"High BP ({sys_bp}/{dia_bp})")
            if is_low_hb:
                flags.append(f"Low Hb ({hb} g/dL)")
            high_risk_patients.append(
                {
                    "id": r["id"],
                    "registration_id": r["registration_id"],
                    "abha_number": r["abha_number"],
                    "full_name": r["full_name"],
                    "hospital_name": r["hospital_name"],
                    "worker_name": r["worker_name"],
                    "case_status": r["case_status"],
                    "next_checkup_date": r["next_checkup_date"],
                    "flags": flags,
                    "severity": len(flags) + (2 if r["case_status"] == "escalated" else 0),
                }
            )

    high_risk_patients.sort(key=lambda item: item["severity"], reverse=True)

    # Hospital breakdown
    hospital_rows = conn.execute(
        """
        SELECT h.code, h.name, h.district,
               COUNT(p.id) AS total_patients,
               SUM(CASE WHEN p.case_status = 'active' THEN 1 ELSE 0 END) AS active_count,
               SUM(CASE WHEN p.case_status = 'overdue' THEN 1 ELSE 0 END) AS overdue_count,
               SUM(CASE WHEN p.case_status = 'escalated' THEN 1 ELSE 0 END) AS escalated_count
        FROM hospitals h
        LEFT JOIN patients p ON p.hospital_id = h.id
        GROUP BY h.id
        ORDER BY total_patients DESC, h.id
        """
    ).fetchall()
    hospital_breakdown = []
    for h in hospital_rows:
        tot = h["total_patients"] or 0
        esc = h["escalated_count"] or 0
        od = (h["overdue_count"] or 0) + esc
        hospital_breakdown.append(
            {
                "code": h["code"],
                "name": h["name"],
                "district": h["district"],
                "total_patients": tot,
                "active_count": h["active_count"] or 0,
                "overdue_count": h["overdue_count"] or 0,
                "escalated_count": esc,
                "overdue_pct": round((od / tot) * 100, 1) if tot else 0.0,
            }
        )

    # ASHA / ANM worker workload & latest location tracking
    worker_rows = conn.execute(
        """
        SELECT u.id, u.username, u.full_name, u.phone, u.last_lat, u.last_lng,
               u.location_updated_at, h.name AS hospital_name,
               COUNT(p.id) AS assigned_cases,
               SUM(CASE WHEN p.case_status IN ('overdue', 'escalated') THEN 1 ELSE 0 END) AS open_overdue,
               SUM(CASE WHEN p.case_status = 'escalated' THEN 1 ELSE 0 END) AS escalated_cases,
               (SELECT COUNT(*) FROM followups f WHERE f.worker_id = u.id) AS followup_actions,
               (SELECT COUNT(*) FROM alerts a WHERE a.target_role = 'asha' AND a.target_user_id = u.id AND a.is_read = 0) AS unread_alerts
        FROM users u
        LEFT JOIN hospitals h ON h.id = u.hospital_id
        LEFT JOIN patients p ON p.assigned_worker_id = u.id
        WHERE u.role = 'asha'
        GROUP BY u.id
        ORDER BY open_overdue DESC, assigned_cases DESC
        """
    ).fetchall()
    worker_breakdown = [dict(w) for w in worker_rows]

    # Staff Nurse / Hospital staff activity & hospital caseload
    staff_rows = conn.execute(
        """
        SELECT u.id, u.username, u.full_name, u.phone, h.name AS hospital_name,
               (SELECT COUNT(*) FROM checkups c WHERE c.recorded_by_id = u.id) AS checkups_recorded,
               (SELECT COUNT(*) FROM audit_logs al WHERE al.actor_user_id = u.id AND al.action = 'resolve_overdue_case') AS resolved_cases,
               (SELECT COUNT(*) FROM patients p WHERE p.hospital_id = u.hospital_id) AS hospital_patients,
               (SELECT COUNT(*) FROM patients p WHERE p.hospital_id = u.hospital_id AND p.case_status IN ('overdue', 'escalated')) AS hospital_overdue
        FROM users u
        LEFT JOIN hospitals h ON h.id = u.hospital_id
        WHERE u.role = 'staff'
        ORDER BY checkups_recorded DESC, u.id
        """
    ).fetchall()
    staff_breakdown = [dict(s) for s in staff_rows]

    # Follow-up outcome distribution
    outcome_rows = conn.execute(
        """
        SELECT outcome, COUNT(*) AS cnt
        FROM followups
        GROUP BY outcome
        ORDER BY cnt DESC
        """
    ).fetchall()
    followup_outcomes = [dict(o) for o in outcome_rows]

    # Checkup volume by month
    monthly_rows = conn.execute(
        """
        SELECT substr(checkup_date, 1, 7) AS month, COUNT(*) AS cnt
        FROM checkups
        GROUP BY month
        ORDER BY month ASC
        """
    ).fetchall()
    monthly_checkups = [dict(m) for m in monthly_rows]

    avg_checkups = round(total_checkups / total_patients, 2) if total_patients else 0.0
    avg_bp_sys = round(sum(bp_sys_vals) / len(bp_sys_vals), 1) if bp_sys_vals else None
    avg_hb = round(sum(hb_vals) / len(hb_vals), 2) if hb_vals else None

    insights = []
    if total_patients:
        insights.append(
            f"{overdue_total} of {total_patients} tracked pregnancies ({overdue_pct}%) currently need follow-up "
            f"({status_counts['escalated']} escalated past 14 days)."
        )
        if high_bp_count or low_hb_count:
            insights.append(
                f"Clinical screening flagged {high_bp_count} high-BP cases (>=140/90 mmHg) and "
                f"{low_hb_count} low-hemoglobin cases (<10.0 g/dL), including {dual_risk_count} dual-risk cases."
            )
        if hospital_breakdown:
            top_hosp = max(hospital_breakdown, key=lambda x: x["overdue_pct"])
            insights.append(
                f"Highest overdue load is at {top_hosp['name']} ({top_hosp['overdue_pct']}% overdue/escalated)."
            )
        if resolved_history_count:
            insights.append(
                f"{resolved_history_count} previously overdue cases were successfully resolved via verified checkups."
            )

    storage = get_storage_stats(conn, db_path)

    return {
        "summary": {
            "total_patients": total_patients,
            "total_checkups": total_checkups,
            "total_followups": total_followups,
            "unread_alerts": unread_alerts,
            "resolved_history_count": resolved_history_count,
            "avg_checkups_per_patient": avg_checkups,
            "overdue_total": overdue_total,
            "overdue_pct": overdue_pct,
            "escalation_pct": escalation_pct,
            "status_counts": status_counts,
        },
        "clinical": {
            "high_bp_count": high_bp_count,
            "low_hb_count": low_hb_count,
            "dual_risk_count": dual_risk_count,
            "avg_bp_systolic": avg_bp_sys,
            "avg_hb": avg_hb,
            "high_risk_patients": high_risk_patients[:15],
        },
        "hospital_breakdown": hospital_breakdown,
        "worker_breakdown": worker_breakdown,
        "staff_breakdown": staff_breakdown,
        "followup_outcomes": followup_outcomes,
        "monthly_checkups": monthly_checkups,
        "insights": insights,
        "storage": storage,
    }
