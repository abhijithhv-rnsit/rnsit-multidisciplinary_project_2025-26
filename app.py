from flask import Flask, render_template, request, redirect, url_for, flash, send_file
from flask import session
from werkzeug.security import generate_password_hash, check_password_hash

from datetime import datetime, timedelta
import pytz
import psycopg2.extras
import sqlite3, pandas as pd, os
import logging

import os
import io
import re
import pandas as pd
import random, string
from flask import send_file
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash

from psycopg2 import pool

def _upload_value(value, lower=False, upper=False):
    """Normalize Excel cells without turning empty cells into the string 'nan'."""
    try:
        if pd.isna(value): return ""
    except (TypeError, ValueError): pass
    value = str(value).strip()
    return value.lower() if lower else value.upper() if upper else value


# Canonical department labels for student records. Match aliases case-insensitively
# while leaving all other department values unchanged.
STUDENT_DEPARTMENT_ALIASES = {
    "CY": "CSE-CY",
    "AIML": "CSE-AIML",
    "CS-DS": "CSE-DS",
    "CS-BS": "CSBS",
}

def normalize_student_department(value):
    value = _upload_value(value)
    return STUDENT_DEPARTMENT_ALIASES.get(value.strip().upper(), value.strip())

def normalize_existing_student_departments(cur):
    """Idempotently normalize legacy department labels without changing student rows."""
    for old_value, canonical_value in STUDENT_DEPARTMENT_ALIASES.items():
        execute(cur, "UPDATE students SET department=? WHERE UPPER(TRIM(COALESCE(department,'')))=?",
                (canonical_value, old_value))


def _upload_report(upload_type, total_rows, success_count, skipped_rows, extra_sheets=None):
    output = io.BytesIO()
    summary = pd.DataFrame([{"Upload Section": upload_type, "Input Rows": int(total_rows),
                             "Successfully Processed": int(success_count), "Skipped Rows": int(len(skipped_rows))}])
    skipped_df = pd.DataFrame(skipped_rows)
    if skipped_df.empty: skipped_df = pd.DataFrame(columns=["Excel Row", "Error Reason"])
    with pd.ExcelWriter(output, engine="xlsxwriter") as writer:
        summary.to_excel(writer, index=False, sheet_name="Summary")
        skipped_df.to_excel(writer, index=False, sheet_name="Skipped Records")
        for sheet_name, rows in (extra_sheets or {}).items():
            pd.DataFrame(rows).to_excel(writer, index=False, sheet_name=sheet_name[:31])
    output.seek(0)
    return output


def _send_upload_report(upload_type, total_rows, success_count, skipped_rows, extra_sheets=None, year=None):
    report = _upload_report(upload_type, total_rows, success_count, skipped_rows, extra_sheets)
    safe_type = re.sub(r"[^a-z0-9]+", "_", upload_type.lower()).strip("_")
    suffix = f"_{year}" if year else ""
    return send_file(report, as_attachment=True, download_name=f"{safe_type}_upload_report{suffix}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

app = Flask(__name__)
app.config["SESSION_PERMANENT"] = False
DEFAULT_STUDENT_PASSWORD = "RNSIT@2026"
DEFAULT_FACULTY_PASSWORD = "RNSIT@2026"
# Hash the shared initial password once per worker; do not run scrypt per uploaded row.
DEFAULT_FACULTY_PASSWORD_HASH = generate_password_hash(DEFAULT_FACULTY_PASSWORD, method="pbkdf2:sha256:600000")

# Central department master for Batch 2 and future batches.
# Keep all department validation, filters, uploads and reports aligned with this list.
DEPARTMENTS = [
    "CSE", "CSE-AIML", "CSE-DS", "CSE-CY",
    "VLSI", "CSBS",
    "ECE", "EEE", "CV", "ME"
]
ACADEMIC_SUPPORT_DEPARTMENTS = DEPARTMENTS + ["PHY", "CHE", "MAT"]

# Display names requested by the department. Stored values remain unchanged so
# existing registrations, filters, and historical records continue to work.
DEPARTMENT_DISPLAY_NAMES = {"CSBS": "CSBS", "VLSI": "VLSI"}

# Branches treated as Core for team-composition validation.
CORE_DEPARTMENTS = {"VLSI", "ECE", "EEE", "CV", "ME"}

def has_core_member(leader_department, members):
    """Return True when the leader or any member belongs to a Core branch."""
    departments = [str(leader_department or "").strip().upper()]
    departments.extend(str(member[4] or "").strip().upper() for member in members)
    return any(dept in CORE_DEPARTMENTS for dept in departments)

@app.template_filter("department_label")
def department_label(value):
    if value is None:
        return value
    return DEPARTMENT_DISPLAY_NAMES.get(str(value), str(value))

#app.secret_key = "rnsit_admin_secret_2025"

app.secret_key = "rnsit-multidisciplinary-project-2025-26"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE_DIR, "rnsit_multidisciplinary_project_2025_26_v3.db")


ADMIN_USER = "rnsit_admin"
ADMIN_PASS = "RNSIT@2025"

#def db():
 #   con = sqlite3.connect(DB)
  #  con.row_factory = sqlite3.Row
   # return con

import os
import sqlite3
import psycopg2
from urllib.parse import urlparse

import psycopg2
import psycopg2.pool
import psycopg2.extras
#from psycopg2.extras import RealDictCursor
DATABASE_URL = os.environ.get("DATABASE_URL")

# A threaded pool is required because each Gunicorn worker serves multiple
# request threads. SimpleConnectionPool is not thread-safe.
pg_pool = None
_pg_pool_pid = None
_pg_pool_lock = __import__("threading").RLock()
_temp_pg_connections = set()
_temp_pg_connections_lock = __import__("threading").Lock()


def _new_pg_pool():
    return psycopg2.pool.ThreadedConnectionPool(
        minconn=1,
        maxconn=10,
        dsn=DATABASE_URL,
        cursor_factory=psycopg2.extras.RealDictCursor,
        connect_timeout=15,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
    )


if DATABASE_URL:
    # The module may be imported before Gunicorn forks workers. Each worker
    # replaces the inherited pool before using it (see _ensure_process_pool).
    pg_pool = _new_pg_pool()
    _pg_pool_pid = os.getpid()


def _ensure_process_pool():
    """Ensure PostgreSQL sockets are owned by the current Gunicorn process."""
    global pg_pool, _pg_pool_pid
    if not DATABASE_URL:
        return None
    current_pid = os.getpid()
    if pg_pool is not None and _pg_pool_pid == current_pid:
        return pg_pool
    with _pg_pool_lock:
        if pg_pool is None or _pg_pool_pid != current_pid:
            inherited_pool = pg_pool
            pg_pool = None
            if inherited_pool is not None:
                try:
                    inherited_pool.closeall()
                except Exception:
                    logging.warning("Could not close inherited PostgreSQL pool", exc_info=True)
            pg_pool = _new_pg_pool()
            _pg_pool_pid = current_pid
    return pg_pool


def release_db_connection(con):
    """Return a healthy connection to this process's pool; discard broken ones."""
    if con is None:
        return

    with _temp_pg_connections_lock:
        is_temporary = id(con) in _temp_pg_connections
        if is_temporary:
            _temp_pg_connections.discard(id(con))

    pool = _ensure_process_pool()
    if is_temporary or not pool:
        try:
            if not getattr(con, "closed", 1):
                try:
                    con.rollback()
                except Exception:
                    pass
            con.close()
        except Exception:
            logging.exception("Could not close temporary PostgreSQL connection")
        return

    if getattr(con, "closed", 1):
        try:
            pool.putconn(con, close=True)
        except Exception:
            try:
                con.close()
            except Exception:
                pass
        return

    try:
        con.rollback()
    except Exception:
        logging.warning("PostgreSQL connection failed during rollback; discarding it", exc_info=True)
        try:
            pool.putconn(con, close=True)
        except Exception:
            try:
                con.close()
            except Exception:
                pass
        return

    try:
        pool.putconn(con)
    except Exception:
        logging.exception("Could not return PostgreSQL connection; closing it")
        try:
            con.close()
        except Exception:
            pass


def _check_pg_connection(conn):
    """Detect stale/broken pooled sockets before handing them to a route."""
    cur = None
    try:
        if getattr(conn, "closed", 1):
            return False
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        # psycopg2 starts a transaction for the health-check SELECT when
        # autocommit is disabled. End it before handing the connection out.
        conn.rollback()
        return True
    except Exception:
        return False
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass


def db():
    """Get a process-local PostgreSQL connection; replace stale connections."""
    pool = _ensure_process_pool()
    if pool:
        last_error = None
        for attempt in range(2):
            conn = None
            try:
                conn = pool.getconn()
                if not _check_pg_connection(conn):
                    raise psycopg2.OperationalError("Pooled PostgreSQL connection failed health check")
                # Pooled connections use psycopg2's default autocommit=False.
                # Do not assign autocommit here: the health check has just
                # completed a transaction, and set_session would fail.
                return conn
            except psycopg2.pool.PoolError:
                # Pool exhaustion: use a separately tracked connection which is
                # always closed rather than returned to the pool.
                logging.warning("PostgreSQL pool exhausted; opening a temporary connection")
                conn = psycopg2.connect(
                    DATABASE_URL,
                    cursor_factory=psycopg2.extras.RealDictCursor,
                    connect_timeout=15,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=3,
                )
                with _temp_pg_connections_lock:
                    _temp_pg_connections.add(id(conn))
                return conn
            except Exception as exc:
                last_error = exc
                if conn is not None:
                    try:
                        pool.putconn(conn, close=True)
                    except Exception:
                        try:
                            conn.close()
                        except Exception:
                            pass
                if attempt == 0:
                    logging.warning("Discarded an unhealthy PostgreSQL connection; retrying once", exc_info=True)
        raise last_error

    conn = sqlite3.connect("database.db")
    conn.row_factory = sqlite3.Row
    return conn

# -------- AUTO DB FIX (runs once on startup) --------
con = db()
cur = con.cursor()

try:
    cur.execute("ALTER TABLE teams ADD COLUMN assigned_department TEXT")
    con.commit()
except:
    pass

try:
    cur.execute("""
        UPDATE teams
        SET assigned_department = leader_department
        WHERE assigned_department IS NULL
    """)
    con.commit()
except:
    pass

if pg_pool:
    release_db_connection(con)
else:
    con.close()


# -------- END AUTO DB FIX --------

def execute(cur, query, params=()):
    # SQLite → PostgreSQL compatibility fixes

    # placeholders
    query = query.replace("?", "%s")

    # SQLite functions to PostgreSQL
    query = query.replace("IFNULL", "COALESCE")

    # SQLite replace insert
    query = query.replace("INSERT OR REPLACE", "INSERT")

    # SQLite ignore insert
    query = query.replace("INSERT OR IGNORE", "INSERT")

    # autoincrement safety
    query = query.replace("AUTOINCREMENT", "")

    if params:
        cur.execute(query, params)
    else:
        cur.execute(query)
# ============================================================
# BATCH SYSTEM - SAFE MIGRATION
# ============================================================

def ensure_batch_system():

    # Batch migration is required only for PostgreSQL/Render
    if not pg_pool:
        return

    con = None

    try:
        con = db()
        cur = con.cursor()

        # ----------------------------------------------------
        # 1. CREATE BATCHES TABLE
        # ----------------------------------------------------
        cur.execute("""
            CREATE TABLE IF NOT EXISTS batches (
                id SERIAL PRIMARY KEY,
                batch_name TEXT NOT NULL,
                academic_year TEXT UNIQUE NOT NULL,
                status TEXT DEFAULT 'inactive',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # ----------------------------------------------------
        # 2. ADD BATCH ID TO PROBLEMS
        # ----------------------------------------------------
        cur.execute("""
            ALTER TABLE problems
            ADD COLUMN IF NOT EXISTS batch_id INTEGER
        """)

        # ----------------------------------------------------
        # 3. ADD BATCH ID TO TEAMS
        # ----------------------------------------------------
        cur.execute("""
            ALTER TABLE teams
            ADD COLUMN IF NOT EXISTS batch_id INTEGER
        """)

        # ----------------------------------------------------
        # 4. CREATE BATCH 1
        # ----------------------------------------------------
        cur.execute("""
            INSERT INTO batches
                (batch_name, academic_year, status)
            VALUES
                (%s, %s, %s)
            ON CONFLICT (academic_year)
            DO NOTHING
        """, (
            "Batch 1",
            "2025-26",
            "completed"
        ))

        # ----------------------------------------------------
        # 5. CREATE BATCH 2
        # ----------------------------------------------------
        cur.execute("""
            INSERT INTO batches
                (batch_name, academic_year, status)
            VALUES
                (%s, %s, %s)
            ON CONFLICT (academic_year)
            DO NOTHING
        """, (
            "Batch 2",
            "2026-27",
            "active"
        ))

        # ----------------------------------------------------
        # 6. GET BATCH 1 ID
        # ----------------------------------------------------
        cur.execute("""
            SELECT id
            FROM batches
            WHERE academic_year = %s
        """, ("2025-26",))

        batch1 = cur.fetchone()

        # ----------------------------------------------------
        # 7. GET BATCH 2 ID
        # ----------------------------------------------------
        cur.execute("""
            SELECT id
            FROM batches
            WHERE academic_year = %s
        """, ("2026-27",))

        batch2 = cur.fetchone()

        if not batch1 or not batch2:
            raise Exception("Unable to create Batch 1 / Batch 2")

        batch1_id = batch1["id"]
        batch2_id = batch2["id"]

        # ----------------------------------------------------
        # 8. ASSIGN EXISTING PROBLEMS TO BATCH 1
        # ----------------------------------------------------
        cur.execute("""
            UPDATE problems
            SET batch_id = %s
            WHERE batch_id IS NULL
        """, (batch1_id,))

        # ----------------------------------------------------
        # 9. ASSIGN EXISTING TEAMS TO BATCH 1
        # ----------------------------------------------------
        cur.execute("""
            UPDATE teams
            SET batch_id = %s
            WHERE batch_id IS NULL
        """, (batch1_id,))

        # ----------------------------------------------------
        # 10. BATCH 1 = COMPLETED
        # ----------------------------------------------------
        cur.execute("""
            UPDATE batches
            SET status = 'completed'
            WHERE academic_year = '2025-26'
        """)

        # ----------------------------------------------------
        # 11. BATCH 2 = ACTIVE
        # ----------------------------------------------------
        cur.execute("""
            UPDATE batches
            SET status = 'inactive'
            WHERE academic_year <> '2026-27'
        """)

        cur.execute("""
            UPDATE batches
            SET status = 'active'
            WHERE academic_year = '2026-27'
        """)

        # ----------------------------------------------------
        # 12. CREATE INDEXES
        # ----------------------------------------------------
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_problems_batch_id
            ON problems(batch_id)
        """)

        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_teams_batch_id
            ON teams(batch_id)
        """)

        con.commit()

        print("==============================================")
        print("✅ Batch system initialized")
        print("✅ Existing data assigned to 2025-26")
        print("✅ 2026-27 created as active batch")
        print("==============================================")

    except Exception as e:

        if con:
            con.rollback()

        print("⚠️ Batch migration failed:", e)

    finally:

        if con:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()


# Run batch migration safely during application startup
ensure_batch_system()

# ============================================================
# ADMIN BATCH ACCESS MIGRATION
# ============================================================

def ensure_admin_batch_system():
    """Create batch-to-admin mapping and preserve existing admin access."""
    if not pg_pool:
        return

    con = None
    try:
        con = db()
        cur = con.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS admin_batches (
                id SERIAL PRIMARY KEY,
                admin_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
                batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(admin_id, batch_id)
            )
        """)

        # Preserve existing admin access: every existing admin can work with
        # every currently configured batch.
        cur.execute("""
            INSERT INTO admin_batches (admin_id, batch_id)
            SELECT a.id, b.id
            FROM admins a
            CROSS JOIN batches b
            ON CONFLICT (admin_id, batch_id) DO NOTHING
        """)

        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_admin_batches_admin_id
            ON admin_batches(admin_id)
        """)

        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_admin_batches_batch_id
            ON admin_batches(batch_id)
        """)

        con.commit()
        print("==============================================")
        print("Admin batch access initialized")
        print("Existing admins linked to all configured batches")
        print("==============================================")

    except Exception as e:
        if con:
            con.rollback()
        print("Admin batch migration failed:", e)

    finally:
        if con:
            release_db_connection(con)

ensure_admin_batch_system()

# ============================================================
# END ADMIN BATCH ACCESS MIGRATION
# ============================================================
# ============================================================
# ACTIVE BATCH HELPER
# ============================================================

def get_active_batch(cur):
    """
    Returns the currently active batch.
    Example:
        Batch 2 / 2026-27
    """

    if not pg_pool:
        return None

    execute(cur, """
        SELECT id, batch_name, academic_year, status
        FROM batches
        WHERE status = 'active'
        ORDER BY id DESC
        LIMIT 1
    """)

    return cur.fetchone()


def get_active_batch_id(cur):
    """
    Returns only the ID of the active batch.
    """

    batch = get_active_batch(cur)

    if batch:
        return batch["id"]

    return None


# ============================================================
# END ACTIVE BATCH HELPER
# ============================================================
# ADMIN BATCH VIEW HELPER
# ============================================================

def get_admin_view_batch(cur):
    """
    Returns the batch currently selected by the admin.
    If the admin has not selected a batch, the active batch is used.
    Students and faculty continue to use get_active_batch()/get_active_batch_id().
    """

    # Refresh the available batch list if this session was created before
    # the batch selector was introduced.
    if not session.get("admin_batches"):
        execute(cur, """
            SELECT id, batch_name, academic_year, status
            FROM batches
            ORDER BY id DESC
        """)
        session["admin_batches"] = [dict(b) for b in cur.fetchall()]

    selected_id = session.get("admin_view_batch_id")

    if selected_id:
        execute(cur, """
            SELECT id, batch_name, academic_year, status
            FROM batches
            WHERE id=%s
        """, (selected_id,))
        batch = cur.fetchone()
        if batch:
            session["admin_view_batch_id"] = batch["id"]
            session["admin_view_batch_name"] = batch["batch_name"]
            session["admin_view_academic_year"] = batch["academic_year"]
            session["admin_view_batch_status"] = batch["status"]
            return batch

    batch = get_active_batch(cur)

    if batch:
        session["admin_view_batch_id"] = batch["id"]
        session["admin_view_batch_name"] = batch["batch_name"]
        session["admin_view_academic_year"] = batch["academic_year"]
        session["admin_view_batch_status"] = batch["status"]

    return batch


def is_admin_batch_read_only(batch):
    """Historical/inactive batches are view-only for admin data screens."""
    return bool(batch and batch.get("status") != "active")


# ============================================================
# END ADMIN BATCH VIEW HELPER
# ============================================================

# ============================================================
# BATCH MEMBERSHIP MIGRATION - STUDENTS / FACULTY
# ============================================================

def ensure_batch_membership_system():
    """
    Adds batch membership to students and faculty without changing
    existing Batch 1 records. Existing students/faculty are attached
    to Batch 1; Batch 2 uploads are attached to Batch 2.
    """

    if not pg_pool:
        return

    con = None
    try:
        con = db()
        cur = con.cursor()

        # Students belong to one academic batch.
        cur.execute("""
            ALTER TABLE students
            ADD COLUMN IF NOT EXISTS batch_id INTEGER
        """)

        # Faculty can guide more than one batch, so use a mapping table.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS faculty_batches (
                faculty_id INTEGER NOT NULL REFERENCES faculty(id) ON DELETE CASCADE,
                batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (faculty_id, batch_id)
            )
        """)

        cur.execute("""
            SELECT id FROM batches
            WHERE academic_year='2025-26'
            LIMIT 1
        """)
        batch1 = cur.fetchone()

        if batch1:
            batch1_id = batch1["id"]

            cur.execute("""
                UPDATE students
                SET batch_id=%s
                WHERE batch_id IS NULL
            """, (batch1_id,))

            cur.execute("""
                INSERT INTO faculty_batches(faculty_id, batch_id)
                SELECT f.id, %s
                FROM faculty f
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM faculty_batches fb
                    WHERE fb.faculty_id=f.id AND fb.batch_id=%s
                )
            """, (batch1_id, batch1_id))

        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_students_batch_id
            ON students(batch_id)
        """)

        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_faculty_batches_batch_id
            ON faculty_batches(batch_id)
        """)

        con.commit()
        print("==============================================")
        print("✅ Student/faculty batch membership initialized")
        print("✅ Existing students assigned to Batch 1")
        print("✅ Existing faculty linked to Batch 1")
        print("==============================================")

    except Exception as e:
        if con:
            con.rollback()
        print("⚠️ Student/faculty batch membership migration failed:", e)

    finally:
        if con:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()

ensure_batch_membership_system()

# ============================================================
# END BATCH MEMBERSHIP MIGRATION
# ============================================================


# ============================================================     
# ONE TIME DEPARTMENT SYNC FIX
try:
    con = db()
    cur = con.cursor()

    cur.execute("""
        UPDATE teams
        SET leader_department = assigned_department
        WHERE assigned_department IS NOT NULL
    """)

    con.commit()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    print("✅ Teams department sync completed")

except Exception as e:
    print("⚠ Department sync skipped:", e)
# ---------- ONE TIME: SYNC ADMINS INTO FACULTY ----------
try:
    con = db()
    cur = con.cursor()

    cur.execute("""
        INSERT INTO faculty (name, email, department)
        SELECT name, email, department
        FROM admins
        WHERE email NOT IN (SELECT email FROM faculty)
    """)

    con.commit()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    print("✅ Admins synced into faculty table")

except Exception as e:
    print("⚠ Sync skipped:", e)
# ============================================================
# CONFIGURABLE EVALUATION ENGINE - BATCH SAFE
# ============================================================

def ensure_evaluation_system():
    if not pg_pool:
        return
    con = None
    try:
        con = db(); cur = con.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_schemes (
                id SERIAL PRIMARY KEY,
                batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                description TEXT,
                status TEXT DEFAULT 'draft',
                evaluator_mode TEXT DEFAULT 'single',
                aggregation_mode TEXT DEFAULT 'average',
                marking_scope TEXT DEFAULT 'team',
                student_visibility TEXT DEFAULT 'hidden',
                show_criterion_marks BOOLEAN DEFAULT TRUE,
                show_remarks BOOLEAN DEFAULT TRUE,
                result_released BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(batch_id, name)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_phases (
                id SERIAL PRIMARY KEY,
                scheme_id INTEGER NOT NULL REFERENCES evaluation_schemes(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                description TEXT,
                max_marks NUMERIC(10,2) NOT NULL DEFAULT 100,
                evaluation_mode TEXT DEFAULT 'presentation',
                start_at TIMESTAMP NULL,
                end_at TIMESTAMP NULL,
                sort_order INTEGER DEFAULT 1,
                locked BOOLEAN DEFAULT FALSE,
                result_released BOOLEAN DEFAULT FALSE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_presentations (
                id SERIAL PRIMARY KEY,
                phase_id INTEGER NOT NULL REFERENCES evaluation_phases(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                description TEXT,
                max_marks NUMERIC(10,2) NOT NULL DEFAULT 0,
                sort_order INTEGER DEFAULT 1,
                evaluation_date DATE NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_criteria (
                id SERIAL PRIMARY KEY,
                presentation_id INTEGER NOT NULL REFERENCES evaluation_presentations(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                description TEXT,
                max_marks NUMERIC(10,2) NOT NULL DEFAULT 0,
                sort_order INTEGER DEFAULT 1,
                rubric_enabled BOOLEAN DEFAULT FALSE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_rubrics (
                id SERIAL PRIMARY KEY,
                criterion_id INTEGER NOT NULL REFERENCES evaluation_criteria(id) ON DELETE CASCADE,
                level_name TEXT NOT NULL,
                min_marks NUMERIC(10,2) NOT NULL DEFAULT 0,
                max_marks NUMERIC(10,2) NOT NULL DEFAULT 0,
                description TEXT,
                sort_order INTEGER DEFAULT 1
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_team_evaluators (
                id SERIAL PRIMARY KEY,
                scheme_id INTEGER NOT NULL REFERENCES evaluation_schemes(id) ON DELETE CASCADE,
                team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                faculty_id INTEGER NOT NULL REFERENCES faculty(id) ON DELETE CASCADE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(scheme_id, team_id, faculty_id)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_entries (
                id SERIAL PRIMARY KEY,
                scheme_id INTEGER NOT NULL REFERENCES evaluation_schemes(id) ON DELETE CASCADE,
                phase_id INTEGER NOT NULL REFERENCES evaluation_phases(id) ON DELETE CASCADE,
                presentation_id INTEGER NULL REFERENCES evaluation_presentations(id) ON DELETE CASCADE,
                team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                evaluator_id INTEGER NOT NULL REFERENCES faculty(id) ON DELETE CASCADE,
                student_usn TEXT NULL,
                marks NUMERIC(10,2) NULL,
                remarks TEXT,
                status TEXT DEFAULT 'draft',
                submitted_at TIMESTAMP NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(scheme_id, phase_id, presentation_id, team_id, evaluator_id, student_usn)
            )
        """)
        # Additional configurable evaluation fields (safe/idempotent migrations).
        for sql in [
            "ALTER TABLE evaluation_presentations ADD COLUMN IF NOT EXISTS start_at TIMESTAMP NULL",
            "ALTER TABLE evaluation_presentations ADD COLUMN IF NOT EXISTS end_at TIMESTAMP NULL",
            "ALTER TABLE evaluation_presentations ADD COLUMN IF NOT EXISTS remarks_required BOOLEAN DEFAULT FALSE",
            "ALTER TABLE evaluation_team_evaluators ADD COLUMN IF NOT EXISTS weight NUMERIC(10,4) DEFAULT 1",
            "ALTER TABLE evaluation_team_evaluators ADD COLUMN IF NOT EXISTS phase_id INTEGER NULL REFERENCES evaluation_phases(id) ON DELETE CASCADE",
            "ALTER TABLE evaluation_team_evaluators ADD COLUMN IF NOT EXISTS presentation_id INTEGER NULL REFERENCES evaluation_presentations(id) ON DELETE CASCADE",
            "ALTER TABLE evaluation_team_evaluators ADD COLUMN IF NOT EXISTS assignment_source TEXT NOT NULL DEFAULT 'manual'",
            "CREATE TABLE IF NOT EXISTS evaluation_team_guide_preferences (id SERIAL PRIMARY KEY, scheme_id INTEGER NOT NULL REFERENCES evaluation_schemes(id) ON DELETE CASCADE, team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE, guide_enabled BOOLEAN NOT NULL DEFAULT TRUE, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(scheme_id, team_id))",
            "CREATE INDEX IF NOT EXISTS idx_eval_team_eval_scheme_team ON evaluation_team_evaluators(scheme_id, team_id)",
            "CREATE INDEX IF NOT EXISTS idx_eval_team_eval_phase ON evaluation_team_evaluators(scheme_id, phase_id)",
            "CREATE INDEX IF NOT EXISTS idx_eval_team_eval_presentation ON evaluation_team_evaluators(scheme_id, presentation_id)",
        ]:
            cur.execute(sql)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_criterion_scores (
                id SERIAL PRIMARY KEY,
                entry_id INTEGER NOT NULL REFERENCES evaluation_entries(id) ON DELETE CASCADE,
                criterion_id INTEGER NOT NULL REFERENCES evaluation_criteria(id) ON DELETE CASCADE,
                marks NUMERIC(10,2) NOT NULL DEFAULT 0,
                rubric_id INTEGER NULL REFERENCES evaluation_rubrics(id) ON DELETE SET NULL,
                UNIQUE(entry_id, criterion_id)
            )
        """)
        for sql in [
            "CREATE INDEX IF NOT EXISTS idx_eval_scheme_batch ON evaluation_schemes(batch_id)",
            "CREATE INDEX IF NOT EXISTS idx_eval_phase_scheme ON evaluation_phases(scheme_id)",
            "CREATE INDEX IF NOT EXISTS idx_eval_pres_phase ON evaluation_presentations(phase_id)",
            "CREATE INDEX IF NOT EXISTS idx_eval_criteria_pres ON evaluation_criteria(presentation_id)",
            "CREATE INDEX IF NOT EXISTS idx_eval_entries_team ON evaluation_entries(team_id)",
            "CREATE INDEX IF NOT EXISTS idx_eval_entries_phase ON evaluation_entries(phase_id)",
            "CREATE INDEX IF NOT EXISTS idx_eval_entries_evaluator ON evaluation_entries(evaluator_id)",
        ]:
            cur.execute(sql)
        con.commit()
        print("Evaluation system initialized")
    except Exception as e:
        if con: con.rollback()
        print("Evaluation migration failed:", e)
    finally:
        if con: release_db_connection(con)

ensure_evaluation_system()

# ============================================================
# PROJECT SUBMISSION / MONITORING SYSTEM - BATCH SAFE
# ============================================================
def ensure_submission_system():
    if not pg_pool:
        return
    con = None
    try:
        con = db(); cur = con.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS submission_configs (
                id SERIAL PRIMARY KEY,
                batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                submission_type TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT,
                start_at TIMESTAMP NULL,
                end_at TIMESTAMP NULL,
                allowed_extensions TEXT DEFAULT 'pdf,doc,docx,ppt,pptx,zip,rar',
                max_size_mb INTEGER DEFAULT 10,
                required BOOLEAN DEFAULT TRUE,
                max_files INTEGER DEFAULT 1,
                review_required BOOLEAN DEFAULT TRUE,
                active BOOLEAN DEFAULT TRUE,
                sort_order INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(batch_id, submission_type)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS report_submissions (
                id SERIAL PRIMARY KEY,
                config_id INTEGER NOT NULL REFERENCES submission_configs(id) ON DELETE CASCADE,
                batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                student_usn TEXT NULL,
                version_no INTEGER DEFAULT 1,
                filename TEXT NOT NULL,
                content_type TEXT,
                file_size INTEGER DEFAULT 0,
                file_data BYTEA NOT NULL,
                status TEXT DEFAULT 'Submitted',
                review_status TEXT DEFAULT 'Pending',
                faculty_remark TEXT,
                reviewed_by INTEGER NULL REFERENCES faculty(id) ON DELETE SET NULL,
                reviewed_at TIMESTAMP NULL,
                submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                is_current BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_submission_configs_batch ON submission_configs(batch_id)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_report_submissions_team ON report_submissions(team_id, config_id, is_current)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_report_submissions_batch ON report_submissions(batch_id)
        """)
        # Synopsis/project-details review metadata.
        for sql in [
            "ALTER TABLE project_details ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'Draft'",
            "ALTER TABLE project_details ADD COLUMN IF NOT EXISTS faculty_remark TEXT",
            "ALTER TABLE project_details ADD COLUMN IF NOT EXISTS reviewed_by INTEGER NULL REFERENCES faculty(id) ON DELETE SET NULL",
            "ALTER TABLE project_details ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMP NULL",
            "ALTER TABLE project_details ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMP NULL",
        ]:
            cur.execute(sql)
        con.commit()
        print('Submission and project monitoring system initialized')
    except Exception as e:
        if con: con.rollback()
        print('Submission system migration failed:', e)
    finally:
        if con: release_db_connection(con)

ensure_submission_system()


def get_selected_evaluation_scheme(cur, batch_id, scheme_id=None):
    if scheme_id:
        execute(cur, "SELECT * FROM evaluation_schemes WHERE id=%s AND batch_id=%s", (scheme_id, batch_id))
    else:
        execute(cur, """
            SELECT * FROM evaluation_schemes WHERE batch_id=%s
            ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, id DESC LIMIT 1
        """, (batch_id,))
    return cur.fetchone()


def evaluation_batch_context(cur):
    batch = get_admin_view_batch(cur)
    return batch, (batch["id"] if batch else None)


def _float(v, default=0):
    try: return float(v)
    except: return default


def _validate_evaluation_structure(cur, phase_id):
    execute(cur, "SELECT max_marks, evaluation_mode FROM evaluation_phases WHERE id=%s", (phase_id,))
    phase = cur.fetchone()
    if not phase: return False, "Phase not found."
    if phase["evaluation_mode"] != "presentation": return True, ""
    execute(cur, "SELECT COALESCE(SUM(max_marks),0) AS total FROM evaluation_presentations WHERE phase_id=%s", (phase_id,))
    total = float(cur.fetchone()["total"] or 0)
    max_marks = float(phase["max_marks"] or 0)
    if abs(total - max_marks) > 0.001:
        return False, f"Presentation marks total {total:g}, but phase total is {max_marks:g}."
    return True, ""

# ---------------- ADMIN: EVALUATION CONFIGURATION ----------------
@app.route("/admin/evaluation-settings", methods=["GET", "POST"])
def admin_evaluation_settings():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))
    if session.get("admin_role") != "super_admin":
        flash("Access denied. Evaluation Module is available only to Super Admins.")
        return redirect(url_for("admin_home"))
    con=db(); cur=con.cursor()
    batch, batch_id = evaluation_batch_context(cur)
    if not batch_id:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("No batch selected."); return redirect(url_for("admin"))
    if request.method == "POST":
        if is_admin_batch_read_only(batch):
            flash("Historical batch is read-only.")
        else:
            action=request.form.get("action")
            try:
                if action=="create_scheme":
                    execute(cur,"""INSERT INTO evaluation_schemes(batch_id,name,description,evaluator_mode,aggregation_mode,marking_scope,student_visibility,show_criterion_marks,show_remarks)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",(
                        batch_id,request.form["name"].strip(),request.form.get("description",""),request.form.get("evaluator_mode","single"),
                        request.form.get("aggregation_mode","average"),request.form.get("marking_scope","team"),request.form.get("student_visibility","hidden"),
                        request.form.get("show_criterion_marks")=='1',request.form.get("show_remarks")=='1'))
                    con.commit(); flash("Evaluation scheme created.")
                elif action=="update_scheme":
                    sid=int(request.form["scheme_id"])
                    execute(cur,"""UPDATE evaluation_schemes SET name=%s,description=%s,evaluator_mode=%s,aggregation_mode=%s,marking_scope=%s,
                        student_visibility=%s,show_criterion_marks=%s,show_remarks=%s,updated_at=CURRENT_TIMESTAMP WHERE id=%s AND batch_id=%s""",
                        (request.form["name"].strip(),request.form.get("description",""),request.form.get("evaluator_mode","single"),request.form.get("aggregation_mode","average"),request.form.get("marking_scope","team"),request.form.get("student_visibility","hidden"),request.form.get("show_criterion_marks")=='1',request.form.get("show_remarks")=='1',sid,batch_id))
                    con.commit(); flash("Evaluation scheme updated.")
                elif action=="activate_scheme":
                    sid=int(request.form["scheme_id"])
                    execute(cur,"UPDATE evaluation_schemes SET status='draft' WHERE batch_id=%s",(batch_id,))
                    execute(cur,"UPDATE evaluation_schemes SET status='active' WHERE id=%s AND batch_id=%s",(sid,batch_id))
                    con.commit(); flash("Evaluation scheme activated.")
                elif action=="add_phase":
                    sid=int(request.form["scheme_id"])
                    execute(cur,"""INSERT INTO evaluation_phases(scheme_id,name,description,max_marks,evaluation_mode,start_at,end_at,sort_order)
                        VALUES(%s,%s,%s,%s,%s,NULLIF(%s,'' )::timestamp,NULLIF(%s,'' )::timestamp,%s)""",
                        (sid,request.form["name"].strip(),request.form.get("description",""),_float(request.form.get("max_marks")),request.form.get("evaluation_mode","presentation"),request.form.get("start_at",""),request.form.get("end_at",""),int(request.form.get("sort_order",1))))
                    con.commit(); flash("Phase added.")
                elif action=="update_phase":
                    pid=int(request.form["phase_id"])
                    execute(cur,"""UPDATE evaluation_phases SET name=%s,description=%s,max_marks=%s,evaluation_mode=%s,
                        start_at=NULLIF(%s,'')::timestamp,end_at=NULLIF(%s,'')::timestamp,sort_order=%s WHERE id=%s""",
                        (request.form["name"].strip(),request.form.get("description",""),_float(request.form.get("max_marks")),request.form.get("evaluation_mode","presentation"),request.form.get("start_at",""),request.form.get("end_at",""),int(request.form.get("sort_order",1)),pid))
                    con.commit(); flash("Phase updated.")
                elif action=="reopen_phase":
                    pid=int(request.form["phase_id"])
                    execute(cur,"""UPDATE evaluation_phases
                        SET locked=FALSE
                        WHERE id=%s
                          AND scheme_id IN (SELECT id FROM evaluation_schemes WHERE batch_id=%s)""",
                        (pid,batch_id))
                    con.commit(); flash("Phase reopened for evaluation.")
                elif action=="update_presentation":
                    prid=int(request.form["presentation_id"])
                    execute(cur,"""UPDATE evaluation_presentations
                        SET name=%s,description=%s,max_marks=%s,sort_order=%s,
                            evaluation_date=NULLIF(%s,'')::date,
                            start_at=NULLIF(%s,'')::timestamp,
                            end_at=NULLIF(%s,'')::timestamp,
                            remarks_required=%s
                        WHERE id=%s
                          AND phase_id IN (
                              SELECT p.id FROM evaluation_phases p
                              JOIN evaluation_schemes s ON s.id=p.scheme_id
                              WHERE s.batch_id=%s
                          )""",
                        (request.form["name"].strip(),request.form.get("description",""),
                         _float(request.form.get("max_marks")),int(request.form.get("sort_order",1)),
                         request.form.get("evaluation_date",""),request.form.get("start_at",""),
                         request.form.get("end_at",""),request.form.get("remarks_required")=='1',
                         prid,batch_id))
                    con.commit(); flash("Presentation updated.")
                elif action=="update_criterion":
                    cid=int(request.form["criterion_id"])
                    execute(cur,"""UPDATE evaluation_criteria
                        SET name=%s,description=%s,max_marks=%s,sort_order=%s,rubric_enabled=%s
                        WHERE id=%s
                          AND presentation_id IN (
                              SELECT p.id FROM evaluation_presentations p
                              JOIN evaluation_phases ph ON ph.id=p.phase_id
                              JOIN evaluation_schemes s ON s.id=ph.scheme_id
                              WHERE s.batch_id=%s
                          )""",
                        (request.form["name"].strip(),request.form.get("description",""),
                         _float(request.form.get("max_marks")),int(request.form.get("sort_order",1)),
                         request.form.get("rubric_enabled")=='1',cid,batch_id))
                    con.commit(); flash("Criterion updated.")
                elif action=="update_rubric":
                    rid=int(request.form["rubric_id"])
                    execute(cur,"""UPDATE evaluation_rubrics
                        SET level_name=%s,min_marks=%s,max_marks=%s,description=%s,sort_order=%s
                        WHERE id=%s
                          AND criterion_id IN (
                              SELECT c.id FROM evaluation_criteria c
                              JOIN evaluation_presentations p ON p.id=c.presentation_id
                              JOIN evaluation_phases ph ON ph.id=p.phase_id
                              JOIN evaluation_schemes s ON s.id=ph.scheme_id
                              WHERE s.batch_id=%s
                          )""",
                        (request.form["level_name"].strip(),_float(request.form.get("min_marks")),
                         _float(request.form.get("max_marks")),request.form.get("description",""),
                         int(request.form.get("sort_order",1)),rid,batch_id))
                    con.commit(); flash("Rubric updated.")
                elif action=="validate_scheme":
                    sid=int(request.form["scheme_id"])
                    execute(cur,"SELECT id,name,max_marks,evaluation_mode FROM evaluation_phases WHERE scheme_id=%s ORDER BY sort_order,id",(sid,))
                    warnings=[]; total=0
                    for vph in cur.fetchall():
                        total += float(vph["max_marks"] or 0)
                        if vph["evaluation_mode"]=="presentation":
                            execute(cur,"SELECT COALESCE(SUM(max_marks),0) AS total,COUNT(*) AS cnt FROM evaluation_presentations WHERE phase_id=%s",(vph["id"],))
                            vp=cur.fetchone()
                            if abs(float(vp["total"] or 0)-float(vph["max_marks"] or 0)) > 0.01:
                                warnings.append(f"Phase '{vph['name']}': presentation total {float(vp['total'] or 0):g} does not equal phase total {float(vph['max_marks'] or 0):g}.")
                            if int(vp["cnt"] or 0)==0:
                                warnings.append(f"Phase '{vph['name']}' is presentation-based but has no presentations.")
                            execute(cur,"""SELECT p.id,p.name,p.max_marks,COALESCE(SUM(c.max_marks),0) AS criteria_total,COUNT(c.id) AS criterion_count
                                FROM evaluation_presentations p
                                LEFT JOIN evaluation_criteria c ON c.presentation_id=p.id
                                WHERE p.phase_id=%s
                                GROUP BY p.id,p.name,p.max_marks
                                ORDER BY p.sort_order,p.id""",(vph["id"],))
                            for vp2 in cur.fetchall():
                                if int(vp2["criterion_count"] or 0)>0 and abs(float(vp2["criteria_total"] or 0)-float(vp2["max_marks"] or 0))>0.01:
                                    warnings.append(f"Presentation '{vp2['name']}': criteria total {float(vp2['criteria_total'] or 0):g} does not equal presentation total {float(vp2['max_marks'] or 0):g}.")
                    if warnings:
                        flash("Validation found: " + " | ".join(warnings))
                    else:
                        flash(f"Evaluation scheme is consistent. Total phase marks: {total:g}.")
                elif action=="add_presentation":
                    pid=int(request.form["phase_id"])
                    execute(cur,"""INSERT INTO evaluation_presentations(
                            phase_id,name,description,max_marks,sort_order,evaluation_date,start_at,end_at,remarks_required
                        ) VALUES(%s,%s,%s,%s,%s,NULLIF(%s,'')::date,NULLIF(%s,'')::timestamp,NULLIF(%s,'')::timestamp,%s)""",
                        (pid,request.form["name"].strip(),request.form.get("description",""),
                         _float(request.form.get("max_marks")),int(request.form.get("sort_order",1)),
                         request.form.get("evaluation_date",""),request.form.get("start_at",""),
                         request.form.get("end_at",""),request.form.get("remarks_required")=='1'))
                    con.commit(); flash("Presentation added.")
                elif action=="add_criterion":
                    prid=int(request.form["presentation_id"])
                    execute(cur,"INSERT INTO evaluation_criteria(presentation_id,name,description,max_marks,sort_order,rubric_enabled) VALUES(%s,%s,%s,%s,%s,%s)",
                        (prid,request.form["name"].strip(),request.form.get("description",""),_float(request.form.get("max_marks")),int(request.form.get("sort_order",1)),request.form.get("rubric_enabled")=='1'))
                    con.commit(); flash("Criterion added.")
                elif action=="add_rubric":
                    cid=int(request.form["criterion_id"])
                    execute(cur,"INSERT INTO evaluation_rubrics(criterion_id,level_name,min_marks,max_marks,description,sort_order) VALUES(%s,%s,%s,%s,%s,%s)",
                        (cid,request.form["level_name"].strip(),_float(request.form.get("min_marks")),_float(request.form.get("max_marks")),request.form.get("description",""),int(request.form.get("sort_order",1))))
                    con.commit(); flash("Rubric level added.")
                elif action=="lock_phase":
                    pid=int(request.form["phase_id"]); execute(cur,"UPDATE evaluation_phases SET locked=TRUE WHERE id=%s",(pid,)); con.commit(); flash("Phase locked.")
                elif action=="release_results":
                    sid=int(request.form["scheme_id"]); execute(cur,"UPDATE evaluation_schemes SET result_released=TRUE WHERE id=%s AND batch_id=%s",(sid,batch_id)); con.commit(); flash("Results released to students according to visibility settings.")
            except Exception as e:
                con.rollback(); flash(f"Could not save evaluation configuration: {e}")
        return redirect(url_for("admin_evaluation_settings", scheme_id=request.form.get("scheme_id","")))
    scheme=get_selected_evaluation_scheme(cur,batch_id,request.args.get("scheme_id"))
    execute(cur,"SELECT * FROM evaluation_schemes WHERE batch_id=%s ORDER BY id DESC",(batch_id,)); schemes=cur.fetchall()
    phases=[]; presentations=[]; criteria=[]; rubrics=[]
    if scheme:
        execute(cur,"SELECT * FROM evaluation_phases WHERE scheme_id=%s ORDER BY sort_order,id",(scheme["id"],)); phases=cur.fetchall()
        if phases:
            ids=[p["id"] for p in phases]
            placeholders=','.join(['%s']*len(ids))
            execute(cur,f"SELECT * FROM evaluation_presentations WHERE phase_id IN ({placeholders}) ORDER BY sort_order,id",tuple(ids))
            presentations=cur.fetchall()
            if presentations:
                pids=[p["id"] for p in presentations]
                placeholders=','.join(['%s']*len(pids))
                execute(cur,f"SELECT * FROM evaluation_criteria WHERE presentation_id IN ({placeholders}) ORDER BY sort_order,id",tuple(pids)); criteria=cur.fetchall()
                if criteria:
                    cids=[c["id"] for c in criteria]
                    placeholders=','.join(['%s']*len(cids))
                    execute(cur,f"SELECT * FROM evaluation_rubrics WHERE criterion_id IN ({placeholders}) ORDER BY sort_order,id",tuple(cids)); rubrics=cur.fetchall()
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template("admin_evaluation_settings.html",batch=batch,schemes=schemes,scheme=scheme,phases=phases,presentations=presentations,criteria=criteria,rubrics=rubrics,active_page="evaluation")


@app.route("/admin/evaluation-dashboard")
def admin_evaluation_dashboard():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))
    if session.get("admin_role") != "super_admin":
        flash("Access denied. Evaluation Module is available only to Super Admins.")
        return redirect(url_for("admin_home"))
    con=db(); cur=con.cursor(); batch,batch_id=evaluation_batch_context(cur)
    if not batch_id: return redirect(url_for("admin"))
    scheme=get_selected_evaluation_scheme(cur,batch_id,request.args.get("scheme_id"))
    filters={k:request.args.get(k,'').strip() for k in ['department','section','faculty_id','phase_id','presentation_id','status','team_id','evaluator_id']}
    params=[batch_id]; where=["t.batch_id=%s"]
    if filters['department']: where.append("COALESCE(t.leader_department,'')=%s"); params.append(filters['department'])
    if filters['section']: where.append("COALESCE(t.leader_section,'')=%s"); params.append(filters['section'])
    if filters['team_id']: where.append("t.id=%s"); params.append(filters['team_id'])
    if filters['faculty_id']: where.append("EXISTS (SELECT 1 FROM team_faculty tx WHERE tx.team_id=t.id AND tx.faculty_id=%s)"); params.append(filters['faculty_id'])
    if filters['phase_id']: where.append("ep.id=%s"); params.append(filters['phase_id'])
    if filters['presentation_id']: where.append("e.presentation_id=%s"); params.append(filters['presentation_id'])
    if filters['status']: where.append("COALESCE(e.status,'pending')=%s"); params.append(filters['status'])
    if filters['evaluator_id']: where.append("e.evaluator_id=%s"); params.append(filters['evaluator_id'])
    join_eval="LEFT JOIN evaluation_entries e ON e.team_id=t.id AND e.scheme_id=%s LEFT JOIN evaluation_phases ep ON ep.id=e.phase_id"
    params2=[scheme['id'] if scheme else -1]+params
    execute(cur,f"""SELECT t.id AS team_id,t.team_name,t.leader_name,t.leader_usn,t.leader_department,t.leader_section,
        p.title AS problem_title,f.name AS assigned_faculty,
        COUNT(DISTINCT e.id) AS entries,
        COUNT(DISTINCT CASE WHEN e.status='submitted' THEN e.id END) AS submitted_entries
        FROM teams t JOIN problems p ON p.id=t.problem_id
        LEFT JOIN team_faculty tf ON tf.team_id=t.id LEFT JOIN faculty f ON f.id=tf.faculty_id
        {join_eval}
        WHERE {' AND '.join(where)} GROUP BY t.id,p.title,f.name ORDER BY t.leader_department,t.leader_section,t.team_name""",params2)
    rows=cur.fetchall()
    execute(cur,"SELECT DISTINCT leader_department FROM teams WHERE batch_id=%s AND leader_department IS NOT NULL ORDER BY leader_department",(batch_id,)); departments=[r['leader_department'] for r in cur.fetchall()]
    execute(cur,"SELECT DISTINCT leader_section FROM teams WHERE batch_id=%s AND leader_section IS NOT NULL ORDER BY leader_section",(batch_id,)); sections=[r['leader_section'] for r in cur.fetchall()]
    execute(cur,"SELECT id,name FROM faculty ORDER BY name"); faculty=cur.fetchall()
    phases=[]; presentations=[]
    if scheme:
        execute(cur,"SELECT id,name FROM evaluation_phases WHERE scheme_id=%s ORDER BY sort_order,id",(scheme['id'],)); phases=cur.fetchall()
        execute(cur,"""SELECT p.id,p.name,ph.name AS phase_name FROM evaluation_presentations p JOIN evaluation_phases ph ON ph.id=p.phase_id WHERE ph.scheme_id=%s ORDER BY ph.sort_order,p.sort_order""",(scheme['id'],)); presentations=cur.fetchall()
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template("admin_evaluation_dashboard.html",batch=batch,scheme=scheme,rows=rows,departments=departments,sections=sections,faculty=faculty,phases=phases,presentations=presentations,filters=filters,active_page="evaluation")


@app.route("/admin/evaluation/export")
def admin_evaluation_export():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))
    if session.get("admin_role") != "super_admin":
        flash("Access denied. Evaluation Module is available only to Super Admins.")
        return redirect(url_for("admin_home"))
    con=db(); cur=con.cursor(); batch,batch_id=evaluation_batch_context(cur)
    scheme=get_selected_evaluation_scheme(cur,batch_id,request.args.get("scheme_id")) if batch_id else None
    if not scheme:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("Create an evaluation scheme before exporting."); return redirect(url_for("admin_evaluation_settings"))
    # Apply all dashboard filters to the detailed export.
    params=[scheme['id'],batch_id]; where=["e.scheme_id=%s","t.batch_id=%s"]
    for key,col in [('department','t.leader_department'),('section','t.leader_section'),('team_id','t.id'),('faculty_id','e.evaluator_id'),('phase_id','e.phase_id'),('presentation_id','e.presentation_id'),('status','e.status')]:
        val=request.args.get(key,'').strip()
        if val: where.append(f"{col}=%s"); params.append(val)
    condition=' AND '.join(where)
    execute(cur,f"""SELECT t.id AS team_id,t.team_name,t.leader_name,t.leader_usn,t.leader_department,t.leader_section,
        p.title AS problem_title,eph.name AS phase_name,ep.name AS presentation_name,
        f.name AS evaluator,e.student_usn,e.marks,e.status,e.remarks,e.submitted_at
        FROM evaluation_entries e JOIN teams t ON t.id=e.team_id JOIN problems p ON p.id=t.problem_id
        JOIN evaluation_phases eph ON eph.id=e.phase_id LEFT JOIN evaluation_presentations ep ON ep.id=e.presentation_id
        JOIN faculty f ON f.id=e.evaluator_id WHERE {condition}
        ORDER BY t.leader_department,t.leader_section,t.team_name,eph.sort_order,ep.sort_order""",params)
    detailed=[dict(r) for r in cur.fetchall()]
    df=pd.DataFrame(detailed)
    if df.empty: df=pd.DataFrame(columns=['team_id','team_name','leader_name','leader_usn','leader_department','leader_section','problem_title','phase_name','presentation_name','evaluator','student_usn','marks','status','remarks','submitted_at'])
    # The remaining sheets deliberately use the same branch/section/team/faculty/phase filters where applicable.
    common=["t.batch_id=%s"]
    cp=[batch_id]
    for key,col in [('department','t.leader_department'),('section','t.leader_section'),('team_id','t.id')]:
        val=request.args.get(key,'').strip()
        if val: common.append(f"{col}=%s"); cp.append(val)
    execute(cur,f"""SELECT t.team_name,t.leader_name,t.leader_department,t.leader_section,p.title AS problem_title,
        COALESCE(SUM(e.marks),0) AS marks_total,COUNT(e.id) AS entries,COUNT(CASE WHEN e.status='submitted' THEN 1 END) AS submitted
        FROM teams t JOIN problems p ON p.id=t.problem_id LEFT JOIN evaluation_entries e ON e.team_id=t.id AND e.scheme_id=%s
        WHERE {' AND '.join(common)} GROUP BY t.id,p.title ORDER BY t.leader_department,t.leader_section,t.team_name""",[scheme['id']]+cp)
    team_summary=pd.DataFrame([dict(r) for r in cur.fetchall()])
    execute(cur,f"""SELECT t.leader_department AS branch,t.leader_section AS section,COUNT(DISTINCT t.id) AS teams,
        COUNT(DISTINCT CASE WHEN e.status='submitted' THEN e.team_id END) AS teams_with_submissions,
        COALESCE(SUM(e.marks),0) AS marks_total,COUNT(e.id) AS entries
        FROM teams t LEFT JOIN evaluation_entries e ON e.team_id=t.id AND e.scheme_id=%s
        WHERE {' AND '.join(common)} GROUP BY t.leader_department,t.leader_section ORDER BY t.leader_department,t.leader_section""",[scheme['id']]+cp)
    branch_summary=pd.DataFrame([dict(r) for r in cur.fetchall()])
    execute(cur,"""SELECT f.name AS faculty,COUNT(e.id) AS entries,COUNT(CASE WHEN e.status='submitted' THEN 1 END) AS submitted,COUNT(CASE WHEN e.status='draft' THEN 1 END) AS drafts,COALESCE(SUM(e.marks),0) AS marks_total
        FROM evaluation_entries e JOIN faculty f ON f.id=e.evaluator_id JOIN teams t ON t.id=e.team_id WHERE e.scheme_id=%s AND t.batch_id=%s GROUP BY f.id,f.name ORDER BY f.name""",(scheme['id'],batch_id))
    faculty_summary=pd.DataFrame([dict(r) for r in cur.fetchall()])
    execute(cur,"""SELECT ph.name AS phase,COALESCE(SUM(e.marks),0) AS marks_total,COUNT(e.id) AS entries,COUNT(CASE WHEN e.status='submitted' THEN 1 END) AS submitted
        FROM evaluation_phases ph LEFT JOIN evaluation_entries e ON e.phase_id=ph.id AND e.scheme_id=%s WHERE ph.scheme_id=%s GROUP BY ph.id,ph.name,ph.sort_order ORDER BY ph.sort_order""",(scheme['id'],scheme['id']))
    phase_summary=pd.DataFrame([dict(r) for r in cur.fetchall()])
    execute(cur,"""SELECT COALESCE(e.student_usn,t.leader_usn) AS usn,COALESCE(s.name,t.leader_name) AS name,COALESCE(s.department,t.leader_department) AS branch,COALESCE(s.section,t.leader_section) AS section,t.team_name,COALESCE(SUM(e.marks),0) AS marks_total,COUNT(e.id) AS entries
        FROM evaluation_entries e JOIN teams t ON t.id=e.team_id LEFT JOIN students s ON s.usn=e.student_usn WHERE e.scheme_id=%s AND t.batch_id=%s GROUP BY COALESCE(e.student_usn,t.leader_usn),COALESCE(s.name,t.leader_name),COALESCE(s.department,t.leader_department),COALESCE(s.section,t.leader_section),t.team_name ORDER BY branch,section,usn""",(scheme['id'],batch_id))
    student_summary=pd.DataFrame([dict(r) for r in cur.fetchall()])
    out=io.BytesIO()
    with pd.ExcelWriter(out,engine='openpyxl') as writer:
        df.to_excel(writer,index=False,sheet_name='Detailed')
        team_summary.to_excel(writer,index=False,sheet_name='Team Summary')
        branch_summary.to_excel(writer,index=False,sheet_name='Branch-Section')
        faculty_summary.to_excel(writer,index=False,sheet_name='Faculty Summary')
        phase_summary.to_excel(writer,index=False,sheet_name='Phase Summary')
        student_summary.to_excel(writer,index=False,sheet_name='Student Summary')
    out.seek(0)
    filename=f"evaluation_{batch['academic_year']}_{scheme['name'].replace(' ','_')}.xlsx"
    if pg_pool: release_db_connection(con)
    else: con.close()
    return send_file(out,download_name=filename,as_attachment=True,mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")



@app.route("/faculty/evaluations")
def faculty_evaluations():
    if not session.get("faculty_id"):
        return redirect(url_for("faculty_login"))

    faculty_id = session["faculty_id"]
    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("faculty_dashboard"))

    execute(cur, """
        SELECT id, name, status
        FROM evaluation_schemes
        WHERE batch_id=%s
        ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, id DESC
        LIMIT 1
    """, (active_batch_id,))
    scheme = cur.fetchone()
    scheme_id_for_landing = scheme['id'] if scheme else -1

    execute(cur, """
        SELECT DISTINCT
            t.id AS team_id,
            t.team_name,
            t.leader_name,
            t.leader_department,
            t.leader_section,
            p.title AS problem_title
        FROM teams t
        LEFT JOIN problems p ON t.problem_id = p.id
        WHERE t.batch_id=%s
          AND (
              EXISTS (SELECT 1 FROM team_faculty tf WHERE tf.team_id=t.id AND tf.faculty_id=%s)
              OR EXISTS (SELECT 1 FROM evaluation_team_evaluators ete WHERE ete.team_id=t.id AND ete.faculty_id=%s AND ete.scheme_id=%s)
          )
        ORDER BY t.team_name
    """, (active_batch_id, faculty_id, faculty_id, scheme_id_for_landing))
    teams = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "faculty_evaluations.html",
        teams=teams,
        scheme=scheme
    )

@app.route("/faculty/evaluation/<int:team_id>", methods=["GET", "POST"])
def faculty_evaluation(team_id):
    if not session.get("faculty_id"):
        return redirect(url_for("faculty_login"))

    con = db()
    cur = con.cursor()
    faculty_id = session["faculty_id"]
    active_batch_id = get_active_batch_id(cur)
    execute(cur, "SELECT * FROM teams WHERE id=%s AND batch_id=%s", (team_id, active_batch_id))
    team = cur.fetchone()
    scheme = get_selected_evaluation_scheme(cur, active_batch_id)
    scheme_id = scheme["id"] if scheme else -1

    execute(cur, """SELECT 1 FROM team_faculty tf WHERE tf.team_id=%s AND tf.faculty_id=%s
        UNION SELECT 1 FROM evaluation_team_evaluators ete
        WHERE ete.team_id=%s AND ete.faculty_id=%s AND ete.scheme_id=%s""",
        (team_id, faculty_id, team_id, faculty_id, scheme_id))
    assigned = cur.fetchone()

    if not team or not assigned:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("Access denied.")
        return redirect(url_for("faculty_dashboard"))
    if not scheme:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("Evaluation scheme is not configured yet.")
        return redirect(url_for("faculty_dashboard"))

    execute(cur, """SELECT usn, member_name AS name, department, section
        FROM team_members WHERE team_id=%s
        UNION SELECT leader_usn, leader_name, leader_department, leader_section
        FROM teams WHERE id=%s
        ORDER BY name""", (team_id, team_id))
    members = cur.fetchall()
    if scheme.get("marking_scope") == "team":
        # A team-marking scheme has exactly one row; retain the team identity in the grid.
        members_for_grid = [{"usn": "", "name": team.get("team_name") or "Team", "department": team.get("leader_department"), "section": team.get("leader_section")}]
    else:
        members_for_grid = members

    if request.method == "POST":
        try:
            phase_id = int(request.form.get("phase_id") or 0)
            presentation_id = request.form.get("presentation_id") or None
            presentation_id = int(presentation_id) if presentation_id else None
            execute(cur, """SELECT id, locked, evaluation_mode, max_marks
                FROM evaluation_phases WHERE id=%s AND scheme_id=%s""", (phase_id, scheme["id"]))
            phase = cur.fetchone()
            if not phase:
                raise ValueError("Select a valid evaluation phase.")
            if phase["locked"]:
                raise ValueError("This evaluation phase is locked.")
            if phase["evaluation_mode"] == "presentation" and not presentation_id:
                raise ValueError("Select a presentation.")

            max_marks = float(phase["max_marks"] or 0)
            if presentation_id:
                execute(cur, """SELECT max_marks FROM evaluation_presentations
                    WHERE id=%s AND phase_id=%s""", (presentation_id, phase_id))
                presentation = cur.fetchone()
                if not presentation:
                    raise ValueError("The selected presentation does not belong to this phase.")
                max_marks = float(presentation["max_marks"] or 0)
                execute(cur, """SELECT id, max_marks FROM evaluation_criteria
                    WHERE presentation_id=%s ORDER BY sort_order, id""", (presentation_id,))
                selected_criteria = cur.fetchall()
            else:
                selected_criteria = []

            submitted_usns = request.form.getlist("student_usn")
            submitted_marks = request.form.getlist("marks")
            submitted_remarks = request.form.getlist("remarks")
            if scheme.get("marking_scope") == "team":
                rows_to_save = [(None, submitted_marks[0] if submitted_marks else "", submitted_remarks[0] if submitted_remarks else "")]
            else:
                rows_to_save = list(zip(submitted_usns, submitted_marks, submitted_remarks))
                valid_usns = {str(m["usn"]) for m in members}
                if any(usn not in valid_usns for usn, _, _ in rows_to_save):
                    raise ValueError("One or more students do not belong to this team.")

            save_status = "submitted" if request.form.get("submit_final") else "draft"
            saved_count = 0
            for usn, entered_marks, remarks in rows_to_save:
                criterion_values = []
                if selected_criteria:
                    total = 0.0
                    key_usn = usn or "team"
                    raw_criteria = [request.form.get(f"criterion__{key_usn}__{criterion['id']}", "").strip() for criterion in selected_criteria]
                    if not any(raw_criteria):
                        continue
                    for criterion, raw in zip(selected_criteria, raw_criteria):
                        if raw == "":
                            raw = "0"
                        value = _float(raw, 0)
                        criterion_max = float(criterion["max_marks"] or 0)
                        if value < 0 or value > criterion_max:
                            raise ValueError(f"Marks must be between 0 and {criterion_max:g} for criterion {criterion['id']}.")
                        total += value
                        criterion_values.append((criterion["id"], value))
                    marks_value = total
                else:
                    if str(entered_marks).strip() == "":
                        continue
                    marks_value = _float(entered_marks, -1)
                if marks_value < 0 or marks_value > max_marks:
                    raise ValueError(f"Marks must be between 0 and {max_marks:g}.")

                # Avoid NULL-related PostgreSQL UNIQUE behaviour for team-level entries.
                execute(cur, """SELECT id FROM evaluation_entries
                    WHERE scheme_id=%s AND phase_id=%s AND presentation_id IS NOT DISTINCT FROM %s
                      AND team_id=%s AND evaluator_id=%s AND student_usn IS NOT DISTINCT FROM %s
                    ORDER BY id DESC LIMIT 1""",
                    (scheme["id"], phase_id, presentation_id, team_id, faculty_id, usn))
                existing = cur.fetchone()
                if existing:
                    entry_id = existing["id"]
                    execute(cur, """UPDATE evaluation_entries SET marks=%s, remarks=%s, status=%s,
                        submitted_at=CASE WHEN %s='submitted' THEN CURRENT_TIMESTAMP ELSE NULL END,
                        updated_at=CURRENT_TIMESTAMP WHERE id=%s""",
                        (marks_value, (remarks or "").strip(), save_status, save_status, entry_id))
                else:
                    execute(cur, """INSERT INTO evaluation_entries
                        (scheme_id,phase_id,presentation_id,team_id,evaluator_id,student_usn,marks,remarks,status,submitted_at,updated_at)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,
                        CASE WHEN %s='submitted' THEN CURRENT_TIMESTAMP ELSE NULL END,CURRENT_TIMESTAMP)
                        RETURNING id""",
                        (scheme["id"], phase_id, presentation_id, team_id, faculty_id, usn,
                         marks_value, (remarks or "").strip(), save_status, save_status))
                    entry_id = cur.fetchone()["id"]

                if selected_criteria:
                    execute(cur, "DELETE FROM evaluation_criterion_scores WHERE entry_id=%s", (entry_id,))
                    for criterion_id, criterion_marks in criterion_values:
                        execute(cur, """INSERT INTO evaluation_criterion_scores
                            (entry_id,criterion_id,marks) VALUES(%s,%s,%s)""",
                            (entry_id, criterion_id, criterion_marks))
                saved_count += 1

            if saved_count == 0:
                raise ValueError("Enter marks for at least one student before saving.")
            con.commit()
            flash(f"{saved_count} evaluation row(s) {'submitted' if save_status == 'submitted' else 'saved as draft'} successfully.")
        except Exception as exc:
            con.rollback()
            flash(f"Could not save evaluation: {exc}")

    execute(cur, "SELECT * FROM evaluation_phases WHERE scheme_id=%s ORDER BY sort_order,id", (scheme["id"],))
    phases = cur.fetchall()
    execute(cur, """SELECT p.*,ph.name AS phase_name,ph.id AS phase_id
        FROM evaluation_presentations p JOIN evaluation_phases ph ON ph.id=p.phase_id
        WHERE ph.scheme_id=%s ORDER BY ph.sort_order,p.sort_order""", (scheme["id"],))
    presentations = cur.fetchall()
    execute(cur, """SELECT c.*,p.name AS presentation_name,p.max_marks AS presentation_max,
        ph.id AS phase_id FROM evaluation_criteria c
        JOIN evaluation_presentations p ON p.id=c.presentation_id
        JOIN evaluation_phases ph ON ph.id=p.phase_id
        WHERE ph.scheme_id=%s ORDER BY ph.sort_order,p.sort_order,c.sort_order""", (scheme["id"],))
    criteria = cur.fetchall()
    execute(cur, """SELECT e.*,ph.name AS phase_name,pr.name AS presentation_name
        FROM evaluation_entries e JOIN evaluation_phases ph ON ph.id=e.phase_id
        LEFT JOIN evaluation_presentations pr ON pr.id=e.presentation_id
        WHERE e.scheme_id=%s AND e.team_id=%s AND e.evaluator_id=%s
        ORDER BY ph.sort_order,pr.sort_order,e.student_usn""", (scheme["id"], team_id, faculty_id))
    entries = cur.fetchall()
    default_phase_id = phases[0]["id"] if phases else None
    default_presentation_id = next((p["id"] for p in presentations if p["phase_id"] == default_phase_id), None)
    execute(cur, """SELECT ecs.entry_id,ecs.criterion_id,ecs.marks
        FROM evaluation_criterion_scores ecs JOIN evaluation_entries e ON e.id=ecs.entry_id
        WHERE e.scheme_id=%s AND e.team_id=%s AND e.evaluator_id=%s""", (scheme["id"], team_id, faculty_id))
    criterion_scores = cur.fetchall()

    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template("faculty_evaluation.html", team=team, scheme=scheme, phases=phases,
        presentations=presentations, criteria=criteria, members=members_for_grid,
        entries=entries, criterion_scores=criterion_scores,
        default_phase_id=default_phase_id, default_presentation_id=default_presentation_id)



@app.route("/admin/evaluation-assignments", methods=["GET","POST"])
def admin_evaluation_assignments():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))
    if session.get("admin_role") != "super_admin":
        flash("Access denied. Evaluation Module is available only to Super Admins.")
        return redirect(url_for("admin_home"))
    con=db(); cur=con.cursor()
    batch,batch_id=evaluation_batch_context(cur)
    scheme=get_selected_evaluation_scheme(cur,batch_id,request.args.get('scheme_id')) if batch_id else None
    # The assignment page can be opened even before a scheme is created.
    # This gives the administrator a clear setup message instead of redirecting
    # immediately back to Evaluation Settings.
    if request.method=='POST' and not scheme:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('Create an evaluation scheme first, then configure evaluator assignments.')
        return redirect(url_for('admin_evaluation_assignments'))

    if request.method=='POST':
        if is_admin_batch_read_only(batch):
            flash('Historical batch is read-only.')
        else:
            action=request.form.get('action','')
            try:
                if action == 'assign':
                    faculty_ids=list(dict.fromkeys(int(x) for x in request.form.getlist('faculty_ids') if x))
                    team_ids=list(dict.fromkeys(int(x) for x in request.form.getlist('team_ids') if x))
                    guide_team_ids=set(int(x) for x in request.form.getlist('guide_team_ids') if x)
                    scope=request.form.get('scope','scheme')
                    phase_id=request.form.get('phase_id') or None
                    presentation_id=request.form.get('presentation_id') or None
                    weight=max(float(request.form.get('weight') or 1),0)
                    if not team_ids: raise ValueError('Select at least one project/team.')
                    if scope=='phase' and not phase_id: raise ValueError('Select a phase.')
                    if scope=='presentation' and not presentation_id: raise ValueError('Select a presentation.')
                    if scope=='scheme': phase_id=None; presentation_id=None
                    elif scope=='phase': presentation_id=None
                    if phase_id:
                        execute(cur,"SELECT id FROM evaluation_phases WHERE id=%s AND scheme_id=%s",(int(phase_id),scheme['id']))
                        if not cur.fetchone(): raise ValueError('Invalid phase selected.')
                        phase_id=int(phase_id)
                    if presentation_id:
                        execute(cur,"SELECT p.id,p.phase_id FROM evaluation_presentations p JOIN evaluation_phases ph ON ph.id=p.phase_id WHERE p.id=%s AND ph.scheme_id=%s",(int(presentation_id),scheme['id']))
                        presentation=cur.fetchone()
                        if not presentation: raise ValueError('Invalid presentation selected.')
                        presentation_id=int(presentation_id)
                        if phase_id and int(presentation['phase_id']) != phase_id: raise ValueError('The selected presentation does not belong to the selected phase.')
                        phase_id=int(presentation['phase_id'])
                    for team_id in team_ids:
                        guide = None
                        execute(cur,"SELECT id FROM teams WHERE id=%s AND batch_id=%s",(team_id,batch_id))
                        if not cur.fetchone(): continue

                        # Persist the guide preference per project so an intentional
                        # opt-out remains disabled when this page is reopened.
                        guide_enabled = team_id in guide_team_ids
                        execute(cur,"""INSERT INTO evaluation_team_guide_preferences(scheme_id,team_id,guide_enabled,updated_at)
                            VALUES(%s,%s,%s,CURRENT_TIMESTAMP)
                            ON CONFLICT(scheme_id,team_id) DO UPDATE SET guide_enabled=EXCLUDED.guide_enabled,updated_at=CURRENT_TIMESTAMP""",
                            (scheme['id'],team_id,guide_enabled))

                        if guide_enabled:
                            execute(cur,"SELECT faculty_id FROM team_faculty WHERE team_id=%s",(team_id,))
                            guide=cur.fetchone()
                            if guide and guide.get('faculty_id'):
                                guide_id=int(guide['faculty_id'])
                                execute(cur,"""DELETE FROM evaluation_team_evaluators
                                    WHERE scheme_id=%s AND team_id=%s AND faculty_id=%s""",
                                    (scheme['id'],team_id,guide_id))
                                execute(cur,"""INSERT INTO evaluation_team_evaluators
                                    (scheme_id,team_id,faculty_id,phase_id,presentation_id,weight,assignment_source)
                                    VALUES(%s,%s,%s,%s,%s,%s,'guide')""",
                                    (scheme['id'],team_id,guide_id,phase_id,presentation_id,weight))
                        else:
                            # Remove only auto-guide assignments; manual/panel faculty remain.
                            execute(cur,"DELETE FROM evaluation_team_evaluators WHERE scheme_id=%s AND team_id=%s AND assignment_source='guide'",
                                    (scheme['id'],team_id))

                        # Any number of additional faculty can be assigned as a panel.
                        for faculty_id in faculty_ids:
                            execute(cur,"SELECT f.id FROM faculty f JOIN faculty_batches fb ON fb.faculty_id=f.id WHERE f.id=%s AND fb.batch_id=%s",(faculty_id,batch_id))
                            if not cur.fetchone(): continue
                            execute(cur,"""DELETE FROM evaluation_team_evaluators
                                WHERE scheme_id=%s AND team_id=%s AND faculty_id=%s""",
                                (scheme['id'],team_id,faculty_id))
                            source='guide' if guide_enabled and guide and int(guide.get('faculty_id') or -1)==faculty_id else 'panel'
                            execute(cur,"""INSERT INTO evaluation_team_evaluators
                                (scheme_id,team_id,faculty_id,phase_id,presentation_id,weight,assignment_source)
                                VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                                (scheme['id'],team_id,faculty_id,phase_id,presentation_id,weight,source))
                    con.commit(); flash('Evaluator allocation saved. Selected guides and additional panel members are now configured for the selected projects.')
                elif action == 'remove':
                    assignment_id=int(request.form['assignment_id'])
                    execute(cur,"SELECT team_id,assignment_source FROM evaluation_team_evaluators WHERE id=%s AND scheme_id=%s",(assignment_id,scheme['id']))
                    removed=cur.fetchone()
                    execute(cur,"DELETE FROM evaluation_team_evaluators WHERE id=%s AND scheme_id=%s",(assignment_id,scheme['id']))
                    if removed and removed.get('assignment_source') == 'guide':
                        execute(cur,"""INSERT INTO evaluation_team_guide_preferences(scheme_id,team_id,guide_enabled,updated_at)
                            VALUES(%s,%s,FALSE,CURRENT_TIMESTAMP)
                            ON CONFLICT(scheme_id,team_id) DO UPDATE SET guide_enabled=FALSE,updated_at=CURRENT_TIMESTAMP""",
                            (scheme['id'],removed['team_id']))
                    con.commit(); flash('Evaluator assignment removed.')
            except Exception as e:
                con.rollback(); flash(f'Could not update evaluator assignment: {e}')
        return redirect(url_for('admin_evaluation_assignments',scheme_id=scheme['id']))

    if not batch_id:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('No batch is selected.')
        return redirect(url_for('admin'))

    if not scheme:
        if pg_pool: release_db_connection(con)
        else: con.close()
        return render_template(
            'admin_evaluation_assignments.html',
            batch=batch,
            scheme=None,
            teams=[],
            faculty=[],
            phases=[],
            presentations=[],
            assignments=[],
            active_page='evaluation'
        )

    execute(cur,"""SELECT t.id,t.team_name,t.leader_department,t.leader_section,
        tf.faculty_id AS guide_id,g.name AS guide_name,
        COALESCE(gp.guide_enabled,TRUE) AS guide_enabled
        FROM teams t
        LEFT JOIN team_faculty tf ON tf.team_id=t.id
        LEFT JOIN faculty g ON g.id=tf.faculty_id
        LEFT JOIN evaluation_team_guide_preferences gp ON gp.team_id=t.id AND gp.scheme_id=%s
        WHERE t.batch_id=%s
        ORDER BY t.leader_department,t.leader_section,t.team_name""",(scheme['id'],batch_id)); teams=cur.fetchall()
    execute(cur,"SELECT f.id,f.name,f.department FROM faculty f JOIN faculty_batches fb ON fb.faculty_id=f.id WHERE fb.batch_id=%s ORDER BY f.name",(batch_id,)); faculty=cur.fetchall()
    execute(cur,"SELECT id,name,sort_order FROM evaluation_phases WHERE scheme_id=%s ORDER BY sort_order,id",(scheme['id'],)); phases=cur.fetchall()
    execute(cur,"""SELECT p.id,p.name,p.max_marks,p.phase_id,ph.name AS phase_name
        FROM evaluation_presentations p JOIN evaluation_phases ph ON ph.id=p.phase_id
        WHERE ph.scheme_id=%s ORDER BY ph.sort_order,p.sort_order,p.id""",(scheme['id'],)); presentations=cur.fetchall()
    execute(cur,"""SELECT ete.id,ete.team_id,ete.faculty_id,ete.phase_id,ete.presentation_id,ete.weight,ete.assignment_source,
        t.team_name,t.leader_department,t.leader_section,f.name AS faculty_name,
        ph.name AS phase_name,pr.name AS presentation_name
        FROM evaluation_team_evaluators ete
        JOIN teams t ON t.id=ete.team_id
        JOIN faculty f ON f.id=ete.faculty_id
        LEFT JOIN evaluation_phases ph ON ph.id=ete.phase_id
        LEFT JOIN evaluation_presentations pr ON pr.id=ete.presentation_id
        WHERE ete.scheme_id=%s AND t.batch_id=%s
        ORDER BY t.leader_department,t.leader_section,t.team_name,f.name,ph.sort_order NULLS FIRST,pr.sort_order NULLS FIRST""",(scheme['id'],batch_id)); assignments=cur.fetchall()
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template('admin_evaluation_assignments.html',batch=batch,scheme=scheme,teams=teams,faculty=faculty,phases=phases,presentations=presentations,assignments=assignments,active_page='evaluation')

@app.route("/student/evaluations")
def student_evaluations():
    if not session.get('student_usn'): return redirect(url_for('student_login'))
    usn=session['student_usn']; con=db(); cur=con.cursor(); batch_id=get_active_batch_id(cur)
    execute(cur,"""SELECT t.id,t.team_name,t.leader_department,t.leader_section FROM teams t WHERE t.batch_id=%s AND (t.leader_usn=%s OR EXISTS(SELECT 1 FROM team_members m WHERE m.team_id=t.id AND m.usn=%s)) LIMIT 1""",(batch_id,usn,usn)); team=cur.fetchone()
    if not team: 
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('You are not part of a registered team.'); return redirect(url_for('student_home'))
    scheme=get_selected_evaluation_scheme(cur,batch_id)
    rows=[]
    visible = bool(scheme and scheme['student_visibility']!='hidden' and (scheme['student_visibility']=='submitted' or scheme['result_released']))
    if visible:
        execute(cur,"""SELECT e.*,ph.name AS phase_name,pr.name AS presentation_name,f.name AS evaluator
            FROM evaluation_entries e JOIN evaluation_phases ph ON ph.id=e.phase_id LEFT JOIN evaluation_presentations pr ON pr.id=e.presentation_id
            JOIN faculty f ON f.id=e.evaluator_id WHERE e.scheme_id=%s AND e.team_id=%s AND e.status='submitted' ORDER BY ph.sort_order,pr.sort_order""",(scheme['id'],team['id'])); rows=cur.fetchall()
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template('student_evaluations.html',team=team,scheme=scheme,rows=rows)


@app.route("/__migrate_to_postgres_once")
def migrate_once():
    import sqlite3
    import psycopg2
    from psycopg2.extras import execute_batch
    import os

    SQLITE_DB = "database.db"
    POSTGRES_URL = os.environ["DATABASE_URL"]

    sqlite_conn = sqlite3.connect(SQLITE_DB)
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_cur = sqlite_conn.cursor()

    pg_conn = psycopg2.connect(POSTGRES_URL)
    pg_cur = pg_conn.cursor()

    sqlite_cur.execute("""
        SELECT name FROM sqlite_master 
        WHERE type='table' AND name NOT LIKE 'sqlite_%'
    """)

    tables = [r[0] for r in sqlite_cur.fetchall()]
    report = []

    for table in tables:
        sqlite_cur.execute(f"SELECT * FROM {table}")
        rows = sqlite_cur.fetchall()
        if not rows:
            continue

        cols = rows[0].keys()
        col_list = ",".join(cols)
        placeholders = ",".join(["%s"] * len(cols))

        insert = f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})"

        values = [tuple(r[c] for c in cols) for r in rows]

        execute_batch(pg_cur, insert, values)
        report.append(f"{table}: {len(rows)} rows")

    pg_conn.commit()
    sqlite_conn.close()
    pg_conn.close()

    return "Migration done ✅<br>" + "<br>".join(report)
@app.route("/__fix_db_now")
def fix_db_now():
    con = db()
    cur = con.cursor()

    try:
        cur.execute("ALTER TABLE problems ADD COLUMN is_locked INTEGER DEFAULT 0;")
    except:
        pass  # column may already exist

    try:
        cur.execute("UPDATE problems SET is_locked = locked;")
    except:
        pass

    con.commit()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()
    return "DB fixed ✅"
@app.route("/__add_chat_cascade_once")
def add_chat_cascade_once():
    con = db()
    cur = con.cursor()

    cur.execute("""
        ALTER TABLE chat_messages
        DROP CONSTRAINT IF EXISTS chat_messages_team_id_fkey,
        ADD CONSTRAINT chat_messages_team_id_fkey
        FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE;
    """)

    con.commit()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return "✅ Chat cascade enabled successfully"
def ensure_students_table():
    con = db()
    cur = con.cursor()
    execute(cur,"""
        CREATE TABLE IF NOT EXISTS students (
            id SERIAL PRIMARY KEY,
            usn TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            batch_id INTEGER
        )
    """)
    con.commit()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()
 
def add_column_if_not_exists(table, column, column_type):
    con = db()
    cur = con.cursor()

    # Check if column exists (PostgreSQL way)
    cur.execute("""
        SELECT column_name
        FROM information_schema.columns
        WHERE table_name=%s AND column_name=%s
    """, (table, column))

    exists = cur.fetchone()

    if not exists:
        cur.execute(f"""
            ALTER TABLE {table}
            ADD COLUMN {column} {column_type}
        """)
        con.commit()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()


from datetime import datetime, timedelta

def get_week_deadline(team_created_at, week_no):
    """
    Deadline rule:
    Week N deadline = Saturday 11:59 PM IST of that week,
    where Week 1 deadline is the first Saturday after team_created_at.
    """
    if isinstance(team_created_at, str):
        try:
            team_created_at = datetime.fromisoformat(team_created_at)
        except:
            team_created_at = datetime.strptime(team_created_at, "%Y-%m-%d %H:%M:%S")

    # Find next Saturday from created_at date
    # Python weekday: Mon=0 ... Sat=5 ... Sun=6
    created_weekday = team_created_at.weekday()
    days_to_saturday = (5 - created_weekday) % 7
    if days_to_saturday == 0:
        # If already Saturday, deadline is same day 11:59 PM
        first_saturday = team_created_at
    else:
        first_saturday = team_created_at + timedelta(days=days_to_saturday)

    # Set time to 23:59:00
    first_deadline = first_saturday.replace(hour=23, minute=59, second=0, microsecond=0)

    # Week 2 = +7 days, Week 3 = +14 days...
    deadline = first_deadline + timedelta(days=(week_no - 1) * 7)
    return deadline


def compute_late_status(submitted_at, deadline):
    if isinstance(submitted_at, str):
        try:
            submitted_at = datetime.fromisoformat(submitted_at)
        except:
            submitted_at = datetime.strptime(submitted_at, "%Y-%m-%d %H:%M:%S")

    late_seconds = (submitted_at - deadline).total_seconds()
    if late_seconds <= 0:
        return ("On Time", None)

    # Late duration
    late_days = int(late_seconds // 86400)
    late_hours = int((late_seconds % 86400) // 3600)

    if late_days > 0:
        return ("Late", f"{late_days} day(s) {late_hours} hour(s)")
    else:
        return ("Late", f"{late_hours} hour(s)")


from datetime import datetime

@app.route("/debug/team-faculty")
def debug_team_faculty():
    con = db()
    cur = con.cursor()
    execute(cur,"SELECT * FROM team_faculty")
    rows = cur.fetchall()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()
    return str([dict(r) for r in rows])
@app.route("/__add_cascade_once")
def add_cascade_once():
    con = db()
    cur = con.cursor()

    sql = [
        """
        ALTER TABLE project_details
        DROP CONSTRAINT IF EXISTS project_details_team_id_fkey,
        ADD CONSTRAINT project_details_team_id_fkey
        FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE;
        """,

        """
        ALTER TABLE weekly_progress
        DROP CONSTRAINT IF EXISTS weekly_progress_team_id_fkey,
        ADD CONSTRAINT weekly_progress_team_id_fkey
        FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE;
        """,

        """
        ALTER TABLE team_members
        DROP CONSTRAINT IF EXISTS team_members_team_id_fkey,
        ADD CONSTRAINT team_members_team_id_fkey
        FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE;
        """,

        """
        ALTER TABLE team_faculty
        DROP CONSTRAINT IF EXISTS team_faculty_team_id_fkey,
        ADD CONSTRAINT team_faculty_team_id_fkey
        FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE;
        """
    ]

    for q in sql:
        cur.execute(q)

    con.commit()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return "✅ Cascade deletes enabled successfully"

def _current_team_for_student(cur, usn, batch_id):
    execute(cur, "SELECT id FROM teams WHERE leader_usn=%s AND batch_id=%s", (usn, batch_id))
    team = cur.fetchone()
    if team:
        return team
    execute(cur, """
        SELECT t.id FROM team_members m JOIN teams t ON t.id=m.team_id
        WHERE m.usn=%s AND t.batch_id=%s
    """, (usn, batch_id))
    return cur.fetchone()


def _parse_dt_local(value):
    if not value:
        return None
    value=str(value).strip()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    return None


def _submission_window_state(config, now=None):
    now = now or datetime.now()
    start = config.get('start_at') if isinstance(config, dict) else config['start_at']
    end = config.get('end_at') if isinstance(config, dict) else config['end_at']
    if hasattr(start, 'replace') and start and not isinstance(start, str):
        start_dt=start.replace(tzinfo=None)
    else:
        start_dt=_parse_dt_local(start)
    if hasattr(end, 'replace') and end and not isinstance(end, str):
        end_dt=end.replace(tzinfo=None)
    else:
        end_dt=_parse_dt_local(end)
    if start_dt and now < start_dt: return 'Not Started'
    if end_dt and now > end_dt: return 'Closed'
    return 'Open'


def _team_submission_summary(cur, team_id, batch_id):
    execute(cur, """
        SELECT sc.id, sc.submission_type, sc.title, sc.required, sc.review_required,
               sc.start_at, sc.end_at, sc.active,
               rs.id AS submission_id, rs.filename, rs.status, rs.review_status,
               rs.version_no, rs.submitted_at, rs.faculty_remark
        FROM submission_configs sc
        LEFT JOIN report_submissions rs
          ON rs.config_id=sc.id AND rs.team_id=%s AND rs.batch_id=%s AND rs.is_current=TRUE
        WHERE sc.batch_id=%s AND sc.active=TRUE
        ORDER BY sc.sort_order, sc.id
    """, (team_id,batch_id,batch_id))
    return cur.fetchall()


@app.route('/admin/submission-settings', methods=['GET','POST'])
def admin_submission_settings():
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin'))
    con=db(); cur=con.cursor(); batch=get_admin_view_batch(cur)
    if not batch:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('No batch is selected.'); return redirect(url_for('admin'))
    batch_id=batch['id']; read_only=is_admin_batch_read_only(batch)
    if request.method=='POST':
        if read_only:
            flash('Historical batch is read-only.')
        else:
            action=request.form.get('action')
            if action=='save':
                sid=request.form.get('id')
                submission_type=request.form.get('submission_type','').strip()
                title=request.form.get('title','').strip()
                description=request.form.get('description','').strip()
                start_at=request.form.get('start_at','').strip() or None
                end_at=request.form.get('end_at','').strip() or None
                exts=request.form.get('allowed_extensions','').strip().lower()
                max_size=int(request.form.get('max_size_mb','10') or 10)
                required=request.form.get('required')=='on'
                max_files=max(1,int(request.form.get('max_files','1') or 1))
                review_required=request.form.get('review_required')=='on'
                active=request.form.get('active')=='on'
                sort_order=int(request.form.get('sort_order','1') or 1)
                if not submission_type or not title:
                    flash('Submission Type and Title are required.')
                elif start_at and end_at and _parse_dt_local(start_at) and _parse_dt_local(end_at) and _parse_dt_local(start_at) >= _parse_dt_local(end_at):
                    flash('End date/time must be after start date/time.')
                else:
                    if sid:
                        execute(cur,"""UPDATE submission_configs SET submission_type=?,title=?,description=?,start_at=?,end_at=?,allowed_extensions=?,max_size_mb=?,required=?,max_files=?,review_required=?,active=?,sort_order=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND batch_id=?""",(submission_type,title,description,start_at,end_at,exts,max_size,required,max_files,review_required,active,sort_order,sid,batch_id))
                    else:
                        execute(cur,"""INSERT INTO submission_configs(batch_id,submission_type,title,description,start_at,end_at,allowed_extensions,max_size_mb,required,max_files,review_required,active,sort_order) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",(batch_id,submission_type,title,description,start_at,end_at,exts,max_size,required,max_files,review_required,active,sort_order))
                    con.commit(); flash('Submission configuration saved successfully.')
            elif action=='delete':
                sid=request.form.get('id')
                execute(cur,'DELETE FROM submission_configs WHERE id=? AND batch_id=?',(sid,batch_id)); con.commit(); flash('Submission configuration deleted.')
        if pg_pool: release_db_connection(con)
        else: con.close()
        return redirect(url_for('admin_submission_settings'))
    execute(cur,'SELECT * FROM submission_configs WHERE batch_id=? ORDER BY sort_order,id',(batch_id,)); configs=cur.fetchall()
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template('admin_submission_settings.html',batch=batch,configs=configs,read_only=read_only,active_page='submissions')


@app.route('/student/reports', methods=['GET','POST'])
def student_reports():
    if not session.get('student_usn'):
        return redirect(url_for('student_login'))
    usn=session['student_usn']; con=db(); cur=con.cursor(); batch_id=get_active_batch_id(cur)
    if not batch_id:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('No active batch is configured.'); return redirect(url_for('student_login'))
    team=_current_team_for_student(cur,usn,batch_id)
    if not team:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('You are not part of any registered team.'); return redirect(url_for('student_home'))
    team_id=team['id']
    if request.method=='POST':
        config_id=request.form.get('config_id')
        execute(cur,'SELECT * FROM submission_configs WHERE id=? AND batch_id=? AND active=TRUE',(config_id,batch_id)); cfg=cur.fetchone()
        if not cfg:
            flash('Invalid submission type.');
        else:
            now=datetime.now(); state=_submission_window_state(cfg,now)
            if state!='Open':
                flash(f"Submission window is {state.lower()}. Students can submit only between the configured start and end date/time.")
            else:
                file=request.files.get('file')
                if not file or not file.filename:
                    flash('Please select a file.')
                else:
                    filename=secure_filename(file.filename)
                    ext=filename.rsplit('.',1)[1].lower() if '.' in filename else ''
                    allowed={x.strip().lstrip('.') for x in (cfg['allowed_extensions'] or '').split(',') if x.strip()}
                    if allowed and ext not in allowed:
                        flash('File type is not allowed for this submission.')
                    else:
                        data=file.read(); max_bytes=int(cfg['max_size_mb'] or 10)*1024*1024
                        if len(data)>max_bytes:
                            flash(f"File exceeds the configured limit of {cfg['max_size_mb']} MB.")
                        else:
                            execute(cur,'SELECT COALESCE(MAX(version_no),0)+1 AS next_version FROM report_submissions WHERE config_id=? AND team_id=?',(config_id,team_id)); ver=cur.fetchone()['next_version']
                            execute(cur,'UPDATE report_submissions SET is_current=FALSE WHERE config_id=? AND team_id=? AND is_current=TRUE',(config_id,team_id))
                            execute(cur,"""INSERT INTO report_submissions(config_id,batch_id,team_id,student_usn,version_no,filename,content_type,file_size,file_data,status,review_status,submitted_at,is_current) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,TRUE)""",(config_id,batch_id,team_id,usn,ver,filename,file.content_type or 'application/octet-stream',len(data),psycopg2.Binary(data),'Submitted','Pending',now))
                            con.commit(); flash(f"{cfg['title']} submitted successfully (Version {ver}).")
        if pg_pool: release_db_connection(con)
        else: con.close()
        return redirect(url_for('student_reports'))
    configs=_team_submission_summary(cur,team_id,batch_id)
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template('student_reports.html',configs=configs,active_page='submissions')


@app.route('/student/reports/download/<int:submission_id>')
def student_report_download(submission_id):
    if not session.get('student_usn'): return redirect(url_for('student_login'))
    con=db(); cur=con.cursor(); batch_id=get_active_batch_id(cur); team=_current_team_for_student(cur,session['student_usn'],batch_id) if batch_id else None
    if not team:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('Access denied.'); return redirect(url_for('student_reports'))
    execute(cur,'SELECT filename,content_type,file_data FROM report_submissions WHERE id=? AND team_id=? AND batch_id=?',(submission_id,team['id'],batch_id)); row=cur.fetchone()
    if pg_pool: release_db_connection(con)
    else: con.close()
    if not row: flash('Submission not found.'); return redirect(url_for('student_reports'))
    return send_file(io.BytesIO(bytes(row['file_data'])),download_name=row['filename'],as_attachment=True,mimetype=row['content_type'] or 'application/octet-stream')


@app.route('/faculty/reports/<int:submission_id>', methods=['POST'])
def faculty_review_report(submission_id):
    if not session.get('faculty_id'): return redirect(url_for('faculty_login'))
    fid=session['faculty_id']; con=db(); cur=con.cursor(); batch_id=get_active_batch_id(cur)
    execute(cur,"""SELECT rs.id,rs.team_id FROM report_submissions rs JOIN team_faculty tf ON tf.team_id=rs.team_id JOIN teams t ON t.id=rs.team_id WHERE rs.id=? AND tf.faculty_id=? AND t.batch_id=?""",(submission_id,fid,batch_id)); row=cur.fetchone()
    if not row:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('Access denied.'); return redirect(url_for('faculty_dashboard'))
    status=request.form.get('review_status','Reviewed'); remark=request.form.get('faculty_remark','').strip()
    execute(cur,'UPDATE report_submissions SET review_status=?,faculty_remark=?,reviewed_by=?,reviewed_at=CURRENT_TIMESTAMP WHERE id=?',(status,remark,fid,submission_id)); con.commit()
    if pg_pool: release_db_connection(con)
    else: con.close()
    flash('Report review saved successfully.'); return redirect(url_for('faculty_team_details',team_id=row['team_id']))


@app.route('/faculty/reports/download/<int:submission_id>')
def faculty_report_download(submission_id):
    if not session.get('faculty_id'): return redirect(url_for('faculty_login'))
    con=db(); cur=con.cursor(); batch_id=get_active_batch_id(cur); fid=session['faculty_id']
    execute(cur,"""SELECT rs.filename,rs.content_type,rs.file_data FROM report_submissions rs JOIN team_faculty tf ON tf.team_id=rs.team_id JOIN teams t ON t.id=rs.team_id WHERE rs.id=? AND tf.faculty_id=? AND t.batch_id=?""",(submission_id,fid,batch_id)); row=cur.fetchone()
    if pg_pool: release_db_connection(con)
    else: con.close()
    if not row: flash('Access denied.'); return redirect(url_for('faculty_dashboard'))
    return send_file(io.BytesIO(bytes(row['file_data'])),download_name=row['filename'],as_attachment=True,mimetype=row['content_type'] or 'application/octet-stream')


def _admin_report_access():
    """Allow super admins and department admins; department admins are scoped to their own department."""
    if not session.get("admin_logged_in"):
        return False, None
    role = session.get("admin_role")
    if role == "super_admin":
        return True, None
    if role == "admin" and session.get("admin_department"):
        return True, session.get("admin_department")
    return False, None


@app.route("/admin/evaluation-reports")
def admin_evaluation_reports():
    """Evaluation reports for Super Admin, or strictly department-scoped for Department Admin."""
    allowed, dept_scope = _admin_report_access()
    if not allowed:
        flash("Access denied.")
        return redirect(url_for("admin"))

    con = db(); cur = con.cursor()
    try:
        batch = get_admin_view_batch(cur)
        if not batch:
            flash("No active batch is configured.")
            return redirect(url_for("admin"))
        batch_id = batch["id"]
        execute(cur, "SELECT * FROM evaluation_schemes WHERE batch_id=%s ORDER BY id DESC", (batch_id,))
        schemes = cur.fetchall()
        scheme = get_selected_evaluation_scheme(cur, batch_id, request.args.get("scheme_id"))
        filters = {k: request.args.get(k, "").strip() for k in
                   ["department", "section", "team_id", "usn", "phase_id", "presentation_id", "evaluator_id", "status"]}
        if dept_scope:
            filters["department"] = dept_scope
        rows = []
        departments, sections, faculty, phases, presentations = [], [], [], [], []
        if scheme:
            where = ["t.batch_id=%s", "e.scheme_id=%s"]
            params = [batch_id, scheme["id"]]
            if dept_scope:
                # Individual entries are visible only for students belonging to this department.
                # Team-level entries are visible only when the team has a member from this department.
                where.append("((e.student_usn IS NOT NULL AND COALESCE(s.department,tm_student.department,'')=%s) OR (e.student_usn IS NULL AND (COALESCE(t.leader_department,'')=%s OR EXISTS (SELECT 1 FROM team_members tm WHERE tm.team_id=t.id AND tm.department=%s))))")
                params.extend([dept_scope, dept_scope, dept_scope])
            elif filters["department"]:
                where.append("COALESCE(s.department,tm_student.department,t.leader_department,'')=%s"); params.append(filters["department"])
            if filters["section"]:
                if dept_scope:
                    where.append("((e.student_usn IS NOT NULL AND COALESCE(s.section,tm_student.section,'')=%s) OR (e.student_usn IS NULL AND (COALESCE(t.leader_section,'')=%s OR EXISTS (SELECT 1 FROM team_members tm WHERE tm.team_id=t.id AND tm.department=%s AND tm.section=%s))))")
                    params.extend([filters["section"], filters["section"], dept_scope, filters["section"]])
                else:
                    where.append("COALESCE(s.section,tm_student.section,t.leader_section,'')=%s"); params.append(filters["section"])
            if filters["team_id"]:
                where.append("t.id=%s"); params.append(filters["team_id"])
            if filters["usn"]:
                where.append("COALESCE(e.student_usn,t.leader_usn,'') ILIKE %s"); params.append("%"+filters["usn"]+"%")
            if filters["phase_id"]:
                where.append("e.phase_id=%s"); params.append(filters["phase_id"])
            if filters["presentation_id"]:
                where.append("e.presentation_id=%s"); params.append(filters["presentation_id"])
            if filters["evaluator_id"]:
                where.append("e.evaluator_id=%s"); params.append(filters["evaluator_id"])
            if filters["status"]:
                where.append("e.status=%s"); params.append(filters["status"])
            execute(cur, f"""SELECT t.id AS team_id,t.team_name,
                COALESCE(s.name,CASE WHEN e.student_usn IS NULL THEN t.leader_name END) AS student_name,
                COALESCE(e.student_usn,t.leader_usn) AS usn,
                COALESCE(s.department,tm_student.department,t.leader_department) AS department,
                COALESCE(s.section,tm_student.section,t.leader_section) AS section,
                ph.name AS phase,pr.name AS presentation,f.name AS evaluator,e.marks,e.status,
                CASE WHEN e.student_usn IS NULL THEN 'Team' ELSE 'Individual' END AS mark_scope,
                e.remarks,e.id AS entry_id
                FROM evaluation_entries e JOIN teams t ON t.id=e.team_id
                LEFT JOIN students s ON s.usn=e.student_usn
                LEFT JOIN team_members tm_student ON tm_student.usn=e.student_usn AND tm_student.team_id=t.id
                JOIN evaluation_phases ph ON ph.id=e.phase_id
                LEFT JOIN evaluation_presentations pr ON pr.id=e.presentation_id
                LEFT JOIN faculty f ON f.id=e.evaluator_id
                WHERE {' AND '.join(where)}
                ORDER BY department,section,t.team_name,usn,ph.sort_order,pr.sort_order,f.name""", params)
            rows = cur.fetchall()
            if not dept_scope:
                execute(cur, "SELECT DISTINCT COALESCE(department,'') AS department FROM students WHERE COALESCE(department,'')<>'' ORDER BY department")
                departments = [r["department"] for r in cur.fetchall()]
            execute(cur, "SELECT DISTINCT section FROM students WHERE section IS NOT NULL AND section<>''" + (" AND department=%s" if dept_scope else "") + " ORDER BY section", (dept_scope,) if dept_scope else ())
            sections = [r["section"] for r in cur.fetchall()]
            execute(cur, "SELECT id,name FROM faculty ORDER BY name")
            faculty = cur.fetchall()
            execute(cur, "SELECT id,name FROM evaluation_phases WHERE scheme_id=%s ORDER BY sort_order,id", (scheme["id"],))
            phases = cur.fetchall()
            execute(cur, "SELECT p.id,p.name,ph.name AS phase_name FROM evaluation_presentations p JOIN evaluation_phases ph ON ph.id=p.phase_id WHERE ph.scheme_id=%s ORDER BY ph.sort_order,p.sort_order", (scheme["id"],))
            presentations = cur.fetchall()
        return render_template("admin_evaluation_reports.html", batch=batch, schemes=schemes, scheme=scheme,
            rows=rows, departments=departments, sections=sections, faculty=faculty, phases=phases,
            presentations=presentations, filters=filters, is_department_admin=bool(dept_scope),
            active_page="evaluation_reports")
    finally:
        if pg_pool: release_db_connection(con)
        else: con.close()


@app.route("/admin/evaluation-reports/export")
def admin_evaluation_reports_export():
    """Download evaluation detail and summaries using the same role and department scope as the report page."""
    allowed, dept_scope = _admin_report_access()
    if not allowed:
        flash("Access denied.")
        return redirect(url_for("admin"))
    con = db(); cur = con.cursor()
    try:
        batch = get_admin_view_batch(cur)
        if not batch:
            flash("No active batch is configured.")
            return redirect(url_for("admin_evaluation_reports"))
        scheme = get_selected_evaluation_scheme(cur, batch["id"], request.args.get("scheme_id"))
        if not scheme:
            flash("No evaluation scheme is available for this batch.")
            return redirect(url_for("admin_evaluation_reports"))
        where = ["t.batch_id=%s", "e.scheme_id=%s"]
        params = [batch["id"], scheme["id"]]
        if dept_scope:
            where.append("((e.student_usn IS NOT NULL AND COALESCE(s.department,tm_student.department,'')=%s) OR (e.student_usn IS NULL AND (COALESCE(t.leader_department,'')=%s OR EXISTS (SELECT 1 FROM team_members tm WHERE tm.team_id=t.id AND tm.department=%s))))")
            params.extend([dept_scope, dept_scope, dept_scope])
        elif request.args.get("department", "").strip():
            where.append("COALESCE(s.department,tm_student.department,t.leader_department,'')=%s"); params.append(request.args["department"].strip())
        for key, column in [("section", "COALESCE(s.section,tm_student.section,t.leader_section)"), ("team_id", "t.id"), ("phase_id", "e.phase_id"), ("presentation_id", "e.presentation_id"), ("evaluator_id", "e.evaluator_id"), ("status", "e.status")]:
            value = request.args.get(key, "").strip()
            if value:
                where.append(f"{column}=%s"); params.append(value)
        usn = request.args.get("usn", "").strip()
        if usn:
            where.append("COALESCE(e.student_usn,t.leader_usn,'') ILIKE %s"); params.append("%"+usn+"%")
        condition = " AND ".join(where)
        execute(cur, f"""SELECT t.id AS team_id,t.team_name,
            COALESCE(s.name,CASE WHEN e.student_usn IS NULL THEN t.leader_name END) AS student_name,
            COALESCE(e.student_usn,t.leader_usn) AS usn,COALESCE(s.department,tm_student.department,t.leader_department) AS department,
            COALESCE(s.section,tm_student.section,t.leader_section) AS section,ph.name AS phase,pr.name AS presentation,
            f.name AS evaluator,e.marks,e.status,CASE WHEN e.student_usn IS NULL THEN 'Team' ELSE 'Individual' END AS mark_scope,
            e.remarks,e.submitted_at
            FROM evaluation_entries e JOIN teams t ON t.id=e.team_id LEFT JOIN students s ON s.usn=e.student_usn LEFT JOIN team_members tm_student ON tm_student.usn=e.student_usn AND tm_student.team_id=t.id
            JOIN evaluation_phases ph ON ph.id=e.phase_id LEFT JOIN evaluation_presentations pr ON pr.id=e.presentation_id
            LEFT JOIN faculty f ON f.id=e.evaluator_id WHERE {condition}
            ORDER BY department,section,t.team_name,usn,phase,presentation,evaluator""", params)
        detailed = pd.DataFrame([dict(r) for r in cur.fetchall()])
        if detailed.empty:
            detailed = pd.DataFrame(columns=["team_id","team_name","student_name","usn","department","section","phase","presentation","evaluator","marks","status","mark_scope","remarks","submitted_at"])
        team_summary = detailed.groupby(["team_id","team_name","department","section"], dropna=False).agg(entries=("marks","count"), marks_total=("marks","sum")).reset_index() if not detailed.empty else pd.DataFrame(columns=["team_id","team_name","department","section","entries","marks_total"])
        student_rows = detailed[detailed["mark_scope"] == "Individual"] if not detailed.empty else detailed
        student_summary = student_rows.groupby(["usn","student_name","department","section","team_name"], dropna=False).agg(entries=("marks","count"), marks_total=("marks","sum")).reset_index() if not student_rows.empty else pd.DataFrame(columns=["usn","student_name","department","section","team_name","entries","marks_total"])
        branch_summary = detailed.groupby(["department","section"], dropna=False).agg(entries=("marks","count"), marks_total=("marks","sum")).reset_index() if not detailed.empty else pd.DataFrame(columns=["department","section","entries","marks_total"])
        evaluator_summary = detailed.groupby("evaluator", dropna=False).agg(entries=("marks","count"), submitted=("status",lambda x: int((x=="submitted").sum())), marks_total=("marks","sum")).reset_index() if not detailed.empty else pd.DataFrame(columns=["evaluator","entries","submitted","marks_total"])
        phase_summary = detailed.groupby(["phase","presentation"], dropna=False).agg(entries=("marks","count"), submitted=("status",lambda x: int((x=="submitted").sum())), marks_total=("marks","sum")).reset_index() if not detailed.empty else pd.DataFrame(columns=["phase","presentation","entries","submitted","marks_total"])
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            detailed.to_excel(writer, index=False, sheet_name="Detailed Marks")
            student_summary.to_excel(writer, index=False, sheet_name="Student Summary")
            team_summary.to_excel(writer, index=False, sheet_name="Team Summary")
            branch_summary.to_excel(writer, index=False, sheet_name="Branch Section")
            evaluator_summary.to_excel(writer, index=False, sheet_name="Evaluator Summary")
            phase_summary.to_excel(writer, index=False, sheet_name="Phase Presentation")
        output.seek(0)
        scope_name = "department" if dept_scope else "all_departments"
        return send_file(output, download_name=f"evaluation_{scope_name}_{batch['academic_year']}.xlsx", as_attachment=True,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    finally:
        if pg_pool: release_db_connection(con)
        else: con.close()


@app.route('/admin/project-status')
def admin_project_status():
    allowed, dept_scope = _admin_report_access()
    if not allowed: return redirect(url_for('admin'))
    con=db(); cur=con.cursor(); batch=get_admin_view_batch(cur)
    if not batch:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('No batch is selected.'); return redirect(url_for('admin'))
    batch_id=batch['id']
    dept=request.args.get('department','').strip(); section=request.args.get('section','').strip(); faculty_id=request.args.get('faculty_id','').strip(); status_filter=request.args.get('status','').strip()
    where=['t.batch_id=%s']; params=[batch_id]
    if dept_scope:
        # Department admins can see a team if its leader OR any registered
        # team member belongs to their department (important for cross-branch teams).
        dept = dept_scope
        where.append("(t.leader_department=%s OR EXISTS (SELECT 1 FROM team_members tm WHERE tm.team_id=t.id AND tm.department=%s))")
        params.extend([dept_scope, dept_scope])
    elif dept:
        where.append('t.leader_department=%s'); params.append(dept)
    if section: where.append('t.leader_section=%s'); params.append(section)
    if faculty_id: where.append('tf.faculty_id=%s'); params.append(faculty_id)
    execute(cur,f"""SELECT t.id,t.team_name,t.leader_name,t.leader_usn,t.leader_department,t.leader_section,COALESCE(f.name,'Unassigned') AS faculty_name
        FROM teams t LEFT JOIN team_faculty tf ON tf.team_id=t.id LEFT JOIN faculty f ON f.id=tf.faculty_id WHERE {' AND '.join(where)} ORDER BY t.leader_department,t.leader_section,t.team_name""",params)
    teams=cur.fetchall(); rows=[]
    if dept_scope:
        execute(cur,'SELECT id,name FROM faculty WHERE department=%s ORDER BY name',(dept_scope,))
    else:
        execute(cur,'SELECT id,name FROM faculty ORDER BY name')
    faculty=cur.fetchall()
    # Use the central department master so the filter shows all departments
    # even before any Batch 2 teams have been registered.
    departments = DEPARTMENTS
    if dept_scope:
        execute(cur,'SELECT DISTINCT leader_section FROM teams WHERE batch_id=%s AND leader_department=%s AND leader_section IS NOT NULL ORDER BY leader_section',(batch_id,dept_scope))
    else:
        execute(cur,'SELECT DISTINCT leader_section FROM teams WHERE batch_id=%s AND leader_section IS NOT NULL ORDER BY leader_section',(batch_id,))
    sections=[r['leader_section'] for r in cur.fetchall()]
    execute(cur,'SELECT id,title,submission_type,required,review_required FROM submission_configs WHERE batch_id=%s AND active=TRUE ORDER BY sort_order,id',(batch_id,)); configs=cur.fetchall()
    execute(cur,"SELECT COUNT(*) AS c FROM evaluation_schemes WHERE batch_id=%s",(batch_id,)); scheme_exists=cur.fetchone()['c']>0
    required_eval=0
    if scheme_exists:
        execute(cur,"SELECT COUNT(*) AS c FROM evaluation_phases ph JOIN evaluation_schemes es ON es.id=ph.scheme_id WHERE es.batch_id=%s",(batch_id,)); required_eval=cur.fetchone()['c']
    for t in teams:
        tid=t['id']
        execute(cur,"SELECT COUNT(*) AS c FROM weekly_progress WHERE team_id=%s",(tid,)); wp_total=cur.fetchone()['c']
        execute(cur,"SELECT COUNT(*) AS c FROM weekly_progress WHERE team_id=%s AND status IN ('Reviewed','Approved')",(tid,)); wp_reviewed=cur.fetchone()['c']
        execute(cur,"SELECT COUNT(*) AS c FROM weekly_progress WHERE team_id=%s AND status='Pending'",(tid,)); wp_pending=cur.fetchone()['c']
        execute(cur,"SELECT status,faculty_remark,reviewed_by,submitted_at FROM project_details WHERE team_id=%s",(tid,)); syn=cur.fetchone()
        execute(cur,"""SELECT sc.submission_type,sc.required,rs.review_status,rs.status FROM submission_configs sc LEFT JOIN report_submissions rs ON rs.config_id=sc.id AND rs.team_id=%s AND rs.is_current=TRUE WHERE sc.batch_id=%s AND sc.active=TRUE""",(tid,batch_id)); subrows=cur.fetchall()
        submitted=sum(1 for r in subrows if r['status'])
        reviewed=sum(1 for r in subrows if r['review_status'] in ('Reviewed','Approved'))
        pending_review=sum(1 for r in subrows if r['status'] and r['review_status']=='Pending')
        required_reports=sum(1 for r in subrows if r['required'])
        report_items=[dict(r) for r in subrows if r['status']]
        execute(cur,"""SELECT COUNT(*) AS total,COUNT(CASE WHEN e.status='submitted' THEN 1 END) AS submitted FROM evaluation_entries e JOIN evaluation_schemes es ON es.id=e.scheme_id WHERE e.team_id=%s AND es.batch_id=%s""",(tid,batch_id)); ev=cur.fetchone()
        marks_status='Not Started'
        if ev and ev['total']:
            marks_status='Completed' if ev['submitted']==ev['total'] else 'In Progress'
        elif scheme_exists: marks_status='Pending'
        row=dict(t); row.update({
            'synopsis_status': (syn['status'] if syn else 'Not Submitted'),
            'synopsis_review': (syn['status'] if syn and syn['reviewed_by'] else ('Submitted' if syn and syn['submitted_at'] else 'Not Submitted')),
            'weekly_total':wp_total,'weekly_reviewed':wp_reviewed,'weekly_pending':wp_pending,
            'reports_submitted':submitted,'reports_required':required_reports,'reports_reviewed':reviewed,'reports_pending_review':pending_review,'report_items':report_items,
            'marks_status':marks_status,'evaluation_entries':ev['total'] if ev else 0,'evaluation_submitted':ev['submitted'] if ev else 0
        })
        if status_filter:
            matches={
                'Synopsis Pending': row['synopsis_status'] in ('Draft','Not Submitted','Needs Improvement'),
                'Synopsis Submitted': row['synopsis_status'] == 'Submitted',
                'Synopsis Reviewed': row['synopsis_review'] in ('Reviewed','Approved'),
                'Weekly Pending Review': row['weekly_pending'] > 0,
                'Report Pending Review': row['reports_pending_review'] > 0,
                'Marks Pending': row['marks_status'] in ('Pending','In Progress'),
                'Marks Completed': row['marks_status'] == 'Completed',
            }
            if not matches.get(status_filter, True): continue
        rows.append(row)
    if request.args.get('export')=='excel':
        data=[]
        for r in rows:
            data.append({
                'Team':r['team_name'],'Leader':r['leader_name'],'USN':r['leader_usn'],'Branch':r['leader_department'],'Section':r['leader_section'],'Faculty':r['faculty_name'],
                'Synopsis Status':r['synopsis_status'],'Synopsis Review':r['synopsis_review'],'Weekly Submitted':r['weekly_total'],'Weekly Reviewed':r['weekly_reviewed'],'Weekly Pending Review':r['weekly_pending'],
                'Reports Submitted':r['reports_submitted'],'Reports Required':r['reports_required'],'Reports Reviewed':r['reports_reviewed'],'Reports Pending Review':r['reports_pending_review'],
                'Marks Status':r['marks_status'],'Evaluation Entries':r['evaluation_entries'],'Evaluation Submitted':r['evaluation_submitted']
            })
        out=io.BytesIO()
        pd.DataFrame(data).to_excel(out,index=False,engine='openpyxl'); out.seek(0)
        if pg_pool: release_db_connection(con)
        else: con.close()
        return send_file(out,download_name=f'project_status_{batch["academic_year"]}.xlsx',as_attachment=True,mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template('admin_project_status.html',batch=batch,rows=rows,configs=configs,departments=departments,sections=sections,faculty=faculty,filters={'department':dept,'section':section,'faculty_id':faculty_id,'status':status_filter},active_page='project_status')


@app.route('/admin/submission-download/<int:submission_id>')
def admin_submission_download(submission_id):
    allowed, dept_scope = _admin_report_access()
    if not allowed:
        return redirect(url_for('admin'))
    con=db(); cur=con.cursor(); batch=get_admin_view_batch(cur)
    if not batch:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('No batch is selected.'); return redirect(url_for('admin_project_status'))
    if dept_scope:
        execute(cur,"""SELECT rs.filename,rs.content_type,rs.file_data,rs.batch_id
            FROM report_submissions rs JOIN teams t ON t.id=rs.team_id
            WHERE rs.id=? AND rs.batch_id=? AND t.leader_department=?""",(submission_id,batch['id'],dept_scope))
    else:
        execute(cur,"""SELECT rs.filename,rs.content_type,rs.file_data,rs.batch_id FROM report_submissions rs WHERE rs.id=? AND rs.batch_id=?""",(submission_id,batch['id']))
    row=cur.fetchone()
    if pg_pool: release_db_connection(con)
    else: con.close()
    if not row:
        flash('Submission not found for the selected batch.'); return redirect(url_for('admin_project_status'))
    return send_file(io.BytesIO(bytes(row['file_data'])),download_name=row['filename'],as_attachment=True,mimetype=row['content_type'] or 'application/octet-stream')


@app.route('/admin/report-submissions')
def admin_report_submissions():
    # Alias for the monitoring dashboard for easy navigation.
    return redirect(url_for('admin_project_status'))


@app.route("/admin/reports")
def admin_reports():
    """Reports index: super admins see all reports; department admins see their department scope."""
    allowed, dept_scope = _admin_report_access()
    if not allowed:
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()
    try:
        view_batch = get_admin_view_batch(cur)
    finally:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

    if not view_batch:
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    return render_template("admin_reports.html", view_batch=view_batch, active_page="reports", dept_scope=dept_scope)


@app.route("/admin/reports/total-students")
def admin_report_total_students():
    allowed, dept_scope = _admin_report_access()
    if not allowed:
        return redirect(url_for("admin"))
    con = db(); cur = con.cursor()
    try:
        view_batch = get_admin_view_batch(cur)
        batch_id = view_batch["id"] if view_batch else None
        if not batch_id:
            flash("No active batch is configured.")
            return redirect(url_for("admin_reports"))
        if dept_scope:
            execute(cur, """SELECT COUNT(DISTINCT usn) AS total_students FROM (
                SELECT t.leader_usn AS usn FROM teams t LEFT JOIN students s ON s.usn=t.leader_usn
                WHERE t.batch_id=%s AND COALESCE(s.department,t.leader_department)=%s
                UNION SELECT tm.usn FROM team_members tm JOIN teams t ON tm.team_id=t.id
                WHERE t.batch_id=%s AND tm.department=%s
            ) x""", (batch_id, dept_scope, batch_id, dept_scope))
        else:
            execute(cur, """SELECT COUNT(DISTINCT usn) AS total_students FROM (
                SELECT leader_usn AS usn FROM teams WHERE batch_id = %s
                UNION SELECT tm.usn FROM team_members tm JOIN teams t ON tm.team_id = t.id WHERE t.batch_id = %s
            ) x""", (batch_id, batch_id))
        total_students = cur.fetchone()["total_students"]
    finally:
        if pg_pool: release_db_connection(con)
        else: con.close()
    return render_template("admin_report_total_students.html", total_students=total_students,
                           view_batch=view_batch, active_page="reports")


@app.route("/admin/reports/team-size")
def admin_report_team_size():
    allowed, dept_scope = _admin_report_access()
    if not allowed:
        return redirect(url_for("admin"))
    con = db(); cur = con.cursor()
    try:
        view_batch = get_admin_view_batch(cur)
        batch_id = view_batch["id"] if view_batch else None
        if not batch_id:
            flash("No active batch is configured.")
            return redirect(url_for("admin_reports"))
        if dept_scope:
            execute(cur, """SELECT t.id AS team_id, t.team_name, t.leader_name,
                COUNT(tm.id) + 1 AS total_students
                FROM teams t LEFT JOIN team_members tm ON t.id = tm.team_id
                WHERE t.batch_id = %s AND t.leader_department = %s
                GROUP BY t.id, t.team_name, t.leader_name
                ORDER BY total_students DESC, t.team_name""", (batch_id, dept_scope))
        else:
            execute(cur, """SELECT t.id AS team_id, t.team_name, t.leader_name,
                COUNT(tm.id) + 1 AS total_students
                FROM teams t LEFT JOIN team_members tm ON t.id = tm.team_id
                WHERE t.batch_id = %s
                GROUP BY t.id, t.team_name, t.leader_name
                ORDER BY total_students DESC, t.team_name""", (batch_id,))
        team_sizes = cur.fetchall()
    finally:
        if pg_pool: release_db_connection(con)
        else: con.close()
    return render_template("admin_report_team_size.html", team_sizes=team_sizes,
                           view_batch=view_batch, active_page="reports")


@app.route("/admin/reports/student-details")
def admin_report_student_details():
    allowed, dept_scope = _admin_report_access()
    if not allowed:
        return redirect(url_for("admin"))
    con = db(); cur = con.cursor()
    try:
        view_batch = get_admin_view_batch(cur)
        batch_id = view_batch["id"] if view_batch else None
        if not batch_id:
            flash("No active batch is configured.")
            return redirect(url_for("admin_reports"))
        if dept_scope:
            execute(cur, """SELECT t.leader_usn AS usn,
                COALESCE(s.name, t.leader_name) AS name,
                COALESCE(s.department, t.leader_department) AS department,
                COALESCE(s.section, t.leader_section) AS section,
                p.title AS problem_title, t.team_name
                FROM teams t JOIN problems p ON t.problem_id = p.id
                LEFT JOIN students s ON s.usn = t.leader_usn
                WHERE t.batch_id = %s AND COALESCE(s.department,t.leader_department) = %s
                UNION ALL
                SELECT m.usn, m.member_name AS name, m.department, m.section,
                p.title AS problem_title, t.team_name
                FROM team_members m JOIN teams t ON m.team_id = t.id
                JOIN problems p ON t.problem_id = p.id
                WHERE t.batch_id = %s AND m.department = %s
                ORDER BY usn""", (batch_id, dept_scope, batch_id, dept_scope))
        else:
            execute(cur, """SELECT t.leader_usn AS usn,
                COALESCE(s.name, t.leader_name) AS name,
                COALESCE(s.department, t.leader_department) AS department,
                COALESCE(s.section, t.leader_section) AS section,
                p.title AS problem_title, t.team_name
                FROM teams t JOIN problems p ON t.problem_id = p.id
                LEFT JOIN students s ON s.usn = t.leader_usn
                WHERE t.batch_id = %s
                UNION ALL
                SELECT m.usn, m.member_name AS name, m.department, m.section,
                p.title AS problem_title, t.team_name
                FROM team_members m JOIN teams t ON m.team_id = t.id
                JOIN problems p ON t.problem_id = p.id
                WHERE t.batch_id = %s
                ORDER BY usn""", (batch_id, batch_id))
        student_projects = cur.fetchall()
    finally:
        if pg_pool: release_db_connection(con)
        else: con.close()
    return render_template("admin_report_student_details.html", student_projects=student_projects,
                           view_batch=view_batch, active_page="reports")

@app.route("/admin/export/team-size")
def export_team_size():

    allowed, dept_scope = _admin_report_access()
    if not allowed:
        return redirect(url_for("admin"))

    import pandas as pd
    import io
    from flask import send_file

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    if dept_scope:
        execute(cur, """
            SELECT t.team_name, t.leader_name, COUNT(tm.id) + 1 AS total_students
            FROM teams t LEFT JOIN team_members tm ON t.id = tm.team_id
            WHERE t.batch_id = %s AND t.leader_department = %s
            GROUP BY t.id, t.team_name, t.leader_name ORDER BY total_students DESC
        """, (active_batch_id, dept_scope))
    else:
        execute(cur, """
            SELECT t.team_name, t.leader_name, COUNT(tm.id) + 1 AS total_students
            FROM teams t LEFT JOIN team_members tm ON t.id = tm.team_id
            WHERE t.batch_id = %s
            GROUP BY t.id, t.team_name, t.leader_name ORDER BY total_students DESC
        """, (active_batch_id,))

    rows = cur.fetchall()

    data = [{
        "Team Name": r["team_name"],
        "Leader": r["leader_name"],
        "Total Students": r["total_students"]
    } for r in rows]

    df = pd.DataFrame(data)

    output = io.BytesIO()
    df.to_excel(output, index=False)
    output.seek(0)

    return send_file(output, download_name="team_size.xlsx", as_attachment=True)

@app.route("/admin/export/total-students")
def export_total_students():

    allowed, dept_scope = _admin_report_access()
    if not allowed:
        return redirect(url_for("admin"))

    import pandas as pd
    import io
    from flask import send_file

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    if dept_scope:
        execute(cur, """
            SELECT COUNT(DISTINCT usn) AS total_students FROM (
                SELECT t.leader_usn AS usn FROM teams t LEFT JOIN students s ON s.usn=t.leader_usn
                WHERE t.batch_id=%s AND COALESCE(s.department,t.leader_department)=%s
                UNION SELECT tm.usn FROM team_members tm JOIN teams t ON tm.team_id=t.id
                WHERE t.batch_id=%s AND tm.department=%s
            ) x
        """, (active_batch_id, dept_scope, active_batch_id, dept_scope))
    else:
        execute(cur, """
            SELECT COUNT(DISTINCT usn) AS total_students
            FROM (
                SELECT leader_usn AS usn FROM teams WHERE batch_id = %s
                UNION SELECT tm.usn FROM team_members tm JOIN teams t ON tm.team_id = t.id WHERE t.batch_id = %s
            ) x
        """, (active_batch_id, active_batch_id))

    total = cur.fetchone()["total_students"]

    df = pd.DataFrame([{
        "Total Registered Students": total
    }])

    output = io.BytesIO()
    df.to_excel(output, index=False)
    output.seek(0)

    return send_file(output, download_name="total_students.xlsx", as_attachment=True)

@app.route("/admin/export/student-mapping")
def export_student_mapping():

    allowed, dept_scope = _admin_report_access()
    if not allowed:
        return redirect(url_for("admin"))

    import pandas as pd
    import io
    from flask import send_file

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    if dept_scope:
        execute(cur, """
            SELECT t.leader_usn AS usn, COALESCE(s.name,t.leader_name) AS name,
                   COALESCE(s.department,t.leader_department) AS department,
                   COALESCE(s.section,t.leader_section) AS section,
                   p.title AS problem_title, t.team_name
            FROM teams t JOIN problems p ON t.problem_id=p.id
            LEFT JOIN students s ON s.usn=t.leader_usn
            WHERE t.batch_id=%s AND COALESCE(s.department,t.leader_department)=%s
            UNION ALL
            SELECT m.usn,m.member_name AS name,m.department,m.section,p.title AS problem_title,t.team_name
            FROM team_members m JOIN teams t ON m.team_id=t.id JOIN problems p ON t.problem_id=p.id
            WHERE t.batch_id=%s AND m.department=%s
            ORDER BY usn
        """, (active_batch_id, dept_scope, active_batch_id, dept_scope))
    else:
        execute(cur, """
            SELECT t.leader_usn AS usn, COALESCE(s.name,t.leader_name) AS name,
                   COALESCE(s.department,t.leader_department) AS department,
                   COALESCE(s.section,t.leader_section) AS section,
                   p.title AS problem_title, t.team_name
            FROM teams t JOIN problems p ON t.problem_id=p.id
            LEFT JOIN students s ON s.usn=t.leader_usn
            WHERE t.batch_id=%s
            UNION ALL
            SELECT m.usn,m.member_name AS name,m.department,m.section,p.title AS problem_title,t.team_name
            FROM team_members m JOIN teams t ON m.team_id=t.id JOIN problems p ON t.problem_id=p.id
            WHERE t.batch_id=%s
            ORDER BY usn
        """, (active_batch_id, active_batch_id))

    rows = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    data = [{
        "Sl. No.": index,
        "Student Name": r["name"],
        "USN": r["usn"],
        "Department": r["department"],
        "Section": r["section"] or "",
        "Team Name": r["team_name"],
        "Problem Statement Title": r["problem_title"]
    } for index, r in enumerate(rows, start=1)]

    df = pd.DataFrame(data)

    output = io.BytesIO()
    df.to_excel(output, index=False)
    output.seek(0)

    return send_file(output, download_name="project_student_details.xlsx", as_attachment=True)
@app.route("/student/signup", methods=["GET", "POST"])
def student_signup():
    ensure_students_table()
    if request.method == "POST":
        usn = request.form["usn"].strip().upper()
        email = request.form["email"].strip().lower()
        password = request.form["password"]

        if not email.endswith("@rnsit.ac.in"):
            flash("Only RNSIT email IDs are allowed")
            return redirect(request.url)

        password_hash = generate_password_hash(password)

        con = db()
        cur = con.cursor()

        try:
            active_batch_id = get_active_batch_id(cur)
            if not active_batch_id:
                if pg_pool:
                    release_db_connection(con)
                else:
                    con.close()
                flash("No active batch is configured")
                return redirect(request.url)

            execute(
                cur,"INSERT INTO students (usn, email, password_hash, batch_id, must_reset_password) VALUES (?,?,?,?,1)",
                (usn, email, password_hash, active_batch_id)
            )
            con.commit()
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Account created successfully. Please login.")
            return redirect(url_for("student_login"))
        except:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("USN or Email already registered")

    return render_template("student_signup.html")
@app.route("/student/login", methods=["GET", "POST"])
def student_login():
    if request.method == "POST":
        usn = request.form["usn"].strip().upper()
        password = request.form["password"]

        con = None
        try:
            con = db()
            cur = con.cursor()
            active_batch_id = get_active_batch_id(cur)
            if not active_batch_id:
                release_db_connection(con)
                flash("No active batch is configured")
                return redirect(request.url)

            execute(cur, "SELECT * FROM students WHERE usn=? AND batch_id=?", (usn, active_batch_id))
            student = cur.fetchone()
        except Exception:
            logging.exception("Student login database lookup failed for USN=%s", usn)
            if con is not None:
                release_db_connection(con)
            flash("Login is temporarily unavailable due to a database connection issue. Please try again shortly.")
            return redirect(request.url)
        else:
            release_db_connection(con)

        if not student:
            flash("Student not found")
            return redirect(request.url)

        if not check_password_hash(student["password_hash"], password):
            flash("Invalid password")
            return redirect(request.url)

        session["student_usn"] = student["usn"]
        session["student_id"] = student["id"]

        # 🔥 Force reset on first login
        if student["must_reset_password"] == 1:
            return redirect(url_for("student_change_password"))

        return redirect(url_for("student_home"))

    return render_template("student_login.html")
@app.route("/student/logout")
def student_logout():
    session.pop("student_usn", None)
    session.pop("student_email", None)
    flash("Logged out successfully")
    return redirect(url_for("student_login"))

@app.route("/student/home")
def student_home():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    con = db()
    cur = con.cursor()
    # ---------------- ACTIVE BATCH ----------------
    active_batch_id = get_active_batch_id(cur)

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # ---------------- FETCH ACTIVE BATCH PROBLEMS ----------------
    execute(cur,"""
        SELECT id, title, category, domain_theme, max_teams
        FROM problems
        WHERE batch_id=%s
        ORDER BY id
    """, (active_batch_id,))

    problems = cur.fetchall()

    data = []
    for p in problems:
        execute(
           cur,
           "SELECT COUNT(*) FROM teams WHERE problem_id=? AND batch_id=?",
           (p["id"], active_batch_id)
        )
        count = list(cur.fetchone().values())[0]
        data.append((p, count))

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template("student_home.html", problems=data)

def registration_window_status(cur):
    """Return (allowed, message) using the configured registration window in India time."""
    tz = pytz.timezone("Asia/Kolkata")
    now = datetime.now(tz)

    values = {}
    for key in ("registration_open", "registration_start", "registration_deadline"):
        execute(cur, "SELECT value FROM settings WHERE key=%s", (key,))
        row = cur.fetchone()
        values[key] = row["value"] if row and row.get("value") is not None else ""

    if values["registration_open"] != "1":
        return False, "Student registration is currently closed by the administrator."

    start_text = (values["registration_start"] or "").strip()
    if start_text:
        try:
            start = datetime.fromisoformat(start_text)
            if start.tzinfo is None:
                start = tz.localize(start)
            else:
                start = start.astimezone(tz)
            if now < start:
                return False, "Registration has not started yet. Please try again after the scheduled start time."
        except (ValueError, TypeError):
            return False, "The registration start date/time is invalid. Please contact the administrator."

    deadline_text = (values["registration_deadline"] or "").strip()
    if deadline_text:
        try:
            deadline = datetime.fromisoformat(deadline_text)
            if deadline.tzinfo is None:
                deadline = tz.localize(deadline)
            else:
                deadline = deadline.astimezone(tz)
            if now > deadline:
                return False, "Registration closed. The deadline has passed."
        except (ValueError, TypeError):
            return False, "The registration deadline is invalid. Please contact the administrator."

    return True, ""


@app.route("/student/problems")
def student_problems():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    student_usn = session.get("student_usn")

    con = db()
    cur = con.cursor()

    # ---------------- REGISTRATION WINDOW CHECK ----------------
    registration_allowed, registration_message = registration_window_status(cur)
    registration_closed = not registration_allowed

    # ---------------- ACTIVE BATCH ----------------
    active_batch_id = get_active_batch_id(cur)

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # ---------------- CHECK IF STUDENT ALREADY IN ANY TEAM ----------------
    already_in_team = False

    execute(cur,"SELECT COUNT(*) AS cnt FROM teams WHERE leader_usn=? AND batch_id=?", (student_usn, active_batch_id))
    if cur.fetchone()["cnt"] > 0:
        already_in_team = True
    else:
        execute(cur,"""
            SELECT COUNT(*) AS cnt
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            WHERE m.usn=? AND t.batch_id=?
        """, (student_usn, active_batch_id))
        if cur.fetchone()["cnt"] > 0:
            already_in_team = True

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))
   
    # ---------------- FETCH PROBLEMS (WITH LOCK STATUS) ----------------


    execute(cur,"""
         SELECT id, year, title, category, domain_theme, max_teams,
               problem_description, problem_details, expected_outcome,
               COALESCE(is_locked,0) AS is_locked
         FROM problems
         WHERE batch_id=%s
         ORDER BY year DESC
    """, (active_batch_id,))

    probs = cur.fetchall()

    # ---------------- BUILD DATA ----------------
    data = []
    for p in probs:
        execute(
            cur,
            "SELECT COUNT(*) AS cnt FROM teams WHERE problem_id=? AND batch_id=?",
            (p["id"], active_batch_id)
        )
        registered_count = cur.fetchone()["cnt"]
        data.append((p, registered_count))

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "student_problems.html",
        data=data,
        registration_closed=registration_closed,
        already_in_team=already_in_team
    )

@app.route("/student/my-registration")
def student_my_registration():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    usn = session["student_usn"]

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # 1️⃣ Check if student is TEAM LEADER
    execute(cur,"""
        SELECT
            t.team_name,
            t.leader_usn,
            p.title AS problem_title
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        WHERE t.leader_usn = ?
          AND t.batch_id = ?
    """, (usn, active_batch_id))
    row = cur.fetchone()

    # 2️⃣ If not leader, check TEAM MEMBERS
    if not row:
        execute(cur,"""
            SELECT
                t.team_name,
                t.leader_usn,
                p.title AS problem_title
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            JOIN problems p ON t.problem_id = p.id
            WHERE m.usn = ?
              AND t.batch_id = ?
        """, (usn, active_batch_id))
        row = cur.fetchone()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "student_my_registration.html",
        registration=row
    )
@app.route("/__fix_project_references")
def fix_project_references():
    con = db()
    cur = con.cursor()

    cur.execute("""
        ALTER TABLE project_details
        ADD COLUMN IF NOT EXISTS project_references TEXT
    """)

    con.commit()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return "project_references column added successfully ✅"
@app.route("/student/my-project")
def student_my_project():

    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    usn = session["student_usn"]

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # ---------------- 1) CHECK IF LEADER ----------------
    execute(cur, """
        SELECT t.*, p.title AS problem_title, p.year AS problem_year
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        WHERE t.leader_usn = %s
          AND t.batch_id = %s
    """, (usn, active_batch_id))
    team = cur.fetchone()

    # ---------------- 2) CHECK IF MEMBER ----------------
    if not team:
        execute(cur, """
            SELECT t.*, p.title AS problem_title, p.year AS problem_year
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            JOIN problems p ON t.problem_id = p.id
            WHERE m.usn = %s
              AND t.batch_id = %s
        """, (usn, active_batch_id))
        team = cur.fetchone()

    # ---------------- 3) NO TEAM ----------------
    if not team:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("You are not registered under any project yet.")
        return redirect(url_for("student_home"))

    team_id = team["id"]

    # ---------------- 4) PROJECT DETAILS ----------------
    execute(cur, """
        SELECT abstract, objectives, tech_stack, methodology,
               modules, expected_output, project_references
        FROM project_details
        WHERE team_id = %s
    """, (team_id,))
    pd = cur.fetchone()

    # ---------------- 5) TEAM MEMBERS ----------------
    execute(cur, """
        SELECT member_name, usn, email, phone, department, section
        FROM team_members
        WHERE team_id = %s
        ORDER BY id
    """, (team_id,))
    members = cur.fetchall()

    # ---------------- 6) FACULTY (FIXED - ALWAYS LATEST) ----------------
    execute(cur, """
        SELECT f.name, f.email, f.department
        FROM team_faculty tf
        JOIN faculty f ON tf.faculty_id = f.id
        WHERE tf.team_id = %s
        LIMIT 1
    """, (team_id,))
    faculty_row = cur.fetchone()

    # ---------------- 7) PROGRESS COUNT ----------------
    execute(cur, """
        SELECT COUNT(*) FROM weekly_progress WHERE team_id = %s
    """, (team_id,))
    progress_count = list(cur.fetchone().values())[0]

    # ---------------- CLOSE DB ----------------
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    # ---------------- RENDER ----------------
    return render_template(
        "student_my_project.html",
        team=team,
        faculty=faculty_row,
        progress_count=progress_count,
        project_details=pd,
        members=members
    )

@app.route("/student/project-details", methods=["GET", "POST"])
def student_project_details():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    usn = session["student_usn"]

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # Get team_id (leader or member)
    execute(cur,"SELECT id FROM teams WHERE leader_usn=? AND batch_id=?", (usn, active_batch_id))
    team = cur.fetchone()

    if not team:
        execute(cur,"""
            SELECT t.id
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            WHERE m.usn=?
              AND t.batch_id=?
        """, (usn, active_batch_id))
        team = cur.fetchone()

    if not team:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("You are not part of any registered team.")
        return redirect(url_for("student_home"))

    team_id = team["id"]

    # Fetch existing details
    execute(cur,"SELECT * FROM project_details WHERE team_id=?", (team_id,))
    details = cur.fetchone()

    if request.method == "POST":
        abstract = request.form.get("abstract", "").strip()
        objectives = request.form.get("objectives", "").strip()
        tech_stack = request.form.get("tech_stack", "").strip()
        methodology = request.form.get("methodology", "").strip()
        modules = request.form.get("modules", "").strip()
        expected_output = request.form.get("expected_output", "").strip()
        project_references = request.form.get("project_references", "").strip()

        if details and details.get('status') in ('Reviewed','Approved'):
            if pg_pool: release_db_connection(con)
            else: con.close()
            flash('Synopsis has already been reviewed and cannot be edited.')
            return redirect(url_for('student_project_details'))
        if details:
            execute(cur,"""
                UPDATE project_details
                SET abstract=?, objectives=?, tech_stack=?, methodology=?, modules=?, expected_output=?, project_references=?, status='Submitted', submitted_at=CURRENT_TIMESTAMP, faculty_remark=NULL, reviewed_by=NULL, reviewed_at=NULL
                WHERE team_id=?
            """, (abstract, objectives, tech_stack, methodology, modules, expected_output, project_references, team_id))
        else:
            execute(cur,"""
                INSERT INTO project_details(team_id, abstract, objectives, tech_stack, methodology, modules, expected_output, project_references, status, submitted_at)
                VALUES (?,?,?,?,?,?,?,?,'Submitted',CURRENT_TIMESTAMP)
            """, (team_id, abstract, objectives, tech_stack, methodology, modules, expected_output, project_references))

        con.commit()
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Project details saved successfully ✅")
        return redirect(url_for("student_project_details"))

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()
    return render_template("student_project_details.html", details=details)
from flask import send_file
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib import colors
import io


from flask import send_file
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.units import inch
import os
from datetime import datetime

@app.route("/student/synopsis-pdf")
def student_synopsis_pdf():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    usn = session["student_usn"]

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # -------- Get team (leader/member) --------
    execute(cur,"""
        SELECT t.*, 
               p.title AS problem_title,
               p.year AS problem_year,
               p.category AS problem_category,
               p.domain_theme AS domain_theme
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        WHERE t.leader_usn=?
      AND t.batch_id=?
    """, (usn, active_batch_id))
    team = cur.fetchone()

    if not team:
        execute(cur,"""
            SELECT t.*, 
                   p.title AS problem_title,
                   p.year AS problem_year,
                   p.category AS problem_category,
                   p.domain_theme AS domain_theme
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            JOIN problems p ON t.problem_id = p.id
            WHERE m.usn=?
              AND t.batch_id=?
        """, (usn, active_batch_id))
        team = cur.fetchone()

    if not team:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("You are not registered under any project yet.")
        return redirect(url_for("student_home"))

    team_id = team["id"]

    # -------- Members --------
    execute(cur,"""
        SELECT member_name, usn, email, phone, department, section
        FROM team_members
        WHERE team_id=?
        ORDER BY id
    """, (team_id,))
    members = cur.fetchall()

    # -------- Faculty --------
    execute(cur,"""
        SELECT f.name, f.email, f.department
        FROM team_faculty tf
        JOIN faculty f ON tf.faculty_id = f.id
        WHERE tf.team_id=?
    """, (team_id,))
    faculty = cur.fetchone()

    # -------- Project Details --------
    execute(cur,"""
        SELECT abstract, objectives, tech_stack, methodology, modules, dataset_or_inputs, expected_output, project_references
        FROM project_details
        WHERE team_id=?
    """, (team_id,))
    pd = cur.fetchone()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    # -------- Safe getters (sqlite3.Row doesn't support .get) --------
    def safe(row, key, default="-"):
        try:
            val = row[key]
            if val is None or str(val).strip() == "":
                return default
            return str(val)
        except:
            return default

    # -------- PDF Output Path --------
    out_path = f"/tmp/Synopsis_{team_id}.pdf"

    # -------- Styles --------
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        "TitleStyle",
        parent=styles["Title"],
        fontSize=16,
        leading=20,
        alignment=1,
        spaceAfter=10
    )

    subtitle_style = ParagraphStyle(
        "SubtitleStyle",
        parent=styles["Normal"],
        fontSize=11,
        leading=14,
        alignment=1,
        textColor=colors.grey,
        spaceAfter=12
    )

    h_style = ParagraphStyle(
        "HeadingStyle",
        parent=styles["Heading2"],
        fontSize=12,
        spaceBefore=10,
        spaceAfter=6
    )

    normal_style = ParagraphStyle(
        "NormalWrap",
        parent=styles["Normal"],
        fontSize=10.5,
        leading=14
    )

    small_style = ParagraphStyle(
        "Small",
        parent=styles["Normal"],
        fontSize=9.5,
        leading=12,
        textColor=colors.grey
    )

    # -------- Document --------
    doc = SimpleDocTemplate(
        out_path,
        pagesize=A4,
        leftMargin=36,
        rightMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    story = []

    # ✅ College Header
    story.append(Paragraph("RNS Institute of Technology, Bengaluru", title_style))
    story.append(Paragraph("Department of Computer Science & Engineering", subtitle_style))

    story.append(Paragraph("<b>PROJECT SYNOPSIS</b>", ParagraphStyle(
        "SynTitle",
        parent=styles["Heading1"],
        alignment=1,
        fontSize=14,
        spaceAfter=12
    )))

    # -------- Project Summary Table (wrap title) --------
    project_table_data = [
        ["Team Name", safe(team, "team_name")],
        ["Problem Title", Paragraph(safe(team, "problem_title"), normal_style)],
        ["Year", safe(team, "problem_year")],
        ["Category", safe(team, "problem_category")],
        ["Domain/Theme", safe(team, "domain_theme", "NA")],
    ]

    project_table = Table(project_table_data, colWidths=[120, 360])
    project_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke),
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))

    story.append(project_table)
    story.append(Spacer(1, 12))

    # -------- Team Leader Block --------
    story.append(Paragraph("Team Leader", h_style))
    leader_line = f"""
    <b>{safe(team,'leader_name')}</b> ({safe(team,'leader_usn')})<br/>
    Email: {safe(team,'leader_email')} &nbsp;&nbsp; | &nbsp;&nbsp; Phone: {safe(team,'leader_phone')}<br/>
    Dept: {safe(team,'leader_department')} &nbsp;&nbsp; | &nbsp;&nbsp; Section: {safe(team,'leader_section')}
    """
    story.append(Paragraph(leader_line, normal_style))
    story.append(Spacer(1, 10))

    # -------- Members Table --------
    story.append(Paragraph("Team Members", h_style))

    members_table_data = [["Name", "USN", "Email", "Phone", "Dept", "Section"]]

    # Add leader as first row
    members_table_data.append([
        f"{safe(team,'leader_name')} (Leader)",
        safe(team, "leader_usn"),
        safe(team, "leader_email"),
        safe(team, "leader_phone"),
        safe(team, "leader_department"),
        safe(team, "leader_section"),
    ])

    for m in members:
        members_table_data.append([
            safe(m, "member_name"),
            safe(m, "usn"),
            safe(m, "email"),
            safe(m, "phone"),
            safe(m, "department"),
            safe(m, "section"),
        ])

    members_table = Table(members_table_data, colWidths=[90, 75, 130, 85, 55, 45])
    members_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.black),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 9.5),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("PADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(members_table)
    story.append(Spacer(1, 12))

    # -------- Faculty --------
    story.append(Paragraph("Faculty Guide", h_style))
    if faculty:
        story.append(Paragraph(
            f"<b>{safe(faculty,'name')}</b> ({safe(faculty,'department')})<br/>Email: {safe(faculty,'email')}",
            normal_style
        ))
    else:
        story.append(Paragraph("Not assigned yet.", normal_style))

    story.append(Spacer(1, 12))

    # -------- Project Details Sections --------
    def add_section(title, text):
        story.append(Paragraph(title, h_style))
        story.append(Paragraph(text if text.strip() else "Not submitted yet.", normal_style))
        story.append(Spacer(1, 8))

    abstract = safe(pd, "abstract", "")
    objectives = safe(pd, "objectives", "")
    tech_stack = safe(pd, "tech_stack", "")
    methodology = safe(pd, "methodology", "")
    modules = safe(pd, "modules", "")
    #dataset = safe(pd, "dataset_or_inputs", "")
    expected_output = safe(pd, "expected_output", "")
    project_references = safe(pd, "project_references", "")

    add_section("Abstract", abstract)
    add_section("Objectives", objectives)
    add_section("Tech Stack (Software + Hardware)", tech_stack)
    add_section("Methodology / Approach", methodology)
    add_section("Modules / Work Breakdown", modules)
    #add_section("Dataset / Inputs", dataset)
    add_section("Expected Output", expected_output)
    add_section("References", project_references)

    # Footer timestamp
    story.append(Spacer(1, 10))
    story.append(Paragraph(
        f"Generated on: {datetime.now().strftime('%d-%m-%Y %I:%M %p')}",
        small_style
    ))

    doc.build(story)

    return send_file(out_path, as_attachment=True)


from datetime import datetime, timedelta, timezone

@app.route("/student/weekly-progress", methods=["GET", "POST"])
def student_weekly_progress():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    usn = session["student_usn"]

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # ---------------- FIND TEAM ID (leader or member) ----------------
    execute(cur,"SELECT id FROM teams WHERE leader_usn=? AND batch_id=?", (usn, active_batch_id))
    team = cur.fetchone()

    if not team:
        execute(cur,"""
            SELECT t.id
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            WHERE m.usn=?
              AND t.batch_id=?
        """, (usn, active_batch_id))
        team = cur.fetchone()

    if not team:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("You are not part of any registered team.")
        return redirect(url_for("student_home"))

    team_id = team["id"]

    # ---------------- IST TIMEZONE ----------------
    IST = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.now(IST)

    # ---------------- GET PROJECT START DATE FROM DB ----------------
    execute(cur,"SELECT value FROM settings WHERE key='project_start_date'")
    row = cur.fetchone()

    if row and row["value"]:
        try:
            # expected format: YYYY-MM-DD
            start_date = datetime.strptime(row["value"], "%Y-%m-%d")
            PROJECT_START_DATE = IST.localize(datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0))
        except:
            # fallback if format wrong
            PROJECT_START_DATE = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        # fallback if admin didn't set
        PROJECT_START_DATE = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)

    # ---------------- AUTO WEEK CALCULATION (Week 1..16) ----------------
    days_since_start = (now_ist.date() - PROJECT_START_DATE.date()).days
    auto_week_no = (days_since_start // 7) + 1

    if auto_week_no < 1:
        auto_week_no = 1

    TOTAL_WEEKS = 16
    if auto_week_no > TOTAL_WEEKS:
        auto_week_no = TOTAL_WEEKS

    # ---------------- CURRENT WEEK DEADLINE (Saturday 11:59 PM IST) ----------------
    # Each week starts from PROJECT_START_DATE + (week_no-1)*7 days
    current_week_start = PROJECT_START_DATE + timedelta(days=(auto_week_no - 1) * 7)

    # Saturday = week_start + 5 days
    deadline_dt = (current_week_start + timedelta(days=5)).replace(
        hour=23, minute=59, second=0, microsecond=0
    )

    # ---------------- FILTERS ----------------
    show = request.args.get("show", "all")  # all / late / reviewed / pending

    # ---------------- POST: SUBMIT WEEKLY PROGRESS ----------------
    if request.method == "POST":
        progress = request.form.get("progress", "").strip()

        if not progress:
            flash("Progress cannot be empty.")
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            return redirect(request.url)

        # Prevent duplicate submission for same week
        execute(cur,"""
            SELECT COUNT(*) AS cnt
            FROM weekly_progress
            WHERE team_id=? AND week_no=?
        """, (team_id, auto_week_no))
        if cur.fetchone()["cnt"] > 0:
            flash(f"Week {auto_week_no} progress already submitted.")
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            return redirect(url_for("student_weekly_progress"))

        execute(cur,"""
            INSERT INTO weekly_progress(team_id, week_no, progress, submitted_at, status)
            VALUES (?,?,?,?,?)
        """, (team_id, auto_week_no, progress, now_ist.strftime("%Y-%m-%d %H:%M:%S"), "Pending"))

        con.commit()
        flash(f"Weekly progress submitted for Week {auto_week_no} ✅")
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        return redirect(url_for("student_weekly_progress"))

    # ---------------- FETCH ALL PROGRESS ----------------
    execute(cur,"""
        SELECT *
        FROM weekly_progress
        WHERE team_id=?
        ORDER BY week_no DESC
    """, (team_id,))
    rows = cur.fetchall()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    progress_list = []

    for r in rows:
        submitted_raw = r["submitted_at"]
        submitted_dt = None

        # parse datetime safely
        try:
            submitted_dt = datetime.strptime(submitted_raw, "%Y-%m-%d %H:%M:%S")
            submitted_dt = IST.localize(submitted_dt)
        except:
            submitted_dt = None

        submitted_at_ist = submitted_raw
        if submitted_dt:
            submitted_at_ist = submitted_dt.strftime("%d-%m-%Y %I:%M %p (IST)")

        # deadline for that specific week
        week_start = PROJECT_START_DATE + timedelta(days=(r["week_no"] - 1) * 7)
        week_deadline = (week_start + timedelta(days=5)).replace(
            hour=23, minute=59, second=0, microsecond=0
        )
        deadline_at = week_deadline.strftime("%d-%m-%Y %I:%M %p (IST)")

        is_late = False
        if submitted_dt:
            is_late = submitted_dt > week_deadline

        progress_list.append({
            "id": r["id"],
            "week_no": r["week_no"],
            "progress": r["progress"],
            "submitted_at_ist": submitted_at_ist,
            "deadline_at": deadline_at,
            "is_late": is_late,
            "faculty_remark": r["faculty_remark"],
            "status": r["status"]
        })

    # ---------------- APPLY FILTERS ----------------
    if show == "late":
        progress_list = [p for p in progress_list if p["is_late"]]
    elif show == "reviewed":
        progress_list = [p for p in progress_list if p["status"] in ["Reviewed", "Approved"]]
    elif show == "pending":
        progress_list = [p for p in progress_list if p["status"] == "Pending"]

    return render_template(
        "student_weekly_progress.html",
        progress_list=progress_list,
        auto_week_no=auto_week_no,
        deadline_dt=deadline_dt.strftime("%d-%m-%Y %I:%M %p (IST)"),
        show=show
    )


@app.route("/student/weekly-progress/edit/<int:progress_id>", methods=["GET", "POST"])
def student_edit_weekly_progress(progress_id):
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    usn = session["student_usn"]

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # Find student's team_id (leader OR member)
    execute(cur,"SELECT id FROM teams WHERE leader_usn=? AND batch_id=?", (usn, active_batch_id))
    team = cur.fetchone()

    if not team:
        execute(cur,"""
            SELECT t.id
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            WHERE m.usn=?
              AND t.batch_id=?
        """, (usn, active_batch_id))
        team = cur.fetchone()

    if not team:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("You are not part of any registered team.")
        return redirect(url_for("student_home"))

    team_id = team["id"]

    # Fetch progress entry
    execute(cur,"""
        SELECT * FROM weekly_progress
        WHERE id=? AND team_id=?
    """, (progress_id, team_id))
    progress_row = cur.fetchone()

    if not progress_row:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Progress record not found.")
        return redirect(url_for("student_weekly_progress"))

    # Only allow edit if Pending
    if progress_row["status"] != "Pending":
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("You cannot edit this progress after faculty review.")
        return redirect(url_for("student_weekly_progress"))

    # POST update
    if request.method == "POST":
        new_progress = request.form.get("progress", "").strip()

        if not new_progress:
            flash("Progress cannot be empty.")
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            return redirect(request.url)

        execute(cur,"""
            UPDATE weekly_progress
            SET progress=?, submitted_at=CURRENT_TIMESTAMP
            WHERE id=? AND team_id=?
        """, (new_progress, progress_id, team_id))

        con.commit()
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("Weekly progress updated successfully ✅")
        return redirect(url_for("student_weekly_progress"))

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()
    return render_template("student_edit_weekly_progress.html", p=progress_row)


@app.route("/faculty/login", methods=["GET", "POST"])
def faculty_login():

    if request.method == "POST":

        email = request.form["email"].strip().lower()
        password = request.form["password"]

        con = db()
        cur = con.cursor()

        # ✅ PostgreSQL fix (%s instead of ?)
        active_batch_id = get_active_batch_id(cur)
        if not active_batch_id:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("No active batch is configured.")
            return redirect(request.url)

        execute(cur,"""
            SELECT f.*
            FROM faculty f
            JOIN faculty_batches fb ON fb.faculty_id=f.id
            WHERE f.email=%s AND fb.batch_id=%s
        """, (email, active_batch_id))
        faculty = cur.fetchone()

        # Faculty login authenticates only faculty accounts. Admin credentials are
        # authenticated separately through the admin login route; a person who
        # holds both roles must have a faculty record linked to this batch.

        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        # ❌ NOT FOUND
        if not faculty:
            flash("Faculty not found ❌")
            return redirect(request.url)

        # 🚨 CRITICAL FIX (THIS WAS MISSING)
        if not faculty.get("password_hash"):
            flash("Password not set. Contact admin ❌")
            return redirect(request.url)

        # ❌ WRONG PASSWORD
        if not check_password_hash(faculty["password_hash"], password):
            flash("Invalid password ❌")
            return redirect(request.url)

        # ✅ LOGIN SUCCESS
        session["faculty_id"] = faculty["id"]
        session["faculty_name"] = faculty["name"]
        session["faculty_department"] = faculty.get("department")

        # 🔐 FORCE PASSWORD RESET
        if faculty.get("must_reset_password", 0) == 1:
            return redirect(url_for("faculty_change_password"))

        return redirect(url_for("faculty_dashboard"))

    return render_template("faculty_login.html")
@app.route("/faculty/change-password", methods=["GET", "POST"])
def faculty_change_password():
    if not session.get("faculty_id"):
        return redirect(url_for("faculty_login"))

    faculty_id = session["faculty_id"]

    if request.method == "POST":
        current_password = request.form.get("current_password", "").strip()
        new_password = request.form.get("new_password", "").strip()
        confirm_password = request.form.get("confirm_password", "").strip()

        if not new_password or len(new_password) < 6:
            flash("New password must be at least 6 characters.")
            return redirect(request.url)

        if new_password != confirm_password:
            flash("New password and confirm password do not match.")
            return redirect(request.url)

        con = db()
        cur = con.cursor()

        execute(cur,"SELECT * FROM faculty WHERE id=?", (faculty_id,))
        faculty = cur.fetchone()

        if not faculty:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Faculty not found.")
            return redirect(url_for("faculty_login"))

        if not check_password_hash(faculty["password_hash"], current_password):
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Current password is incorrect.")
            return redirect(request.url)

        new_hash = generate_password_hash(new_password)

        execute(cur,"""
            UPDATE faculty
            SET password_hash=?, must_reset_password=0, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
        """, (new_hash, faculty_id))

        con.commit()
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("Password updated successfully ✅")
        return redirect(url_for("faculty_dashboard"))

    return render_template("faculty_change_password.html")

def get_faculty_team_count(cur, faculty_id):

    active_batch_id = get_active_batch_id(cur)

    if not active_batch_id:
        return 0

    execute(cur,"""
        SELECT COUNT(*)
        FROM team_faculty tf
        JOIN teams t ON tf.team_id = t.id
        WHERE tf.faculty_id = ?
          AND t.batch_id = ?
    """, (faculty_id, active_batch_id))

    return list(cur.fetchone().values())[0]
@app.route("/faculty/dashboard")
def faculty_dashboard():
    if not session.get("faculty_id"):
        return redirect(url_for("faculty_login"))

    faculty_id = session["faculty_id"]

    search = request.args.get("search", "").strip().lower()
    status_filter = request.args.get("status", "").strip()

    con = db()
    cur = con.cursor()

    # ---------------- ACTIVE BATCH ----------------
    active_batch_id = get_active_batch_id(cur)

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("No active batch is configured.")
        return redirect(url_for("faculty_login"))

    # ---------------- ASSIGNED TEAMS ----------------
    execute(cur,"""
        SELECT
            t.id AS team_id,
            t.team_name,
            t.leader_name,
            t.leader_usn,
            p.title AS problem_title,
            p.year AS problem_year
        FROM team_faculty tf
        JOIN teams t ON tf.team_id = t.id
        JOIN problems p ON t.problem_id = p.id
        WHERE tf.faculty_id = ?
          AND t.batch_id = ?
        ORDER BY p.title
    """, (faculty_id, active_batch_id))
    assigned_teams = cur.fetchall()

    # Pending review count
    execute(cur,"""
        SELECT COUNT(*)
        FROM weekly_progress wp
        JOIN team_faculty tf ON wp.team_id = tf.team_id
        JOIN teams t ON tf.team_id = t.id
        WHERE tf.faculty_id=?
          AND t.batch_id=?
          AND wp.status='Pending'
    """, (faculty_id, active_batch_id))
    pending_count = list(cur.fetchone().values())[0]

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    # Apply search/filter in python (simple)
    filtered = []
    for t in assigned_teams:
        text = f"{t['team_name']} {t['leader_usn']} {t['problem_title']}".lower()
        if search and search not in text:
            continue
        filtered.append(t)

    return render_template(
        "faculty_dashboard.html",
        assigned_teams=filtered,
        pending_count=pending_count,
        search=search,
        status_filter=status_filter
    )


@app.route("/faculty/team/<int:team_id>")
def faculty_team_details(team_id):
    if not session.get("faculty_id"):
        return redirect(url_for("faculty_login"))

    faculty_id = session["faculty_id"]

    con = db()
    cur = con.cursor()
    # ---------------- ACTIVE BATCH ----------------
    active_batch_id = get_active_batch_id(cur)

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("No active batch is configured.")
        return redirect(url_for("faculty_login"))
    # 🔐 Security check: faculty can only access assigned team
    execute(cur,"""
        SELECT COUNT(*)
        FROM team_faculty tf
        JOIN teams t ON tf.team_id = t.id
        WHERE tf.team_id=?
          AND tf.faculty_id=?
          AND t.batch_id=?
    """, (team_id, faculty_id, active_batch_id))

    if list(cur.fetchone().values())[0] == 0:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Access denied")
        return redirect(url_for("faculty_dashboard"))

    # ---------------- TEAM + PROBLEM INFO ----------------
    execute(cur,"""
        SELECT
            t.id,
            t.team_name,
            t.leader_name,
            t.leader_usn,
            t.leader_email,
            t.leader_phone,
            t.leader_department,
            t.leader_section,
            p.title AS problem_title,
            p.year AS problem_year,
            p.problem_description,
            p.problem_details,
            p.expected_outcome
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        WHERE t.id=?
          AND t.batch_id=?
    """, (team_id,active_batch_id))
    team = cur.fetchone()

    # ---------------- TEAM MEMBERS ----------------
    execute(cur,"""
        SELECT member_name, usn, email, phone, department, section
        FROM team_members
        WHERE team_id=?
        ORDER BY id
    """, (team_id,))
    members = cur.fetchall()

    # ---------------- PROJECT DETAILS ----------------
    execute(cur,"""
        SELECT abstract, objectives, tech_stack, methodology, modules,
               dataset_or_inputs, expected_output, project_references
        FROM project_details
        WHERE team_id=?
    """, (team_id,))
    project_details = cur.fetchone()

    # ---------------- WEEKLY PROGRESS ----------------
    execute(cur,"""
        SELECT *
        FROM weekly_progress
        WHERE team_id=?
        ORDER BY week_no DESC
    """, (team_id,))
    progress_list = cur.fetchall()

    execute(cur,"""
        SELECT sc.id,sc.title,sc.submission_type,rs.id AS submission_id,rs.filename,rs.review_status,rs.faculty_remark,rs.submitted_at
        FROM submission_configs sc LEFT JOIN report_submissions rs ON rs.config_id=sc.id AND rs.team_id=? AND rs.is_current=TRUE
        WHERE sc.batch_id=? AND sc.active=TRUE ORDER BY sc.sort_order,sc.id
    """,(team_id,active_batch_id))
    report_submissions=cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "faculty_team_details.html",
        team=team,
        members=members,
        project_details=project_details,
        progress_list=progress_list,
        report_submissions=report_submissions
    )


@app.route("/faculty/logout")
def faculty_logout():
    session.pop("faculty_id", None)
    session.pop("faculty_name", None)
    flash("Logged out successfully")
    return redirect(url_for("faculty_login"))

@app.route("/admin/assign-faculty", methods=["GET", "POST"])
def admin_assign_faculty():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    # ---------------- ACTIVE BATCH ----------------
    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    if request.method == "POST" and is_admin_batch_read_only(view_batch):
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Historical batch is read-only. Select the active batch to make changes.")
        return redirect(url_for("admin_assign_faculty"))

    # ---------------- FETCH SELECTED BATCH TEAMS ----------------
    execute(cur,"""
        SELECT id, team_name, leader_usn
        FROM teams
        WHERE batch_id=?
        ORDER BY team_name
    """, (active_batch_id,))

    teams = cur.fetchall()

    # Fetch faculty
    execute(cur,"""
        SELECT f.id, f.name, f.department
        FROM faculty f
        JOIN faculty_batches fb ON fb.faculty_id=f.id
        WHERE fb.batch_id=?
        ORDER BY f.name
    """, (active_batch_id,))
    faculty = cur.fetchall()

    if request.method == "POST":

        team_id = request.form["team_id"]
        faculty_id = request.form["faculty_id"]

        # ---------------- VERIFY ACTIVE BATCH TEAM ----------------
        execute(cur,"""
            SELECT id
            FROM teams
            WHERE id=?
              AND batch_id=?
        """, (team_id, active_batch_id))

        active_team = cur.fetchone()

        if not active_team:
            flash("Invalid team or team does not belong to the active batch.")
        else:

            # ---------------- ASSIGN FACULTY ----------------
            execute(cur,"""
                INSERT INTO team_faculty(team_id, faculty_id)
                VALUES (?, ?)
                ON CONFLICT(team_id)
                DO UPDATE SET faculty_id=excluded.faculty_id
            """, (team_id, faculty_id))

            con.commit()

            flash("Faculty assigned successfully")

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_assign_faculty.html",
        teams=teams,
        faculty=faculty
    )

@app.route("/admin/faculty/template")
def admin_faculty_template():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    df = pd.DataFrame(columns=["Name", "Email", "Department"])
    file_name = "faculty_bulk_upload_template.xlsx"
    df.to_excel(file_name, index=False)

    return send_file(file_name, as_attachment=True)

import random
import string



def generate_random_password(length=8):
    chars = string.ascii_letters + string.digits + "@#"
    return "".join(random.choice(chars) for _ in range(length))


@app.route("/admin/faculty-management", methods=["GET", "POST"])
def admin_faculty_management():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con=db(); cur=con.cursor()
    view_batch=get_admin_view_batch(cur)
    if not view_batch:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin"))
    batch_id=view_batch["id"]
    read_only=is_admin_batch_read_only(view_batch)

    # One-time Batch 2 initialization: make every existing faculty account
    # available in Batch 2 by default. A marker prevents disabled faculty from
    # being re-enabled on every subsequent page load.
    if view_batch.get("academic_year") == "2026-27" and not read_only:
        execute(cur, """CREATE TABLE IF NOT EXISTS faculty_batch_defaults_applied (
            batch_id INTEGER PRIMARY KEY REFERENCES batches(id) ON DELETE CASCADE,
            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        execute(cur, "SELECT 1 FROM faculty_batch_defaults_applied WHERE batch_id=?", (batch_id,))
        if not cur.fetchone():
            execute(cur, """INSERT INTO faculty_batches(faculty_id,batch_id)
                SELECT f.id, ? FROM faculty f
                ON CONFLICT (faculty_id,batch_id) DO NOTHING""", (batch_id,))
            execute(cur, "INSERT INTO faculty_batch_defaults_applied(batch_id) VALUES (?) ON CONFLICT (batch_id) DO NOTHING", (batch_id,))
            con.commit()

    admin_role=session.get("admin_role"); admin_dept=session.get("admin_department")
    search=request.args.get("search","").strip().lower(); dept_filter=request.args.get("dept","").strip()
    page=int(request.args.get("page",1)); per_page=int(request.args.get("per_page",25))
    if per_page not in [25,50,100]: per_page=25
    sort_by=request.args.get("sort_by","name"); order=request.args.get("order","asc")
    allowed_sort={"name":"f.name","email":"f.email","department":"f.department"}
    if sort_by not in allowed_sort: sort_by="name"
    if order not in ["asc","desc"]: order="asc"
    order_sql=f"ORDER BY {allowed_sort[sort_by]} {order.upper()}"
    offset=(page-1)*per_page
    departments_list=DEPARTMENTS
    if admin_role=="admin": dept_filter=admin_dept

    if request.args.get("download")=="template":
        df=pd.DataFrame(columns=["Name","Email","Department"])
        path="faculty_template.xlsx"; df.to_excel(path,index=False)
        if pg_pool: release_db_connection(con)
        else: con.close()
        return send_file(path,as_attachment=True)

    where=["1=1"]; params=[]
    if dept_filter: where.append("f.department=?"); params.append(dept_filter)
    if search:
        where.append("(LOWER(f.name) LIKE ? OR LOWER(f.email) LIKE ?)"); params.extend([f"%{search}%",f"%{search}%"])
    where_sql=" WHERE "+" AND ".join(where)

    if request.args.get("export")=="excel":
        execute(cur,f"""
            SELECT f.name,f.email,f.department
            FROM faculty f LEFT JOIN faculty_batches fb ON fb.faculty_id=f.id AND fb.batch_id=?
            {where_sql} {order_sql}
        """,[batch_id]+params)
        rows=cur.fetchall(); df=pd.DataFrame(rows)
        path=f"faculty_{view_batch['academic_year']}.xlsx"; df.to_excel(path,index=False)
        if pg_pool: release_db_connection(con)
        else: con.close()
        return send_file(path,as_attachment=True)

    if request.method=="POST":
        action=request.form.get("action")
        if read_only:
            if pg_pool: release_db_connection(con)
            else: con.close()
            flash("Historical batch is read-only. Select the active batch to make changes.")
            return redirect(url_for("admin_faculty_management"))

        if action=="toggle_batch_membership":
            fid=request.form.get("fid")
            enabled=request.form.get("enabled")=="1"
            execute(cur,"SELECT id FROM faculty WHERE id=?",(fid,))
            if not cur.fetchone():
                flash("Faculty account was not found.")
            elif enabled:
                execute(cur,"SELECT 1 FROM faculty_batches WHERE faculty_id=? AND batch_id=?",(fid,batch_id))
                if cur.fetchone():
                    flash("Faculty is already enabled for this batch.")
                else:
                    execute(cur,"INSERT INTO faculty_batches(faculty_id,batch_id) VALUES (?,?)",(fid,batch_id))
                    con.commit()
                    flash("Faculty enabled for the selected batch. Existing account reused.")
            else:
                execute(cur,"SELECT COUNT(*) FROM team_faculty tf JOIN teams t ON t.id=tf.team_id WHERE tf.faculty_id=? AND t.batch_id=?",(fid,batch_id))
                assigned=list(cur.fetchone().values())[0]
                if assigned:
                    flash("This faculty member is assigned to teams in this batch. Remove/reassign those team assignments first.")
                else:
                    execute(cur,"DELETE FROM faculty_batches WHERE faculty_id=? AND batch_id=?",(fid,batch_id))
                    con.commit()
                    flash("Faculty disabled for the selected batch. Account and other-batch records were retained.")

        elif action=="edit_faculty":
            fid=request.form.get("fid"); name=request.form.get("name").strip(); email=request.form.get("email").strip().lower(); department=admin_dept if admin_role=="admin" else request.form.get("department")
            execute(cur,"SELECT id FROM faculty WHERE id=?",(fid,))
            if not cur.fetchone(): flash("Faculty account was not found.")
            else:
                execute(cur,"UPDATE faculty SET name=?,email=?,department=? WHERE id=?",(name,email,department,fid)); con.commit(); flash("Faculty account updated successfully across batches ✅")

        elif action=="delete_faculty":
            fid=request.form.get("fid")
            execute(cur,"SELECT COUNT(*) FROM team_faculty tf JOIN teams t ON tf.team_id=t.id WHERE tf.faculty_id=? AND t.batch_id=?",(fid,batch_id))
            assigned=list(cur.fetchone().values())[0]
            if assigned:
                flash("Faculty is assigned to teams in this batch and cannot be deleted.")
            else:
                execute(cur,"DELETE FROM faculty_batches WHERE faculty_id=? AND batch_id=?",(fid,batch_id)); con.commit(); flash("Faculty removed from selected batch ✅")

        elif action in ("bulk_enable_batch", "bulk_disable_batch"):
            faculty_ids=list(dict.fromkeys(request.form.getlist("faculty_id")))
            if not faculty_ids:
                flash("Select at least one faculty member first.")
            else:
                placeholders=",".join(["%s"]*len(faculty_ids))
                if action=="bulk_enable_batch":
                    execute(cur, f"""INSERT INTO faculty_batches(faculty_id,batch_id)
                        SELECT f.id, %s FROM faculty f WHERE f.id IN ({placeholders})
                        ON CONFLICT (faculty_id,batch_id) DO NOTHING""", [batch_id]+faculty_ids)
                    con.commit()
                    flash(f"Selected faculty enabled for this batch. Existing accounts and other-batch memberships were preserved.")
                else:
                    execute(cur, f"""SELECT COUNT(DISTINCT tf.faculty_id)
                        FROM team_faculty tf JOIN teams t ON t.id=tf.team_id
                        WHERE t.batch_id=%s AND tf.faculty_id IN ({placeholders})""", [batch_id]+faculty_ids)
                    assigned=list(cur.fetchone().values())[0]
                    if assigned:
                        flash(f"Cannot disable selection: {assigned} selected faculty member(s) have team assignments in this batch. Remove/reassign those assignments first.")
                    else:
                        execute(cur, f"DELETE FROM faculty_batches WHERE batch_id=%s AND faculty_id IN ({placeholders})", [batch_id]+faculty_ids)
                        con.commit()
                        flash("Selected faculty disabled for this batch only. Accounts and other-batch memberships were preserved.")

        elif action=="bulk_reset_password":
            faculty_ids=request.form.getlist("faculty_id")
            if faculty_ids:
                placeholders=",".join(["%s"]*len(faculty_ids)); password_hash=DEFAULT_FACULTY_PASSWORD_HASH
                execute(cur,f"""UPDATE faculty SET password_hash=%s,must_reset_password=1 WHERE id IN ({placeholders}) AND id IN (SELECT faculty_id FROM faculty_batches WHERE batch_id=%s)""",[password_hash]+faculty_ids+[batch_id]); con.commit(); flash("Passwords reset successfully 🔁")

        elif action=="bulk_delete":
            faculty_ids=request.form.getlist("faculty_id")
            if faculty_ids:
                placeholders=",".join(["%s"]*len(faculty_ids))
                execute(cur,f"DELETE FROM faculty_batches WHERE batch_id=%s AND faculty_id IN ({placeholders})",[batch_id]+faculty_ids); con.commit(); flash(f"{len(faculty_ids)} faculty removed from selected batch 🗑️")

        elif action=="bulk_upload":
            file=request.files.get("file")
            if not file: flash("No file selected ❗")
            else:
                try: df=pd.read_excel(file)
                except Exception: df=None
                if df is None: flash("Invalid Excel file ❗")
                else:
                    missing=[c for c in ["Name","Email","Department"] if c not in df.columns]
                    if missing: flash("Missing column(s): "+", ".join(missing))
                    else:
                        created=associated=0
                        skipped_rows=[]
                        for idx,r in df.iterrows():
                            excel_row=int(idx)+2
                            name=_upload_value(r["Name"]); email=_upload_value(r["Email"], lower=True); dept=admin_dept if admin_role=="admin" else _upload_value(r["Department"])
                            if not name or not email or not dept:
                                skipped_rows.append({"Excel Row":excel_row,"Name":name,"Email":email,"Department":dept,"Error Reason":"Missing Name, Email, or Department"}); continue
                            if "@" not in email or email.startswith("@") or email.endswith("@"):
                                skipped_rows.append({"Excel Row":excel_row,"Name":name,"Email":email,"Department":dept,"Error Reason":"Invalid email address"}); continue
                            execute(cur,"SELECT id FROM faculty WHERE email=?",(email,)); f=cur.fetchone()
                            if f:
                                fid=f["id"]
                                execute(cur,"SELECT 1 FROM faculty_batches WHERE faculty_id=? AND batch_id=?",(fid,batch_id))
                                if cur.fetchone():
                                    skipped_rows.append({"Excel Row":excel_row,"Name":name,"Email":email,"Department":dept,"Error Reason":"Faculty already belongs to selected batch"}); continue
                                execute(cur,"INSERT INTO faculty_batches(faculty_id,batch_id) VALUES (?,?)",(fid,batch_id)); associated+=1
                            else:
                                password_hash=DEFAULT_FACULTY_PASSWORD_HASH
                                execute(cur,"INSERT INTO faculty(name,email,password_hash,department,must_reset_password) VALUES (?,?,?,?,1)",(name,email,password_hash,dept))
                                execute(cur,"SELECT id FROM faculty WHERE email=?",(email,)); fid=cur.fetchone()["id"]
                                execute(cur,"INSERT INTO faculty_batches(faculty_id,batch_id) VALUES (?,?)",(fid,batch_id)); created+=1
                        con.commit()
                        flash(f"Batch {view_batch['academic_year']} faculty upload completed. New: {created}, Existing faculty linked: {associated}, Skipped: {len(skipped_rows)}. Report downloaded.")
                        report=_upload_report("Faculty",len(df),created+associated,skipped_rows)
                        if pg_pool: release_db_connection(con)
                        else: con.close()
                        return send_file(report,as_attachment=True,download_name=f"faculty_upload_report_{view_batch['academic_year']}.xlsx",mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

        elif action=="manual_add":
            name=request.form.get("name").strip(); email=request.form.get("email").strip().lower(); department=admin_dept if admin_role=="admin" else request.form.get("department")
            password_hash=DEFAULT_FACULTY_PASSWORD_HASH
            execute(cur,"SELECT id FROM faculty WHERE email=?",(email,)); f=cur.fetchone()
            if f:
                fid=f["id"]
                execute(cur,"SELECT 1 FROM faculty_batches WHERE faculty_id=? AND batch_id=?",(fid,batch_id))
                if cur.fetchone(): flash("Faculty already belongs to this batch ❌")
                else: execute(cur,"INSERT INTO faculty_batches(faculty_id,batch_id) VALUES (?,?)",(fid,batch_id)); con.commit(); flash("Faculty added to selected batch ✅")
            else:
                execute(cur,"INSERT INTO faculty(name,email,password_hash,department,must_reset_password) VALUES (?,?,?,?,1)",(name,email,password_hash,department)); execute(cur,"SELECT id FROM faculty WHERE email=?",(email,)); fid=cur.fetchone()["id"]; execute(cur,"INSERT INTO faculty_batches(faculty_id,batch_id) VALUES (?,?)",(fid,batch_id)); con.commit(); flash("Faculty created successfully ✅")

        if pg_pool: release_db_connection(con)
        else: con.close()
        return redirect(url_for("admin_faculty_management"))

    execute(cur,f"SELECT COUNT(*) FROM faculty f {where_sql}",params)
    total_rows=list(cur.fetchone().values())[0]; total_pages=max(1,(total_rows+per_page-1)//per_page)
    execute(cur,f"""SELECT f.id,f.name,f.email,f.department,
        CASE WHEN EXISTS (SELECT 1 FROM faculty_batches fb WHERE fb.faculty_id=f.id AND fb.batch_id=?) THEN 1 ELSE 0 END AS batch_enabled
        FROM faculty f {where_sql} {order_sql} LIMIT ? OFFSET ?""",[batch_id]+params+[per_page,offset])
    faculty=cur.fetchall()
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template("admin_faculty_management.html",faculty=faculty,departments_list=departments_list,search=search,dept_filter=dept_filter,page=page,total_pages=total_pages,total_rows=total_rows,per_page=per_page,sort_by=sort_by,order=order,active_page="faculty",view_batch=view_batch,read_only=read_only)

@app.route("/admin/faculty/bulk-upload", methods=["GET", "POST"])
def admin_faculty_bulk_upload():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con=db(); cur=con.cursor()
    view_batch=get_admin_view_batch(cur)
    if not view_batch:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin"))
    if is_admin_batch_read_only(view_batch):
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("Historical batch is read-only. Select the active batch to upload faculty.")
        return redirect(url_for("admin_faculty_management"))
    batch_id=view_batch["id"]

    if request.method=="POST":
        file=request.files.get("file")
        if not file:
            if pg_pool: release_db_connection(con)
            else: con.close()
            flash("Please upload an Excel file.")
            return redirect(request.url)
        try: df=pd.read_excel(file)
        except Exception:
            if pg_pool: release_db_connection(con)
            else: con.close()
            flash("Invalid file. Please upload a valid Excel file.")
            return redirect(request.url)
        required_cols=["Name","Email","Department"]
        missing=[c for c in required_cols if c not in df.columns]
        if missing:
            if pg_pool: release_db_connection(con)
            else: con.close()
            flash("Missing column(s): "+", ".join(missing)); return redirect(request.url)
        created=[]; associated=[]; skipped=[]
        for idx,r in df.iterrows():
            excel_row=int(idx)+2
            name=_upload_value(r["Name"]); email=_upload_value(r["Email"], lower=True); dept=_upload_value(r["Department"])
            if not name or not email or not dept:
                skipped.append({"Excel Row":excel_row,"Name":name,"Email":email,"Department":dept,"Error Reason":"Missing Name, Email, or Department"}); continue
            if "@" not in email or email.startswith("@") or email.endswith("@"):
                skipped.append({"Excel Row":excel_row,"Name":name,"Email":email,"Department":dept,"Error Reason":"Invalid email address"}); continue
            execute(cur,"SELECT id FROM faculty WHERE email=?",(email,)); f=cur.fetchone()
            if f:
                fid=f["id"]; execute(cur,"SELECT 1 FROM faculty_batches WHERE faculty_id=? AND batch_id=?",(fid,batch_id))
                if cur.fetchone(): skipped.append({"Excel Row":excel_row,"Name":name,"Email":email,"Department":dept,"Error Reason":"Faculty already belongs to selected batch"}); continue
                execute(cur,"INSERT INTO faculty_batches(faculty_id,batch_id) VALUES (?,?)",(fid,batch_id)); associated.append((name,email,dept,"Existing faculty linked")); continue
            raw_password=generate_random_password(10); password_hash=generate_password_hash(raw_password)
            execute(cur,"INSERT INTO faculty(name,email,password_hash,department,must_reset_password) VALUES (?,?,?,?,1)",(name,email,password_hash,dept))
            execute(cur,"SELECT id FROM faculty WHERE email=?",(email,)); fid=cur.fetchone()["id"]
            execute(cur,"INSERT INTO faculty_batches(faculty_id,batch_id) VALUES (?,?)",(fid,batch_id)); created.append({"Name":name,"Email":email,"Department":dept,"Generated Password":raw_password})
        con.commit()
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash(f"Faculty upload completed. New: {len(created)}, Existing linked: {len(associated)}, Skipped: {len(skipped)}. Report downloaded.")
        return _send_upload_report("Faculty",len(df),len(created)+len(associated),skipped,{"Generated Passwords":created},view_batch['academic_year'])

    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template("admin_faculty_bulk_upload.html",active_page="faculty",view_batch=view_batch,read_only=False)

@app.route("/admin/add-faculty", methods=["GET", "POST"])
def admin_add_faculty():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    if request.method == "POST":
        name = request.form["name"]
        email = request.form["email"].strip().lower()
        department = request.form["department"]
        password = request.form["password"]

        password_hash = generate_password_hash(password)

        con = db()
        cur = con.cursor()
        try:
            execute(cur,"""
                INSERT INTO faculty(name, email, password_hash, department)
                VALUES (?,?,?,?)
            """, (name, email, password_hash, department))
            con.commit()
            flash("Faculty created successfully")
        except:
            flash("Faculty email already exists")
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

    return render_template("admin_add_faculty.html")

@app.route("/admin/faculty")
def admin_faculty_list():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()
    view_batch=get_admin_view_batch(cur)
    batch_id=view_batch["id"] if view_batch else None
    execute(cur,"""
        SELECT f.id, f.name, f.email, f.department
        FROM faculty f
        JOIN faculty_batches fb ON fb.faculty_id=f.id
        WHERE fb.batch_id=?
        ORDER BY f.name
    """, (batch_id,))
    faculty = cur.fetchall()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template("admin_faculty_list.html", faculty=faculty)

@app.route("/admin/faculty/delete/<int:fid>")
def admin_delete_faculty(fid):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    execute(cur,"DELETE FROM team_faculty WHERE faculty_id=?", (fid,))
    execute(cur,"DELETE FROM faculty WHERE id=?", (fid,))

    con.commit()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    flash("Faculty deleted successfully ✅")
    return redirect(url_for("admin_faculty_management"))

@app.route("/admin/students", methods=["GET", "POST"])
def admin_students():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    # One-time-in-effect (idempotent) data cleanup: preserves IDs, credentials,
    # batch membership, and all other student data while correcting legacy labels.
    normalize_existing_student_departments(cur)
    con.commit()

    view_batch = get_admin_view_batch(cur)
    if not view_batch:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin"))

    batch_id = view_batch["id"]
    read_only = is_admin_batch_read_only(view_batch)

    is_dept_admin = session.get("admin_role") == "admin"
    dept_admin_department = session.get("admin_department")
    departments_list = DEPARTMENTS

    if request.method == "POST":
        action = request.form.get("action")

        if read_only:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Historical batch is read-only. Select the active batch to make changes.")
            return redirect(url_for("admin_students"))

        if action == "bulk_upload":
            file = request.files.get("file")
            if not file:
                flash("Please select an Excel file.")
                return redirect(url_for("admin_students"))

            try:
                df = pd.read_excel(file)
            except Exception:
                flash("Invalid Excel file.")
                return redirect(url_for("admin_students"))

            required = ["USN", "Email", "Name", "Department", "Section"]
            missing = [c for c in required if c not in df.columns]
            if missing:
                flash("Missing column(s): " + ", ".join(missing))
                return redirect(url_for("admin_students"))

            created = 0
            skipped = []
            password_hash = generate_password_hash(DEFAULT_STUDENT_PASSWORD)

            for idx, r in df.iterrows():
                excel_row = int(idx) + 2
                usn = _upload_value(r["USN"], upper=True)
                email = _upload_value(r["Email"], lower=True)
                name = _upload_value(r["Name"])
                dept = dept_admin_department if is_dept_admin else normalize_student_department(r["Department"])
                sec = _upload_value(r["Section"])
                if not usn or not email or not name or not dept or not sec:
                    skipped.append({"Excel Row":excel_row,"USN":usn,"Email":email,"Name":name,"Department":dept,"Section":sec,"Error Reason":"Missing USN, Email, Name, Department, or Section"})
                    continue
                if "@" not in email or email.startswith("@") or email.endswith("@"):
                    skipped.append({"Excel Row":excel_row,"USN":usn,"Email":email,"Name":name,"Department":dept,"Section":sec,"Error Reason":"Invalid email address"})
                    continue
                execute(cur,"SELECT id FROM students WHERE usn=? OR email=?", (usn, email))
                existing = cur.fetchone()
                if existing:
                    skipped.append({"Excel Row":excel_row,"USN":usn,"Email":email,"Name":name,"Department":dept,"Section":sec,"Error Reason":"USN or email already exists"})
                    continue
                execute(cur,"""INSERT INTO students(usn,email,password_hash,name,department,section,must_reset_password,batch_id) VALUES (?,?,?,?,?,?,1,?)""", (usn,email,password_hash,name,dept,sec,batch_id))
                created += 1
            con.commit()
            flash(f"Batch {view_batch['academic_year']} student upload completed. Created: {created}, Skipped: {len(skipped)}. Report downloaded.")
            if pg_pool: release_db_connection(con)
            else: con.close()
            return _send_upload_report("Students",len(df),created,skipped,year=view_batch['academic_year'])

        elif action == "manual_add":
            usn = request.form["usn"].strip().upper()
            email = request.form["email"].strip().lower()
            name = request.form.get("name","").strip()
            dept = dept_admin_department if is_dept_admin else normalize_student_department(request.form.get("department"))
            sec = request.form.get("section","").strip()

            execute(cur,"SELECT COUNT(*) FROM students WHERE usn=? OR email=?", (usn, email))
            if list(cur.fetchone().values())[0] == 0:
                password_hash = generate_password_hash(DEFAULT_STUDENT_PASSWORD)
                execute(cur,"""
                    INSERT INTO students(usn,email,password_hash,name,department,section,must_reset_password,batch_id)
                    VALUES (?,?,?,?,?,?,1,?)
                """, (usn,email,password_hash,name,dept,sec,batch_id))
                con.commit()
                flash("Student created successfully ✅")
            else:
                flash("USN or Email already exists ❌")

        elif action == "edit_student":
            sid = request.form.get("sid")
            usn = request.form.get("usn").strip().upper()
            email = request.form.get("email").strip().lower()
            name = request.form.get("name").strip()
            department = normalize_student_department(request.form.get("department"))
            section = request.form.get("section").strip()
            if is_dept_admin:
                department = dept_admin_department

            execute(cur,"SELECT id FROM students WHERE id=? AND batch_id=?", (sid,batch_id))
            if not cur.fetchone():
                flash("Student does not belong to the selected batch.")
            else:
                execute(cur,"SELECT COUNT(*) FROM students WHERE (usn=? OR email=?) AND id<>?", (usn,email,sid))
                if list(cur.fetchone().values())[0] > 0:
                    flash("USN or Email already exists ❌")
                else:
                    execute(cur,"""
                        UPDATE students
                        SET usn=?, email=?, name=?, department=?, section=?
                        WHERE id=? AND batch_id=?
                    """, (usn,email,name,department,section,sid,batch_id))
                    con.commit()
                    flash("Student updated successfully ✅")

        elif action == "reset_password":
            sid = request.form.get("sid")
            password_hash = generate_password_hash(DEFAULT_STUDENT_PASSWORD)
            execute(cur,"""
                UPDATE students
                SET password_hash=?, must_reset_password=1
                WHERE id=? AND batch_id=?
            """, (password_hash,sid,batch_id))
            con.commit()
            flash("Password reset successfully 🔁")

        elif action == "delete_student":
            sid = request.form.get("sid")
            execute(cur,"DELETE FROM students WHERE id=? AND batch_id=?", (sid,batch_id))
            con.commit()
            flash("Student deleted successfully 🗑️")

        elif action == "bulk_reset_password":
            student_ids = request.form.getlist("student_id")
            if student_ids:
                placeholders = ",".join(["%s"] * len(student_ids))
                password_hash = generate_password_hash(DEFAULT_STUDENT_PASSWORD)
                execute(cur,f"""
                    UPDATE students
                    SET password_hash=%s, must_reset_password=1
                    WHERE batch_id=%s AND id IN ({placeholders})
                """, [password_hash,batch_id] + student_ids)
                con.commit()
                flash(f"{len(student_ids)} student password(s) reset 🔁")

        elif action == "bulk_delete":
            student_ids = request.form.getlist("student_id")
            if student_ids:
                placeholders = ",".join(["%s"] * len(student_ids))
                execute(cur,f"DELETE FROM students WHERE batch_id=%s AND id IN ({placeholders})", [batch_id] + student_ids)
                con.commit()
                flash(f"{len(student_ids)} students deleted successfully 🗑️")
            else:
                flash("No students selected ❗")

        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        return redirect(url_for("admin_students"))

    search = request.args.get("search","").strip().lower()
    dept_filter = request.args.get("dept","").strip()
    page = int(request.args.get("page",1))
    per_page = int(request.args.get("per_page",25))
    if per_page not in [25,50,100]: per_page=25
    sort_by = request.args.get("sort_by","created_at")
    order = request.args.get("order","desc")
    allowed_sort_columns = {"usn":"usn","email":"email","name":"name","department":"department","section":"section","created_at":"created_at"}
    if sort_by not in allowed_sort_columns: sort_by="created_at"
    if order not in ["asc","desc"]: order="desc"
    order_sql=f"ORDER BY {allowed_sort_columns[sort_by]} {order.upper()}"
    offset=(page-1)*per_page

    where=["batch_id=?"]
    params=[batch_id]
    if is_dept_admin:
        where.append("department=?"); params.append(dept_admin_department)
    elif dept_filter:
        where.append("department=?"); params.append(dept_filter)
    if search:
        where.append("(LOWER(usn) LIKE ? OR LOWER(email) LIKE ? OR LOWER(COALESCE(name,'')) LIKE ?)")
        params.extend([f"%{search}%",f"%{search}%",f"%{search}%"])
    where_sql=" WHERE "+" AND ".join(where)

    # Download a blank Excel template for bulk student upload.
    # This endpoint only creates a file in memory and does not modify database records.
    if request.args.get("download") == "template":
        template_df = pd.DataFrame(columns=["USN", "Email", "Name", "Department", "Section"])
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="xlsxwriter") as writer:
            template_df.to_excel(writer, index=False, sheet_name="Students")
        output.seek(0)

        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        return send_file(
            output,
            as_attachment=True,
            download_name="student_upload_template.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )

    if request.args.get("export")=="excel":
        execute(cur,f"""
            SELECT usn,email,name,department,section,must_reset_password,created_at
            FROM students {where_sql} {order_sql}
        """,params)
        rows=cur.fetchall()
        data=[{"USN":r["usn"],"Email":r["email"],"Name":r["name"],"Department":r["department"],"Section":r["section"],"Reset Status":"Must Reset" if r["must_reset_password"]==1 else "Reset Done","Created At":r["created_at"]} for r in rows]
        output=io.BytesIO()
        with pd.ExcelWriter(output,engine="xlsxwriter") as writer:
            pd.DataFrame(data).to_excel(writer,index=False,sheet_name="Students")
            pd.DataFrame([{"Batch":view_batch["batch_name"],"Academic Year":view_batch["academic_year"],"Status":view_batch["status"],"Total Students":len(data)}]).to_excel(writer,index=False,sheet_name="Batch Info")
        output.seek(0)
        if pg_pool: release_db_connection(con)
        else: con.close()
        return send_file(output,download_name=f"students_{view_batch['academic_year']}.xlsx",as_attachment=True,mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    execute(cur,f"SELECT COUNT(*) FROM students {where_sql}",params)
    total_rows=list(cur.fetchone().values())[0]
    total_pages=max(1,(total_rows+per_page-1)//per_page)
    execute(cur,f"""
        SELECT id,usn,email,name,department,section,must_reset_password,created_at
        FROM students {where_sql} {order_sql} LIMIT ? OFFSET ?
    """,params+[per_page,offset])
    students=cur.fetchall()
    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template("admin_students.html",students=students,departments_list=departments_list,search=search,dept_filter=dept_filter,page=page,total_pages=total_pages,total_rows=total_rows,per_page=per_page,sort_by=sort_by,order=order,active_page="students",view_batch=view_batch,read_only=read_only)
@app.route("/student/change-password", methods=["GET", "POST"])
def student_change_password():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    usn = session["student_usn"]

    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not new_password or len(new_password) < 6:
            flash("New password must be at least 6 characters.")
            return redirect(request.url)

        if new_password != confirm_password:
            flash("New password and confirm password do not match.")
            return redirect(request.url)

        con = db()
        cur = con.cursor()

        active_batch_id = get_active_batch_id(cur)
        if not active_batch_id:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("No active batch is configured.")
            return redirect(url_for("student_login"))

        execute(cur,"SELECT * FROM students WHERE usn=? AND batch_id=?", (usn, active_batch_id))
        student = cur.fetchone()

        if not student:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Student not found.")
            return redirect(url_for("student_login"))

        if not check_password_hash(student["password_hash"], current_password):
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Current password is incorrect.")
            return redirect(request.url)

        new_hash = generate_password_hash(new_password)

        execute(cur,"""
            UPDATE students
            SET password_hash=?, must_reset_password=0, updated_at=CURRENT_TIMESTAMP
            WHERE usn=?
        """, (new_hash, usn))

        con.commit()
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("Password updated successfully ✅")
        return redirect(url_for("student_home"))

    return render_template("student_change_password.html")

@app.route("/admin/deadline", methods=["GET", "POST"])
def admin_deadline():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))
    con = db()
    cur = con.cursor()

    if request.method == "POST":
        deadline = request.form["deadline"]
        execute(cur,
            "REPLACE INTO settings(key,value) VALUES (?,?)",
            ("registration_deadline", deadline)
        )
        con.commit()
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Registration deadline updated successfully")
        return redirect(url_for("admin_deadline"))

    execute(cur,
        "SELECT value FROM settings WHERE key='registration_deadline'"
    )
    row = cur.fetchone()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_deadline.html",active_page="deadline",
        deadline=row[0] if row else ""
    )

@app.route("/admin/project-settings", methods=["GET", "POST"])
def admin_project_settings():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    def save_setting(key, value):
        # Store blank values too, so clearing an optional field removes its old value.
        execute(cur, """
            INSERT INTO settings(key, value)
            VALUES (%s, %s)
            ON CONFLICT (key)
            DO UPDATE SET value = EXCLUDED.value
        """, (key, value or ""))

    def get_setting(key, default=""):
        execute(cur, "SELECT value FROM settings WHERE key=%s", (key,))
        row = cur.fetchone()
        return row["value"] if row and row["value"] is not None else default

    if request.method == "POST":
        registration_open = "1" if request.form.get("registration_open") == "1" else "0"
        registration_start = request.form.get("registration_start", "").strip()
        registration_deadline = request.form.get("registration_deadline", "").strip()
        project_start_date = request.form.get("project_start_date", "").strip()
        total_weeks = request.form.get("total_weeks", "16").strip() or "16"

        try:
            weeks = int(total_weeks)
            if not 1 <= weeks <= 52:
                raise ValueError
        except ValueError:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Total Weeks must be between 1 and 52.")
            return redirect(url_for("admin_project_settings"))

        save_setting("registration_open", registration_open)
        save_setting("registration_start", registration_start)
        save_setting("registration_deadline", registration_deadline)
        save_setting("project_start_date", project_start_date)
        save_setting("total_weeks", str(weeks))

        con.commit()
        flash("Project settings saved successfully.")
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        return redirect(url_for("admin_project_settings"))

    registration_open = get_setting("registration_open", "0") == "1"
    registration_start = get_setting("registration_start", "")
    registration_deadline = get_setting("registration_deadline", "")
    project_start_date = get_setting("project_start_date", "")
    total_weeks = get_setting("total_weeks", "16")

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_project_settings.html",
        active_page="project_settings",
        registration_open=registration_open,
        registration_start=registration_start,
        registration_deadline=registration_deadline,
        project_start_date=project_start_date,
        total_weeks=total_weeks,
        view_batch=None,
        read_only=False,
        registration_message=None,
        registration_closed=False,
    )

@app.route('/faculty/review-synopsis/<int:team_id>', methods=['POST'])
def faculty_review_synopsis(team_id):
    if not session.get('faculty_id'): return redirect(url_for('faculty_login'))
    fid=session['faculty_id']; con=db(); cur=con.cursor(); batch_id=get_active_batch_id(cur)
    execute(cur,"""SELECT pd.team_id FROM project_details pd JOIN team_faculty tf ON tf.team_id=pd.team_id JOIN teams t ON t.id=pd.team_id WHERE pd.team_id=? AND tf.faculty_id=? AND t.batch_id=?""",(team_id,fid,batch_id)); row=cur.fetchone()
    if not row:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash('Access denied.'); return redirect(url_for('faculty_dashboard'))
    status=request.form.get('status','Reviewed'); remark=request.form.get('faculty_remark','').strip()
    execute(cur,"UPDATE project_details SET status=?,faculty_remark=?,reviewed_by=?,reviewed_at=CURRENT_TIMESTAMP WHERE team_id=?",(status,remark,fid,team_id)); con.commit()
    if pg_pool: release_db_connection(con)
    else: con.close()
    flash('Synopsis review saved successfully.'); return redirect(url_for('faculty_team_details',team_id=team_id))


@app.route("/faculty/review-progress/<int:progress_id>", methods=["POST"])
def faculty_review_progress(progress_id):
    if not session.get("faculty_id"):
        return redirect(url_for("faculty_login"))

    faculty_id = session["faculty_id"]

    remark = request.form.get("faculty_remark", "").strip()
    status = request.form.get("status", "Reviewed").strip()

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("faculty_login"))

    # Security check: faculty can only review progress of assigned teams
    execute(cur,"""
        SELECT wp.team_id
        FROM weekly_progress wp
        JOIN team_faculty tf ON wp.team_id = tf.team_id
        JOIN teams t ON wp.team_id = t.id
        WHERE wp.id=? AND tf.faculty_id=? AND t.batch_id=?
    """, (progress_id, faculty_id, active_batch_id))

    row = cur.fetchone()
    if not row:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Access denied")
        return redirect(url_for("faculty_dashboard"))

    team_id = row["team_id"]

    # Update progress review
    execute(cur,"""
        UPDATE weekly_progress
        SET faculty_remark=?, status=?
        WHERE id=?
    """, (remark, status, progress_id))

    con.commit()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    flash("Review updated successfully")
    return redirect(url_for("faculty_team_details", team_id=team_id))

"""@app.route("/")
def index():
   con=db(); cur=con.cursor()
    execute(cur,""" """
    SELECT id, year, title, category, domain_theme, max_teams,
           problem_description, problem_details, expected_outcome
    FROM problems
"""""")

    probs=cur.fetchall()
    data=[]
    for p in probs:
        execute(cur,"SELECT COUNT(*) FROM teams WHERE problem_id=?", (p[0],))
        data.append((p, list(cur.fetchone().values())[0]))
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()
    from datetime import datetime

    # Check registration deadline
    con = db()
    cur = con.cursor()
    execute(cur,"SELECT value FROM settings WHERE key='registration_deadline'")
    row = cur.fetchone()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    registration_closed = False
    if row:
        deadline = datetime.fromisoformat(row[0])
        if datetime.now() > deadline:
            registration_closed = True

    return render_template(
    "index.html",
    data=data,
    registration_closed=registration_closed
)"""
@app.route("/")
def index():
    return render_template("landing.html")


@app.route("/register/<int:pid>", methods=["GET", "POST"])
def register(pid):

    from datetime import datetime
    clear_saved_form = session.pop("clear_registration_form_pid", None) == pid

    if not session.get("student_usn"):
        flash("Please login as student to register a team.")
        return redirect(url_for("student_login"))

    # ---------------- DEADLINE CHECK ----------------
    con = db()
    cur = con.cursor()

     # ---------------- ACTIVE BATCH ----------------
    active_batch_id = get_active_batch_id(cur)

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("No active batch is configured.")
        return redirect(url_for("student_problems"))

    # Enforce registration switch, start time, and deadline on the server for both GET and POST.
    registration_allowed, registration_message = registration_window_status(cur)
    if not registration_allowed:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash(registration_message)
        return redirect(url_for("student_problems"))

    # ---------------- GET PROBLEM DETAILS ----------------
    execute(cur, """
        SELECT title, max_teams, locked 
        FROM problems 
        WHERE id=%s
           AND batch_id=%s
    """, (pid,active_batch_id))
    prob = cur.fetchone()

    if not prob:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Invalid problem selected.")
        return redirect(url_for("index"))

    problem_title = prob["title"]
    max_teams = prob["max_teams"] if prob["max_teams"] else 5
    locked = prob["locked"]

    # 🔒 ADMIN LOCK CHECK
    if locked == 1:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("This problem is temporarily locked by admin. Please choose another problem.")
        return redirect(url_for("student_problems"))

    # ---------------- TEAM COUNT CHECK ----------------
    execute(cur, "SELECT COUNT(*) FROM teams WHERE problem_id=%s AND batch_id=%s", (pid, active_batch_id))
    already_registered = list(cur.fetchone().values())[0]

    if already_registered >= 1:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Registration closed for this project (1 team already registered).")
        return redirect(url_for("student_problems"))

    # ---------------- POST SUBMIT ----------------
    if request.method == "POST":

        team_name = request.form.get("team_name", "").strip()

        leader_name = request.form.get("leader_name", "").strip()
        leader_usn = request.form.get("leader_usn", "").strip().upper()
        leader_email = request.form.get("leader_email", "").strip().lower()
        leader_phone = request.form.get("leader_phone", "").strip()
        leader_department = request.form.get("leader_department", "").strip().upper()
        leader_section = request.form.get("leader_section", "").strip().upper()

        if not team_name or not leader_name or not leader_usn or not leader_email:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Please fill all required Team Leader details.")
            return redirect(request.url)

        # ---------------- MEMBERS ----------------
        members = []
        for i in range(1, 6):
            name = request.form.get(f"member{i}_name", "").strip()
            usn = request.form.get(f"member{i}_usn", "").strip().upper()
            email = request.form.get(f"member{i}_email", "").strip().lower()
            phone = request.form.get(f"member{i}_phone", "").strip()
            dept = request.form.get(f"member{i}_department", "").strip().upper()
            sec = request.form.get(f"member{i}_section", "").strip().upper()

            if usn:
                members.append((name, usn, email, phone, dept, sec))

        # ---------------- TEAM SIZE CHECK ----------------
        team_size = 1 + len(members)

        if team_size < 4 or team_size > 6:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Team must have between 4 and 6 members (including leader).")
            return redirect(request.url)

        # Cross-branch requirement relaxed: any department combination is allowed.

        # ---------------- DUPLICATE CHECKS ----------------
        execute(cur, "SELECT COUNT(*) FROM teams WHERE leader_usn=%s AND batch_id=%s", (leader_usn, active_batch_id))
        if list(cur.fetchone().values())[0] > 0:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Team Leader USN already registered.")
            return redirect(request.url)

        execute(cur, """
            SELECT COUNT(*)
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            WHERE m.usn=%s AND t.batch_id=%s
        """, (leader_usn, active_batch_id))
        if list(cur.fetchone().values())[0] > 0:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("This USN already exists as team member.")
            return redirect(request.url)

        execute(cur, "SELECT COUNT(*) FROM teams WHERE LOWER(leader_email)=LOWER(%s) AND batch_id=%s", (leader_email, active_batch_id))
        if list(cur.fetchone().values())[0] > 0:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Email already used as Team Leader.")
            return redirect(request.url)

        used_usns = {leader_usn}
        used_emails = {leader_email}

        for name, usn, email, phone, dept, sec in members:
            if usn in used_usns:
                if pg_pool:
                    release_db_connection(con)
                else:
                    con.close()
                flash(f"Duplicate USN: {usn}")
                return redirect(request.url)
            used_usns.add(usn)

            if email and email in used_emails:
                if pg_pool:
                    release_db_connection(con)
                else:
                    con.close()
                flash(f"Duplicate Email: {email}")
                return redirect(request.url)
            used_emails.add(email)

        try:
            # ---------------- INSERT TEAM ----------------
            execute(cur, """
                INSERT INTO teams(
                    team_name,
                    leader_name,
                    leader_usn,
                    leader_email,
                    leader_phone,
                    leader_department,
                    assigned_department,
                    leader_section,
                    problem_id,
                    batch_id,
                    created_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id
            """, (
                team_name,
                leader_name,
                leader_usn,
                leader_email,
                leader_phone,
                leader_department,
                leader_department,   # IMPORTANT SYNC
                leader_section,
                pid,
                active_batch_id,
                datetime.now()
            ))

            team_id = cur.fetchone()["id"]

            # ---------------- INSERT MEMBERS ----------------
            for name, usn, email, phone, dept, sec in members:
                execute(cur, """
                    INSERT INTO team_members(
                        team_id,
                        member_name,
                        usn,
                        email,
                        phone,
                        department,
                        section
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s)
                """, (team_id, name, usn, email, phone, dept, sec))

            con.commit()

        except Exception:
            logging.exception("Team registration failed for problem_id=%s, batch_id=%s, leader_usn=%s", pid, active_batch_id, leader_usn)
            try:
                con.rollback()
            except Exception:
                logging.exception("Rollback failed after team registration error")
            release_db_connection(con)
            flash("Registration could not be completed. Please check the details or try again. Your entered details have been retained.")
            return redirect(request.url)

        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        session["clear_registration_form_pid"] = pid
        flash("Team registered successfully ✅")
        return redirect(url_for("student_my_project"))

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template("register.html", title=problem_title, clear_saved_form=clear_saved_form)

@app.route("/admin/unlock-problem/<int:pid>", methods=["POST"])
def unlock_problem(pid):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    if is_admin_batch_read_only(view_batch):
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Historical batch is read-only. Select the active batch to make changes.")
        return redirect(request.referrer or url_for("admin_home"))

    # Unlock only a problem belonging to the selected batch.
    execute(cur, """
        UPDATE problems
        SET is_locked=0
        WHERE id=? AND batch_id=?
    """, (pid, active_batch_id))

    # Remove only the selected-batch team linked to this problem.
    execute(cur, """
        DELETE FROM teams
        WHERE problem_id=? AND batch_id=?
    """, (pid, active_batch_id))

    con.commit()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    flash("Problem unlocked successfully ✅ Team registration cleared.")

    return redirect(request.referrer or url_for("admin_dashboard"))
@app.route("/admin/edit-team/<int:team_id>", methods=["GET", "POST"])
def admin_edit_team(team_id):

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    # ---------------- LOAD TEAM ----------------
    execute(cur,"SELECT * FROM teams WHERE id=%s AND batch_id=%s", (team_id, active_batch_id))
    team = cur.fetchone()

    if not team:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Invalid team.")
        return redirect(url_for("admin_teams"))

    # ---------------- LOAD MEMBERS ----------------
    execute(cur, """
        SELECT id, member_name, usn, email, phone, department, section
        FROM team_members WHERE team_id=%s
    """, (team_id,))
    members = cur.fetchall()

    # ---------------- SAVE EDIT ----------------
    if request.method == "POST":

        if is_admin_batch_read_only(view_batch):
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Historical batch is read-only. Select the active batch to make changes.")
            return redirect(request.url)

        team_name = request.form.get("team_name").strip()

        # ✅ FULL LEADER EDIT (NEW)
        leader_name = request.form.get("leader_name").strip()
        leader_usn = request.form.get("leader_usn").strip().upper()
        leader_email = request.form.get("leader_email").strip().lower()
        leader_phone = request.form.get("leader_phone").strip()
        leader_department = request.form.get("leader_department").strip().upper()
        leader_section = request.form.get("leader_section").strip().upper()

        # ✅ UPDATE TEAM (FULL FIX)
        execute(cur, """
            UPDATE teams
            SET team_name=%s,
                leader_name=%s,
                leader_usn=%s,
                leader_email=%s,
                leader_phone=%s,
                leader_department=%s,
                assigned_department=%s,
                leader_section=%s
            WHERE id=%s
        """, (
            team_name,
            leader_name,
            leader_usn,
            leader_email,
            leader_phone,
            leader_department,
            leader_department,  # 🔥 sync both
            leader_section,
            team_id
        ))

        # ---------------- DELETE OLD MEMBERS ----------------
        execute(cur,"DELETE FROM team_members WHERE team_id=%s", (team_id,))

        # ---------------- COLLECT NEW MEMBERS ----------------
        members_new = []

        for i in range(1, 7):
            name = request.form.get(f"member{i}_name", "").strip()
            usn = request.form.get(f"member{i}_usn", "").strip().upper()
            email = request.form.get(f"member{i}_email", "").strip().lower()
            phone = request.form.get(f"member{i}_phone", "").strip()
            dept = request.form.get(f"member{i}_department", "").strip().upper()
            sec = request.form.get(f"member{i}_section", "").strip().upper()

            if usn:
                members_new.append((name, usn, email, phone, dept, sec))

        # ---- TEAM SIZE RULE ----
        team_size = 1 + len(members_new)
        if team_size < 4 or team_size > 6:
            flash("Team size must be between 4 and 6.")
            return redirect(request.url)

        # Cross-branch requirement relaxed for admin edits as well.

        # ---------------- INSERT MEMBERS ----------------
        for m in members_new:
            execute(cur, """
                INSERT INTO team_members
                (team_id, member_name, usn, email, phone, department, section)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
            """, (team_id, *m))

        con.commit()

        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("Team updated successfully ✅")
        return redirect(url_for("admin_teams"))

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_edit_team.html",
        team=team,
        members=members
    )

@app.route("/admin/home")
def admin_home():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))



    con = db()
    cur = con.cursor()

    # ---------------- ACTIVE BATCH ----------------
    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    # ---------------- COUNTS ----------------
    execute(
        cur,
        "SELECT COUNT(*) FROM teams WHERE batch_id=%s",
        (active_batch_id,)
    )
    teams = list(cur.fetchone().values())[0]

    execute(
        cur,
        "SELECT COUNT(*) FROM problems WHERE batch_id=%s",
        (active_batch_id,)
    )
    problems = list(cur.fetchone().values())[0]

    # ---------------- FETCH NOTICES (ROLE AWARE) ----------------

    where = []
    params = []

    # Department admin → only their dept or common notices
    if session.get("admin_role") == "admin":
        where.append("(department IS NULL OR department=?)")   # ✅ FIXED
        params.append(session.get("admin_department"))

    where_sql = "WHERE " + " AND ".join(where) if where else ""

    execute(cur,f"""
        SELECT id, title, content AS message, expires_at, created_at
        FROM notices
        {where_sql}
        ORDER BY created_at DESC
    """, params)

    notices = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_home.html",
        teams=teams,
        problems=problems,
        notices=notices,
        view_batch=view_batch,
        active_page="home"
    )
@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        email = request.form["u"].strip().lower()
        password = request.form["p"]

        con = db()
        cur = con.cursor()

        execute(cur,"""
            SELECT * FROM admins WHERE email=?
        """, (email,))
        admin = cur.fetchone()

        # Load available batches for the admin batch selector.
        execute(cur, """
            SELECT id, batch_name, academic_year, status
            FROM batches
            ORDER BY id DESC
        """)
        admin_batches = cur.fetchall()

        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        if not admin:
            flash("Invalid credentials")
            return redirect(request.url)

        if not check_password_hash(admin["password_hash"], password):
            flash("Invalid credentials")
            return redirect(request.url)

        # ✅ SESSION SETUP
        session["admin_logged_in"] = True
        session["admin_id"] = admin["id"]
        session["admin_role"] = admin["role"]              # super_admin / admin
        session["admin_department"] = admin["department"]  # None or dept

        # Default admin view = current active batch.
        session["admin_batches"] = [dict(b) for b in admin_batches]
        active_admin_batch = next(
            (b for b in admin_batches if b.get("status") == "active"),
            None
        )
        if active_admin_batch:
            session["admin_view_batch_id"] = active_admin_batch["id"]
            session["admin_view_batch_name"] = active_admin_batch["batch_name"]
            session["admin_view_academic_year"] = active_admin_batch["academic_year"]
            session["admin_view_batch_status"] = active_admin_batch["status"]

        # Force password reset if needed
        if admin["must_reset_password"]:
            return redirect(url_for("admin_change_password"))

        return redirect(url_for("admin_home"))

    return render_template("admin.html")

@app.route("/admin/select-batch", methods=["POST"])
def admin_select_batch():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    selected_id = request.form.get("batch_id")
    next_url = request.form.get("next", "")

    if not selected_id:
        flash("Please select a batch.")
        return redirect(next_url if next_url.startswith("/") else url_for("admin_home"))

    con = db()
    cur = con.cursor()

    execute(cur, """
        SELECT id, batch_name, academic_year, status
        FROM batches
        WHERE id=%s
    """, (selected_id,))
    batch = cur.fetchone()

    if not batch:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Invalid batch selected.")
        return redirect(next_url if next_url.startswith("/") else url_for("admin_home"))

    execute(cur, """
        SELECT id, batch_name, academic_year, status
        FROM batches
        ORDER BY id DESC
    """)
    admin_batches = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    session["admin_batches"] = [dict(b) for b in admin_batches]
    session["admin_view_batch_id"] = batch["id"]
    session["admin_view_batch_name"] = batch["batch_name"]
    session["admin_view_academic_year"] = batch["academic_year"]
    session["admin_view_batch_status"] = batch["status"]

    if batch["status"] == "active":
        flash(f"Viewing active batch: {batch['batch_name']} ({batch['academic_year']})")
    else:
        flash(
            f"Viewing historical batch: {batch['batch_name']} ({batch['academic_year']}). "
            "Historical batch is read-only."
        )

    return redirect(next_url if next_url.startswith("/") else url_for("admin_home"))

@app.route("/admin/change-password", methods=["GET", "POST"])
def admin_change_password():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    if request.method == "POST":
        new_password = request.form.get("password", "").strip()
        confirm_password = request.form.get("confirm_password", "").strip()

        if not new_password or not confirm_password:
            flash("All fields are required")
            return redirect(request.url)

        if new_password != confirm_password:
            flash("Passwords do not match")
            return redirect(request.url)

        password_hash = generate_password_hash(new_password)

        con = db()
        cur = con.cursor()

        execute(cur,"""
            UPDATE admins
            SET password_hash=?, must_reset_password=0
            WHERE id=?
        """, (password_hash, session["admin_id"]))

        con.commit()
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("Password updated successfully ✅")
        return redirect(url_for("admin_home"))

    return render_template("admin_change_password.html")

@app.route("/admin/admin-management", methods=["GET", "POST"])
def admin_management():

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    # Only super admin can manage administrator accounts/access.
    if session.get("admin_role") != "super_admin":
        flash("Access denied")
        return redirect(url_for("admin_home"))

    con = db()
    cur = con.cursor()

    departments_list = ACADEMIC_SUPPORT_DEPARTMENTS

    # Resolve the currently selected admin batch. If the session does not yet
    # have one, fall back to the active batch.
    selected_batch_id = session.get("admin_view_batch_id")
    if selected_batch_id:
        execute(cur, """
            SELECT id, batch_name, academic_year, status
            FROM batches
            WHERE id=?
        """, (selected_batch_id,))
        selected_batch = cur.fetchone()
    else:
        execute(cur, """
            SELECT id, batch_name, academic_year, status
            FROM batches
            WHERE status='active'
            ORDER BY id DESC
            LIMIT 1
        """)
        selected_batch = cur.fetchone()
        if selected_batch:
            selected_batch_id = selected_batch["id"]
            session["admin_view_batch_id"] = selected_batch_id
            session["admin_view_batch_name"] = selected_batch["batch_name"]
            session["admin_view_academic_year"] = selected_batch["academic_year"]
            session["admin_view_batch_status"] = selected_batch["status"]

    if not selected_batch:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin_home"))

    read_only = selected_batch["status"] != "active"

    # ---------------- POST ACTIONS ----------------
    if request.method == "POST":

        action = request.form.get("action")

        # Historical batches are view-only. Do not permit account changes
        # through a historical batch context.
        if read_only:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Historical batch is read-only. Select the active batch to manage admins.")
            return redirect(request.url)

        # ---------- CREATE ADMIN ----------
        if action == "create_admin":

            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            department = request.form.get("department", "").strip()
            role = request.form.get("role", "").strip()

            if not name or not email or not role:
                flash("All fields are required")
            elif role == "admin" and not department:
                flash("Department is required for Department Admin")
            else:
                password = "RNSIT@2026"
                password_hash = generate_password_hash(password)
                try:
                    # Reuse an existing admin account if the email already
                    # exists; otherwise create a new account.
                    execute(cur, "SELECT id FROM admins WHERE email=?", (email,))
                    existing = cur.fetchone()

                    if existing:
                        aid = existing["id"]
                    else:
                        execute(cur, """
                            INSERT INTO admins
                            (name, email, password_hash, role, department, must_reset_password)
                            VALUES (?,?,?,?,?,1)
                        """, (name, email, password_hash, role, department if role == "admin" else None))
                        execute(cur, "SELECT id FROM admins WHERE email=?", (email,))
                        aid = cur.fetchone()["id"]

                    execute(cur, """
                        INSERT INTO admin_batches (admin_id, batch_id)
                        VALUES (?, ?)
                        ON CONFLICT (admin_id, batch_id) DO NOTHING
                    """, (aid, selected_batch_id))

                    # Keep the existing faculty synchronization behaviour.
                    try:
                        execute(cur, """
                            INSERT INTO faculty (name, email, department)
                            VALUES (%s, %s, %s)
                            ON CONFLICT (email) DO NOTHING
                        """, (name, email, department if role == "admin" else None))
                    except Exception:
                        pass

                    con.commit()
                    flash(f"Admin assigned to {selected_batch['batch_name']} ({selected_batch['academic_year']}) successfully ✅ Default password: {password}")
                except Exception as e:
                    con.rollback()
                    flash(f"Unable to create/assign admin: {e}")

        # ---------- EDIT ADMIN ----------
        elif action == "edit_admin":

            aid = request.form.get("aid")
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            department = request.form.get("department", "").strip()

            execute(cur, """
                SELECT a.id
                FROM admins a
                JOIN admin_batches ab ON ab.admin_id = a.id
                WHERE a.id=? AND ab.batch_id=?
            """, (aid, selected_batch_id))
            allowed = cur.fetchone()

            if not allowed:
                flash("Admin is not assigned to the selected batch.")
            else:
                execute(cur, """
                    UPDATE admins
                    SET name=?, email=?, department=?
                    WHERE id=?
                """, (name, email, department, aid))

                execute(cur, """
                    UPDATE faculty
                    SET name=%s, department=%s
                    WHERE email=%s
                """, (name, department, email))

                con.commit()
                flash("Admin updated successfully ✅")

        # ---------- RESET PASSWORD ----------
        elif action == "reset_password":

            aid = request.form.get("aid")
            execute(cur, """
                SELECT a.id
                FROM admins a
                JOIN admin_batches ab ON ab.admin_id = a.id
                WHERE a.id=? AND ab.batch_id=?
            """, (aid, selected_batch_id))
            allowed = cur.fetchone()

            if not allowed:
                flash("Admin is not assigned to the selected batch.")
            else:
                password_hash = generate_password_hash("RNSIT@2026")
                execute(cur, """
                    UPDATE admins
                    SET password_hash=?, must_reset_password=1
                    WHERE id=?
                """, (password_hash, aid))
                con.commit()
                flash("Password reset successfully 🔁")

        # ---------- REMOVE ADMIN FROM SELECTED BATCH ----------
        elif action == "delete_admin":

            aid = request.form.get("aid")

            execute(cur, """
                SELECT a.role
                FROM admins a
                JOIN admin_batches ab ON ab.admin_id = a.id
                WHERE a.id=? AND ab.batch_id=?
            """, (aid, selected_batch_id))
            row = cur.fetchone()

            if not row:
                flash("Admin is not assigned to the selected batch.")
            elif row["role"] == "super_admin":
                flash("Super Admin access cannot be removed from a batch.")
            else:
                execute(cur, """
                    DELETE FROM admin_batches
                    WHERE admin_id=? AND batch_id=?
                """, (aid, selected_batch_id))
                con.commit()
                flash("Admin removed from the selected batch. The admin account was not deleted.")

        else:
            flash("Invalid admin action.")

        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        return redirect(request.url)

    # ---------------- LIST ADMINS FOR SELECTED BATCH ----------------
    execute(cur, """
        SELECT a.id, a.name, a.email, a.role, a.department, a.created_at
        FROM admins a
        JOIN admin_batches ab ON ab.admin_id = a.id
        WHERE ab.batch_id=?
        ORDER BY a.role DESC, a.department, a.name
    """, (selected_batch_id,))

    admins = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_management.html",
        admins=admins,
        departments_list=departments_list,
        active_page="admins",
        view_batch=selected_batch,
        read_only=read_only
    )

@app.route("/admin/upload", methods=["GET", "POST"])
def admin_upload():

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    if request.method == "POST":

        file = request.files.get("file")

        if not file:
            flash("Please upload an Excel file.")
            return redirect(request.url)

        try:
            df = pd.read_excel(file)
        except Exception as e:
            print("Excel Error:", e)
            flash("Invalid file. Please upload a valid Excel file.")
            return redirect(request.url)

        required_cols = [
            "Year",
            "Problem Statement",
            "Type",
            "Domain/Theme",
            "Problem Description",
            "Problem Details",
            "Expected Outcome"
        ]

        for col in required_cols:
            if col not in df.columns:
                flash(f"Missing column in Excel: {col}")
                return redirect(request.url)

        con = db()
        cur = con.cursor()
        # ---------------- ACTIVE BATCH ----------------
        active_batch = get_active_batch(cur)
        active_batch_id = active_batch["id"] if active_batch else None

        if not active_batch_id:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()

            flash("No active batch is configured.")
            return redirect(request.url)

        selected_batch = get_admin_view_batch(cur)
        if selected_batch and selected_batch["id"] != active_batch_id:
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Problem uploads are allowed only for the active batch. Select Batch 2 – 2026-27 first.")
            return redirect(request.url)

        added = 0
        skipped_rows = []

        for idx, r in df.iterrows():
            excel_row = int(idx) + 2
            year = _upload_value(r["Year"])
            title = _upload_value(r["Problem Statement"])
            category = _upload_value(r["Type"])
            domain_theme = _upload_value(r["Domain/Theme"])
            problem_description = _upload_value(r["Problem Description"])
            problem_details = _upload_value(r["Problem Details"])
            expected_outcome = _upload_value(r["Expected Outcome"])
            missing_fields = [label for label, value in [
                ("Year", year), ("Problem Statement", title), ("Type", category),
                ("Domain/Theme", domain_theme), ("Problem Description", problem_description),
                ("Problem Details", problem_details), ("Expected Outcome", expected_outcome)
            ] if not value]
            if missing_fields:
                skipped_rows.append({"Excel Row":excel_row,"Year":year,"Problem Statement":title,"Type":category,"Domain/Theme":domain_theme,"Problem Description":problem_description,"Problem Details":problem_details,"Expected Outcome":expected_outcome,"Error Reason":"Missing required value(s): " + ", ".join(missing_fields)})
                continue

            # ✅ FIXED: PostgreSQL placeholder
            execute(cur, """
                SELECT COUNT(*) FROM problems 
                WHERE year=%s AND title=%s AND batch_id=%s
            """, (year, title, active_batch_id))

            if list(cur.fetchone().values())[0] > 0:
                skipped_rows.append({"Excel Row":excel_row,"Year":year,"Problem Statement":title,"Type":category,"Domain/Theme":domain_theme,"Error Reason":"Duplicate problem statement already exists in this batch"})
                continue

            # ✅ FIXED: PostgreSQL placeholder
            execute(cur, """
                INSERT INTO problems(
                    year, title, category, domain_theme, max_teams,
                    problem_description, problem_details, expected_outcome, batch_id
                )
                VALUES (%s,%s,%s,%s,1,%s,%s,%s,%s)
            """, (
                year,
                title,
                category,
                domain_theme,
                problem_description,
                problem_details,
                expected_outcome,
                active_batch_id
            ))

            added += 1

        con.commit()

        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash(f"Problem upload completed. Added: {added}, Skipped: {len(skipped_rows)}. Report downloaded.")
        return _send_upload_report("Problem Statements",len(df),added,skipped_rows,year="active_batch")

    return render_template("admin_upload.html", active_page="upload")

@app.route("/admin/problems")
def admin_problems():

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    view_batch_id = view_batch["id"] if view_batch else None

    if not view_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin"))

    execute(cur, """
        SELECT
            id,
            year,
            title,
            category,
            domain_theme,
            max_teams,
            problem_description,
            problem_details,
            expected_outcome,
            COALESCE(is_locked, 0) AS is_locked
        FROM problems
        WHERE batch_id=%s
        ORDER BY id
    """, (view_batch_id,))

    problems = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_problems.html",
        problems=problems,
        view_batch=view_batch,
        active_page="problems"
    )


@app.route("/admin/problems/download/<int:problem_id>")
def admin_download_problem(problem_id):
    """Download one uploaded problem statement as a readable text file."""
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()
    view_batch = get_admin_view_batch(cur)
    view_batch_id = view_batch["id"] if view_batch else None
    if not view_batch_id:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin_problems"))

    execute(cur, """
        SELECT year, title, category, domain_theme, max_teams,
               problem_description, problem_details, expected_outcome
        FROM problems WHERE id=%s AND batch_id=%s
    """, (problem_id, view_batch_id))
    problem = cur.fetchone()
    if pg_pool: release_db_connection(con)
    else: con.close()
    if not problem:
        flash("Problem statement not found in the selected batch.")
        return redirect(url_for("admin_problems"))

    content = (
        f"Problem Statement: {problem['title'] or ''}\n"
        f"Year: {problem['year'] or ''}\n"
        f"Type: {problem['category'] or ''}\n"
        f"Domain / Theme: {problem['domain_theme'] or ''}\n"
        f"Maximum Teams: {problem['max_teams'] or ''}\n\n"
        f"Problem Description\n{problem['problem_description'] or ''}\n\n"
        f"Problem Details\n{problem['problem_details'] or ''}\n\n"
        f"Expected Outcome\n{problem['expected_outcome'] or ''}\n"
    )
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(problem['title'] or 'problem')).strip("_")[:70] or "problem"
    output = io.BytesIO(content.encode("utf-8"))
    return send_file(output, mimetype="text/plain; charset=utf-8", as_attachment=True,
                     download_name=f"{safe_name}.txt")


@app.route("/admin/problems/edit/<int:problem_id>", methods=["GET", "POST"])
def admin_edit_problem(problem_id):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))
    if session.get("admin_role") != "super_admin":
        flash("Only Super Admin can modify problem statements.")
        return redirect(url_for("admin_problems"))

    con = db()
    cur = con.cursor()
    view_batch = get_admin_view_batch(cur)
    view_batch_id = view_batch["id"] if view_batch else None
    if not view_batch_id:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin_problems"))
    if is_admin_batch_read_only(view_batch):
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("Historical batches are read-only. Problem statements cannot be modified.")
        return redirect(url_for("admin_problems"))

    execute(cur, """SELECT id, year, title, category, domain_theme, max_teams,
                      problem_description, problem_details, expected_outcome
                   FROM problems WHERE id=%s AND batch_id=%s""", (problem_id, view_batch_id))
    problem = cur.fetchone()
    if not problem:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("Problem statement not found in the selected batch.")
        return redirect(url_for("admin_problems"))

    if request.method == "POST":
        values = (
            request.form.get("year", "").strip(),
            request.form.get("title", "").strip(),
            request.form.get("category", "").strip(),
            request.form.get("domain_theme", "").strip(),
            request.form.get("max_teams", "1").strip() or "1",
            request.form.get("problem_description", "").strip(),
            request.form.get("problem_details", "").strip(),
            request.form.get("expected_outcome", "").strip(),
            problem_id, view_batch_id
        )
        try:
            execute(cur, """UPDATE problems SET year=%s, title=%s, category=%s,
                       domain_theme=%s, max_teams=%s, problem_description=%s,
                       problem_details=%s, expected_outcome=%s
                       WHERE id=%s AND batch_id=%s""", values)
            con.commit()
            flash("Problem statement updated successfully.")
        except Exception as exc:
            con.rollback()
            flash(f"Could not update problem statement: {exc}")
        finally:
            if pg_pool: release_db_connection(con)
            else: con.close()
        return redirect(url_for("admin_problems"))

    if pg_pool: release_db_connection(con)
    else: con.close()
    return render_template("admin_edit_problem.html", problem=problem,
                           view_batch=view_batch, active_page="problems")


@app.route("/admin/problems/toggle/<int:problem_id>", methods=["POST"])
def admin_toggle_problem(problem_id):
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))
    if session.get("admin_role") != "super_admin":
        flash("Only Super Admin can enable or disable problem statements.")
        return redirect(url_for("admin_problems"))

    con = db()
    cur = con.cursor()
    view_batch = get_admin_view_batch(cur)
    view_batch_id = view_batch["id"] if view_batch else None
    if not view_batch_id:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin_problems"))
    if is_admin_batch_read_only(view_batch):
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("Historical batches are read-only. Problem availability cannot be changed.")
        return redirect(url_for("admin_problems"))

    execute(cur, "SELECT id, title, COALESCE(is_locked, 0) AS is_locked FROM problems WHERE id=%s AND batch_id=%s",
            (problem_id, view_batch_id))
    problem = cur.fetchone()
    if not problem:
        if pg_pool: release_db_connection(con)
        else: con.close()
        flash("Problem statement not found in the selected batch.")
        return redirect(url_for("admin_problems"))

    new_locked = 0 if int(problem["is_locked"] or 0) else 1
    execute(cur, "UPDATE problems SET is_locked=%s, locked=%s WHERE id=%s AND batch_id=%s",
            (new_locked, new_locked, problem_id, view_batch_id))
    con.commit()
    if pg_pool: release_db_connection(con)
    else: con.close()
    flash(f"Problem {'disabled' if new_locked else 'enabled'}: {problem['title']}")
    return redirect(url_for("admin_problems"))


@app.route("/admin/problems/delete/<int:problem_id>", methods=["POST"])
def admin_delete_problem(problem_id):

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    if session.get("admin_role") != "super_admin":
        flash("Only Super Admin can delete problem statements.")
        return redirect(url_for("admin_problems"))

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    view_batch_id = view_batch["id"] if view_batch else None

    if not view_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin_problems"))

    if is_admin_batch_read_only(view_batch):
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Historical batches are read-only. Problem statement cannot be deleted.")
        return redirect(url_for("admin_problems"))

    # Verify that the problem belongs to the currently selected active batch.
    execute(cur, """
        SELECT id, title
        FROM problems
        WHERE id=%s AND batch_id=%s
    """, (problem_id, view_batch_id))
    problem = cur.fetchone()

    if not problem:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Problem statement not found in the selected batch.")
        return redirect(url_for("admin_problems"))

    # Never delete a problem that already has registered teams.
    execute(cur, """
        SELECT COUNT(*) AS cnt
        FROM teams
        WHERE problem_id=%s AND batch_id=%s
    """, (problem_id, view_batch_id))
    team_count = cur.fetchone()["cnt"]

    if team_count and int(team_count) > 0:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash(
            f'Cannot delete "{problem["title"]}" because {team_count} registered team(s) are using this problem.'
        )
        return redirect(url_for("admin_problems"))

    execute(cur, "DELETE FROM problems WHERE id=%s AND batch_id=%s", (problem_id, view_batch_id))
    con.commit()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    flash(f'Problem deleted successfully: {problem["title"]}')
    return redirect(url_for("admin_problems"))


@app.route("/admin/problems/delete-all", methods=["POST"])
def admin_delete_all_problems():
    """Delete all problems and their associated team registrations for the selected active batch."""
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    if session.get("admin_role") != "super_admin":
        flash("Only Super Admin can delete problem statements and registrations.")
        return redirect(url_for("admin_problems"))

    con = db()
    cur = con.cursor()
    try:
        view_batch = get_admin_view_batch(cur)
        view_batch_id = view_batch["id"] if view_batch else None

        if not view_batch_id:
            flash("No batch is configured.")
            return redirect(url_for("admin_problems"))

        if is_admin_batch_read_only(view_batch):
            flash("Historical batches are read-only. Their problems and registrations cannot be deleted.")
            return redirect(url_for("admin_problems"))

        execute(cur, "SELECT COUNT(*) AS cnt FROM problems WHERE batch_id=%s", (view_batch_id,))
        problem_count = int(cur.fetchone()["cnt"] or 0)
        execute(cur, "SELECT COUNT(*) AS cnt FROM teams WHERE batch_id=%s", (view_batch_id,))
        team_count = int(cur.fetchone()["cnt"] or 0)

        if problem_count == 0 and team_count == 0:
            flash("No problem statements or team registrations found in the selected batch.")
            return redirect(url_for("admin_problems"))

        # Delete team records first so their dependent member, project, submission,
        # chat, progress and evaluation records can be removed by database cascades.
        # The transaction ensures neither teams nor problems are partially deleted.
        execute(cur, "DELETE FROM teams WHERE batch_id=%s", (view_batch_id,))
        execute(cur, "DELETE FROM problems WHERE batch_id=%s", (view_batch_id,))
        con.commit()
        flash(
            f"Deleted {problem_count} problem statement(s) and {team_count} team registration(s) "
            f"from {view_batch['academic_year']}."
        )
        return redirect(url_for("admin_problems"))
    except Exception as e:
        try:
            con.rollback()
        except Exception:
            pass
        app.logger.exception("Delete All Problems failed for selected batch")
        flash("Delete All Problems failed. No changes were committed. Check the application logs for details.")
        return redirect(url_for("admin_problems"))
    finally:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()


@app.route("/admin/export/problems")
def admin_export_problems():

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    import io
    import pandas as pd
    from flask import send_file

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    view_batch_id = view_batch["id"] if view_batch else None

    if not view_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No batch is configured.")
        return redirect(url_for("admin"))

    execute(cur, """
        SELECT
            id,
            year,
            title,
            category,
            domain_theme,
            max_teams,
            problem_description,
            problem_details,
            expected_outcome
        FROM problems
        WHERE batch_id=%s
        ORDER BY id
    """, (view_batch_id,))

    rows = cur.fetchall()

    data = [{
        "Sl. No.": index,
        "Year": row["year"],
        "Problem Statement": row["title"],
        "Type": row["category"],
        "Domain/Theme": row["domain_theme"],
        "Max Teams": row["max_teams"],
        "Problem Description": row["problem_description"],
        "Problem Details": row["problem_details"],
        "Expected Outcome": row["expected_outcome"]
    } for index, row in enumerate(rows, start=1)]

    df = pd.DataFrame(data)

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Problems")

        # Add batch information to a second sheet for clear identification
        batch_info = pd.DataFrame([{
            "Batch": view_batch["batch_name"],
            "Academic Year": view_batch["academic_year"],
            "Status": view_batch["status"],
            "Total Problems": len(rows)
        }])
        batch_info.to_excel(writer, index=False, sheet_name="Batch Info")

    output.seek(0)

    academic_year = str(view_batch["academic_year"]).replace("/", "-")
    filename = f"rnsit_problems_{academic_year}.xlsx"

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return send_file(output, download_name=filename, as_attachment=True)


@app.route("/admin/teams", methods=["GET", "POST"])
def admin_teams():

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    # ---------------- ACTIVE BATCH ----------------
    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("No active batch is configured.")
        return redirect(url_for("admin"))
   
    # ================= ACTIONS =================
    if request.method == "POST":

        if is_admin_batch_read_only(view_batch):
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Historical batch is read-only. Select the active batch to make changes.")
            return redirect(url_for("admin_teams"))

        action = request.form.get("action")
        team_id = request.form.get("team_id")
        # ---------------- VERIFY TEAM BELONGS TO ACTIVE BATCH ----------------
        if team_id:

            execute(
                cur,
                "SELECT id FROM teams WHERE id=%s AND batch_id=%s",
                (team_id, active_batch_id)
            )

            active_team = cur.fetchone()

            if not active_team:
                flash("This team does not belong to the active batch.")
                return redirect(url_for("admin_teams"))
        # -------- TRANSFER TEAM (SUPER ADMIN ONLY) --------
        if action == "transfer_department":

            # 🔒 Block department admin
            if session.get("admin_role") != "super_admin":
                flash("Only Super Admin can move teams ❌")
                return redirect(url_for("admin_teams"))

            new_department = request.form.get("department")

            if team_id and new_department:

                execute(cur, """
                    UPDATE teams
                    SET assigned_department = ?,
                        leader_department = ?
                    WHERE id = ?
                """, (new_department, new_department, team_id))

                con.commit()

                flash("Team transferred successfully ✅")

        # -------- DELETE TEAM --------
        elif action == "delete_team":

            if team_id:

                execute(cur, "DELETE FROM team_faculty WHERE team_id=?", (team_id,))
                execute(cur, "DELETE FROM team_members WHERE team_id=?", (team_id,))
                execute(cur, "DELETE FROM teams WHERE id=?", (team_id,))

                con.commit()

                flash("Team unlocked and removed successfully ✅ Problem available again.")

        return redirect(url_for("admin_teams"))

    # ---------------- ROLE FILTER ----------------
    where = ["t.batch_id=%s"]
    params = [active_batch_id]

    if session.get("admin_role") == "admin":
        where.append("COALESCE(t.assigned_department,t.leader_department)=?")
        params.append(session.get("admin_department"))

    where_sql = " WHERE " + " AND ".join(where) if where else ""

    # ---------------- FETCH TEAMS ----------------
    execute(cur, f"""
        SELECT
            t.id AS team_id,
            t.team_name,
            COALESCE(t.assigned_department,t.leader_department) AS assigned_department,
            t.leader_section,
            p.title AS problem_title,
            t.leader_name,
            t.leader_usn,
            t.leader_phone,

            tf.faculty_id,
            f.name AS faculty_name,
            f.email AS faculty_email,
            f.department AS faculty_department

        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        LEFT JOIN team_faculty tf ON t.id = tf.team_id
        LEFT JOIN faculty f ON tf.faculty_id = f.id

        {where_sql}

        ORDER BY p.title, t.team_name
    """, params)

    teams = cur.fetchall()

    # ---------------- FETCH MEMBERS ----------------
    execute(cur, f"""
        SELECT
            tm.team_id,
            tm.member_name,
            tm.usn,
            tm.department
        FROM team_members tm
        JOIN teams t ON tm.team_id = t.id
        {where_sql}
        ORDER BY tm.team_id, tm.id
    """, params)

    members_rows = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    # ---------------- BUILD MEMBER MAP ----------------
    members_map = {}

    for m in members_rows:
        members_map.setdefault(m["team_id"], []).append({
            "member_name": m["member_name"],
            "usn": m["usn"],
            "department": m["department"]
        })

    # ---------------- FINAL ROWS ----------------
    rows = []

    for t in teams:

        tid = t["team_id"]

        member_list = members_map.get(tid, [])

        if member_list:
            members_text = " | ".join(
                f"{m['member_name']} ({m['usn']}, {m['department']})"
                for m in member_list
            )
        else:
            members_text = "-"

        # ✅ FIX: show cross-department faculty properly
        if t["faculty_id"] and not t["faculty_name"]:
            faculty_text = "Assigned (External Department)"
        elif t["faculty_name"]:
            faculty_text = f"{t['faculty_name']} ({t['faculty_department']}) - {t['faculty_email']}"
        else:
            faculty_text = "Not Assigned"

        rows.append({
            "team_id": tid,
            "team_name": t["team_name"],
            "leader_department": t["assigned_department"],
            "leader_section": t["leader_section"],
            "problem_title": t["problem_title"],
            "leader_name": t["leader_name"],
            "leader_usn": t["leader_usn"],
            "leader_phone": t["leader_phone"],
            "members_text": members_text,
            "faculty_text": faculty_text
        })

    return render_template(
        "admin_teams.html",
        rows=rows,
        view_batch=view_batch,
        active_page="teams"
    )
@app.route("/admin/export-teams")
def admin_export_teams():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    # ---------------- ROLE-BASED FILTER ----------------
    where = ["t.batch_id=%s"]
    params = [active_batch_id]

    # Department admin should see ONLY their department
    if session.get("admin_role") == "admin":
        where.append("t.leader_department = ?")
        params.append(session.get("admin_department"))

    where_sql = " WHERE " + " AND ".join(where) if where else ""

    # ---------------- FETCH TEAMS + PROBLEM + FACULTY ----------------
    execute(cur,f"""
        SELECT
            t.id AS team_id,
            t.team_name,
            t.leader_department,
            t.leader_section,
            p.title AS problem_title,
            t.leader_name,
            t.leader_usn,
            t.leader_phone,

            f.name AS faculty_name,
            f.email AS faculty_email,
            f.department AS faculty_department
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        LEFT JOIN team_faculty tf ON t.id = tf.team_id
        LEFT JOIN faculty f ON tf.faculty_id = f.id
        {where_sql}
        ORDER BY p.title, t.team_name
    """, params)

    teams = cur.fetchall()

    # ---------------- FETCH TEAM MEMBERS ----------------
    execute(cur,"""
        SELECT tm.team_id, tm.member_name, tm.usn, tm.department
        FROM team_members tm
        JOIN teams t ON tm.team_id = t.id
        WHERE t.batch_id = ?
        ORDER BY tm.team_id, tm.id
    """, (active_batch_id,))
    members_rows = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    # ---------------- BUILD MEMBERS MAP ----------------
    members_map = {}
    for m in members_rows:
        tid = m["team_id"]
        members_map.setdefault(tid, []).append(
            f"{m['member_name']} ({m['usn']}, {m['department']})"
        )

    # ---------------- BUILD EXCEL ROWS ----------------
    export_rows = []
    for t in teams:
        tid = t["team_id"]

        members_text = " | ".join(members_map.get(tid, [])) if members_map.get(tid) else "-"

        if t["faculty_name"]:
            faculty_text = f"{t['faculty_name']} ({t['faculty_department']}) - {t['faculty_email']}"
        else:
            faculty_text = "Not Assigned"

        export_rows.append({
            "Team Name": t["team_name"],
            "Department": t["leader_department"],
            "Section": t["leader_section"],
            "Problem Title": t["problem_title"],
            "Leader Name": t["leader_name"],
            "Leader USN": t["leader_usn"],
            "Leader Phone": t["leader_phone"],
            "Team Members": members_text,
            "Faculty Guide": faculty_text
        })

    df = pd.DataFrame(export_rows)

    out_file = "Guide_Allocation_Report.xlsx"
    df.to_excel(out_file, index=False)

    return send_file(out_file, as_attachment=True)

@app.route("/dashboard")
def dashboard():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()
    # ---------------- ACTIVE BATCH ----------------
    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None

    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()

        flash("No active batch is configured.")
        return redirect(url_for("admin"))
    # ---------------- ROLE-BASED FILTER ----------------
    where = ["t.batch_id=%s"]
    params = [active_batch_id]

    if session.get("admin_role") == "admin":
        where.append("t.leader_department = %s")
        params.append(session.get("admin_department"))

    where_sql = " WHERE " + " AND ".join(where) if where else ""

    # ---------------- TOTAL TEAMS ----------------
    execute(cur, f"""
        SELECT COUNT(*)
        FROM teams t
        {where_sql}
    """, params)
    total_teams = list(cur.fetchone().values())[0]

    # ---------------- TOTAL PROBLEMS ----------------
    execute(
        cur,
        "SELECT COUNT(*) FROM problems WHERE batch_id=%s",
        (active_batch_id,)
    )
    total_problems = list(cur.fetchone().values())[0]

    # ---------------- TEAMS PER DEPARTMENT ----------------
    execute(cur, f"""
        SELECT t.leader_department, COUNT(*)
        FROM teams t
        {where_sql}
        GROUP BY t.leader_department
        ORDER BY COUNT(*) DESC
    """, params)
    dept_data = [(r[list(r.keys())[0]], r[list(r.keys())[1]]) for r in cur.fetchall()]

    # ---------------- TEAMS BY CATEGORY ----------------
    execute(cur, f"""
        SELECT p.category, COUNT(*)
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        {where_sql}
        GROUP BY p.category
        ORDER BY COUNT(*) DESC
    """, params)
    type_data = [(r[list(r.keys())[0]], r[list(r.keys())[1]]) for r in cur.fetchall()]

    # ---------------- DOMAIN / THEME DISTRIBUTION ----------------
    execute(cur, f"""
        SELECT p.domain_theme, COUNT(*)
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        {where_sql}
        GROUP BY p.domain_theme
        ORDER BY COUNT(*) DESC
    """, params)
    domain_data = [(r[list(r.keys())[0]], r[list(r.keys())[1]]) for r in cur.fetchall()]

    # ---------------- NOT ASSIGNED TEAMS ----------------
    execute(cur, f"""
        SELECT COUNT(*)
        FROM teams t
        LEFT JOIN team_faculty tf ON t.id = tf.team_id
        {where_sql}
        AND tf.faculty_id IS NULL
    """, params)
    not_assigned_count = list(cur.fetchone().values())[0]

    # ---------------- PENDING WEEKLY PROGRESS ----------------
    execute(cur, f"""
        SELECT COUNT(*)
        FROM weekly_progress wp
        JOIN teams t ON wp.team_id = t.id
        {where_sql}
        AND wp.status = 'Pending'
    """, params)
    pending_progress_count = list(cur.fetchone().values())[0]

    # ---------------- FACULTY WISE ASSIGNMENT ----------------
    execute(cur, f"""
        SELECT f.name, COUNT(tf.team_id)
        FROM faculty f
        LEFT JOIN team_faculty tf ON f.id = tf.faculty_id
        LEFT JOIN teams t ON tf.team_id = t.id
        {where_sql}
        GROUP BY f.name
        ORDER BY COUNT(tf.team_id) DESC
    """, params)
    faculty_data = [(r[list(r.keys())[0]], r[list(r.keys())[1]]) for r in cur.fetchall()]

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "dashboard.html",
        total_teams=total_teams,
        total_problems=total_problems,
        dept_data=dept_data,
        type_data=type_data,
        domain_data=domain_data,
        faculty_data=faculty_data,
        not_assigned_count=not_assigned_count,
        pending_progress_count=pending_progress_count,
        view_batch=view_batch,
        active_page="dashboard"
    )


@app.route("/export")
@app.route("/export")
def export():
    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    query = """
    SELECT
        t.team_name,
        t.department,
        t.section,

        t.leader_name,
        t.leader_usn,
        t.leader_email,
        t.leader_phone,

        p.title AS problem_title,
        p.year AS problem_year,

        m.member_name,
        m.usn AS member_usn,
        m.email AS member_email,
        m.phone AS member_phone

    FROM teams t
    JOIN problems p ON t.problem_id = p.id
    LEFT JOIN team_members m ON t.id = m.team_id
    WHERE t.batch_id = %s

    ORDER BY p.title, t.team_name
    """
    df = pd.read_sql(query, con, params=[active_batch_id])
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    file_name = "rnsit_multidisciplinary_project_registrations.xlsx"
    df.to_excel(file_name, index=False)

    return send_file(file_name, as_attachment=True)

@app.route("/admin/logout")
def admin_logout():
    session.pop("admin_logged_in", None)
    session.pop("admin_view_batch_id", None)
    session.pop("admin_view_batch_name", None)
    session.pop("admin_view_academic_year", None)
    session.pop("admin_view_batch_status", None)
    session.pop("admin_batches", None)
    flash("Logged out successfully")
    return redirect(url_for("admin"))

@app.route("/admin/assignments", methods=["GET", "POST"])
def admin_assignments():

    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    # ---------------- SAVE ASSIGNMENTS ----------------
    if request.method == "POST":

        if is_admin_batch_read_only(view_batch):
            if pg_pool:
                release_db_connection(con)
            else:
                con.close()
            flash("Historical batch is read-only. Select the active batch to make changes.")
            return redirect(url_for("admin_assignments"))

        team_ids = request.form.getlist("team_id")
        updated = 0
        skipped = 0

        for team_id in team_ids:

            faculty_id = request.form.get(f"faculty_{team_id}")
            if not faculty_id:
                continue

            # 🔒 VERIFY TEAM BELONGS TO ACTIVE BATCH
            execute(cur, """
                SELECT id
                FROM teams
                WHERE id=%s AND batch_id=%s
            """, (team_id, active_batch_id))

            if not cur.fetchone():
                skipped += 1
                continue

            # 🔒 CHECK CURRENT LOAD OF FACULTY
            execute(cur, """
                SELECT COUNT(*)
                FROM team_faculty tf
                JOIN teams t ON tf.team_id = t.id
                WHERE tf.faculty_id = %s
                  AND tf.team_id != %s
                  AND t.batch_id = %s
            """, (faculty_id, team_id, active_batch_id))

            assigned_count = list(cur.fetchone().values())[0]

            # 🚫 LIMIT = 5 TEAMS PER FACULTY
            if assigned_count >= 5:
                skipped += 1
                continue

            # ✅ UPSERT (POSTGRESQL FIX)
            execute(cur, """
                INSERT INTO team_faculty (team_id, faculty_id)
                VALUES (%s, %s)
                ON CONFLICT (team_id)
                DO UPDATE SET faculty_id = EXCLUDED.faculty_id
            """, (team_id, faculty_id))

            updated += 1

        con.commit()

        if skipped > 0:
            flash(
                f"{updated} assignment(s) saved ✅ | "
                f"{skipped} skipped ❌ (Faculty already has 5 teams)",
                "warning"
            )
        else:
            flash(f"{updated} assignment(s) saved successfully ✅", "success")

        return redirect(url_for("admin_assignments"))

    # ---------------- FILTER INPUTS ----------------
    search = request.args.get("search", "").strip().lower()
    dept_filter = request.args.get("dept", "").strip()
    faculty_filter = request.args.get("faculty", "").strip()
    problem_filter = request.args.get("problem", "").strip()

    page = int(request.args.get("page", 1))
    per_page = 25
    offset = (page - 1) * per_page

    # ---------------- FACULTY LIST ----------------
    if session.get("admin_role") == "admin":
        execute(cur, """
            SELECT id, name, email, department
            FROM faculty
            WHERE department=%s
            ORDER BY name
        """, (session.get("admin_department"),))
    else:
        execute(cur, """
            SELECT id, name, email, department
            FROM faculty
            ORDER BY name
        """)

    faculty_list = cur.fetchall()

    # ---------------- PROBLEM LIST ----------------
    execute(
        cur,
        "SELECT DISTINCT title FROM problems WHERE batch_id=%s ORDER BY title",
        (active_batch_id,)
    )
    problems_list = [r["title"] for r in cur.fetchall()]

    departments_list = DEPARTMENTS

    # ---------------- WHERE CLAUSE ----------------
    where = ["t.batch_id=%s"]
    params = [active_batch_id]

    if session.get("admin_role") == "admin":
        where.append("COALESCE(t.assigned_department, t.leader_department) = %s")
        params.append(session.get("admin_department"))

    if session.get("admin_role") == "super_admin" and dept_filter:
        where.append("COALESCE(t.assigned_department, t.leader_department) = %s")
        params.append(dept_filter)

    if faculty_filter:
        if faculty_filter == "NOT_ASSIGNED":
            where.append("tf.faculty_id IS NULL")
        else:
            where.append("tf.faculty_id = %s")
            params.append(faculty_filter)

    if problem_filter:
        where.append("p.title = %s")
        params.append(problem_filter)

    if search:
        where.append("""
            (
              LOWER(t.team_name) LIKE %s
              OR LOWER(t.leader_usn) LIKE %s
              OR LOWER(p.title) LIKE %s
            )
        """)
        params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])

    where_sql = " WHERE " + " AND ".join(where) if where else ""

    # ---------------- TOTAL COUNT ----------------
    execute(cur, f"""
        SELECT COUNT(*)
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        LEFT JOIN team_faculty tf ON t.id = tf.team_id
        {where_sql}
    """, params)

    total_rows = list(cur.fetchone().values())[0]
    total_pages = max(1, (total_rows + per_page - 1) // per_page)

    # ---------------- FETCH DATA ----------------
    execute(cur, f"""
        SELECT
            t.id AS team_id,
            t.team_name,
            t.leader_usn,
            t.leader_name,
            COALESCE(t.assigned_department, t.leader_department) AS leader_department,
            p.title AS problem_title,
            p.year AS problem_year,
            tf.faculty_id AS assigned_faculty_id
        FROM teams t
        JOIN problems p ON t.problem_id = p.id
        LEFT JOIN team_faculty tf ON t.id = tf.team_id
        {where_sql}
        ORDER BY p.title, t.team_name
        LIMIT %s OFFSET %s
    """, params + [per_page, offset])

    teams = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_assignments.html",
        teams=teams,
        faculty_list=faculty_list,
        problems_list=problems_list,
        departments_list=departments_list,
        view_batch=view_batch,
        active_page="assignments",
        search=search,
        dept_filter=dept_filter,
        faculty_filter=faculty_filter,
        problem_filter=problem_filter,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_rows=total_rows
    )
@app.route("/admin/export-assignments")
def export_assignments():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    # Read filters from query params (same as assignment page)
    q = request.args.get("q", "").strip()
    department = request.args.get("department", "").strip()
    faculty_id = request.args.get("faculty_id", "").strip()
    problem_id = request.args.get("problem_id", "").strip()
    only_unassigned = request.args.get("only_unassigned", "").strip()  # "1" means only unassigned

    con = db()
    cur = con.cursor()

    view_batch = get_admin_view_batch(cur)
    active_batch_id = view_batch["id"] if view_batch else None
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("admin"))

    base_query = """
    SELECT
        t.id AS team_id,
        t.team_name,
        t.leader_name,
        t.leader_usn,
        t.leader_email,
        t.leader_phone,
        t.leader_department,
        t.leader_section,

        p.title AS problem_title,
        p.year AS problem_year,

        f.name AS faculty_name,
        f.email AS faculty_email,
        f.department AS faculty_department,

        CASE
            WHEN tf.faculty_id IS NULL THEN 'Not Assigned'
            ELSE 'Assigned'
        END AS assignment_status

    FROM teams t
    JOIN problems p ON t.problem_id = p.id
    LEFT JOIN team_faculty tf ON tf.team_id = t.id
    LEFT JOIN faculty f ON f.id = tf.faculty_id
    WHERE t.batch_id = ?
    """

    params = [active_batch_id]

    # Search filter
    if q:
        base_query += """
        AND (
            LOWER(t.team_name) LIKE ?
            OR LOWER(t.leader_name) LIKE ?
            OR LOWER(t.leader_usn) LIKE ?
            OR LOWER(p.title) LIKE ?
        )
        """
        like_q = f"%{q.lower()}%"
        params.extend([like_q, like_q, like_q, like_q])

    # Department filter (leader department)
    if department:
        base_query += " AND t.leader_department = ? "
        params.append(department)

    # Faculty filter
    if faculty_id:
        base_query += " AND tf.faculty_id = ? "
        params.append(faculty_id)

    # Problem filter
    if problem_id:
        base_query += " AND t.problem_id = ? "
        params.append(problem_id)

    # Only unassigned filter
    if only_unassigned == "1":
        base_query += " AND tf.faculty_id IS NULL "

    base_query += """
    ORDER BY assignment_status DESC, faculty_name, p.title, t.team_name
    """

    df = pd.read_sql(base_query, con, params=params)
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    # File name based on export type
    if only_unassigned == "1":
        file_name = "faculty_assignments_not_assigned.xlsx"
    else:
        file_name = "faculty_assignments_filtered.xlsx"

    df.to_excel(file_name, index=False)
    return send_file(file_name, as_attachment=True)

@app.route("/student/chat", methods=["GET", "POST"])
def student_chat():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    usn = session["student_usn"]

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("student_login"))

    # Find team_id (leader or member)
    execute(cur,"SELECT id, team_name, leader_name FROM teams WHERE leader_usn=? AND batch_id=?", (usn, active_batch_id))
    team = cur.fetchone()

    if not team:
        execute(cur,"""
            SELECT t.id, t.team_name, t.leader_name
            FROM team_members m
            JOIN teams t ON m.team_id = t.id
            WHERE m.usn=?
              AND t.batch_id=?
        """, (usn, active_batch_id))
        team = cur.fetchone()

    if not team:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("You are not part of any registered team.")
        return redirect(url_for("student_home"))

    team_id = team["id"]

    # Check faculty assigned
    execute(cur,"""
        SELECT f.name, f.email, f.department
        FROM team_faculty tf
        JOIN faculty f ON tf.faculty_id = f.id
        WHERE tf.team_id=?
    """, (team_id,))
    faculty = cur.fetchone()

    if not faculty:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Faculty guide not assigned yet. Chat will be available after assignment.")
        return redirect(url_for("student_my_project"))

    # Send message
    if request.method == "POST":
        msg = request.form.get("message", "").strip()
        if msg:
            execute(cur,"""
                INSERT INTO chat_messages(team_id, sender_role, sender_name, message)
                VALUES (?,?,?,?)
            """, (team_id, "student", usn, msg))
            con.commit()
        return redirect(url_for("student_chat"))

    # Fetch chat history
    execute(cur,"""
        SELECT * FROM chat_messages
        WHERE team_id=?
        ORDER BY sent_at ASC
    """, (team_id,))
    messages = cur.fetchall()

    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "student_chat.html",
        team=team,
        faculty=faculty,
        messages=messages
    )

@app.route("/admin/notices", methods=["GET", "POST"])
def admin_notices():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()

    # -------- ADD NOTICE (SUPER ADMIN ONLY) --------
    if request.method == "POST" and session.get("admin_role") == "super_admin":
        title = request.form.get("title", "").strip()
        content = request.form.get("content", "").strip()
        department = request.form.get("department") or None

        if not title or not content:
            flash("Title and content required.")
            return redirect(request.url)

        execute(cur,"""
            INSERT INTO notices(title, content, department, created_by)
            VALUES (?,?,?,?)
        """, (title, content, department, session.get("admin_email")))

        con.commit()
        flash("Notice published successfully ✅")

    # -------- FETCH NOTICES (ROLE AWARE) --------
    if session.get("admin_role") == "admin":
        execute(cur,"""
            SELECT * FROM notices
            WHERE department IS NULL OR department=?
            ORDER BY created_at DESC
        """, (session.get("admin_department"),))
    else:
        execute(cur,"SELECT * FROM notices ORDER BY created_at DESC")

    notices = cur.fetchall()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "admin_notices.html",
        notices=notices,
        active_page="notices"
    )

@app.route("/student/notices")
def student_notices():
    if not session.get("student_usn"):
        return redirect(url_for("student_login"))

    con = db()
    cur = con.cursor()

    # Students see global notices (and can extend later to dept)
    execute(cur,"""
        SELECT title, content, created_at 
        FROM notices 
        WHERE is_active=1 
        ORDER BY created_at DESC
    """)

    notices = cur.fetchall()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "student_notices.html",
        notices=notices
    )
@app.route("/faculty/notices")
def faculty_notices():
    if not session.get("faculty_id"):
        return redirect(url_for("faculty_login"))

    dept = session.get("faculty_department")

    con = db()
    cur = con.cursor()

    # Faculty see global + their department notices
    execute(cur,"""
        SELECT title, content, created_at, department
        FROM notices
        WHERE is_active=1
          AND (department IS NULL OR department=?)
        ORDER BY created_at DESC
    """, (dept,))

    notices = cur.fetchall()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    return render_template(
        "faculty_notices.html",
        notices=notices
    )

@app.route("/admin/notices/delete/<int:nid>")
def delete_notice(nid):
    if not session.get("admin_logged_in") or session.get("admin_role") != "super_admin":
        return redirect(url_for("admin"))

    con = db()
    cur = con.cursor()
    execute(cur,"DELETE FROM notices WHERE id=?", (nid,))
    con.commit()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    flash("Notice deleted successfully ❌")
    return redirect(url_for("admin_notices"))

@app.route("/faculty/chat/<int:team_id>", methods=["GET", "POST"])
def faculty_chat(team_id):
    if not session.get("faculty_id"):
        return redirect(url_for("faculty_login"))

    faculty_id = session["faculty_id"]

    con = db()
    cur = con.cursor()

    active_batch_id = get_active_batch_id(cur)
    if not active_batch_id:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("No active batch is configured.")
        return redirect(url_for("faculty_login"))

    # Ensure this team belongs to this faculty
    execute(cur,"""
        SELECT t.id, t.team_name, t.leader_name, t.leader_usn
        FROM team_faculty tf
        JOIN teams t ON tf.team_id = t.id
        WHERE tf.faculty_id=?
          AND tf.team_id=?
          AND t.batch_id=?
    """, (faculty_id, team_id, active_batch_id))
    team = cur.fetchone()

    if not team:
        if pg_pool:
            release_db_connection(con)
        else:
            con.close()
        flash("Unauthorized access.")
        return redirect(url_for("faculty_dashboard"))

    # Send message
    if request.method == "POST":
        msg = request.form.get("message", "").strip()
        if msg:
            execute(cur,"""
                INSERT INTO chat_messages(team_id, sender_role, sender_name, message)
                VALUES (?,?,?,?)
            """, (team_id, "faculty", session.get("faculty_name", "Faculty"), msg))
            con.commit()
        return redirect(url_for("faculty_chat", team_id=team_id))

    # Fetch chat history
    execute(cur,"""
        SELECT * FROM chat_messages
        WHERE team_id=?
        ORDER BY sent_at ASC
    """, (team_id,))
    messages = cur.fetchall()

    con.close()

    return render_template(
        "faculty_chat.html",
        team=team,
        messages=messages
    )



if __name__ == "__main__":
    con = db()
    cur = con.cursor()

    # ---------------- CREATE TABLES (POSTGRES SAFE) ----------------

    cur.execute("""
    CREATE TABLE IF NOT EXISTS problems (
        id SERIAL PRIMARY KEY,
        year TEXT,
        title TEXT,
        category TEXT,
        domain_theme TEXT,
        max_teams INTEGER DEFAULT 1,
        problem_description TEXT,
        problem_details TEXT,
        expected_outcome TEXT,
        locked INTEGER DEFAULT 0
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS teams (
        id SERIAL PRIMARY KEY,
        team_name TEXT,
        leader_name TEXT,
        leader_usn TEXT UNIQUE,
        leader_email TEXT,
        leader_phone TEXT,
        leader_department TEXT,
        leader_section TEXT,
        problem_id INTEGER REFERENCES problems(id),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS team_members (
        id SERIAL PRIMARY KEY,
        team_id INTEGER REFERENCES teams(id),
        member_name TEXT,
        usn TEXT UNIQUE,
        email TEXT,
        phone TEXT,
        department TEXT,
        section TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS students (
        id SERIAL PRIMARY KEY,
        usn TEXT UNIQUE,
        email TEXT UNIQUE,
        password_hash TEXT,
        name TEXT,
        department TEXT,
        section TEXT,
        must_reset_password INTEGER DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS project_details (
        id SERIAL PRIMARY KEY,
        team_id INTEGER UNIQUE REFERENCES teams(id),
        abstract TEXT,
        objectives TEXT,
        tech_stack TEXT,
        methodology TEXT,
        modules TEXT,
        dataset_or_inputs TEXT,
        expected_output TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS weekly_progress (
        id SERIAL PRIMARY KEY,
        team_id INTEGER REFERENCES teams(id),
        week_no INTEGER,
        progress TEXT,
        submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        faculty_remark TEXT,
        status TEXT DEFAULT 'Pending'
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS faculty (
        id SERIAL PRIMARY KEY,
        name TEXT,
        email TEXT UNIQUE,
        password_hash TEXT,
        department TEXT,
        must_reset_password INTEGER DEFAULT 1,
        updated_at TIMESTAMP
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS team_faculty (
        team_id INTEGER UNIQUE REFERENCES teams(id),
        faculty_id INTEGER REFERENCES faculty(id)
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS chat_messages (
        id SERIAL PRIMARY KEY,
        team_id INTEGER REFERENCES teams(id),
        sender_role TEXT,
        sender_name TEXT,
        message TEXT,
        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS admins (
        id SERIAL PRIMARY KEY,
        name TEXT,
        email TEXT UNIQUE,
        password_hash TEXT,
        role TEXT CHECK(role IN ('super_admin','admin')),
        department TEXT,
        must_reset_password INTEGER DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS notices (
        id SERIAL PRIMARY KEY,
        title TEXT,
        content TEXT,
        department TEXT,
        target_department TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        created_by TEXT,
        expires_at TIMESTAMP,
        is_active INTEGER DEFAULT 1
    )
    """)

    # 🔥 Ensure column exists even on old DB
    cur.execute("""
        ALTER TABLE notices
        ADD COLUMN IF NOT EXISTS target_department TEXT
    """)
    # ---------------- DEFAULT SETTINGS ----------------

    cur.execute("""
        INSERT INTO settings(key,value)
        VALUES ('project_start_date','2026-02-02')
        ON CONFLICT (key) DO NOTHING
    """)
    try:
        cur.execute("""
            ALTER TABLE teams
            ADD COLUMN assigned_department TEXT
        """)
        con.commit()
    except:
        pass
    # ---------------- DEFAULT SUPER ADMIN ----------------

    from werkzeug.security import generate_password_hash

    cur.execute("""
        INSERT INTO admins (name,email,password_hash,role,must_reset_password)
        VALUES (%s,%s,%s,%s,0)
        ON CONFLICT (email) DO NOTHING
    """, (
        "Super Admin",
        ADMIN_USER,
        generate_password_hash(ADMIN_PASS),
        "super_admin"
    ))

    con.commit()
    if pg_pool:
        release_db_connection(con)
    else:
        con.close()

    print("✅ PostgreSQL schema initialized successfully")

    #port = int(os.environ.get("PORT", 5000))
    #app.run(host="0.0.0.0", port=port)
