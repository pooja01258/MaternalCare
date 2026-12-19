"""MaternalCare Flask Application — Hospital Website, ASHA Worker PWA, Authority & Analytics."""

from __future__ import annotations

import functools
import os
from datetime import date, datetime
from typing import Any, Callable

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.security import check_password_hash

from abha_mock import (
    PROTOTYPE_ABHA_NOTICE,
    fetch_patient_summary_by_query,
    lookup_abha_prototype,
    normalize_abha_number,
)
from analytics import compute_analytics
from database import (
    compact_database,
    ensure_default_users_and_hospitals,
    generate_registration_id,
    get_connection,
    get_db_path,
    get_storage_stats,
    init_db,
    log_audit,
    record_checkup,
    refresh_overdue_statuses,
)
from rate_limiter import RateLimitRule, SlidingWindowRateLimiter, rate_limit
from seed_data import seed_synthetic_data
from hindsight_agent import GLOBAL_BANK_ID, agent as hindsight_agent


def create_app(db_path: str | None = None, seed_if_empty: bool = True) -> Flask:
    """Create and configure the MaternalCare Flask application."""
    app = Flask(__name__)
    app.secret_key = os.environ.get("MATERNALCARE_SECRET", "maternalcare-hackathon-proto-2026")

    if db_path:
        os.environ["MATERNALCARE_DB"] = db_path
    active_db = db_path or get_db_path()
    app.config["DB_PATH"] = active_db

    limiter = SlidingWindowRateLimiter(
        {
            "read": RateLimitRule("read", max_requests=180, window_seconds=60),
            "write": RateLimitRule("write", max_requests=40, window_seconds=60),
            "abha": RateLimitRule("abha", max_requests=25, window_seconds=60),
            "system": RateLimitRule("system", max_requests=12, window_seconds=60),
        }
    )
    app.config["RATE_LIMITER"] = limiter

    init_db(active_db)
    conn = get_connection(active_db)
    try:
        ensure_default_users_and_hospitals(conn)
        patient_count = conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
    finally:
        conn.close()

    if seed_if_empty and patient_count == 0:
        seed_synthetic_data(db_path=active_db, reset_existing=False, compact_after=True)

    def db() -> Any:
        if "db_conn" not in g:
            g.db_conn = get_connection(app.config["DB_PATH"])
        return g.db_conn

    @app.teardown_appcontext
    def close_db(_exc: BaseException | None) -> None:
        conn_obj = g.pop("db_conn", None)
        if conn_obj is not None:
            conn_obj.close()

    @app.before_request
    def load_current_user() -> None:
        user_id = session.get("user_id")
        g.user = None
        if user_id is not None:
            row = db().execute(
                """
                SELECT u.id, u.username, u.full_name, u.role, u.hospital_id, u.phone,
                       h.name AS hospital_name, h.code AS hospital_code
                FROM users u
                LEFT JOIN hospitals h ON h.id = u.hospital_id
                WHERE u.id = ?
                """,
                (user_id,),
            ).fetchone()
            if row:
                g.user = dict(row)
            else:
                session.pop("user_id", None)

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        unread_count = 0
        if g.get("user"):
            u = g.user
            if u["role"] == "asha":
                unread_count = db().execute(
                    """
                    SELECT COUNT(*) FROM alerts
                    WHERE is_read = 0 AND target_role = 'asha' AND target_user_id = ?
                    """,
                    (u["id"],),
                ).fetchone()[0]
            elif u["role"] == "authority":
                unread_count = db().execute(
                    "SELECT COUNT(*) FROM alerts WHERE is_read = 0 AND target_role = 'authority'"
                ).fetchone()[0]
            else:
                unread_count = db().execute(
                    "SELECT COUNT(*) FROM alerts WHERE is_read = 0 AND target_role = 'staff'"
                ).fetchone()[0]
        return {
            "current_user": g.get("user"),
            "unread_alert_count": unread_count,
            "today_iso": date.today().isoformat(),
            "abha_notice": PROTOTYPE_ABHA_NOTICE,
        }

    def login_required(view: Callable) -> Callable:
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not g.get("user"):
                if request.path.startswith("/api/"):
                    return jsonify({"error": "authentication_required"}), 401
                return redirect(url_for("login", next=request.full_path))
            return view(*args, **kwargs)

        return wrapped

    def roles_required(*roles: str) -> Callable:
        def decorator(view: Callable) -> Callable:
            @functools.wraps(view)
            def wrapped(*args, **kwargs):
                if not g.get("user"):
                    if request.path.startswith("/api/"):
                        return jsonify({"error": "authentication_required"}), 401
                    return redirect(url_for("login", next=request.full_path))
                if g.user["role"] not in roles:
                    if request.path.startswith("/api/"):
                        return jsonify({"error": "forbidden", "required_roles": list(roles)}), 403
                    return (
                        render_template(
                            "error.html",
                            code=403,
                            title="Access Restricted",
                            message=(
                                f"Your current role ({g.user['role']}) does not have permission "
                                f"for this view. Required: {', '.join(roles)}."
                            ),
                        ),
                        403,
                    )
                return view(*args, **kwargs)

            return wrapped

        return decorator

    def _query_patients_with_latest(
        where_sql: str = "", params: tuple[Any, ...] = (), limit: int = 100
    ) -> list[dict[str, Any]]:
        sql = f"""
            SELECT p.*, h.name AS hospital_name, h.code AS hospital_code,
                   u.full_name AS worker_name,
                   c.checkup_date AS latest_checkup_date,
                   c.next_checkup_date AS latest_next_checkup_date,
                   c.bp_systolic AS latest_bp_sys,
                   c.bp_diastolic AS latest_bp_dia,
                   c.weight_kg AS latest_weight_kg,
                   c.hb_level AS latest_hb_level,
                   (SELECT f.followup_date || ' (' || f.outcome || ')'
                    FROM followups f WHERE f.patient_id = p.id
                    ORDER BY f.followup_date DESC, f.id DESC LIMIT 1) AS latest_followup
            FROM patients p
            JOIN hospitals h ON h.id = p.hospital_id
            LEFT JOIN users u ON u.id = p.assigned_worker_id
            LEFT JOIN checkups c ON c.id = (
                SELECT c2.id FROM checkups c2
                WHERE c2.patient_id = p.id
                ORDER BY c2.checkup_date DESC, c2.id DESC
                LIMIT 1
            )
            {where_sql}
            ORDER BY
                CASE p.case_status
                    WHEN 'escalated' THEN 1
                    WHEN 'overdue' THEN 2
                    WHEN 'active' THEN 3
                    ELSE 4
                END,
                p.overdue_since ASC,
                p.id DESC
            LIMIT ?
        """
        rows = db().execute(sql, (*params, limit)).fetchall()
        today_dt = date.today()
        result = []
        for r in rows:
            item = dict(r)
            if item["overdue_since"]:
                item["days_overdue"] = (today_dt - date.fromisoformat(item["overdue_since"])).days
            else:
                item["days_overdue"] = 0
            result.append(item)
        return result

    # ------------------------------------------------------------------
    # Authentication & Role Switching
    # ------------------------------------------------------------------

    @app.route("/login", methods=["GET", "POST"])
    @rate_limit(limiter, "read")
    def login():
        conn_obj = db()
        demo_users = conn_obj.execute(
            """
            SELECT u.id, u.username, u.full_name, u.role, h.name AS hospital_name
            FROM users u
            LEFT JOIN hospitals h ON h.id = u.hospital_id
            ORDER BY CASE u.role WHEN 'staff' THEN 1 WHEN 'asha' THEN 2 ELSE 3 END, u.id
            """
        ).fetchall()

        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            quick_user_id = request.form.get("quick_user_id", "").strip()

            user_row = None
            if quick_user_id.isdigit():
                user_row = conn_obj.execute(
                    "SELECT * FROM users WHERE id = ?", (int(quick_user_id),)
                ).fetchone()
            elif username:
                candidate = conn_obj.execute(
                    "SELECT * FROM users WHERE username = ?", (username,)
                ).fetchone()
                if candidate and check_password_hash(candidate["password_hash"], password):
                    user_row = candidate

            if not user_row:
                flash("Invalid username or password. Demo password is 'demo123'.", "error")
                return render_template("login.html", demo_users=demo_users), 401

            session["user_id"] = user_row["id"]
            log_audit(conn_obj, user_row["id"], "login", "user", user_row["id"], f"role={user_row['role']}")
            conn_obj.commit()

            next_url = request.args.get("next") or request.form.get("next")
            if next_url and next_url.startswith("/"):
                return redirect(next_url)
            if user_row["role"] == "asha":
                return redirect(url_for("worker_app"))
            if user_row["role"] == "authority":
                return redirect(url_for("authority_dashboard"))
            return redirect(url_for("index"))

        return render_template("login.html", demo_users=demo_users)

    @app.route("/logout")
    def logout():
        session.clear()
        flash("Signed out of MaternalCare.", "info")
        return redirect(url_for("login"))

    # ------------------------------------------------------------------
    # PWA Static Assets (Service Worker & Manifest)
    # ------------------------------------------------------------------

    @app.route("/manifest.webmanifest")
    def pwa_manifest():
        return send_from_directory(
            os.path.join(app.root_path, "static"),
            "manifest.webmanifest",
            mimetype="application/manifest+json",
        )

    @app.route("/sw.js")
    def pwa_sw():
        return send_from_directory(
            os.path.join(app.root_path, "static"),
            "sw.js",
            mimetype="application/javascript",
        )

    # ------------------------------------------------------------------
    # Hospital Staff Website Routes
    # ------------------------------------------------------------------

    @app.route("/")
    @login_required
    @rate_limit(limiter, "read")
    def index():
        if g.user["role"] == "asha":
            return redirect(url_for("worker_app"))
        if g.user["role"] == "authority":
            return redirect(url_for("authority_dashboard"))
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)

        q = request.args.get("q", "").strip()
        search_result = None
        abha_lookup_result = None
        if q:
            search_result = fetch_patient_summary_by_query(conn_obj, q)
            if not search_result:
                try:
                    abha_lookup_result = lookup_abha_prototype(conn_obj, q)
                except ValueError:
                    abha_lookup_result = None

        stats = compute_analytics(conn_obj, app.config["DB_PATH"])["summary"]
        return render_template(
            "index.html",
            stats=stats,
            q=q,
            search_result=search_result,
            abha_lookup_result=abha_lookup_result,
        )

    @app.route("/patients")
    @login_required
    @rate_limit(limiter, "read")
    def patients_list():
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)
        q = request.args.get("q", "").strip()
        status_filter = request.args.get("status", "").strip()

        clauses = []
        params: list[Any] = []
        if g.user["role"] == "asha":
            clauses.append("p.assigned_worker_id = ?")
            params.append(g.user["id"])
        if status_filter in ("active", "overdue", "escalated", "resolved"):
            clauses.append("p.case_status = ?")
            params.append(status_filter)
        if q:
            like = f"%{q}%"
            clauses.append(
                "(UPPER(p.registration_id) LIKE UPPER(?) OR UPPER(COALESCE(p.abha_number,'')) LIKE UPPER(?) "
                "OR LOWER(p.full_name) LIKE LOWER(?) OR p.phone LIKE ?)"
            )
            params.extend([like, like, like, like])

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        patients = _query_patients_with_latest(where_sql, tuple(params), limit=120)
        return render_template(
            "patients.html",
            patients=patients,
            q=q,
            status_filter=status_filter,
        )

    @app.route("/register", methods=["GET", "POST"])
    @roles_required("staff")
    @rate_limit(limiter, "write")
    def register_patient():
        conn_obj = db()
        hospitals = conn_obj.execute("SELECT * FROM hospitals ORDER BY id").fetchall()
        workers = conn_obj.execute(
            "SELECT id, full_name, hospital_id FROM users WHERE role = 'asha' ORDER BY full_name"
        ).fetchall()
        sample_abha = conn_obj.execute(
            """
            SELECT m.abha_number, m.full_name, m.linked_hospital_code
            FROM mock_abha_registry m
            LEFT JOIN patients p ON p.abha_number = m.abha_number
            WHERE p.id IS NULL
            LIMIT 5
            """
        ).fetchall()

        if request.method == "POST":
            full_name = request.form.get("full_name", "").strip()
            age_raw = request.form.get("age", "").strip()
            phone = request.form.get("phone", "").strip()
            address = request.form.get("address", "").strip()
            hospital_id = request.form.get("hospital_id", "").strip()
            worker_id = request.form.get("assigned_worker_id", "").strip()
            lmp_date = request.form.get("lmp_date", "").strip() or None
            abha_raw = request.form.get("abha_number", "").strip()
            initial_checkup_date = request.form.get("initial_checkup_date", "").strip()
            initial_next_due = request.form.get("initial_next_due", "").strip()

            errors = []
            if not full_name:
                errors.append("Patient name is required.")
            try:
                age = int(age_raw)
                if not (12 <= age <= 65):
                    errors.append("Age must be between 12 and 65.")
            except ValueError:
                age = 0
                errors.append("Valid age is required.")
            if not phone:
                errors.append("Contact phone number is required.")
            if not address:
                errors.append("Address / locality is required.")
            if not hospital_id.isdigit():
                errors.append("Select a participating hospital/PHC.")

            abha_formatted = None
            if abha_raw:
                try:
                    abha_formatted = normalize_abha_number(abha_raw)
                    exists = conn_obj.execute(
                        "SELECT registration_id FROM patients WHERE abha_number = ?",
                        (abha_formatted,),
                    ).fetchone()
                    if exists:
                        errors.append(
                            f"ABHA {abha_formatted} is already linked to {exists['registration_id']}."
                        )
                except ValueError as exc:
                    errors.append(str(exc))

            if errors:
                for err in errors:
                    flash(err, "error")
                return (
                    render_template(
                        "register.html",
                        hospitals=hospitals,
                        workers=workers,
                        sample_abha=sample_abha,
                        form=request.form,
                    ),
                    400,
                )

            reg_id = generate_registration_id(conn_obj)
            now = datetime.now().isoformat(timespec="seconds")
            cur = conn_obj.execute(
                """
                INSERT INTO patients (
                    registration_id, abha_number, full_name, age, phone, address,
                    hospital_id, assigned_worker_id, lmp_date, case_status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    reg_id,
                    abha_formatted,
                    full_name,
                    age,
                    phone,
                    address,
                    int(hospital_id),
                    int(worker_id) if worker_id.isdigit() else None,
                    lmp_date,
                    now,
                ),
            )
            patient_id = int(cur.lastrowid)
            log_audit(
                conn_obj,
                g.user["id"],
                "register_patient",
                "patient",
                patient_id,
                f"Registered {reg_id} (ABHA={abha_formatted or 'none'})",
            )
            conn_obj.commit()

            if initial_checkup_date:
                record_checkup(
                    conn_obj,
                    patient_id=patient_id,
                    checkup_date=initial_checkup_date,
                    bp_systolic=None,
                    bp_diastolic=None,
                    weight_kg=None,
                    hb_level=None,
                    notes="Initial registration checkup",
                    next_checkup_date=initial_next_due or None,
                    recorded_by_id=g.user["id"],
                    verified=1,
                )

            hindsight_agent.retain(
                conn_obj,
                f"patient:{reg_id}",
                f"Registered pregnancy record for {full_name} ({reg_id}), age {age}, address {address}.",
                memory_type="experience",
                metadata={"source": "registration", "patient_id": patient_id},
            )

            flash(f"Registered pregnancy record {reg_id}.", "success")
            return redirect(url_for("patient_detail", patient_id=patient_id))

        return render_template(
            "register.html",
            hospitals=hospitals,
            workers=workers,
            sample_abha=sample_abha,
            form={},
        )

    @app.route("/patient/<int:patient_id>")
    @login_required
    @rate_limit(limiter, "read")
    def patient_detail(patient_id: int):
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)

        patient = conn_obj.execute(
            """
            SELECT p.*, h.name AS hospital_name, h.code AS hospital_code,
                   u.full_name AS worker_name, u.phone AS worker_phone
            FROM patients p
            JOIN hospitals h ON h.id = p.hospital_id
            LEFT JOIN users u ON u.id = p.assigned_worker_id
            WHERE p.id = ?
            """,
            (patient_id,),
        ).fetchone()
        if not patient:
            abort(404)

        if g.user["role"] == "asha" and patient["assigned_worker_id"] != g.user["id"]:
            return (
                render_template(
                    "error.html",
                    code=403,
                    title="Case Not Assigned",
                    message="ASHA workers can only view cases assigned to them.",
                ),
                403,
            )

        checkups = conn_obj.execute(
            """
            SELECT c.*, u.full_name AS recorded_by_name
            FROM checkups c
            LEFT JOIN users u ON u.id = c.recorded_by_id
            WHERE c.patient_id = ?
            ORDER BY c.checkup_date DESC, c.id DESC
            """,
            (patient_id,),
        ).fetchall()

        followups = conn_obj.execute(
            """
            SELECT f.*, u.full_name AS worker_name
            FROM followups f
            LEFT JOIN users u ON u.id = f.worker_id
            WHERE f.patient_id = ?
            ORDER BY f.followup_date DESC, f.id DESC
            """,
            (patient_id,),
        ).fetchall()

        latest_checkup = checkups[0] if checkups else None
        days_overdue = 0
        if patient["overdue_since"]:
            days_overdue = (date.today() - date.fromisoformat(patient["overdue_since"])).days

        patient_dict = dict(patient)
        checkup_dicts = [dict(c) for c in checkups]
        followup_dicts = [dict(f) for f in followups]
        hindsight_brief = hindsight_agent.get_patient_brief(
            conn_obj, patient_dict, checkup_dicts, followup_dicts
        )

        return render_template(
            "patient_detail.html",
            patient=patient_dict,
            latest_checkup=dict(latest_checkup) if latest_checkup else None,
            checkups=checkup_dicts,
            followups=followup_dicts,
            days_overdue=days_overdue,
            hindsight_brief=hindsight_brief,
        )

    @app.route("/patient/<int:patient_id>/checkup", methods=["POST"])
    @roles_required("staff")
    @rate_limit(limiter, "write")
    def add_checkup(patient_id: int):
        conn_obj = db()
        patient = conn_obj.execute(
            "SELECT id, registration_id, full_name FROM patients WHERE id = ?", (patient_id,)
        ).fetchone()
        if not patient:
            abort(404)

        checkup_date = request.form.get("checkup_date", "").strip() or date.today().isoformat()
        next_checkup_date = request.form.get("next_checkup_date", "").strip() or None
        notes = request.form.get("notes", "").strip()
        verified = 1 if request.form.get("verified", "1") == "1" else 0

        def _parse_int(val: str) -> int | None:
            v = val.strip()
            return int(v) if v else None

        def _parse_float(val: str) -> float | None:
            v = val.strip()
            return float(v) if v else None

        try:
            bp_sys = _parse_int(request.form.get("bp_systolic", ""))
            bp_dia = _parse_int(request.form.get("bp_diastolic", ""))
            weight_kg = _parse_float(request.form.get("weight_kg", ""))
            hb_level = _parse_float(request.form.get("hb_level", ""))
        except ValueError:
            flash("Numeric fields (BP, weight, hemoglobin) must be valid numbers.", "error")
            return redirect(url_for("patient_detail", patient_id=patient_id))

        record_checkup(
            conn_obj,
            patient_id=patient_id,
            checkup_date=checkup_date,
            bp_systolic=bp_sys,
            bp_diastolic=bp_dia,
            weight_kg=weight_kg,
            hb_level=hb_level,
            notes=notes,
            next_checkup_date=next_checkup_date,
            recorded_by_id=g.user["id"],
            verified=verified,
        )
        bp_str = f"BP {bp_sys}/{bp_dia}" if bp_sys and bp_dia else "BP not recorded"
        hb_str = f", Hb {hb_level} g/dL" if hb_level else ""
        hindsight_agent.retain(
            conn_obj,
            f"patient:{patient['registration_id']}",
            (
                f"Checkup on {checkup_date} for {patient['full_name']} ({patient['registration_id']}): "
                f"{bp_str}{hb_str}, next due {next_checkup_date or 'not scheduled'}. "
                f"{'Verified checkup.' if verified else 'Unverified.'} {notes}"
            ).strip(),
            memory_type="experience",
            metadata={"source": "checkup", "verified": verified, "patient_id": patient_id},
        )
        flash(
            f"Checkup saved. Next checkup due date: {next_checkup_date or 'Not scheduled'}.",
            "success",
        )
        return redirect(url_for("patient_detail", patient_id=patient_id))

    @app.route("/patient/<int:patient_id>/followup", methods=["POST"])
    @roles_required("staff", "asha")
    @rate_limit(limiter, "write")
    def add_followup(patient_id: int):
        conn_obj = db()
        patient = conn_obj.execute(
            "SELECT id, registration_id, full_name, assigned_worker_id FROM patients WHERE id = ?",
            (patient_id,),
        ).fetchone()
        if not patient:
            abort(404)
        if g.user["role"] == "asha" and patient["assigned_worker_id"] != g.user["id"]:
            abort(403)

        followup_date = request.form.get("followup_date", "").strip() or date.today().isoformat()
        outcome = request.form.get("outcome", "contacted").strip()
        remarks = request.form.get("remarks", "").strip()

        def _parse_coord(val: str) -> float | None:
            v = val.strip()
            return float(v) if v else None

        try:
            visit_lat = _parse_coord(request.form.get("visit_lat", ""))
            visit_lng = _parse_coord(request.form.get("visit_lng", ""))
        except ValueError:
            visit_lat = None
            visit_lng = None

        if outcome not in ("contacted", "visited", "rescheduled", "unreachable", "resolved"):
            flash("Invalid follow-up outcome.", "error")
            return redirect(request.referrer or url_for("patient_detail", patient_id=patient_id))

        now = datetime.now().isoformat(timespec="seconds")
        conn_obj.execute(
            """
            INSERT INTO followups (
                patient_id, worker_id, followup_date, outcome, remarks,
                visit_lat, visit_lng, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (patient_id, g.user["id"], followup_date, outcome, remarks, visit_lat, visit_lng, now),
        )
        if visit_lat is not None and visit_lng is not None:
            conn_obj.execute(
                "UPDATE users SET last_lat = ?, last_lng = ?, location_updated_at = ? WHERE id = ?",
                (visit_lat, visit_lng, now, g.user["id"]),
            )
            if request.form.get("update_patient_pin") == "1":
                conn_obj.execute(
                    "UPDATE patients SET latitude = ?, longitude = ?, location_updated_at = ? WHERE id = ?",
                    (visit_lat, visit_lng, now, patient_id),
                )
        log_audit(
            conn_obj,
            g.user["id"],
            "record_followup",
            "patient",
            patient_id,
            f"Follow-up outcome={outcome} on {followup_date}",
        )
        conn_obj.commit()
        hindsight_agent.retain(
            conn_obj,
            f"patient:{patient['registration_id']}",
            (
                f"ASHA follow-up on {followup_date} for {patient['full_name']} ({patient['registration_id']}): "
                f"outcome={outcome}. {remarks}"
            ).strip(),
            memory_type="experience",
            metadata={"source": "followup", "outcome": outcome, "patient_id": patient_id},
        )
        flash("Follow-up attempt recorded.", "success")

        if request.form.get("source") == "worker":
            return redirect(url_for("worker_app"))
        return redirect(url_for("patient_detail", patient_id=patient_id))

    @app.route("/upcoming")
    @roles_required("staff", "authority")
    @rate_limit(limiter, "read")
    def upcoming_due_dates():
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)
        window = request.args.get("window", "14").strip()
        today_dt = date.today()

        all_cases = _query_patients_with_latest(limit=200)
        upcoming = []
        for item in all_cases:
            due_str = item.get("latest_next_checkup_date")
            if not due_str:
                continue
            due_dt = date.fromisoformat(due_str)
            days_until = (due_dt - today_dt).days
            item["days_until_due"] = days_until
            if window == "7" and not (0 <= days_until <= 7):
                continue
            if window == "14" and not (0 <= days_until <= 14):
                continue
            if window == "30" and not (0 <= days_until <= 30):
                continue
            if window == "all_future" and days_until < 0:
                continue
            upcoming.append(item)

        upcoming.sort(key=lambda x: (x["days_until_due"], x["registration_id"]))
        return render_template("upcoming.html", upcoming=upcoming, window=window)

    @app.route("/history")
    @roles_required("staff", "authority")
    @rate_limit(limiter, "read")
    def checkup_history_log():
        conn_obj = db()
        q = request.args.get("q", "").strip()
        params: list[Any] = []
        where_sql = ""
        if q:
            like = f"%{q}%"
            where_sql = (
                "WHERE UPPER(p.registration_id) LIKE UPPER(?) "
                "OR UPPER(COALESCE(p.abha_number,'')) LIKE UPPER(?) "
                "OR LOWER(p.full_name) LIKE LOWER(?)"
            )
            params.extend([like, like, like])

        rows = conn_obj.execute(
            f"""
            SELECT c.*, p.id AS patient_id, p.registration_id, p.abha_number, p.full_name,
                   h.name AS hospital_name, u.full_name AS recorded_by_name
            FROM checkups c
            JOIN patients p ON p.id = c.patient_id
            JOIN hospitals h ON h.id = p.hospital_id
            LEFT JOIN users u ON u.id = c.recorded_by_id
            {where_sql}
            ORDER BY c.checkup_date DESC, c.id DESC
            LIMIT 100
            """,
            tuple(params),
        ).fetchall()
        return render_template("history.html", records=[dict(r) for r in rows], q=q)

    @app.route("/dashboard")
    @roles_required("staff", "authority")
    @rate_limit(limiter, "read")
    def dashboard():
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)
        overdue_cases = _query_patients_with_latest(
            "WHERE p.case_status IN ('overdue', 'escalated')", limit=100
        )
        target_role = "authority" if g.user["role"] == "authority" else "staff"
        alerts = conn_obj.execute(
            """
            SELECT a.*, p.registration_id, p.full_name
            FROM alerts a
            JOIN patients p ON p.id = a.patient_id
            WHERE a.target_role = ?
            ORDER BY a.is_read ASC, a.created_at DESC
            LIMIT 25
            """,
            (target_role,),
        ).fetchall()
        return render_template(
            "dashboard.html",
            overdue_cases=overdue_cases,
            alerts=alerts,
        )

    @app.route("/alerts/<int:alert_id>/read", methods=["POST"])
    @login_required
    @rate_limit(limiter, "write")
    def mark_alert_read(alert_id: int):
        conn_obj = db()
        conn_obj.execute("UPDATE alerts SET is_read = 1 WHERE id = ?", (alert_id,))
        conn_obj.commit()
        return redirect(request.referrer or url_for("dashboard"))

    @app.route("/authority")
    @roles_required("authority")
    @rate_limit(limiter, "read")
    def authority_dashboard():
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)
        escalated_cases = _query_patients_with_latest(
            "WHERE p.case_status = 'escalated'", limit=100
        )
        overdue_cases = _query_patients_with_latest(
            "WHERE p.case_status = 'overdue'", limit=100
        )
        analytics_data = compute_analytics(conn_obj, app.config["DB_PATH"])
        authority_alerts = conn_obj.execute(
            """
            SELECT a.*, p.registration_id, p.full_name, p.phone
            FROM alerts a
            JOIN patients p ON p.id = a.patient_id
            WHERE a.target_role = 'authority'
            ORDER BY a.is_read ASC, a.created_at DESC, a.id DESC
            LIMIT 30
            """
        ).fetchall()
        audits = conn_obj.execute(
            """
            SELECT a.*, u.full_name AS actor_name
            FROM audit_logs a
            LEFT JOIN users u ON u.id = a.actor_user_id
            ORDER BY a.id DESC
            LIMIT 20
            """
        ).fetchall()
        alert_by_patient = {}
        for a in authority_alerts:
            if a["patient_id"] not in alert_by_patient:
                alert_by_patient[a["patient_id"]] = dict(a)
        for c in escalated_cases:
            c["alert"] = alert_by_patient.get(c["id"])

        authority_insight = hindsight_agent.get_authority_reflection(conn_obj, escalated_cases)

        return render_template(
            "authority.html",
            escalated_cases=escalated_cases,
            overdue_cases=overdue_cases,
            analytics=analytics_data,
            audits=audits,
            authority_insight=authority_insight,
        )

    # ------------------------------------------------------------------
    # Simulated ABHA Lookup, Analytics & System Optimization Routes
    # ------------------------------------------------------------------

    @app.route("/abha", methods=["GET"])
    @login_required
    @rate_limit(limiter, "abha")
    def abha_portal():
        conn_obj = db()
        abha_query = request.args.get("abha", "").strip()
        result = None
        error = None
        if abha_query:
            try:
                result = lookup_abha_prototype(conn_obj, abha_query)
            except ValueError as exc:
                error = str(exc)

        sample_registered = conn_obj.execute(
            """
            SELECT registration_id, abha_number, full_name, case_status
            FROM patients
            WHERE abha_number IS NOT NULL
            ORDER BY id LIMIT 6
            """
        ).fetchall()
        sample_unregistered = conn_obj.execute(
            """
            SELECT m.abha_number, m.full_name, m.linked_hospital_code
            FROM mock_abha_registry m
            LEFT JOIN patients p ON p.abha_number = m.abha_number
            WHERE p.id IS NULL
            ORDER BY m.abha_number LIMIT 6
            """
        ).fetchall()
        return render_template(
            "abha.html",
            abha_query=abha_query,
            result=result,
            error=error,
            sample_registered=sample_registered,
            sample_unregistered=sample_unregistered,
        )

    @app.route("/analytics")
    @roles_required("staff", "authority")
    @rate_limit(limiter, "read")
    def analytics_view():
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)
        data = compute_analytics(conn_obj, app.config["DB_PATH"])
        return render_template("analytics.html", data=data)

    @app.route("/system")
    @roles_required("staff", "authority")
    @rate_limit(limiter, "read")
    def system_status():
        conn_obj = db()
        storage = get_storage_stats(conn_obj, app.config["DB_PATH"])
        rl_stats = limiter.stats()
        return render_template("system.html", storage=storage, rl_stats=rl_stats)

    @app.route("/system/compact", methods=["POST"])
    @roles_required("staff", "authority")
    @rate_limit(limiter, "system")
    def system_compact():
        result = compact_database(app.config["DB_PATH"])
        flash(
            f"SQLite compacted: {result['after']['file_kb']} KB "
            f"(freed {result['saved_bytes']} bytes, freelist={result['after']['freelist_count']}).",
            "success",
        )
        return redirect(url_for("system_status"))

    @app.route("/system/reseed", methods=["POST"])
    @roles_required("staff", "authority")
    @rate_limit(limiter, "system")
    def system_reseed():
        summary = seed_synthetic_data(
            db_path=app.config["DB_PATH"], reset_existing=True, compact_after=True
        )
        flash(
            f"Regenerated {summary['patients']} synthetic patients and {summary['checkups']} checkups.",
            "success",
        )
        return redirect(url_for("analytics_view"))

    # ------------------------------------------------------------------
    # ASHA / Local Worker Mobile PWA Routes
    # ------------------------------------------------------------------

    @app.route("/worker")
    @login_required
    @rate_limit(limiter, "read")
    def worker_app():
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)

        # Staff/Authority can preview a worker's view; ASHA sees their own assigned cases
        selected_worker_id = g.user["id"]
        workers = conn_obj.execute(
            "SELECT id, full_name FROM users WHERE role = 'asha' ORDER BY full_name"
        ).fetchall()
        if g.user["role"] != "asha":
            req_wid = request.args.get("worker_id", "").strip()
            if req_wid.isdigit():
                selected_worker_id = int(req_wid)
            elif workers:
                selected_worker_id = workers[0]["id"]

        q = request.args.get("q", "").strip()
        tab = request.args.get("tab", "assigned")

        clauses = ["p.assigned_worker_id = ?"]
        params: list[Any] = [selected_worker_id]
        if tab == "overdue":
            clauses.append("p.case_status IN ('overdue', 'escalated')")
        elif tab == "assigned" and not q:
            clauses.append("p.case_status NOT IN ('overdue', 'escalated')")
        if q:
            like = f"%{q}%"
            clauses.append(
                "(UPPER(p.registration_id) LIKE UPPER(?) OR UPPER(COALESCE(p.abha_number,'')) LIKE UPPER(?) "
                "OR LOWER(p.full_name) LIKE LOWER(?))"
            )
            params.extend([like, like, like])

        cases = _query_patients_with_latest("WHERE " + " AND ".join(clauses), tuple(params), limit=60)
        for c in cases:
            c["hindsight_brief"] = hindsight_agent.get_patient_brief(conn_obj, c)
        alerts = conn_obj.execute(
            """
            SELECT a.*, p.registration_id, p.full_name
            FROM alerts a
            JOIN patients p ON p.id = a.patient_id
            WHERE a.target_role = 'asha' AND a.target_user_id = ?
            ORDER BY a.is_read ASC, a.created_at DESC
            LIMIT 15
            """,
            (selected_worker_id,),
        ).fetchall()

        abha_lookup = None
        if q and not cases:
            try:
                abha_lookup = lookup_abha_prototype(conn_obj, q)
            except ValueError:
                abha_lookup = None

        selected_worker = conn_obj.execute(
            "SELECT id, full_name, phone, last_lat, last_lng, location_updated_at FROM users WHERE id = ?",
            (selected_worker_id,),
        ).fetchone()

        return render_template(
            "worker.html",
            cases=cases,
            alerts=alerts,
            workers=workers,
            selected_worker_id=selected_worker_id,
            selected_worker=dict(selected_worker) if selected_worker else None,
            tab=tab,
            q=q,
            abha_lookup=abha_lookup,
        )

    @app.route("/api/worker/location", methods=["POST"])
    @roles_required("asha", "staff")
    @rate_limit(limiter, "write")
    def api_worker_location():
        conn_obj = db()
        payload = request.get_json(silent=True) or request.form
        try:
            lat = float(payload.get("latitude", ""))
            lng = float(payload.get("longitude", ""))
        except (TypeError, ValueError):
            return jsonify({"error": "invalid_coordinates", "message": "Valid latitude and longitude are required."}), 400

        if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
            return jsonify({"error": "invalid_coordinates", "message": "Coordinates out of valid range."}), 400

        target_worker_id = g.user["id"]
        if g.user["role"] != "asha" and str(payload.get("worker_id", "")).isdigit():
            target_worker_id = int(payload["worker_id"])

        now = datetime.now().isoformat(timespec="seconds")
        conn_obj.execute(
            "UPDATE users SET last_lat = ?, last_lng = ?, location_updated_at = ? WHERE id = ?",
            (round(lat, 6), round(lng, 6), now, target_worker_id),
        )

        patient_id_raw = str(payload.get("patient_id", "")).strip()
        if patient_id_raw.isdigit():
            conn_obj.execute(
                "UPDATE patients SET latitude = ?, longitude = ?, location_updated_at = ? WHERE id = ?",
                (round(lat, 6), round(lng, 6), now, int(patient_id_raw)),
            )

        log_audit(
            conn_obj,
            g.user["id"],
            "update_location",
            "user",
            target_worker_id,
            f"lat={lat:.5f}, lng={lng:.5f}" + (f", patient_id={patient_id_raw}" if patient_id_raw.isdigit() else ""),
        )
        conn_obj.commit()
        return jsonify({"status": "ok", "latitude": round(lat, 6), "longitude": round(lng, 6), "updated_at": now})

    # ------------------------------------------------------------------
    # JSON APIs (used by Worker PWA, ABHA autofill, Rate-limit & Analytics)
    # ------------------------------------------------------------------

    @app.route("/article")
    @rate_limit(limiter, "read")
    def article_page():
        return render_template("article.html")

    @app.route("/api/health")
    @rate_limit(limiter, "read")
    def api_health():
        return jsonify({"status": "ok", "service": "MaternalCare Prototype"})

    @app.route("/api/cron/overdue")
    def api_cron_overdue():
        """Daily Vercel Cron endpoint to refresh overdue & 14-day escalation statuses."""
        conn_obj = db()
        counts = refresh_overdue_statuses(conn_obj)
        return jsonify({"status": "ok", "refreshed": counts})

    @app.route("/api/abha/lookup")
    @login_required
    @rate_limit(limiter, "abha")
    def api_abha_lookup():
        abha_raw = request.args.get("abha", "")
        try:
            res = lookup_abha_prototype(db(), abha_raw)
            return jsonify(res)
        except ValueError as exc:
            return jsonify({"error": "invalid_abha", "message": str(exc)}), 400

    @app.route("/api/analytics")
    @roles_required("staff", "authority")
    @rate_limit(limiter, "read")
    def api_analytics():
        conn_obj = db()
        refresh_overdue_statuses(conn_obj)
        return jsonify(compute_analytics(conn_obj, app.config["DB_PATH"]))

    @app.route("/api/system/storage")
    @roles_required("staff", "authority")
    @rate_limit(limiter, "read")
    def api_system_storage():
        return jsonify(
            {
                "storage": get_storage_stats(db(), app.config["DB_PATH"]),
                "rate_limiter": limiter.stats(),
            }
        )

    # ------------------------------------------------------------------
    # Hindsight AI Memory Agent Routes (Web + Worker Mobile)
    # ------------------------------------------------------------------

    @app.route("/agent", methods=["GET", "POST"])
    @login_required
    @rate_limit(limiter, "read")
    def agent_console():
        conn_obj = db()
        patients_sample = conn_obj.execute(
            "SELECT id, registration_id, full_name, case_status FROM patients ORDER BY id LIMIT 40"
        ).fetchall()

        selected_bank = request.values.get("bank_id", "").strip() or GLOBAL_BANK_ID
        query_text = request.values.get("query", "").strip() or (
            "What outreach strategies and clinical risks should we prioritize?"
        )
        reflection_result = None
        retain_result = None

        if request.method == "POST":
            action = request.form.get("action", "reflect")
            if action == "retain":
                obs_text = request.form.get("content", "").strip()
                mem_type = request.form.get("memory_type", "observation").strip()
                if obs_text:
                    retain_result = hindsight_agent.retain(
                        conn_obj,
                        selected_bank,
                        obs_text,
                        memory_type=mem_type,
                        metadata={"source": "agent_console", "actor": g.user["username"]},
                    )
                    flash(f"Retained memory in {selected_bank} (interaction #{retain_result['interaction_count']}).", "success")
                else:
                    flash("Please enter an observation to retain.", "error")
            reflection_result = hindsight_agent.reflect(conn_obj, selected_bank, query_text)
        else:
            reflection_result = hindsight_agent.reflect(conn_obj, selected_bank, query_text)

        learning_curve = hindsight_agent.get_learning_curve_demo(conn_obj)
        stats = hindsight_agent.get_memory_stats(conn_obj)

        return render_template(
            "agent.html",
            patients_sample=patients_sample,
            selected_bank=selected_bank,
            query_text=query_text,
            reflection=reflection_result,
            retain_result=retain_result,
            learning_curve=learning_curve,
            stats=stats,
            global_bank_id=GLOBAL_BANK_ID,
        )

    @app.route("/api/agent/retain", methods=["POST"])
    @login_required
    @rate_limit(limiter, "write")
    def api_agent_retain():
        payload = request.get_json(silent=True) or request.form
        bank_id = str(payload.get("bank_id", GLOBAL_BANK_ID)).strip() or GLOBAL_BANK_ID
        content = str(payload.get("content", "")).strip()
        memory_type = str(payload.get("memory_type", "experience")).strip() or "experience"
        if not content:
            return jsonify({"error": "missing_content", "message": "content is required."}), 400
        result = hindsight_agent.retain(
            db(),
            bank_id,
            content,
            memory_type=memory_type,
            metadata={"source": "api", "actor": g.user["username"]},
        )
        return jsonify(result), 201

    @app.route("/api/agent/recall", methods=["GET"])
    @login_required
    @rate_limit(limiter, "read")
    def api_agent_recall():
        bank_id = request.args.get("bank_id", GLOBAL_BANK_ID).strip() or GLOBAL_BANK_ID
        query = request.args.get("q", "").strip() or "recent checkup and outreach history"
        limit = min(max(int(request.args.get("limit", "6")), 1), 20)
        return jsonify(hindsight_agent.recall(db(), bank_id, query, limit=limit))

    @app.route("/api/agent/reflect", methods=["POST"])
    @login_required
    @rate_limit(limiter, "read")
    def api_agent_reflect():
        payload = request.get_json(silent=True) or request.form
        bank_id = str(payload.get("bank_id", GLOBAL_BANK_ID)).strip() or GLOBAL_BANK_ID
        query = str(payload.get("query", "")).strip() or "Summarize risks and recommended follow-up action."
        return jsonify(hindsight_agent.reflect(db(), bank_id, query))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
