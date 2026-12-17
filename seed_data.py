"""Synthetic fictional dataset generator for MaternalCare prototype & analysis."""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta

from database import (
    compact_database,
    ensure_default_users_and_hospitals,
    get_connection,
    get_db_path,
    init_db,
    log_audit,
    refresh_overdue_statuses,
)
from hindsight_agent import GLOBAL_BANK_ID, extract_entities

FIRST_NAMES = [
    "Ananya", "Bhavana", "Chaitra", "Deepika", "Eshwari", "Farida", "Gayatri",
    "Harika", "Indira", "Jyothi", "Kalpana", "Lavanya", "Madhavi", "Nandini",
    "Padmavathi", "Qamar", "Radhika", "Sandhya", "Tabassum", "Usha", "Vasudha",
    "Yamini", "Zoya", "Archana", "Bindu", "Divya", "Geetha", "Hema", "Kavya",
    "Mounika", "Niharika", "Pravalika", "Revathi", "Shalini", "Tejaswini", "Vani",
]

LAST_NAMES = [
    "Begum", "Devi", "Goud", "Kaur", "Kumari", "Naidu", "Patel", "Rao",
    "Reddy", "Sharma", "Sheikh", "Varma", "Yadav", "Choudhary", "Bano",
]

LOCALITIES = [
    "Moghalpura Ward 14", "Falaknuma Lane 3", "Trimulgherry Block B",
    "Bolarum East", "Attapur Crossroad", "Shivarampally Colony",
    "Kandlakoya Village", "Gundlapochampally", "Yakutpura Sector 2",
    "Alwal Main Road", "Budvel Hamlet", "Pudur Ward 5",
]

BLOOD_GROUPS = ["A+", "A-", "B+", "B-", "O+", "O-", "AB+", "AB-"]


def _synthetic_abha(rng: random.Random, index: int) -> str:
    """Generate a deterministic fictional 14-digit ABHA number (XX-XXXX-XXXX-XXXX)."""
    block1 = 27 + (index % 70)
    block2 = 1000 + ((index * 137 + rng.randint(10, 99)) % 8999)
    block3 = 1000 + ((index * 251 + rng.randint(10, 99)) % 8999)
    block4 = 1000 + ((index * 389 + rng.randint(10, 99)) % 8999)
    return f"{block1:02d}-{block2:04d}-{block3:04d}-{block4:04d}"


def seed_synthetic_data(
    db_path: str | None = None,
    patient_count: int = 65,
    unregistered_abha_count: int = 15,
    reference_date: date | None = None,
    reset_existing: bool = True,
    compact_after: bool = True,
) -> dict[str, int]:
    """
    Populate the SQLite database with rich fictional maternal healthcare data.

    Creates hospitals, users, mock ABHA directory entries, synthetic patients,
    multi-visit checkups (including high-BP and low-Hb cases), follow-ups,
    overdue (<14d) cases, 14-day escalated cases, and resolved cases.
    """
    path = db_path or get_db_path()
    init_db(path)
    conn = get_connection(path)
    ref = reference_date or date.today()
    rng = random.Random(20261205)

    try:
        if reset_existing:
            for tbl in (
                "hindsight_memories",
                "audit_logs",
                "alerts",
                "followups",
                "checkups",
                "patients",
                "mock_abha_registry",
            ):
                conn.execute(f"DELETE FROM {tbl}")
            conn.commit()

        ensure_default_users_and_hospitals(conn)

        hospitals = conn.execute("SELECT id, code FROM hospitals ORDER BY id").fetchall()
        asha_users = conn.execute(
            "SELECT id, hospital_id FROM users WHERE role = 'asha' ORDER BY id"
        ).fetchall()
        staff_users = conn.execute(
            "SELECT id, hospital_id FROM users WHERE role = 'staff' ORDER BY id"
        ).fetchall()

        staff_by_hosp = {u["hospital_id"]: u["id"] for u in staff_users}
        asha_by_hosp: dict[int, list[int]] = {}
        for u in asha_users:
            asha_by_hosp.setdefault(u["hospital_id"], []).append(u["id"])
        all_asha_ids = [u["id"] for u in asha_users]

        total_records = patient_count + unregistered_abha_count
        name_pool = [f"{fn} {ln}" for fn in FIRST_NAMES for ln in LAST_NAMES]
        rng.shuffle(name_pool)

        mock_profiles = []
        for idx in range(1, total_records + 1):
            full_name = name_pool[(idx - 1) % len(name_pool)]
            age = rng.randint(19, 38)
            phone = f"9800{idx:06d}"
            address = f"{rng.choice(LOCALITIES)}, Fictional Demo Area"
            hosp = hospitals[(idx - 1) % len(hospitals)]
            abha = _synthetic_abha(rng, idx)
            blood_group = rng.choice(BLOOD_GROUPS)
            mock_profiles.append((abha, full_name, age, phone, address, blood_group, hosp["code"], hosp["id"]))

        conn.executemany(
            """
            INSERT OR IGNORE INTO mock_abha_registry
                (abha_number, full_name, age, phone, address, blood_group, linked_hospital_code)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [p[:7] for p in mock_profiles],
        )

        created_patients = 0
        created_checkups = 0
        created_followups = 0

        # Cohort distribution across patient_count:
        # ~43% active (on-track), ~25% overdue (<14d), ~18% escalated (>=14d), ~14% resolved
        for idx in range(patient_count):
            abha, full_name, age, phone, address, _bg, _hcode, hosp_id = mock_profiles[idx]
            worker_pool = asha_by_hosp.get(hosp_id) or all_asha_ids
            worker_id = worker_pool[idx % len(worker_pool)]
            staff_id = staff_by_hosp.get(hosp_id, staff_users[0]["id"])

            reg_id = f"MC-{ref.year}-{idx + 1:04d}"
            lmp_date = (ref - timedelta(days=rng.randint(90, 245))).isoformat()
            created_ts = datetime.combine(ref - timedelta(days=rng.randint(40, 120)), datetime.min.time()).isoformat()
            lat = round(17.36 + rng.uniform(0.0, 0.16), 5)
            lng = round(78.42 + rng.uniform(0.0, 0.14), 5)
            loc_ts = created_ts

            pct = idx / max(1, patient_count)
            if pct < 0.43:
                cohort = "active"
            elif pct < 0.68:
                cohort = "overdue"
            elif pct < 0.86:
                cohort = "escalated"
            else:
                cohort = "resolved"

            overdue_since = None
            case_status = "active"
            last_resolved_at = None

            if cohort == "overdue":
                days_od = rng.randint(2, 12)
                overdue_since = (ref - timedelta(days=days_od)).isoformat()
                case_status = "overdue"
            elif cohort == "escalated":
                days_od = rng.randint(15, 34)
                overdue_since = (ref - timedelta(days=days_od)).isoformat()
                case_status = "escalated"
            elif cohort == "resolved":
                case_status = "active"
                last_resolved_at = (ref - timedelta(days=rng.randint(1, 7))).isoformat()

            cur = conn.execute(
                """
                INSERT INTO patients (
                    registration_id, abha_number, full_name, age, phone, address,
                    hospital_id, assigned_worker_id, lmp_date, latitude, longitude,
                    location_updated_at, overdue_since, case_status, last_resolved_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reg_id, abha, full_name, age, phone, address,
                    hosp_id, worker_id, lmp_date, lat, lng,
                    loc_ts, overdue_since, case_status, last_resolved_at, created_ts,
                ),
            )
            patient_id = int(cur.lastrowid)
            created_patients += 1

            # Generate 2 to 5 historical checkups per patient
            visit_count = rng.randint(2, 5)
            high_bp_patient = (idx % 6 == 0)
            anemia_patient = (idx % 5 == 0)
            base_weight = rng.uniform(47.0, 66.0)

            if cohort == "active":
                latest_due = ref + timedelta(days=rng.randint(3, 25))
                latest_visit = latest_due - timedelta(days=28)
            elif cohort == "overdue":
                od_dt = date.fromisoformat(overdue_since)
                latest_due = od_dt - timedelta(days=rng.randint(0, 2))
                latest_visit = latest_due - timedelta(days=28)
            elif cohort == "escalated":
                od_dt = date.fromisoformat(overdue_since)
                latest_due = od_dt - timedelta(days=rng.randint(0, 3))
                latest_visit = latest_due - timedelta(days=28)
            else:  # resolved
                latest_visit = ref - timedelta(days=rng.randint(1, 6))
                latest_due = latest_visit + timedelta(days=28)

            # Create earlier checkups leading up to latest_visit
            for v in range(visit_count):
                offset_cycles = visit_count - 1 - v
                v_date = latest_visit - timedelta(days=28 * offset_cycles)
                v_next = (
                    latest_due.isoformat()
                    if v == visit_count - 1
                    else (v_date + timedelta(days=28)).isoformat()
                )
                sys_bp = rng.randint(140, 158) if high_bp_patient else rng.randint(106, 128)
                dia_bp = rng.randint(90, 102) if high_bp_patient else rng.randint(68, 82)
                weight = round(base_weight + v * rng.uniform(0.6, 1.4), 1)
                hb = round(rng.uniform(8.2, 9.8), 1) if anemia_patient else round(rng.uniform(10.6, 13.0), 1)

                note_parts = [f"ANC visit #{v + 1}"]
                if sys_bp >= 140 or dia_bp >= 90:
                    note_parts.append("Elevated BP monitored")
                if hb < 10.0:
                    note_parts.append("IFA supplement advised (low Hb)")
                if cohort == "resolved" and v == visit_count - 1:
                    note_parts.append("Post-followup verified checkup completed")

                conn.execute(
                    """
                    INSERT INTO checkups (
                        patient_id, checkup_date, bp_systolic, bp_diastolic, weight_kg,
                        hb_level, notes, next_checkup_date, verified, recorded_by_id, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        patient_id,
                        v_date.isoformat(),
                        sys_bp,
                        dia_bp,
                        weight,
                        hb,
                        "; ".join(note_parts),
                        v_next,
                        staff_id,
                        datetime.combine(v_date, datetime.min.time()).isoformat(),
                    ),
                )
                created_checkups += 1

            # Create follow-up logs for overdue, escalated, and resolved cohorts
            if cohort == "overdue":
                f_date = date.fromisoformat(overdue_since) + timedelta(days=1)
                if f_date > ref:
                    f_date = ref
                outcome = rng.choice(["contacted", "visited", "rescheduled"])
                conn.execute(
                    """
                    INSERT INTO followups (patient_id, worker_id, followup_date, outcome, remarks, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        patient_id,
                        worker_id,
                        f_date.isoformat(),
                        outcome,
                        "ASHA reached out; advised visit to PHC this week.",
                        datetime.combine(f_date, datetime.min.time()).isoformat(),
                    ),
                )
                created_followups += 1
            elif cohort == "escalated":
                f1 = date.fromisoformat(overdue_since) + timedelta(days=2)
                f2 = date.fromisoformat(overdue_since) + timedelta(days=9)
                for fd, outc, rem in [
                    (f1, "unreachable", "Phone unreachable; home visit planned."),
                    (f2, "visited", "Family temporarily away; escalated to authority after 14 days."),
                ]:
                    conn.execute(
                        """
                        INSERT INTO followups (patient_id, worker_id, followup_date, outcome, remarks, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            patient_id,
                            worker_id,
                            fd.isoformat(),
                            outc,
                            rem,
                            datetime.combine(fd, datetime.min.time()).isoformat(),
                        ),
                    )
                    created_followups += 1
            elif cohort == "resolved":
                f_date = latest_visit - timedelta(days=2)
                conn.execute(
                    """
                    INSERT INTO followups (patient_id, worker_id, followup_date, outcome, remarks, created_at)
                    VALUES (?, ?, ?, 'resolved', 'ASHA accompanied patient; verified checkup completed.', ?)
                    """,
                    (
                        patient_id,
                        worker_id,
                        f_date.isoformat(),
                        datetime.combine(f_date, datetime.min.time()).isoformat(),
                    ),
                )
                created_followups += 1
                log_audit(
                    conn,
                    staff_id,
                    "resolve_overdue_case",
                    "patient",
                    patient_id,
                    f"Resolved after ASHA follow-up on {latest_visit.isoformat()}",
                )

        # Seed synthetic latest GPS pings for ASHA workers
        now_iso = datetime.combine(ref, datetime.min.time()).replace(hour=10, minute=30).isoformat()
        for w_idx, w in enumerate(asha_users):
            w_lat = round(17.37 + 0.03 * w_idx + rng.uniform(0.0, 0.02), 5)
            w_lng = round(78.44 + 0.02 * w_idx + rng.uniform(0.0, 0.02), 5)
            conn.execute(
                "UPDATE users SET last_lat = ?, last_lng = ?, location_updated_at = ? WHERE id = ?",
                (w_lat, w_lng, now_iso, w["id"]),
            )

        conn.commit()
        status_counts = refresh_overdue_statuses(conn, as_of_date=ref.isoformat())
        hindsight_count = _seed_hindsight_memories(conn, ref, rng)
        conn.commit()
    finally:
        conn.close()

    if compact_after:
        compact_database(path)

    return {
        "patients": created_patients,
        "mock_abha_profiles": len(mock_profiles),
        "unregistered_abha_profiles": unregistered_abha_count,
        "checkups": created_checkups,
        "followups": created_followups,
        "hindsight_memories": hindsight_count,
        **status_counts,
    }


def _seed_hindsight_memories(conn: Any, ref: date, rng: random.Random) -> int:
    """Seed Hindsight memory banks so Learning Curve (1 -> 5 -> 10+) is demonstrable."""
    import json

    rows_to_insert: list[tuple[str, str, str, str, str, str]] = []
    now_iso = datetime.combine(ref, datetime.min.time()).replace(hour=9, minute=0).isoformat()

    global_facts = [
        (
            "world_fact",
            "ASHA home visits in Sector B and Ward 4 have 3x higher resolution rate than phone calls when mothers are unreachable.",
        ),
        (
            "experience",
            "Tuesday afternoon slots show elevated missed checkups due to local market day and transport barriers.",
        ),
        (
            "world_fact",
            "Anemia cases (Hb < 10.0 g/dL) respond best when ASHA workers verify IFA tablet adherence during doorstep visits.",
        ),
        (
            "experience",
            "Morning clinic windows (9 AM - 11 AM) reduce transport-related missed appointments across rural localities.",
        ),
    ]
    for mtype, text in global_facts:
        rows_to_insert.append(
            (
                GLOBAL_BANK_ID,
                mtype,
                text,
                json.dumps(extract_entities(text)),
                json.dumps({"source": "seed_global"}),
                now_iso,
            )
        )

    outreach_notes = [
        "Mother prefers morning 9 AM - 11 AM visits; afternoon transport is difficult.",
        "Phone was unreachable twice; ASHA home visit succeeded with mother-in-law support.",
        "Husband works out of town on Tuesdays; reschedule clinic checkups to Friday morning.",
        "Responded well to reminder one day prior; prefers doorstep follow-up during monsoon rain.",
    ]

    patients = conn.execute(
        "SELECT id, registration_id, full_name, case_status, address FROM patients ORDER BY id"
    ).fetchall()
    for idx, p in enumerate(patients):
        bank_id = f"patient:{p['registration_id']}"
        checkups = conn.execute(
            "SELECT checkup_date, bp_systolic, bp_diastolic, hb_level, weight_kg, notes FROM checkups WHERE patient_id = ? ORDER BY checkup_date ASC",
            (p["id"],),
        ).fetchall()
        followups = conn.execute(
            "SELECT followup_date, outcome, remarks FROM followups WHERE patient_id = ? ORDER BY followup_date ASC",
            (p["id"],),
        ).fetchall()

        # Keep a few patients at Interaction 1 (cold start) to contrast with Interaction 5+
        if idx % 7 == 0 and checkups:
            c0 = checkups[0]
            txt = f"Initial registration & checkup for {p['full_name']} ({p['registration_id']}) on {c0['checkup_date']}."
            rows_to_insert.append(
                (bank_id, "experience", txt, json.dumps(extract_entities(txt)), json.dumps({"source": "seed"}), c0["checkup_date"] + "T10:00:00")
            )
            continue

        for c in checkups:
            bp = f"BP {c['bp_systolic']}/{c['bp_diastolic']}" if c["bp_systolic"] else "BP recorded"
            hb = f"Hb {c['hb_level']} g/dL" if c["hb_level"] else ""
            txt = f"Checkup on {c['checkup_date']} for {p['registration_id']}: {bp}, {hb}. {c['notes'] or ''}".strip()
            rows_to_insert.append(
                (bank_id, "experience", txt, json.dumps(extract_entities(txt)), json.dumps({"source": "checkup"}), c["checkup_date"] + "T10:30:00")
            )

        for f in followups:
            txt = f"Follow-up on {f['followup_date']} for {p['registration_id']}: outcome={f['outcome']}. {f['remarks'] or ''}".strip()
            rows_to_insert.append(
                (bank_id, "experience", txt, json.dumps(extract_entities(txt)), json.dumps({"source": "followup"}), f["followup_date"] + "T14:00:00")
            )

        if p["case_status"] in ("overdue", "escalated") or idx % 3 == 0:
            pref = outreach_notes[idx % len(outreach_notes)]
            txt = f"Learned outreach pattern for {p['full_name']} ({p['registration_id']}): {pref}"
            rows_to_insert.append(
                (bank_id, "observation", txt, json.dumps(extract_entities(txt)), json.dumps({"source": "learned_pattern"}), now_iso)
            )
        if p["case_status"] == "escalated":
            esc_txt = f"Case {p['registration_id']} escalated after 14-day overdue window; requires urgent ASHA home visit and verified checkup."
            rows_to_insert.append(
                (bank_id, "observation", esc_txt, json.dumps(extract_entities(esc_txt)), json.dumps({"source": "escalation"}), now_iso)
            )

    conn.executemany(
        """
        INSERT INTO hindsight_memories (bank_id, memory_type, content, entities, metadata, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows_to_insert,
    )
    return len(rows_to_insert)


if __name__ == "__main__":
    summary = seed_synthetic_data()
    print("Seeded synthetic MaternalCare dataset:", summary)
