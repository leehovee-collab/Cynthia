"""The Business section of the admin: food safety records, costing and profit.

It sits behind the same ADMIN_KEY login as the orders page, at /admin/business.

Records are honest for an inspection:
  * every record stores the real date and time it was typed in ("entered at"),
    taken from the server clock - it can't be typed in or changed;
  * every change is kept in the edit history (what changed, from what, to what, when);
  * nothing is ever really deleted - "Remove" hides a record but keeps it and its history.
"""

import csv
import io
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, send_file, url_for
from werkzeug.exceptions import RequestEntityTooLarge

# =============================================================================
#  SETTINGS for the Business section
# =============================================================================

# Warn this many days before a best-before or use-by date.
USE_SOON_DAYS = 3

# Only nag about low stock for ingredients bought within this many days,
# so something you've stopped buying doesn't warn forever.
LOW_STOCK_LOOKBACK_DAYS = 60

# Units an ingredient can be measured in.
UNITS = {"g": "grams (g)", "ml": "millilitres (ml)", "items": "items (e.g. eggs)"}

DATE_KINDS = {"best-before": "Best before", "use-by": "Use by"}

# Suggestions for "Where it's stored". Anything else can be typed in.
STORAGE_PLACES = ["Cupboard", "Fridge", "Freezer"]

# Reasons for taking stock out by hand (baking batches take stock out automatically).
STOCK_REASONS = [
    "Thrown away - out of date",
    "Thrown away - damaged or spoiled",
    "Used, not in a batch",
    "Stock count correction",
    "Other",
]

# Uploaded files (receipt photos and, later, the Documents folder).
UPLOAD_LIMIT_MB = 20
UPLOAD_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

# =============================================================================
#  END OF SETTINGS
# =============================================================================


def env_float(name, default):
    """A number from .env (may be negative); blank or nonsense falls back to the default."""
    try:
        return float(os.getenv(name, "").strip())
    except ValueError:
        return default


LOW_STOCK_PERCENT = env_float("LOW_STOCK_PERCENT", 20)

bp = Blueprint("biz", __name__, url_prefix="/admin/business")

# Filled in by init_business() with things shared from app.py (database, login check, clock).
core = SimpleNamespace()


# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS edit_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    record_type TEXT NOT NULL,
    record_id   INTEGER NOT NULL,
    action      TEXT NOT NULL,
    changes     TEXT NOT NULL DEFAULT '{}',
    changed_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS suppliers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    address    TEXT NOT NULL DEFAULT '',
    phone      TEXT NOT NULL DEFAULT '',
    notes      TEXT NOT NULL DEFAULT '',
    entered_at TEXT NOT NULL,
    removed    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS documents (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    category      TEXT NOT NULL,
    doc_date      TEXT NOT NULL DEFAULT '',
    expiry_date   TEXT NOT NULL DEFAULT '',
    notes         TEXT NOT NULL DEFAULT '',
    stored_name   TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL DEFAULT '',
    content_type  TEXT NOT NULL DEFAULT '',
    size_bytes    INTEGER NOT NULL DEFAULT 0,
    entered_at    TEXT NOT NULL,
    removed       INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS purchases (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bought_on   TEXT NOT NULL,
    supplier_id INTEGER REFERENCES suppliers(id),
    product     TEXT NOT NULL,
    brand       TEXT NOT NULL DEFAULT '',
    pack_size   REAL NOT NULL,
    unit        TEXT NOT NULL,
    packs       REAL NOT NULL,
    total_pence INTEGER NOT NULL,
    lot_code    TEXT NOT NULL DEFAULT '',
    date_kind   TEXT NOT NULL,
    expiry_date TEXT NOT NULL,
    storage     TEXT NOT NULL DEFAULT '',
    receipt_ref TEXT NOT NULL DEFAULT '',
    document_id INTEGER REFERENCES documents(id),
    notes       TEXT NOT NULL DEFAULT '',
    entered_at  TEXT NOT NULL,
    removed     INTEGER NOT NULL DEFAULT 0
);
-- Stock taken out of a purchase. A positive amount takes stock out; a negative
-- amount puts it back (a correction). batch_id is filled in when a bake used it.
CREATE TABLE IF NOT EXISTS stock_movements (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    purchase_id INTEGER NOT NULL REFERENCES purchases(id),
    amount      REAL NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    batch_id    INTEGER,
    entered_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_record ON edit_history(record_type, record_id);
CREATE INDEX IF NOT EXISTS idx_movements_purchase ON stock_movements(purchase_id);
"""


def migrate(db, db_path):
    """Add the Business tables. Only ever adds tables and columns, so existing
    orders are untouched. Before the very first upgrade, a backup copy of the
    database is saved next to it, just in case."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "edit_history" not in tables and "orders" in tables and os.path.exists(db_path):
        backup_path = f"{db_path}.before-business-{date.today().isoformat()}.bak"
        if not os.path.exists(backup_path):
            backup = sqlite3.connect(backup_path)
            db.backup(backup)
            backup.close()
    db.executescript(SCHEMA)


@contextmanager
def transaction(db):
    """Run several statements as one: either all are saved or none are."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def init_business(app, **shared):
    core.__dict__.update(shared)
    db_folder = os.path.dirname(os.path.abspath(shared["db_path"]))
    core.documents_path = os.path.abspath(os.getenv("DOCUMENTS_PATH") or os.path.join(db_folder, "documents"))
    os.makedirs(core.documents_path, exist_ok=True)
    db = shared["connect_db"]()
    try:
        migrate(db, shared["db_path"])
    finally:
        db.close()
    # A little over the file limit, to leave room for the rest of the form.
    app.config["MAX_CONTENT_LENGTH"] = (UPLOAD_LIMIT_MB + 1) * 1024 * 1024
    app.register_blueprint(bp)


def db():
    return core.get_db()


def stamp():
    """The real date and time right now, UK time. Used for every 'entered at'."""
    return core.now_uk().isoformat(timespec="seconds")


def today():
    return core.now_uk().date()


@bp.before_request
def require_admin():
    if not core.is_admin():
        return redirect(url_for("admin"))


@bp.app_errorhandler(RequestEntityTooLarge)
def too_large(_error):
    if request.path.startswith(bp.url_prefix):
        flash(f"That file is too big. The most you can upload is {UPLOAD_LIMIT_MB} MB per file.")
        return redirect(request.referrer or url_for("biz.dashboard"))
    return "That upload is too big.", 413


# ----------------------------------------------------------------------------
# Edit history
# ----------------------------------------------------------------------------

RECORD_TYPES = {
    "purchase": "Ingredient purchase",
    "supplier": "Supplier",
    "document": "Document",
    "stock": "Stock movement",
}


def log_history(record_type, record_id, action, changes=None):
    db().execute(
        "INSERT INTO edit_history (record_type, record_id, action, changes, changed_at) VALUES (?, ?, ?, ?, ?)",
        (record_type, record_id, action, json.dumps(changes or {}, ensure_ascii=False), stamp()),
    )


def history_for(record_type, record_id):
    rows = db().execute(
        "SELECT * FROM edit_history WHERE record_type = ? AND record_id = ? ORDER BY id",
        (record_type, record_id),
    ).fetchall()
    return [history_view(row) for row in rows]


def history_view(row):
    entry = dict(row)
    entry["changes"] = json.loads(row["changes"] or "{}")
    entry["type_label"] = RECORD_TYPES.get(row["record_type"], row["record_type"])
    return entry


def describe_changes(entry):
    """One line of text for an edit-history entry (used in CSV files)."""
    parts = []
    for label, value in entry["changes"].items():
        if isinstance(value, list) and len(value) == 2:
            parts.append(f"{label}: {value[0] or '(blank)'} -> {value[1] or '(blank)'}")
        else:
            parts.append(f"{label}: {value}")
    return "; ".join(parts)


# ----------------------------------------------------------------------------
# Forms
# ----------------------------------------------------------------------------

class Field:
    """One box on a form: how to show it, check it and record it in the history."""

    def __init__(self, name, label, kind="text", required=True, hint="", choices=None,
                 max_len=200, suggestions=None, no_future=False, step="any"):
        self.name = name
        self.label = label
        self.kind = kind  # text, textarea, date, number, money, select
        self.required = required
        self.hint = hint
        self.choices = choices or {}
        self.max_len = max_len
        self.suggestions = suggestions
        self.no_future = no_future
        self.step = step

    def parse(self, form):
        """Returns (value, error message or None)."""
        raw = (form.get(self.name) or "").strip()
        if not raw:
            if self.required:
                verb = "choose" if self.kind == "select" else "fill in"
                return None, f"Please {verb} “{self.label}”."
            return (None if self.kind in ("number", "money") else ""), None
        if self.kind == "date":
            try:
                value = date.fromisoformat(raw)
            except ValueError:
                return None, f"“{self.label}” isn't a real date."
            if self.no_future and value > today():
                return None, f"“{self.label}” can't be in the future."
            return raw, None
        if self.kind in ("number", "money"):
            try:
                number = float(raw.replace("£", "").replace(",", ""))
            except ValueError:
                return None, f"“{self.label}” must be a number."
            if not number > 0 or number > 10_000_000:
                return None, f"“{self.label}” must be more than 0."
            return (int(round(number * 100)) if self.kind == "money" else number), None
        if self.kind == "select":
            if raw not in self.choices:
                return None, f"Please choose “{self.label}”."
            return raw, None
        if len(raw) > self.max_len:
            return None, f"“{self.label}” is too long (keep it under {self.max_len} characters)."
        return raw, None

    def show(self, value):
        """The value as a person would read it."""
        if value is None or value == "":
            return ""
        if self.kind == "money":
            return f"£{value / 100:,.2f}"
        if self.kind == "number":
            return number_text(value)
        if self.kind == "select":
            return self.choices.get(value, value)
        return str(value)

    def form_value(self, value):
        """The value as it goes back into the box on an edit form."""
        if value is None:
            return ""
        if self.kind == "money":
            return f"{value / 100:.2f}"
        if self.kind == "number":
            return number_text(value, commas=False)
        return value


def read_form(fields, form):
    values, errors = {}, []
    for field in fields:
        value, error = field.parse(form)
        values[field.name] = value
        if error:
            errors.append(error)
    return values, errors


def insert_record(table, record_type, fields, values, extra_history=None):
    """Save a new record with the real time it was entered, and note it in the history."""
    columns = list(values) + ["entered_at"]
    cursor = db().execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        [*values.values(), stamp()],
    )
    record_id = cursor.lastrowid
    shown = {f.label: f.show(values[f.name]) for f in fields if f.name in values and f.show(values[f.name])}
    shown.update(extra_history or {})
    log_history(record_type, record_id, "created", shown)
    return record_id


def update_record(table, record_type, fields, row, values, extra_changes=None):
    """Save changes to a record and note exactly what changed in the history."""
    changes = {}
    for field in fields:
        if field.name in values and row[field.name] != values[field.name]:
            changes[field.label] = [field.show(row[field.name]), field.show(values[field.name])]
    changes.update(extra_changes or {})
    if changes:
        assignments = ", ".join(f"{name} = ?" for name in values)
        db().execute(f"UPDATE {table} SET {assignments} WHERE id = ?", [*values.values(), row["id"]])
        log_history(record_type, row["id"], "edited", changes)
    return changes


def set_removed(table, record_type, record_id, removed):
    db().execute(f"UPDATE {table} SET removed = ? WHERE id = ?", (int(removed), record_id))
    log_history(record_type, record_id, "removed" if removed else "restored")


# ----------------------------------------------------------------------------
# Formatting
# ----------------------------------------------------------------------------

def number_text(value, commas=True):
    if value is None:
        return ""
    if abs(value - round(value)) < 1e-9:
        return f"{round(value):,}" if commas else str(round(value))
    text = f"{value:,.2f}" if commas else f"{value:.2f}"
    return text.rstrip("0").rstrip(".")


def plain(value):
    """A number for a CSV file: 250.0 -> 250, 12.5 -> 12.5."""
    return number_text(value, commas=False)


@bp.app_template_filter("qty")
def qty_filter(value, unit=""):
    unit_text = {"items": " items", "g": " g", "ml": " ml"}.get(unit, f" {unit}" if unit else "")
    if unit == "items" and abs(value - 1) < 1e-9:
        unit_text = " item"
    return number_text(value) + unit_text


@bp.app_template_filter("when")
def when_filter(stamp_text):
    """'2026-11-28T14:03:12+00:00' -> '28 Nov 2026, 14:03'"""
    if not stamp_text:
        return ""
    moment = datetime.fromisoformat(stamp_text)
    return f"{moment.day} {moment:%b %Y, %H:%M}"


@bp.app_template_filter("day")
def day_filter(date_text):
    """'2026-11-28' -> 'Sat 28 Nov 2026'"""
    if not date_text:
        return ""
    d = date.fromisoformat(date_text) if isinstance(date_text, str) else date_text
    return f"{d:%a} {d.day} {d:%b %Y}"


def unit_cost_text(pounds_per_unit, unit):
    """How much one unit costs, in the way you'd compare prices in a shop."""
    if unit == "items":
        return f"£{pounds_per_unit:,.2f} each" if pounds_per_unit >= 0.01 else f"£{pounds_per_unit:.4f} each"
    big = "kg" if unit == "g" else "litre"
    return f"£{pounds_per_unit * 100:,.2f} per 100 {unit} · £{pounds_per_unit * 1000:,.2f} per {big}"


# ----------------------------------------------------------------------------
# CSV files
# ----------------------------------------------------------------------------

def safe_cell(value):
    # Stop spreadsheet programs treating typed-in text as a formula.
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        try:
            float(value)
            return value  # a plain number such as -100 is safe
        except ValueError:
            return "'" + value
    return "" if value is None else value


def csv_text(headers, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([safe_cell(v) for v in row])
    return out.getvalue()


def csv_response(filename, headers, rows):
    # The "﻿" at the start makes Excel open the £ signs correctly.
    return Response(
        "﻿" + csv_text(headers, rows),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}-{today().isoformat()}.csv"'},
    )


# ----------------------------------------------------------------------------
# Uploaded files
# ----------------------------------------------------------------------------

class UploadProblem(Exception):
    pass


def check_upload(upload):
    """Check an uploaded file before anything is saved. Returns its extension, or None if no file was chosen."""
    if upload is None or not upload.filename:
        return None
    extension = os.path.splitext(upload.filename)[1].lower()
    if extension not in UPLOAD_TYPES:
        raise UploadProblem("That type of file can't be uploaded. Please use a PDF, photo (JPG, PNG, HEIC) or Word document.")
    upload.stream.seek(0, os.SEEK_END)
    size = upload.stream.tell()
    upload.stream.seek(0)
    if size == 0:
        raise UploadProblem("That file is empty.")
    if size > UPLOAD_LIMIT_MB * 1024 * 1024:
        raise UploadProblem(f"That file is too big. The most you can upload is {UPLOAD_LIMIT_MB} MB per file.")
    return extension


def save_document(upload, extension, title, category, doc_date="", notes=""):
    """Save an uploaded file in the documents folder and record it. Returns the document id."""
    stored_name = secrets.token_hex(12) + extension
    upload.save(os.path.join(core.documents_path, stored_name))
    size = os.path.getsize(os.path.join(core.documents_path, stored_name))
    values = {
        "title": title[:200],
        "category": category,
        "doc_date": doc_date,
        "notes": notes,
        "stored_name": stored_name,
        "original_name": os.path.basename(upload.filename)[:200],
        "content_type": UPLOAD_TYPES[extension],
        "size_bytes": size,
    }
    cursor = db().execute(
        "INSERT INTO documents (title, category, doc_date, notes, stored_name, original_name, content_type, "
        "size_bytes, entered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [*values.values(), stamp()],
    )
    log_history("document", cursor.lastrowid, "created", {
        "Title": values["title"], "Category": category, "File": values["original_name"],
    })
    return cursor.lastrowid


@bp.get("/documents/<int:doc_id>/file")
def document_file(doc_id):
    doc = db().execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if doc is None or not doc["stored_name"]:
        abort(404)
    path = os.path.join(core.documents_path, os.path.basename(doc["stored_name"]))
    if not os.path.isfile(path):
        abort(404)
    return send_file(
        path,
        mimetype=doc["content_type"] or None,
        as_attachment=request.args.get("download") == "1",
        download_name=doc["original_name"] or doc["stored_name"],
    )


# ----------------------------------------------------------------------------
# Suppliers
# ----------------------------------------------------------------------------

SUPPLIER_FIELDS = [
    Field("name", "Supplier name", hint="e.g. Tesco Extra, Costco, Booker", max_len=100),
    Field("address", "Address or website", kind="textarea", required=False, max_len=300),
    Field("phone", "Phone", required=False, max_len=30),
    Field("notes", "Notes", kind="textarea", required=False, max_len=500),
]


def supplier_ref(supplier_id):
    return f"SUP-{supplier_id:03d}"


def active_suppliers():
    return db().execute("SELECT * FROM suppliers WHERE removed = 0 ORDER BY name COLLATE NOCASE").fetchall()


@bp.get("/suppliers")
def suppliers():
    rows = db().execute(
        "SELECT s.*, (SELECT COUNT(*) FROM purchases p WHERE p.supplier_id = s.id AND p.removed = 0) AS purchases "
        "FROM suppliers s ORDER BY s.removed, s.name COLLATE NOCASE"
    ).fetchall()
    return render_template("business/suppliers.html", suppliers=rows)


@bp.route("/suppliers/new", methods=["GET", "POST"])
@bp.route("/suppliers/<int:supplier_id>/edit", methods=["GET", "POST"])
def supplier_form(supplier_id=None):
    row = None
    if supplier_id is not None:
        row = db().execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
        if row is None:
            abort(404)
    errors = []
    if request.method == "POST":
        values, errors = read_form(SUPPLIER_FIELDS, request.form)
        if not errors:
            with transaction(db()):
                if row is None:
                    insert_record("suppliers", "supplier", SUPPLIER_FIELDS, values)
                    flash(f"Supplier “{values['name']}” added.")
                else:
                    changed = update_record("suppliers", "supplier", SUPPLIER_FIELDS, row, values)
                    flash("Changes saved." if changed else "Nothing was changed.")
            return redirect(url_for("biz.suppliers"))
        current = request.form
    else:
        current = {f.name: f.form_value(row[f.name]) for f in SUPPLIER_FIELDS} if row else {}
    return render_template(
        "business/supplier_form.html", row=row, fields=SUPPLIER_FIELDS, values=current, errors=errors,
        history=history_for("supplier", row["id"]) if row else [],
    )


@bp.post("/suppliers/<int:supplier_id>/remove")
def supplier_remove(supplier_id):
    row = db().execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
    if row is None:
        abort(404)
    with transaction(db()):
        set_removed("suppliers", "supplier", supplier_id, not row["removed"])
    flash(f"“{row['name']}” " + ("restored." if row["removed"] else "removed. Its old purchases still show it."))
    return redirect(url_for("biz.suppliers"))


@bp.get("/suppliers.csv")
def suppliers_csv():
    rows = db().execute("SELECT * FROM suppliers ORDER BY id").fetchall()
    return csv_response(
        "suppliers",
        ["Supplier ID", "Name", "Address or website", "Phone", "Notes", "Entered at", "Removed"],
        [[supplier_ref(r["id"]), r["name"], r["address"], r["phone"], r["notes"], r["entered_at"],
          "Yes" if r["removed"] else ""] for r in rows],
    )


# ----------------------------------------------------------------------------
# Ingredient purchases and stock
# ----------------------------------------------------------------------------

PURCHASE_FIELDS = [
    Field("bought_on", "Date bought", kind="date", no_future=True),
    Field("product", "Product", hint="Use the same name each time you buy it, e.g. “Plain flour”.", max_len=100),
    Field("brand", "Brand", required=False, max_len=100),
    Field("pack_size", "Size of ONE pack", kind="number",
          hint="Just the number. A 1.5 kg bag is 1500 g; a 6-pack of eggs is 6 items."),
    Field("unit", "Unit", kind="select", choices=UNITS),
    Field("packs", "How many packs", kind="number", step="1"),
    Field("total_pence", "Total price paid (£)", kind="money", hint="For all the packs together."),
    Field("lot_code", "Batch or lot code", required=False, max_len=100, hint="Printed on the pack, often near the date."),
    Field("date_kind", "Date type", kind="select", choices=DATE_KINDS),
    Field("expiry_date", "Best-before or use-by date", kind="date"),
    Field("storage", "Where it's stored", max_len=100, suggestions=STORAGE_PLACES),
    Field("receipt_ref", "Receipt reference", required=False, max_len=100,
          hint="Anything that finds the receipt again, e.g. the receipt number."),
    Field("notes", "Notes", kind="textarea", required=False, max_len=500),
]


def purchase_ref(purchase_id):
    return f"ING-{purchase_id:03d}"


PURCHASE_QUERY = (
    "SELECT p.*, s.name AS supplier_name, "
    "COALESCE((SELECT SUM(m.amount) FROM stock_movements m WHERE m.purchase_id = p.id), 0) AS used, "
    "(SELECT COUNT(*) FROM stock_movements m WHERE m.purchase_id = p.id AND m.batch_id IS NOT NULL) AS batch_uses "
    "FROM purchases p LEFT JOIN suppliers s ON s.id = p.supplier_id"
)


def purchase_view(row, on_day):
    """A purchase with its stock and warnings worked out."""
    p = dict(row)
    p["ref"] = purchase_ref(row["id"])
    p["total_qty"] = row["pack_size"] * row["packs"]
    p["remaining"] = max(p["total_qty"] - row["used"], 0)
    p["percent_left"] = round(p["remaining"] / p["total_qty"] * 100) if p["total_qty"] else 0
    p["unit_cost"] = row["total_pence"] / 100 / p["total_qty"] if p["total_qty"] else 0
    p["unit_cost_text"] = unit_cost_text(p["unit_cost"], row["unit"])
    p["used_up"] = p["remaining"] < 1e-6
    expiry = date.fromisoformat(row["expiry_date"])
    p["days_left"] = (expiry - on_day).days
    in_stock = not p["used_up"] and not row["removed"]
    p["out_of_date"] = in_stock and p["days_left"] < 0
    p["use_soon"] = in_stock and 0 <= p["days_left"] <= USE_SOON_DAYS
    p["date_label"] = DATE_KINDS.get(row["date_kind"], "Date")
    p["low"] = False
    return p


def all_purchases(include_removed=False):
    where = "" if include_removed else " WHERE p.removed = 0"
    rows = db().execute(PURCHASE_QUERY + where + " ORDER BY p.bought_on DESC, p.id DESC").fetchall()
    on_day = today()
    return [purchase_view(r, on_day) for r in rows]


def find_purchase(purchase_id):
    row = db().execute(PURCHASE_QUERY + " WHERE p.id = ?", (purchase_id,)).fetchone()
    if row is None:
        abort(404)
    return purchase_view(row, today())


def low_stock(purchases):
    """Ingredients running low: everything still in date adds up to LOW_STOCK_PERCENT
    or less of the most recent purchase of it. Returns a list, and marks the purchases."""
    since = (today() - timedelta(days=LOW_STOCK_LOOKBACK_DAYS)).isoformat()
    groups = {}
    for p in purchases:
        if p["removed"]:
            continue
        groups.setdefault((p["product"].strip().lower(), p["unit"]), []).append(p)
    low = []
    for (_key, unit), group in groups.items():
        latest = max(group, key=lambda p: (p["bought_on"], p["id"]))
        if latest["bought_on"] < since:
            continue
        left = sum(p["remaining"] for p in group if not p["out_of_date"])
        if left <= latest["total_qty"] * LOW_STOCK_PERCENT / 100:
            low.append({"product": latest["product"], "unit": unit, "left": left, "latest": latest})
            for p in group:
                if not p["used_up"]:
                    p["low"] = True
    return sorted(low, key=lambda item: item["product"].lower())


def stock_warnings():
    purchases = all_purchases()
    return {
        "out_of_date": [p for p in purchases if p["out_of_date"]],
        "use_soon": [p for p in purchases if p["use_soon"]],
        "low": low_stock(purchases),
    }


@bp.get("/purchases")
def purchases():
    show = request.args.get("show", "stock")
    search = request.args.get("q", "").strip()
    rows = all_purchases(include_removed=show == "removed")
    low_stock(rows)
    if show == "stock":
        rows = [p for p in rows if not p["used_up"]]
    elif show == "used":
        rows = [p for p in rows if p["used_up"]]
    elif show == "removed":
        rows = [p for p in rows if p["removed"]]
    if search:
        needle = search.lower()
        rows = [
            p for p in rows
            if needle in " ".join([p["ref"], p["product"], p["brand"], p["supplier_name"] or "", p["lot_code"],
                                   p["storage"], p["receipt_ref"]]).lower()
        ]
    return render_template("business/purchases.html", purchases=rows, show=show, search=search)


def product_suggestions():
    rows = db().execute(
        "SELECT product, brand, storage FROM purchases WHERE removed = 0 ORDER BY id DESC"
    ).fetchall()

    def unique(key):
        seen = {}
        for row in rows:
            if row[key] and row[key].lower() not in seen:
                seen[row[key].lower()] = row[key]
        return sorted(seen.values(), key=str.lower)

    return {"product": unique("product"), "brand": unique("brand"),
            "storage": sorted(set(STORAGE_PLACES) | set(unique("storage")), key=str.lower)}


def choose_supplier(form):
    """The supplier picked from the list, or a new one typed in. Returns (supplier id, new name, error)."""
    new_name = (form.get("new_supplier") or "").strip()
    if new_name:
        if len(new_name) > 100:
            return None, None, "The supplier name is too long."
        existing = db().execute(
            "SELECT id FROM suppliers WHERE removed = 0 AND name = ? COLLATE NOCASE", (new_name,)
        ).fetchone()
        return (existing["id"], None, None) if existing else (None, new_name, None)
    try:
        supplier_id = int(form.get("supplier_id") or 0)
    except ValueError:
        supplier_id = 0
    if not db().execute("SELECT 1 FROM suppliers WHERE id = ?", (supplier_id,)).fetchone():
        return None, None, "Please choose who you bought it from, or type a new supplier."
    return supplier_id, None, None


def supplier_name(supplier_id):
    row = db().execute("SELECT name FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
    return row["name"] if row else ""


@bp.route("/purchases/new", methods=["GET", "POST"])
@bp.route("/purchases/<int:purchase_id>/edit", methods=["GET", "POST"])
def purchase_form(purchase_id=None):
    row = find_purchase(purchase_id) if purchase_id is not None else None
    errors = []
    if request.method == "POST":
        values, errors = read_form(PURCHASE_FIELDS, request.form)
        supplier_id, new_supplier, problem = choose_supplier(request.form)
        if problem:
            errors.insert(0, problem)
        upload = request.files.get("receipt_photo")
        try:
            extension = check_upload(upload)
        except UploadProblem as error:
            errors.append(str(error))
            extension = None
        if row and values["pack_size"] and values["packs"] and values["pack_size"] * values["packs"] < row["used"] - 1e-6:
            errors.append(
                f"{number_text(row['used'])} {row['unit']} of this has already been used, "
                "so the total bought can't be less than that."
            )
        if not errors:
            with transaction(db()):
                if new_supplier:
                    supplier_id = insert_record(
                        "suppliers", "supplier", SUPPLIER_FIELDS, {"name": new_supplier}
                    )
                values["supplier_id"] = supplier_id
                if row is None:
                    record_id = insert_record("purchases", "purchase", PURCHASE_FIELDS, values,
                                              {"Supplier": supplier_name(supplier_id)})
                else:
                    record_id = row["id"]
                    extra = {}
                    if row["supplier_id"] != supplier_id:
                        extra["Supplier"] = [row["supplier_name"] or "", supplier_name(supplier_id)]
                    changed = update_record("purchases", "purchase", PURCHASE_FIELDS, row, values, extra)
                if extension:
                    doc_id = save_document(
                        upload, extension, f"Receipt - {purchase_ref(record_id)} {values['product']}",
                        "Receipts and invoices", values["bought_on"],
                    )
                    db().execute("UPDATE purchases SET document_id = ? WHERE id = ?", (doc_id, record_id))
                    old = f"DOC-{row['document_id']:03d}" if row and row["document_id"] else ""
                    log_history("purchase", record_id, "edited", {"Receipt photo": [old, f"DOC-{doc_id:03d}"]})
            if row is None:
                flash(f"Saved as {purchase_ref(record_id)}.")
            else:
                flash("Changes saved." if changed or extension else "Nothing was changed.")
            return redirect(url_for("biz.purchase_detail", purchase_id=record_id))
        current = request.form
    elif row:
        current = {f.name: f.form_value(row[f.name]) for f in PURCHASE_FIELDS}
        current["supplier_id"] = str(row["supplier_id"] or "")
    else:
        current = {"bought_on": today().isoformat(), "packs": "1", "date_kind": "best-before"}
        copy_id = request.args.get("copy", type=int)
        if copy_id:
            source = find_purchase(copy_id)
            for name in ("product", "brand", "pack_size", "unit", "packs", "total_pence", "date_kind", "storage"):
                field = next(f for f in PURCHASE_FIELDS if f.name == name)
                current[name] = field.form_value(source[name])
            current["supplier_id"] = str(source["supplier_id"] or "")
    return render_template(
        "business/purchase_form.html", row=row, fields=PURCHASE_FIELDS, values=current, errors=errors,
        suppliers=active_suppliers(), suggestions=product_suggestions(),
    )


@bp.get("/purchases/<int:purchase_id>")
def purchase_detail(purchase_id):
    purchase = find_purchase(purchase_id)
    low_stock([p for p in all_purchases() if p["id"] == purchase_id] or [purchase])
    movements = db().execute(
        "SELECT * FROM stock_movements WHERE purchase_id = ? ORDER BY id", (purchase_id,)
    ).fetchall()
    document = None
    if purchase["document_id"]:
        document = db().execute("SELECT * FROM documents WHERE id = ?", (purchase["document_id"],)).fetchone()
    return render_template(
        "business/purchase.html", p=purchase, movements=movements, document=document,
        history=history_for("purchase", purchase_id), reasons=STOCK_REASONS,
    )


@bp.post("/purchases/<int:purchase_id>/stock")
def purchase_stock(purchase_id):
    purchase = find_purchase(purchase_id)
    form = request.form
    reason = form.get("reason", "")
    if form.get("all") == "1":
        amount = purchase["remaining"]
    else:
        try:
            amount = float((form.get("amount") or "").replace(",", ""))
        except ValueError:
            amount = 0
    direction = -1 if form.get("direction") == "back" else 1
    if reason not in STOCK_REASONS:
        flash("Please choose a reason.")
    elif not amount > 0:
        flash("Please enter how much, as a number more than 0.")
    elif direction == 1 and amount > purchase["remaining"] + 1e-6:
        flash(f"There's only {number_text(purchase['remaining'])} {purchase['unit']} left to take out.")
    elif direction == -1 and amount > purchase["used"] + 1e-6:
        flash("You can't put back more than has been taken out.")
    else:
        amount *= direction
        with transaction(db()):
            cursor = db().execute(
                "INSERT INTO stock_movements (purchase_id, amount, reason, entered_at) VALUES (?, ?, ?, ?)",
                (purchase_id, amount, reason, stamp()),
            )
            what = "Taken out" if amount > 0 else "Put back"
            log_history("purchase", purchase_id, "stock",
                        {what: f"{number_text(abs(amount))} {purchase['unit']}", "Reason": reason})
            log_history("stock", cursor.lastrowid, "created",
                        {"Purchase": purchase["ref"], what: f"{number_text(abs(amount))} {purchase['unit']}",
                         "Reason": reason})
        flash(f"{what}: {number_text(abs(amount))} {purchase['unit']}.")
    return redirect(url_for("biz.purchase_detail", purchase_id=purchase_id))


@bp.post("/purchases/<int:purchase_id>/remove")
def purchase_remove(purchase_id):
    purchase = find_purchase(purchase_id)
    if not purchase["removed"] and purchase["batch_uses"]:
        flash("This purchase was used in a bake, so it can't be removed. You can still edit it.")
    else:
        with transaction(db()):
            set_removed("purchases", "purchase", purchase_id, not purchase["removed"])
        flash(f"{purchase['ref']} " + ("restored." if purchase["removed"] else "removed. It's kept in the history."))
    return redirect(url_for("biz.purchase_detail", purchase_id=purchase_id))


@bp.get("/purchases.csv")
def purchases_csv():
    rows = all_purchases(include_removed=True)
    low_stock(rows)
    return csv_response(
        "ingredient-purchases",
        ["Purchase ID", "Entered at", "Date bought", "Supplier", "Product", "Brand", "Pack size", "Unit",
         "Packs", "Total bought", "Total price (£)", "Cost per unit (£)", "Batch/lot code", "Date type",
         "Date", "Stored", "Receipt reference", "Receipt document", "Used", "Remaining", "Status", "Notes",
         "Removed"],
        [[p["ref"], p["entered_at"], p["bought_on"], p["supplier_name"] or "", p["product"], p["brand"],
          plain(p["pack_size"]), p["unit"], plain(p["packs"]), plain(p["total_qty"]), f"{p['total_pence'] / 100:.2f}",
          f"{p['unit_cost']:.5f}", p["lot_code"], p["date_label"], p["expiry_date"], p["storage"],
          p["receipt_ref"], f"DOC-{p['document_id']:03d}" if p["document_id"] else "",
          plain(p["used"]), plain(p["remaining"]), purchase_status(p), p["notes"],
          "Yes" if p["removed"] else ""] for p in rows],
    )


def purchase_status(p):
    if p["removed"]:
        return "Removed"
    if p["used_up"]:
        return "Used up"
    if p["out_of_date"]:
        return "Out of date"
    if p["use_soon"]:
        return "Use soon"
    if p["low"]:
        return "Running low"
    return "In stock"


@bp.get("/stock-movements.csv")
def stock_movements_csv():
    rows = db().execute(
        "SELECT m.*, p.product, p.unit FROM stock_movements m JOIN purchases p ON p.id = m.purchase_id ORDER BY m.id"
    ).fetchall()
    return csv_response(
        "stock-movements",
        ["Entered at", "Purchase ID", "Product", "Amount taken out (negative = put back)", "Unit", "Reason",
         "Batch"],
        [[r["entered_at"], purchase_ref(r["purchase_id"]), r["product"], plain(r["amount"]), r["unit"], r["reason"],
          f"B-{r['batch_id']:03d}" if r["batch_id"] else ""] for r in rows],
    )


# ----------------------------------------------------------------------------
# Edit history and dashboard
# ----------------------------------------------------------------------------

def record_link(record_type, record_id):
    """Where a history entry's record can be seen, and its short name."""
    if record_type == "purchase":
        return url_for("biz.purchase_detail", purchase_id=record_id), purchase_ref(record_id)
    if record_type == "supplier":
        return url_for("biz.supplier_form", supplier_id=record_id), supplier_ref(record_id)
    if record_type == "document":
        return url_for("biz.document_file", doc_id=record_id), f"DOC-{record_id:03d}"
    return None, f"#{record_id}"


@bp.app_context_processor
def business_template_values():
    return {"record_link": record_link, "purchase_ref": purchase_ref, "supplier_ref": supplier_ref}


@bp.get("/history")
def history():
    rows = db().execute("SELECT * FROM edit_history ORDER BY id DESC LIMIT 300").fetchall()
    return render_template("business/history.html", entries=[history_view(r) for r in rows])


@bp.get("/history.csv")
def history_csv():
    rows = [history_view(r) for r in db().execute("SELECT * FROM edit_history ORDER BY id").fetchall()]
    return csv_response(
        "edit-history",
        ["When", "Record type", "Record", "Action", "What changed"],
        [[e["changed_at"], e["type_label"], record_link(e["record_type"], e["record_id"])[1], e["action"],
          describe_changes(e)] for e in rows],
    )


@bp.get("/")
def dashboard():
    return render_template("business/dashboard.html", warnings=stock_warnings(), low_percent=LOW_STOCK_PERCENT,
                           use_soon_days=USE_SOON_DAYS)
