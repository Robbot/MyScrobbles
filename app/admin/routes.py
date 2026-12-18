import os
import glob
import sqlite3
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta
from flask import Blueprint, render_template, request, jsonify, current_app, redirect, url_for, session
from functools import wraps
from . import admin_bp
from app.logging_config import get_logger
from app.db.notifications import get_notifications, dismiss_notification, dismiss_all_notifications, get_unread_count
from app.db.connections import get_db_connection
from app.services.migrate_entity_tables import ensure_entity_schema
from app.services.resolve_track_mismatch import (
    add_to_tracklist,
    keep_mismatch,
    list_mismatches,
    map_mismatch,
)

logger = get_logger(__name__)

# Default: keep logs for 30 days
DEFAULT_LOG_RETENTION_DAYS = 30


def is_database_column_editable(column):
    """Return whether the admin database editor may update a column."""
    return (
        column not in ('id', 'rowid', 'mbid')
        and not column.endswith('_mbid')
    )


def is_localhost_allowed(remote_addr):
    """Check if the request is from localhost or local network."""
    if not remote_addr:
        return False

    # Allow localhost variants
    localhost_addrs = {
        '127.0.0.1',
        'localhost',
        '::1',
    }

    if remote_addr in localhost_addrs:
        return True

    # Allow local network (192.168.x.x)
    if remote_addr.startswith('192.168.'):
        return True

    # Allow 10.x.x.x (private network)
    if remote_addr.startswith('10.'):
        return True

    return False


def require_localhost(f):
    """Decorator to restrict access to localhost only."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        remote_addr = request.remote_addr

        if not is_localhost_allowed(remote_addr):
            logger.warning(f"Admin access denied from {remote_addr}")

            # Return JSON for API requests, HTML for browser requests
            if request.path.startswith('/admin/database/execute') or request.path.startswith('/admin/notifications/') or request.path == '/admin/sync' or request.path == '/admin/logs/cleanup' or request.path == '/admin/database/update':
                return jsonify({
                    "error": "Access denied",
                    "message": "Admin panel is only accessible from localhost or local network (192.168.x.x or 10.x.x.x)"
                }), 403
            else:
                return render_template("admin/access_denied.html"), 403

        return f(*args, **kwargs)
    return decorated_function


def get_admin_csrf_token():
    """Return the session-bound token used by admin mutation requests."""
    token = session.get("admin_csrf_token")
    if token is None:
        token = secrets.token_urlsafe(32)
        session["admin_csrf_token"] = token
    return token


def require_admin_csrf(f):
    """Reject admin POST requests without a valid session-bound CSRF token."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
        expected = session.get("admin_csrf_token")

        if not supplied or not expected or not secrets.compare_digest(supplied, expected):
            logger.warning(
                "Rejected admin request with invalid CSRF token: endpoint=%s remote=%s",
                request.endpoint,
                request.remote_addr,
            )
            return jsonify({"error": "Invalid or missing CSRF token"}), 403

        return f(*args, **kwargs)
    return decorated_function


@admin_bp.app_context_processor
def inject_admin_csrf_token():
    """Expose a lazy CSRF token helper to admin templates."""
    return {"admin_csrf_token": get_admin_csrf_token}


def cleanup_old_logs(logs_dir, retention_days=DEFAULT_LOG_RETENTION_DAYS):
    """
    Remove log files older than the specified retention period.

    Args:
        logs_dir: Path to the logs directory
        retention_days: Number of days to keep logs (default: 30)

    Returns:
        dict: Summary of cleanup operation
    """
    if not os.path.exists(logs_dir):
        return {"deleted": 0, "freed_bytes": 0, "errors": []}

    cutoff_date = datetime.now() - timedelta(days=retention_days)
    deleted_files = []
    errors = []
    freed_bytes = 0

    for log_file in glob.glob(os.path.join(logs_dir, 'app_*.log')):
        try:
            # Extract date from filename (app_YYYYMMDD.log)
            basename = os.path.basename(log_file)
            date_str = basename.replace('app_', '').replace('.log', '')

            try:
                file_date = datetime.strptime(date_str, '%Y%m%d')

                # Skip if file is newer than cutoff
                if file_date >= cutoff_date:
                    continue

                # Delete old file
                file_size = os.path.getsize(log_file)
                os.remove(log_file)
                deleted_files.append(basename)
                freed_bytes += file_size
                logger.info(f"Deleted old log file: {basename}")

            except ValueError:
                # Filename doesn't match expected pattern, skip
                continue

        except Exception as e:
            errors.append(f"{basename}: {str(e)}")
            logger.error(f"Error deleting log file {log_file}: {e}")

    return {
        "deleted": len(deleted_files),
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "errors": errors
    }


@admin_bp.route("/admin")
@require_localhost
def admin_dashboard():
    """Admin dashboard with overview and quick actions."""
    # Get database info
    db_path = current_app.config.get('DATABASE_PATH', 'files/lastfmstats.sqlite')

    db_info = {
        "path": db_path,
        "exists": os.path.exists(db_path),
        "size": None
    }

    if os.path.exists(db_path):
        db_info["size"] = os.path.getsize(db_path)
        try:
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            # Get table counts
            tables = {}
            for table in ['scrobble', 'album_art', 'album_tracks']:
                cursor.execute(f"SELECT COUNT(*) FROM {table}")
                tables[table] = cursor.fetchone()[0]

            db_info["tables"] = tables
            conn.close()
        except sqlite3.Error as e:
            db_info["error"] = str(e)

    # Get log files info
    logs_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'logs')
    log_files = []

    if os.path.exists(logs_dir):
        for log_file in sorted(glob.glob(os.path.join(logs_dir, 'app_*.log')), reverse=True):
            stat = os.stat(log_file)
            log_files.append({
                "name": os.path.basename(log_file),
                "path": log_file,
                "size": stat.st_size,
                "modified": stat.st_mtime
            })

    # Get sync log if exists
    sync_log = os.path.join(logs_dir, 'sync_cron.log')
    sync_log_info = None
    if os.path.exists(sync_log):
        stat = os.stat(sync_log)
        sync_log_info = {
            "name": os.path.basename(sync_log),
            "path": sync_log,
            "size": stat.st_size,
            "modified": stat.st_mtime
        }

    return render_template("admin/dashboard.html",
                           db_info=db_info,
                           log_files=log_files,
                           sync_log=sync_log_info,
                           unread_count=get_unread_count())


@admin_bp.route("/admin/logs")
@require_localhost
def admin_logs():
    """View log files."""
    log_name = request.args.get('file', '')
    logs_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'logs')

    # List all log files
    log_files = []
    if os.path.exists(logs_dir):
        for log_file in sorted(glob.glob(os.path.join(logs_dir, '*.log')), reverse=True):
            stat = os.stat(log_file)
            log_files.append({
                "name": os.path.basename(log_file),
                "size": stat.st_size,
                "modified": stat.st_mtime
            })

    content = None
    current_log = None
    lines = 100  # Default lines to show

    if log_name:
        # Sanitize the log name to prevent directory traversal
        log_name = os.path.basename(log_name)
        log_path = os.path.join(logs_dir, log_name)

        if os.path.exists(log_path) and log_path.endswith('.log'):
            current_log = log_name
            lines = request.args.get('lines', 100, type=int)
            lines = max(10, min(10000, lines))  # Limit between 10 and 10000 lines

            try:
                with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
                    # Read last N lines and reverse to show newest first
                    all_lines = f.readlines()
                    content = all_lines[-lines:][::-1] if len(all_lines) > lines else all_lines[::-1]
            except Exception as e:
                content = [f"Error reading log file: {str(e)}\n"]

    return render_template("admin/logs.html",
                           log_files=log_files,
                           current_log=current_log,
                           content=content,
                           lines=lines,
                           unread_count=get_unread_count())


@admin_bp.route("/admin/database")
@require_localhost
def admin_database():
    """Database browser and editor."""
    db_path = current_app.config.get('DATABASE_PATH', 'files/lastfmstats.sqlite')

    if not os.path.exists(db_path):
        return render_template("admin/database.html", error="Database file not found", unread_count=get_unread_count())

    table = request.args.get('table', 'scrobble')
    page = request.args.get('page', 1, type=int)
    per_page = 50
    offset = (page - 1) * per_page

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Get list of tables
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    tables = [row[0] for row in cursor.fetchall()]

    # Validate table name
    if table not in tables:
        table = tables[0] if tables else 'scrobble'

    # Get table schema
    cursor.execute(f"PRAGMA table_info({table})")
    columns = [row['name'] for row in cursor.fetchall()]
    editable_columns = [col for col in columns if is_database_column_editable(col)]

    # Get total count
    cursor.execute(f"SELECT COUNT(*) as count FROM {table}")
    total_count = cursor.fetchone()['count']
    total_pages = (total_count + per_page - 1) // per_page

    # Get data with pagination (include rowid for editing)
    # Select rowid with explicit alias to avoid being overwritten
    columns_str = ', '.join(columns)
    cursor.execute(f"SELECT rowid as rowid, {columns_str} FROM {table} ORDER BY rowid LIMIT ? OFFSET ?", (per_page, offset))
    rows = [dict(row) for row in cursor.fetchall()]

    conn.close()

    return render_template("admin/database.html",
                           tables=tables,
                           current_table=table,
                           columns=columns,
                           editable_columns=editable_columns,
                           rows=rows,
                           page=page,
                           total_pages=total_pages,
                           total_count=total_count,
                           unread_count=get_unread_count())


@admin_bp.route("/admin/database/execute", methods=['POST'])
@require_localhost
@require_admin_csrf
def admin_database_execute():
    """Execute a custom SQL query (read-only for safety)."""
    db_path = current_app.config.get('DATABASE_PATH', 'files/lastfmstats.sqlite')

    if not os.path.exists(db_path):
        return jsonify({"error": "Database file not found"}), 404

    query = request.form.get('query', '').strip()

    if not query:
        return jsonify({"error": "No query provided"}), 400

    # Safety check: only allow SELECT queries
    if not query.upper().startswith('SELECT'):
        return jsonify({"error": "Only SELECT queries are allowed for security"}), 400

    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(query)
        rows = cursor.fetchall()
        columns = [desc[0] for desc in cursor.description] if cursor.description else []
        conn.close()

        return jsonify({
            "success": True,
            "columns": columns,
            "editable_columns": [
                col for col in columns if is_database_column_editable(col)
            ],
            "rows": [dict(row) for row in rows],
            "count": len(rows)
        })
    except sqlite3.Error as e:
        logger.error(f"Database query error: {e}")
        return jsonify({"error": str(e)}), 400


@admin_bp.route("/admin/database/update", methods=['POST'])
@require_localhost
@require_admin_csrf
def admin_database_update():
    """Update a database record."""
    db_path = current_app.config.get('DATABASE_PATH', 'files/lastfmstats.sqlite')

    if not os.path.exists(db_path):
        return jsonify({"error": "Database file not found"}), 404

    table = request.form.get('table')
    rowid = request.form.get('rowid')

    if not table or not rowid:
        return jsonify({"error": "Table and rowid are required"}), 400

    # Validate table name to prevent SQL injection
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
    if not cursor.fetchone():
        conn.close()
        return jsonify({"error": "Invalid table name"}), 400

    # Get table schema
    cursor.execute(f"PRAGMA table_info({table})")
    columns_info = cursor.fetchall()
    editable_columns = [
        col[1] for col in columns_info if is_database_column_editable(col[1])
    ]

    try:
        # Only update fields the client actually submitted. An omitted field must
        # never be interpreted as a request to replace its value with an empty
        # string.
        submitted_columns = [
            col for col in editable_columns if col in request.form
        ]
        if not submitted_columns:
            conn.close()
            return jsonify({"error": "No editable fields provided"}), 400

        set_clauses = [f"{col} = ?" for col in submitted_columns]
        values = [request.form[col] for col in submitted_columns]

        query = f"UPDATE {table} SET {', '.join(set_clauses)} WHERE rowid = ?"
        values.append(rowid)

        cursor.execute(query, values)
        conn.commit()
        conn.close()

        logger.info(f"Updated rowid {rowid} in table {table}")

        return jsonify({
            "success": True,
            "message": f"Record {rowid} updated successfully"
        })

    except sqlite3.Error as e:
        conn.close()
        logger.error(f"Database update error: {e}")
        return jsonify({"error": str(e)}), 400


@admin_bp.route("/admin/sync", methods=['POST'])
@require_localhost
@require_admin_csrf
def admin_sync():
    """Trigger a Last.fm sync."""
    import subprocess

    try:
        result = subprocess.run(
            ['python', '-m', 'app.services.sync_lastfm'],
            capture_output=True,
            text=True,
            timeout=300  # 5 minute timeout
        )

        return jsonify({
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Sync timed out after 5 minutes"}), 500
    except Exception as e:
        logger.error(f"Sync error: {e}")
        return jsonify({"error": str(e)}), 500


@admin_bp.route("/admin/logs/cleanup", methods=['POST'])
@require_localhost
@require_admin_csrf
def admin_logs_cleanup():
    """Clean up old log files."""
    retention_days = request.json.get('days', DEFAULT_LOG_RETENTION_DAYS) if request.is_json else DEFAULT_LOG_RETENTION_DAYS

    # Validate retention days
    try:
        retention_days = int(retention_days)
        if retention_days < 1:
            retention_days = 1
        elif retention_days > 365:
            retention_days = 365
    except (ValueError, TypeError):
        retention_days = DEFAULT_LOG_RETENTION_DAYS

    logs_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'logs')
    result = cleanup_old_logs(logs_dir, retention_days)

    return jsonify({
        "success": True,
        "deleted": result["deleted"],
        "freed_bytes": result["freed_bytes"],
        "freed_mb": round(result["freed_bytes"] / 1024 / 1024, 2),
        "deleted_files": result["deleted_files"],
        "errors": result["errors"],
        "retention_days": retention_days
    })


@admin_bp.route("/admin/health")
@require_localhost
def admin_health():
    """Health check page with system status."""
    return render_template("admin/health.html", unread_count=get_unread_count())


@admin_bp.route("/admin/health/check")
@require_localhost
def admin_health_check():
    """API endpoint for health checks."""
    import requests
    import time
    from pathlib import Path

    status = {
        "timestamp": datetime.now().isoformat(),
        "checks": {}
    }

    # Check database connectivity
    db_status = {"status": "unknown", "message": "", "response_time_ms": 0}
    db_path = current_app.config.get('DATABASE_PATH', 'files/lastfmstats.sqlite')

    try:
        start_time = time.time()
        if os.path.exists(db_path):
            conn = sqlite3.connect(db_path)
            conn.execute("SELECT 1")
            conn.close()
            response_time = (time.time() - start_time) * 1000

            # Get database info
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM scrobble")
            scrobble_count = cursor.fetchone()[0]
            conn.close()

            db_status = {
                "status": "healthy",
                "message": f"Database connected ({scrobble_count:,} scrobbles)",
                "response_time_ms": round(response_time, 2)
            }
        else:
            db_status = {
                "status": "error",
                "message": "Database file not found",
                "response_time_ms": 0
            }
    except sqlite3.Error as e:
        db_status = {
            "status": "error",
            "message": str(e),
            "response_time_ms": 0
        }

    status["checks"]["database"] = db_status

    # Check Last.fm API availability
    api_status = {"status": "unknown", "message": "", "response_time_ms": 0}

    try:
        api_key = current_app.config.get("api_key", "")
        username = current_app.config.get("lastfm_username", "")

        if not api_key or not username:
            api_status = {
                "status": "warning",
                "message": "Last.fm credentials not configured",
                "response_time_ms": 0
            }
        else:
            start_time = time.time()
            # Test API with a simple user.getinfo call
            response = requests.get(
                "https://ws.audioscrobbler.com/2.0/",
                params={
                    "method": "user.getinfo",
                    "user": username,
                    "api_key": api_key,
                    "format": "json"
                },
                timeout=10
            )
            response_time = (time.time() - start_time) * 1000

            if response.status_code == 200:
                data = response.json()
                if "error" in data:
                    api_status = {
                        "status": "error",
                        "message": f"API error: {data.get('message', 'Unknown error')}",
                        "response_time_ms": round(response_time, 2)
                    }
                else:
                    user_data = data.get("user", {})
                    playcount_data = user_data.get("playcount")
                    # Playcount can be a string directly or a dict with #text key
                    if isinstance(playcount_data, dict):
                        playcount = playcount_data.get("#text", "N/A")
                    elif isinstance(playcount_data, str):
                        playcount = playcount_data
                    else:
                        playcount = "N/A"
                    api_status = {
                        "status": "healthy",
                        "message": f"Last.fm API connected (user: {username}, plays: {playcount})",
                        "response_time_ms": round(response_time, 2)
                    }
            else:
                api_status = {
                    "status": "error",
                    "message": f"HTTP {response.status_code}",
                    "response_time_ms": round(response_time, 2)
                }
    except requests.exceptions.Timeout:
        api_status = {
            "status": "error",
            "message": "Request timeout",
            "response_time_ms": 0
        }
    except requests.exceptions.RequestException as e:
        api_status = {
            "status": "error",
            "message": str(e),
            "response_time_ms": 0
        }
    except Exception as e:
        api_status = {
            "status": "error",
            "message": str(e),
            "response_time_ms": 0
        }

    status["checks"]["lastfm_api"] = api_status

    # Check application status
    app_status = {
        "status": "healthy",
        "message": "Application running",
        "details": {
            "python_version": f"{os.sys.version_info.major}.{os.sys.version_info.minor}.{os.sys.version_info.micro}",
            "flask_env": current_app.config.get("ENV", "production"),
            "lastfm_username": current_app.config.get("lastfm_username", "N/A")
        }
    }

    # Check log directory
    logs_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'logs')
    if os.path.exists(logs_dir):
        app_status["details"]["logs_directory"] = "accessible"
    else:
        app_status["details"]["logs_directory"] = "not accessible"

    # Check database file size
    if os.path.exists(db_path):
        db_size_mb = round(os.path.getsize(db_path) / 1024 / 1024, 2)
        app_status["details"]["database_size_mb"] = db_size_mb

    status["checks"]["application"] = app_status

    # Overall status
    all_statuses = [check["status"] for check in status["checks"].values()]
    if "error" in all_statuses:
        status["overall"] = "error"
    elif "warning" in all_statuses:
        status["overall"] = "warning"
    else:
        status["overall"] = "healthy"

    return jsonify(status)


@admin_bp.route("/admin/notifications")
@require_localhost
def admin_notifications():
    """View and manage notifications."""
    include_dismissed = request.args.get('dismissed', '0') == '1'
    severity_filter = request.args.get('severity')
    limit = request.args.get('limit', 100, type=int)
    limit = max(10, min(500, limit))  # Limit between 10 and 500

    notifications = get_notifications(
        include_dismissed=include_dismissed,
        limit=limit,
        severity_filter=severity_filter
    )

    track_mismatches = []
    if not include_dismissed:
        with get_db_connection() as conn:
            track_mismatches = list_mismatches(conn)
        if severity_filter:
            track_mismatches = [
                mismatch for mismatch in track_mismatches
                if mismatch.get("severity") == severity_filter
            ]

        # Active mismatch notifications are represented by the grouped,
        # actionable cards instead of appearing repeatedly in the flat list.
        notifications = [
            notification for notification in notifications
            if notification.get("type") != "track_mismatch"
        ]

    unread_count = get_unread_count()

    return render_template(
        "admin/notifications.html",
        notifications=notifications,
        track_mismatches=track_mismatches,
        unread_count=unread_count,
        include_dismissed=include_dismissed,
        severity_filter=severity_filter
    )


@admin_bp.route(
    "/admin/notifications/<int:notification_id>/resolve", methods=['POST']
)
@require_localhost
@require_admin_csrf
def admin_resolve_track_mismatch(notification_id):
    """Preview or apply a schema-aware track mismatch resolution."""
    payload = request.get_json(silent=True) or {}
    action = payload.get("action")
    apply_resolution = payload.get("apply") is True

    try:
        with get_db_connection() as conn:
            ensure_entity_schema(conn)

            if action == "map":
                canonical_track = str(payload.get("canonical_track") or "").strip()
                if not canonical_track:
                    raise ValueError("Select a canonical track before mapping")
                result = map_mismatch(
                    conn,
                    notification_id,
                    canonical_track,
                    dry_run=not apply_resolution,
                )
            elif action == "add":
                track_number = payload.get("track_number")
                if isinstance(track_number, bool):
                    raise ValueError("Track number must be a positive integer")
                try:
                    track_number = int(track_number)
                except (TypeError, ValueError) as exc:
                    raise ValueError("Track number must be a positive integer") from exc
                if track_number < 1:
                    raise ValueError("Track number must be a positive integer")
                result = add_to_tracklist(
                    conn,
                    notification_id,
                    track_number,
                    shift_existing=payload.get("shift_existing") is True,
                    dry_run=not apply_resolution,
                )
            elif action == "keep":
                result = keep_mismatch(
                    conn, notification_id, dry_run=not apply_resolution
                )
            else:
                raise ValueError("Action must be one of: map, add, keep")

            if apply_resolution:
                conn.commit()

        return jsonify({
            "success": True,
            "applied": apply_resolution,
            "result": asdict(result),
        })
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except sqlite3.IntegrityError as exc:
        logger.warning(
            "Track mismatch resolution conflict: notification=%s action=%s error=%s",
            notification_id,
            action,
            exc,
        )
        return jsonify({"success": False, "error": str(exc)}), 409
    except sqlite3.Error:
        logger.exception(
            "Track mismatch resolution failed: notification=%s action=%s",
            notification_id,
            action,
        )
        return jsonify({
            "success": False,
            "error": "Database error while resolving the mismatch",
        }), 500


@admin_bp.route("/admin/notifications/<int:notification_id>/dismiss", methods=['POST'])
@require_localhost
@require_admin_csrf
def admin_dismiss_notification(notification_id):
    """Dismiss a single notification."""
    success = dismiss_notification(notification_id)

    if success:
        return jsonify({
            "success": True,
            "message": f"Notification {notification_id} dismissed"
        })
    else:
        return jsonify({
            "success": False,
            "error": "Notification not found"
        }), 404


@admin_bp.route("/admin/notifications/dismiss-all", methods=['POST'])
@require_localhost
@require_admin_csrf
def admin_dismiss_all_notifications():
    """Dismiss all active notifications."""
    count = dismiss_all_notifications()

    return jsonify({
        "success": True,
        "message": f"Dismissed {count} notification(s)"
    })


@admin_bp.route("/admin/notifications/count")
@require_localhost
def admin_notifications_count():
    """Get the count of unread notifications (for badge)."""
    count = get_unread_count()

    return jsonify({
        "count": count
    })


@admin_bp.get("/admin/multi-scrobbler")
@require_localhost
def multi_scrobbler():
    from pathlib import Path
    from .multi_scrobbler import report, timer_state

    path = Path(current_app.config["DATABASE_PATH"]).with_name("ms_stage.sqlite")
    source = request.args.get("source", "")
    status = request.args.get("status", "")
    page = max(1, request.args.get("page", 1, type=int))
    try:
        data = report(path, source, status, page)
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        logger.warning("Multi-Scrobbler stage unavailable", exc_info=True)
        data = None
    return render_template("admin/multi_scrobbler.html", data=data, source=source,
                           status=status, timer=timer_state(), unread_count=get_unread_count())
