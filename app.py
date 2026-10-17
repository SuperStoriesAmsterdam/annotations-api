"""
Annotation API — SuperStories
Shared microservice for website review feedback.
Flask + SQLite. One deploy, serves all projects.
"""

from flask import Flask, request, jsonify
from flask_cors import CORS
from datetime import datetime, timezone
import sqlite3
import os
import requests as http

app = Flask(__name__)
CORS(app)

DB_PATH = os.environ.get("DB_PATH", "/data/annotations.db")
API_KEYS = os.environ.get("API_KEYS", "").split(",")  # comma-separated: "denimcity:key1,clientx:key2"
# Allowed origins: browser requests from these domains don't need an API key
ALLOWED_ORIGINS = os.environ.get("ALLOWED_ORIGINS", "").split(",")
# e.g. "https://denimcityhomepage.superstories.com,https://denimcity.superstories.com"

GHL_API_TOKEN = os.environ.get("GHL_API_TOKEN", "")
GHL_LOCATION_ID = os.environ.get("GHL_LOCATION_ID", "")
GHL_API_BASE = "https://services.leadconnectorhq.com"


def get_db():
    """Get database connection with row factory."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    """Create tables if they don't exist."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS annotations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            page TEXT NOT NULL,
            block TEXT DEFAULT 'general',
            target TEXT DEFAULT 'claude',
            priority TEXT DEFAULT 'medium',
            text TEXT NOT NULL,
            name TEXT NOT NULL,
            x INTEGER DEFAULT 0,
            y INTEGER DEFAULT 0,
            status TEXT DEFAULT 'open',
            resolved_in TEXT,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_project_page ON annotations(project, page)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_project_target ON annotations(project, target, status)")
    # Generic single-document KV store (one JSON blob per project+key, versioned).
    # Used by small collaborative tools (e.g. the NWFA organisation board) that
    # persist their whole state server-side with optimistic last-write-wins.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            project TEXT NOT NULL,
            key TEXT NOT NULL,
            data TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL,
            updated_by TEXT DEFAULT '',
            PRIMARY KEY (project, key)
        )
    """)
    conn.commit()
    conn.close()


def check_auth():
    """Check auth via API key OR allowed origin.
    Browser requests use Origin header (no key needed in HTML).
    CLI/script requests use X-Annotation-Key header.
    """
    # Check API key first (for CLI/Claude Code access)
    key = request.headers.get("X-Annotation-Key", "")
    for entry in API_KEYS:
        if ":" in entry:
            project, project_key = entry.strip().split(":", 1)
            if project_key == key:
                return project

    # Check Origin header (for browser requests from allowed sites).
    # Explicit allowlist (ALLOWED_ORIGINS env) PLUS any SuperStories
    # staging/ecosystem subdomain over https, so new staging sites work
    # without editing the env each time (internal review tool).
    origin = request.headers.get("Origin", "").strip()
    if origin:
        explicit = [o.strip() for o in ALLOWED_ORIGINS if o.strip()]
        if (origin in explicit
                or (origin.startswith("https://") and origin.endswith(".superstories.com"))
                or origin == "https://superstories.com"
                or (origin.startswith("https://") and origin.endswith(".naturalwinefestival.nl"))
                or origin == "https://naturalwinefestival.nl"):
            return "browser"

    return None


def row_to_dict(row):
    """Convert sqlite3.Row to dict."""
    return dict(row)


# --- Routes ---

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


@app.route("/annotations", methods=["GET"])
def get_annotations():
    """Get annotations for a project/page."""
    project = request.args.get("project")
    page = request.args.get("page")
    target = request.args.get("target")
    status = request.args.get("status")

    if not project:
        return jsonify({"error": "project parameter required"}), 400

    auth_project = check_auth()
    if not auth_project:
        return jsonify({"error": "invalid API key"}), 401

    query = "SELECT * FROM annotations WHERE project = ?"
    params = [project]

    if page:
        query += " AND page = ?"
        params.append(page)
    if target:
        query += " AND target = ?"
        params.append(target)
    if status:
        query += " AND status = ?"
        params.append(status)

    query += " ORDER BY created_at DESC"

    conn = get_db()
    rows = conn.execute(query, params).fetchall()
    conn.close()

    return jsonify([row_to_dict(r) for r in rows])


@app.route("/annotations", methods=["POST"])
def create_annotation():
    """Create a new annotation."""
    auth_project = check_auth()
    if not auth_project:
        return jsonify({"error": "invalid API key"}), 401

    data = request.get_json()
    if not data:
        return jsonify({"error": "JSON body required"}), 400

    required = ["project", "page", "text", "name"]
    for field in required:
        if field not in data:
            return jsonify({"error": f"'{field}' is required"}), 400

    conn = get_db()
    cursor = conn.execute("""
        INSERT INTO annotations (project, page, block, target, priority, text, name, x, y, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
    """, (
        data["project"],
        data["page"],
        data.get("block", "general"),
        data.get("target", "claude"),
        data.get("priority", "medium"),
        data["text"],
        data["name"],
        data.get("x", 0),
        data.get("y", 0),
        datetime.now(timezone.utc).isoformat()
    ))
    conn.commit()
    annotation_id = cursor.lastrowid

    row = conn.execute("SELECT * FROM annotations WHERE id = ?", (annotation_id,)).fetchone()
    conn.close()

    return jsonify(row_to_dict(row)), 201


@app.route("/annotations/<int:annotation_id>", methods=["PUT"])
def update_annotation(annotation_id):
    """Update an annotation (resolve, edit)."""
    auth_project = check_auth()
    if not auth_project:
        return jsonify({"error": "invalid API key"}), 401

    data = request.get_json()
    if not data:
        return jsonify({"error": "JSON body required"}), 400

    conn = get_db()
    existing = conn.execute("SELECT * FROM annotations WHERE id = ?", (annotation_id,)).fetchone()
    if not existing:
        conn.close()
        return jsonify({"error": "not found"}), 404

    # Build update query from provided fields
    allowed = ["text", "block", "target", "priority", "status", "resolved_in"]
    updates = []
    params = []
    for field in allowed:
        if field in data:
            updates.append(f"{field} = ?")
            params.append(data[field])

    # Auto-set resolved_in when status changes to resolved
    if data.get("status") == "resolved" and "resolved_in" not in data:
        updates.append("resolved_in = ?")
        params.append(datetime.now(timezone.utc).strftime("%Y-%m-%d"))

    if not updates:
        conn.close()
        return jsonify({"error": "no fields to update"}), 400

    params.append(annotation_id)
    conn.execute(f"UPDATE annotations SET {', '.join(updates)} WHERE id = ?", params)
    conn.commit()

    row = conn.execute("SELECT * FROM annotations WHERE id = ?", (annotation_id,)).fetchone()
    conn.close()

    return jsonify(row_to_dict(row))


@app.route("/annotations/<int:annotation_id>", methods=["DELETE"])
def delete_annotation(annotation_id):
    """Delete an annotation."""
    auth_project = check_auth()
    if not auth_project:
        return jsonify({"error": "invalid API key"}), 401

    conn = get_db()
    existing = conn.execute("SELECT * FROM annotations WHERE id = ?", (annotation_id,)).fetchone()
    if not existing:
        conn.close()
        return jsonify({"error": "not found"}), 404

    conn.execute("DELETE FROM annotations WHERE id = ?", (annotation_id,))
    conn.commit()
    conn.close()

    return jsonify({"deleted": annotation_id})


@app.route("/export", methods=["GET"])
def export_annotations():
    """Export annotations as JSON for claude or designer."""
    project = request.args.get("project")
    target = request.args.get("target")

    if not project or not target:
        return jsonify({"error": "project and target parameters required"}), 400

    auth_project = check_auth()
    if not auth_project:
        return jsonify({"error": "invalid API key"}), 401

    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM annotations WHERE project = ? AND target = ? AND status = 'open' ORDER BY priority, created_at",
        (project, target)
    ).fetchall()
    conn.close()

    # Group by page and block
    grouped = {}
    for row in rows:
        r = row_to_dict(row)
        page = r["page"]
        if page not in grouped:
            grouped[page] = []
        grouped[page].append(r)

    return jsonify({
        "project": project,
        "target": target,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "count": len(rows),
        "pages": grouped
    })


# --- Generic document store (versioned JSON blob per project+key) ---

@app.route("/doc", methods=["GET"])
def get_doc():
    """Return the stored JSON document for project+key (version 0 if none)."""
    project = request.args.get("project")
    key = request.args.get("key", "default")
    if not project:
        return jsonify({"error": "project parameter required"}), 400
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401

    conn = get_db()
    row = conn.execute(
        "SELECT data, version, updated_at, updated_by FROM documents WHERE project = ? AND key = ?",
        (project, key)
    ).fetchone()
    conn.close()
    if not row:
        return jsonify({"project": project, "key": key, "data": None, "version": 0})
    import json as _json
    return jsonify({
        "project": project, "key": key,
        "data": _json.loads(row["data"]),
        "version": row["version"],
        "updated_at": row["updated_at"],
        "updated_by": row["updated_by"],
    })


@app.route("/doc", methods=["PUT"])
def put_doc():
    """Save a JSON document with optimistic concurrency.

    Body: {project, key, data, base_version, by?, force?}
    If base_version is given and does not match the stored version (and force
    is not set), returns 409 with the current {data, version} so the client
    can reconcile. On success returns the new {version}.
    """
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    project = body.get("project")
    key = body.get("key", "default")
    if not project or "data" not in body:
        return jsonify({"error": "project and data required"}), 400

    import json as _json
    base = body.get("base_version", None)
    force = bool(body.get("force"))
    by = (body.get("by") or "")[:60]
    data_str = _json.dumps(body["data"])

    conn = get_db()
    row = conn.execute("SELECT version FROM documents WHERE project = ? AND key = ?", (project, key)).fetchone()
    cur = row["version"] if row else 0

    if base is not None and not force and int(base) != int(cur):
        full = conn.execute(
            "SELECT data, version, updated_at, updated_by FROM documents WHERE project = ? AND key = ?",
            (project, key)
        ).fetchone()
        conn.close()
        return jsonify({
            "error": "conflict",
            "version": cur,
            "data": _json.loads(full["data"]) if full else None,
            "updated_at": full["updated_at"] if full else None,
            "updated_by": full["updated_by"] if full else "",
        }), 409

    newv = cur + 1
    now = datetime.now(timezone.utc).isoformat()
    if row:
        conn.execute("UPDATE documents SET data = ?, version = ?, updated_at = ?, updated_by = ? WHERE project = ? AND key = ?",
                     (data_str, newv, now, by, project, key))
    else:
        conn.execute("INSERT INTO documents (project, key, data, version, updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?)",
                     (project, key, data_str, newv, now, by))
    conn.commit()
    conn.close()
    return jsonify({"version": newv, "updated_at": now})


# --- Email preferences (GHL) ---

def _ghl_headers():
    return {
        "Authorization": f"Bearer {GHL_API_TOKEN}",
        "Version": "2021-07-28",
        "Content-Type": "application/json",
    }

def _ghl_lookup(email):
    """Return GHL contact dict for email, or None."""
    r = http.get(
        f"{GHL_API_BASE}/contacts/search/duplicate",
        headers=_ghl_headers(),
        params={"locationId": GHL_LOCATION_ID, "email": email},
        timeout=8,
    )
    if not r.ok:
        return None
    return r.json().get("contact")


@app.route("/preferences", methods=["GET"])
def get_preferences():
    """Read a contact's method newsletter preferences from GHL tags."""
    email = request.args.get("email", "").strip().lower()
    if not email:
        return jsonify({"error": "email required"}), 400
    if not GHL_API_TOKEN:
        return jsonify({"error": "GHL not configured"}), 503

    contact = _ghl_lookup(email)
    if not contact:
        return jsonify({"found": False}), 200

    tags = set(contact.get("tags", []))
    return jsonify({
        "found":        True,
        "contact_id":   contact.get("id"),
        "ct":           "ct-newsletter|off"  not in tags,
        "ww":           "ww-newsletter|off"  not in tags,
        "mom":          "mom-newsletter|off" not in tags,
        "occasional":   "email-frequency|occasional" in tags,
        "unsubscribed": "email|unsubscribed" in tags,
    })


@app.route("/preferences", methods=["POST"])
def set_preferences():
    """Update a contact's method newsletter preferences in GHL."""
    data = request.get_json()
    if not data:
        return jsonify({"error": "JSON required"}), 400
    email = data.get("email", "").strip().lower()
    if not email:
        return jsonify({"error": "email required"}), 400
    if not GHL_API_TOKEN:
        return jsonify({"error": "GHL not configured"}), 503

    contact = _ghl_lookup(email)
    if not contact:
        return jsonify({"found": False, "error": "email not found"}), 404

    cid = contact["id"]
    current = set(contact.get("tags", []))

    to_add = set()
    to_remove = set()

    if data.get("unsubscribe_all"):
        to_add.update(["ct-newsletter|off", "ww-newsletter|off", "mom-newsletter|off", "email|unsubscribed"])
        to_remove.add("email-frequency|occasional")
    else:
        to_remove.add("email|unsubscribed")
        if data.get("ct", True):
            to_remove.add("ct-newsletter|off")
        else:
            to_add.add("ct-newsletter|off")
        if data.get("ww", True):
            to_remove.add("ww-newsletter|off")
        else:
            to_add.add("ww-newsletter|off")
        if data.get("mom", True):
            to_remove.add("mom-newsletter|off")
        else:
            to_add.add("mom-newsletter|off")
        if data.get("occasional", False):
            to_add.add("email-frequency|occasional")
        else:
            to_remove.add("email-frequency|occasional")

    actual_add    = list(to_add    - current)
    actual_remove = list(to_remove & current)

    if actual_add:
        http.post(f"{GHL_API_BASE}/contacts/{cid}/tags",
                  headers=_ghl_headers(), json={"tags": actual_add}, timeout=8)
    if actual_remove:
        http.delete(f"{GHL_API_BASE}/contacts/{cid}/tags",
                    headers=_ghl_headers(), json={"tags": actual_remove}, timeout=8)

    # Pause support: tag + note
    if data.get("pause"):
        to_add.add("email-paused")
        http.post(f"{GHL_API_BASE}/contacts/{cid}/notes",
                  headers=_ghl_headers(),
                  json={"body": "Email paused from preferences centre. Resume: 3 months."},
                  timeout=8)

    # Audit timestamp tag (idempotent)
    http.post(f"{GHL_API_BASE}/contacts/{cid}/tags",
              headers=_ghl_headers(), json={"tags": ["email-preferences-updated"]}, timeout=8)

    return jsonify({"success": True})


@app.route("/preferences/exit", methods=["POST"])
def exit_interview():
    """Store exit interview intelligence in GHL (tags + contact note)."""
    data = request.get_json()
    if not data:
        return jsonify({"error": "JSON required"}), 400
    email = data.get("email", "").strip().lower()
    if not email or not GHL_API_TOKEN:
        return jsonify({"error": "email required or GHL not configured"}), 400

    contact = _ghl_lookup(email)
    if not contact:
        return jsonify({"found": False}), 200

    cid = contact["id"]
    reason    = data.get("reason", "")
    open_text  = data.get("open_text", "").strip()
    open_text2 = data.get("open_text_2", "").strip()
    share      = data.get("share_consent", False)
    action     = data.get("action", "unsubscribe")

    tags_to_add = {"exit-interview|completed"}

    reason_tags = {
        "solved":         "unsub-reason|solved",
        "overwhelmed":    "unsub-reason|overwhelmed",
        "irrelevant":     "unsub-reason|irrelevant",
        "busy":           "unsub-reason|busy",
        "never-expected": "unsub-reason|never-expected",
        "other":          "unsub-reason|other",
    }
    if reason in reason_tags:
        tags_to_add.add(reason_tags[reason])

    if reason == "solved" and open_text and share:
        tags_to_add.add("testimonial-candidate")

    if action == "pause":
        tags_to_add.add("email-paused")

    # Build note body
    note_lines = [f"[Exit interview — {reason or 'unknown'}]"]
    if open_text:
        note_lines.append(f"Their words: \"{open_text}\"")
    if open_text2:
        note_lines.append(f"Product brief: \"{open_text2}\"")
    if share:
        note_lines.append("Consented to testimonial outreach.")
    note_lines.append(f"Action taken: {action}")

    current = set(contact.get("tags", []))
    actual_add = list(tags_to_add - current)
    if actual_add:
        http.post(f"{GHL_API_BASE}/contacts/{cid}/tags",
                  headers=_ghl_headers(), json={"tags": actual_add}, timeout=8)

    http.post(f"{GHL_API_BASE}/contacts/{cid}/notes",
              headers=_ghl_headers(),
              json={"body": "\n".join(note_lines)},
              timeout=8)

    return jsonify({"success": True})


# --- Startup ---

with app.app_context():
    init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
