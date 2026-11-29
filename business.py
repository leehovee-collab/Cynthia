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
import re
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

# Uploaded files: the Documents folder, receipt and label photos.
UPLOAD_LIMIT_MB = 20

DOCUMENT_CATEGORIES = [
    "Registration and council letters",
    "Food hygiene certificates",
    "Safer Food Better Business pack",
    "Insurance",
    "Receipts and invoices",
    "Inspection reports",
    "Supplier documents",
    "Ingredient labels and specs",
    "Other",
]

# Warn on the Business page this many days before a document expires.
DOCUMENT_EXPIRY_WARNING_DAYS = 30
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
TARGET_MARGIN_PERCENT = env_float("TARGET_MARGIN_PERCENT", 60)


def parse_profit_split(text):
    """'Reinvest:30,Tax:20,Savings:10,Pay:40' -> ([('Reinvest', 30.0), ...], problem or '')."""
    pots = []
    for part in (text or "").split(","):
        if not part.strip():
            continue
        name, _colon, percent = part.rpartition(":")
        try:
            value = float(percent.strip().rstrip("%"))
        except ValueError:
            return [], f"“{part.strip()}” should look like Name:30."
        if not name.strip() or value < 0:
            return [], f"“{part.strip()}” should look like Name:30."
        pots.append((name.strip(), value))
    if not pots:
        return [], ""
    total = sum(value for _name, value in pots)
    if abs(total - 100) > 0.01:
        return [], f"The PROFIT_SPLIT percentages add up to {total:g}%, not 100%."
    return pots, ""


FRIDGE_MAX_C = env_float("FRIDGE_MAX_C", 5)
FREEZER_MAX_C = env_float("FREEZER_MAX_C", -18)

PROFIT_SPLIT_TEXT = os.getenv("PROFIT_SPLIT", "").strip()
PROFIT_SPLIT, PROFIT_SPLIT_PROBLEM = parse_profit_split(PROFIT_SPLIT_TEXT)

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
-- One recipe per product on the menu (product_id matches PRODUCTS in app.py).
CREATE TABLE IF NOT EXISTS recipes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id      TEXT NOT NULL UNIQUE,
    items_per_batch REAL NOT NULL,
    notes           TEXT NOT NULL DEFAULT '',
    entered_at      TEXT NOT NULL
);
-- The ingredients in a recipe. "ingredient" matches the Product name on
-- ingredient purchases, so the latest price can be found.
CREATE TABLE IF NOT EXISTS recipe_ingredients (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_id  INTEGER NOT NULL REFERENCES recipes(id),
    ingredient TEXT NOT NULL,
    unit       TEXT NOT NULL,
    quantity   REAL NOT NULL
);
-- Packaging used for one box of each size. cost_pence may be a fraction of a penny.
CREATE TABLE IF NOT EXISTS packaging (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    box_size   INTEGER NOT NULL,
    item       TEXT NOT NULL,
    cost_pence REAL NOT NULL,
    entered_at TEXT NOT NULL,
    removed    INTEGER NOT NULL DEFAULT 0
);
-- A bake. Ingredients used are in stock_movements (with batch_id), and
-- the orders it went into are in order_items.batch_id.
CREATE TABLE IF NOT EXISTS batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    baked_on      TEXT NOT NULL,
    product_id    TEXT NOT NULL,
    product_name  TEXT NOT NULL,
    quantity_made REAL NOT NULL,
    notes         TEXT NOT NULL DEFAULT '',
    entered_at    TEXT NOT NULL,
    removed       INTEGER NOT NULL DEFAULT 0
);
-- The bakery's own running costs (never website hosting or domain costs).
CREATE TABLE IF NOT EXISTS other_costs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    cost_on      TEXT NOT NULL,
    category     TEXT NOT NULL,
    description  TEXT NOT NULL,
    amount_pence INTEGER NOT NULL,
    document_id  INTEGER REFERENCES documents(id),
    entered_at   TEXT NOT NULL,
    removed      INTEGER NOT NULL DEFAULT 0
);
-- Which of the 14 major allergens each product contains (comma-separated keys).
CREATE TABLE IF NOT EXISTS product_allergens (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL UNIQUE,
    allergens  TEXT NOT NULL DEFAULT '',
    details    TEXT NOT NULL DEFAULT '',
    entered_at TEXT NOT NULL
);
-- Daily records. The time of each check is the real time it was entered.
CREATE TABLE IF NOT EXISTS cleaning_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task       TEXT NOT NULL,
    method     TEXT NOT NULL DEFAULT '',
    done_by    TEXT NOT NULL DEFAULT '',
    notes      TEXT NOT NULL DEFAULT '',
    entered_at TEXT NOT NULL,
    removed    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS temperature_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    appliance   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    temperature REAL NOT NULL,
    action      TEXT NOT NULL DEFAULT '',
    checked_by  TEXT NOT NULL DEFAULT '',
    entered_at  TEXT NOT NULL,
    removed     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_movements_batch ON stock_movements(batch_id);
CREATE INDEX IF NOT EXISTS idx_recipe_lines ON recipe_ingredients(recipe_id);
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
    # Each line of an order can be linked to the batch it came from.
    item_columns = {row[1] for row in db.execute("PRAGMA table_info(order_items)")}
    if item_columns and "batch_id" not in item_columns:
        db.execute("ALTER TABLE order_items ADD COLUMN batch_id INTEGER")
    # A purchase can link to a receipt (document_id) and a label photo.
    purchase_columns = {row[1] for row in db.execute("PRAGMA table_info(purchases)")}
    if "label_document_id" not in purchase_columns:
        db.execute("ALTER TABLE purchases ADD COLUMN label_document_id INTEGER REFERENCES documents(id)")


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
    "recipe": "Recipe",
    "packaging": "Packaging",
    "batch": "Batch",
    "order": "Order",
    "cost": "Other cost",
    "allergens": "Allergens",
    "cleaning": "Cleaning log",
    "temperature": "Temperature log",
    "pack": "Inspection pack",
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
        # text, textarea, date, number, money (whole pence), price (pence, fractions allowed), select
        self.kind = kind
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
            return (None if self.kind in ("number", "money", "price", "temperature") else ""), None
        if self.kind == "date":
            try:
                value = date.fromisoformat(raw)
            except ValueError:
                return None, f"“{self.label}” isn't a real date."
            if self.no_future and value > today():
                return None, f"“{self.label}” can't be in the future."
            return raw, None
        if self.kind == "temperature":
            try:
                number = float(raw.replace("°", "").replace("C", "").replace("c", "").strip())
            except ValueError:
                return None, f"“{self.label}” must be a number, e.g. 4 or -19."
            if not -60 <= number <= 60:
                return None, f"“{self.label}” doesn't look right. Please check the thermometer."
            return number, None
        if self.kind in ("number", "money", "price"):
            try:
                number = float(raw.replace("£", "").replace(",", ""))
            except ValueError:
                return None, f"“{self.label}” must be a number."
            if not number > 0 or number > 10_000_000:
                return None, f"“{self.label}” must be more than 0."
            if self.kind == "money":
                return int(round(number * 100)), None
            if self.kind == "price":
                return round(number * 100, 2), None
            return number, None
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
        if self.kind in ("money", "price"):
            return pounds_text(value)
        if self.kind == "number":
            return number_text(value)
        if self.kind == "temperature":
            return f"{number_text(value)}°C"
        if self.kind == "select":
            return self.choices.get(value, value)
        return str(value)

    def form_value(self, value):
        """The value as it goes back into the box on an edit form."""
        if value is None:
            return ""
        if self.kind in ("money", "price"):
            return pounds_text(value, symbol=False)
        if self.kind in ("number", "temperature"):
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


def pounds_text(pence, symbol=True):
    """Pence as pounds: 350 -> '£3.50', 2.5 -> '£0.025' (extra places only when needed)."""
    text = f"{pence / 100:,.4f}" if symbol else f"{pence / 100:.4f}"
    whole, decimals = text.split(".")
    decimals = decimals.rstrip("0").ljust(2, "0")
    return ("£" if symbol else "") + whole + "." + decimals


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
    if doc is None or doc["removed"] or not doc["stored_name"]:
        abort(404)
    path = document_path(doc)
    if not os.path.isfile(path):
        abort(404)
    return send_file(
        path,
        mimetype=doc["content_type"] or None,
        as_attachment=request.args.get("download") == "1",
        download_name=doc["original_name"] or doc["stored_name"],
    )


# ----------------------------------------------------------------------------
# Documents folder
# ----------------------------------------------------------------------------

DOCUMENT_FIELDS = [
    Field("title", "Title", required=False, max_len=200,
          hint="e.g. Food hygiene certificate level 2. Left blank, the file name is used."),
    Field("category", "Category", kind="select", choices={c: c for c in DOCUMENT_CATEGORIES}),
    Field("doc_date", "Date on the document", kind="date", no_future=True),
    Field("expiry_date", "Expiry or renewal date", kind="date", required=False,
          hint="If it runs out, e.g. insurance or a certificate. You'll be warned 30 days before."),
    Field("notes", "Notes", kind="textarea", required=False, max_len=1000),
]


def doc_ref(doc_id):
    return f"DOC-{doc_id:03d}" if doc_id else ""


def document_path(doc):
    return os.path.join(core.documents_path, os.path.basename(doc["stored_name"]))


def document_view(row, on_day=None):
    d = dict(row)
    on_day = on_day or today()
    d["ref"] = doc_ref(row["id"])
    d["extension"] = os.path.splitext(row["original_name"] or row["stored_name"])[1].lower()
    d["is_image"] = d["extension"] in (".jpg", ".jpeg", ".png")
    d["is_photo"] = d["is_image"] or d["extension"] in (".heic", ".heif")
    d["kind_label"] = {".pdf": "PDF", ".doc": "Word", ".docx": "Word"}.get(d["extension"], "Photo" if d["is_photo"] else "File")
    d["size_text"] = (f"{row['size_bytes'] / 1024 / 1024:.1f} MB" if row["size_bytes"] >= 1024 * 1024
                      else f"{max(row['size_bytes'] // 1024, 1)} KB")
    d["days_to_expiry"] = (date.fromisoformat(row["expiry_date"]) - on_day).days if row["expiry_date"] else None
    d["expired"] = d["days_to_expiry"] is not None and d["days_to_expiry"] < 0
    d["expiring"] = d["days_to_expiry"] is not None and 0 <= d["days_to_expiry"] <= DOCUMENT_EXPIRY_WARNING_DAYS
    return d


def find_document(doc_id):
    row = db().execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        abort(404)
    return document_view(row)


def documents_for_picking(category, current_id=None):
    """Documents to link from a purchase: that category first (newest first), plus whatever is linked now."""
    rows = db().execute(
        "SELECT * FROM documents WHERE removed = 0 AND (category = ? OR id = ?) "
        "ORDER BY doc_date DESC, id DESC LIMIT 100", (category, current_id or 0),
    ).fetchall()
    return [document_view(r) for r in rows]


def document_links(doc_id):
    """Records that use a document, as (link, name) pairs."""
    links = []
    for row in db().execute("SELECT id, product, document_id, label_document_id FROM purchases "
                            "WHERE document_id = ? OR label_document_id = ?", (doc_id, doc_id)):
        what = "receipt" if row["document_id"] == doc_id else "label"
        links.append((url_for("biz.purchase_detail", purchase_id=row["id"]),
                      f"{purchase_ref(row['id'])} {row['product']} ({what})"))
    for row in db().execute("SELECT id, description FROM other_costs WHERE document_id = ?", (doc_id,)):
        links.append((url_for("biz.cost_form", cost_id=row["id"]), f"{cost_ref(row['id'])} {row['description']}"))
    return links


def expiring_documents():
    limit = (today() + timedelta(days=DOCUMENT_EXPIRY_WARNING_DAYS)).isoformat()
    rows = db().execute(
        "SELECT * FROM documents WHERE removed = 0 AND expiry_date != '' AND expiry_date <= ? ORDER BY expiry_date",
        (limit,),
    ).fetchall()
    return [document_view(r) for r in rows]


@bp.get("/documents")
def documents():
    search = request.args.get("q", "").strip()[:100]
    show_deleted = request.args.get("show") == "deleted"
    rows = db().execute(
        "SELECT * FROM documents WHERE removed = ? ORDER BY doc_date DESC, id DESC", (int(show_deleted),)
    ).fetchall()
    on_day = today()
    docs = [document_view(r, on_day) for r in rows]
    if search:
        words = search.lower().split()
        docs = [d for d in docs if all(
            w in " ".join([d["ref"], d["title"], d["category"], d["notes"], d["original_name"]]).lower()
            for w in words)]
    groups = [(category, [d for d in docs if d["category"] == category]) for category in DOCUMENT_CATEGORIES]
    others = [d for d in docs if d["category"] not in DOCUMENT_CATEGORIES]
    if others:
        groups.append(("Other", others))
    return render_template("business/documents.html", groups=[g for g in groups if g[1]], search=search,
                           total=len(docs), show_deleted=show_deleted, categories=DOCUMENT_CATEGORIES)


def chosen_upload(files, *names):
    """The first of these file boxes that has a file in it (camera or file picker)."""
    for name in names:
        upload = files.get(name)
        if upload is not None and upload.filename:
            return upload
    return None


@bp.route("/documents/new", methods=["GET", "POST"])
def document_new():
    errors = []
    if request.method == "POST":
        values, errors = read_form(DOCUMENT_FIELDS, request.form)
        upload = chosen_upload(request.files, "photo", "file")
        extension = None
        if upload is None:
            errors.insert(0, "Please take a photo or choose a file.")
        else:
            try:
                extension = check_upload(upload)
            except UploadProblem as error:
                errors.insert(0, str(error))
        if not errors:
            title = values["title"] or os.path.splitext(os.path.basename(upload.filename))[0][:200] or "Document"
            with transaction(db()):
                doc_id = save_document(upload, extension, title, values["category"], values["doc_date"], values["notes"])
                if values["expiry_date"]:
                    db().execute("UPDATE documents SET expiry_date = ? WHERE id = ?", (values["expiry_date"], doc_id))
                    log_history("document", doc_id, "edited", {"Expiry or renewal date": ["", values["expiry_date"]]})
            flash(f"Saved as {doc_ref(doc_id)}.")
            return redirect(url_for("biz.document_detail", doc_id=doc_id))
        current = request.form
    else:
        current = {"doc_date": today().isoformat(), "category": request.args.get("category", "")}
    return render_template("business/document_form.html", row=None, fields=DOCUMENT_FIELDS, values=current,
                           errors=errors, limit_mb=UPLOAD_LIMIT_MB)


@bp.route("/documents/<int:doc_id>/edit", methods=["GET", "POST"])
def document_edit(doc_id):
    doc = find_document(doc_id)
    if doc["removed"]:
        abort(404)
    errors = []
    if request.method == "POST":
        values, errors = read_form(DOCUMENT_FIELDS, request.form)
        if not errors:
            values["title"] = values["title"] or doc["title"]
            with transaction(db()):
                changed = update_record("documents", "document", DOCUMENT_FIELDS, doc, values)
            flash("Changes saved." if changed else "Nothing was changed.")
            return redirect(url_for("biz.document_detail", doc_id=doc_id))
        current = request.form
    else:
        current = {f.name: f.form_value(doc[f.name]) for f in DOCUMENT_FIELDS}
    return render_template("business/document_form.html", row=doc, fields=DOCUMENT_FIELDS, values=current,
                           errors=errors, limit_mb=UPLOAD_LIMIT_MB)


@bp.get("/documents/<int:doc_id>")
def document_detail(doc_id):
    doc = find_document(doc_id)
    return render_template("business/document.html", d=doc, links=document_links(doc_id),
                           history=history_for("document", doc_id))


@bp.post("/documents/<int:doc_id>/delete")
def document_delete(doc_id):
    """Delete the file. Its details stay, marked deleted, and the deletion is in the edit history."""
    doc = find_document(doc_id)
    if doc["removed"]:
        flash("That document was already deleted.")
        return redirect(url_for("biz.documents"))
    unlinked = []
    with transaction(db()):
        for column, label in (("document_id", "Receipt document"), ("label_document_id", "Label document")):
            for row in db().execute(f"SELECT id FROM purchases WHERE {column} = ?", (doc_id,)).fetchall():
                db().execute(f"UPDATE purchases SET {column} = NULL WHERE id = ?", (row["id"],))
                log_history("purchase", row["id"], "edited", {label: [doc["ref"] + " (deleted)", ""]})
                unlinked.append(purchase_ref(row["id"]))
        for row in db().execute("SELECT id FROM other_costs WHERE document_id = ?", (doc_id,)).fetchall():
            db().execute("UPDATE other_costs SET document_id = NULL WHERE id = ?", (row["id"],))
            log_history("cost", row["id"], "edited", {"Receipt document": [doc["ref"] + " (deleted)", ""]})
            unlinked.append(cost_ref(row["id"]))
        db().execute("UPDATE documents SET removed = 1 WHERE id = ?", (doc_id,))
        log_history("document", doc_id, "deleted", {
            "Title": doc["title"], "Category": doc["category"], "File": doc["original_name"],
            **({"Taken off": ", ".join(unlinked)} if unlinked else {}),
        })
    path = document_path(doc)
    if doc["stored_name"] and os.path.isfile(path):
        os.remove(path)
    flash(f"{doc['ref']} deleted." + (f" It was taken off {', '.join(unlinked)}." if unlinked else ""))
    return redirect(url_for("biz.documents"))


@bp.get("/documents.csv")
def documents_csv():
    rows = [document_view(r) for r in db().execute("SELECT * FROM documents ORDER BY id")]
    return csv_response(
        "documents",
        ["Document", "Entered at", "Title", "Category", "Date", "Expiry or renewal date", "File name", "Type",
         "Size", "Used by", "Notes", "Deleted"],
        [[d["ref"], d["entered_at"], d["title"], d["category"], d["doc_date"], d["expiry_date"], d["original_name"],
          d["kind_label"], d["size_text"], "; ".join(name for _link, name in document_links(d["id"])),
          d["notes"], "Yes" if d["removed"] else ""] for d in rows],
    )


def safe_file_name(text):
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', "-", text).strip(" .-")[:80] or "document"


@bp.get("/download-everything.zip")
def download_everything():
    """One zip of every document plus the inspection pack, as a backup.
    Built in a temporary file so a big folder of photos doesn't fill the memory."""
    import tempfile
    import zipfile
    docs = [document_view(r) for r in db().execute("SELECT * FROM documents WHERE removed = 0 ORDER BY id")]
    missing = []
    backup = tempfile.TemporaryFile()
    with zipfile.ZipFile(backup, "w", zipfile.ZIP_DEFLATED) as pack:
        pack.writestr("README.txt", inspection_readme() + "\r\ndocuments/: every document, in a folder for each "
                      "category. documents.csv lists them all.\r\n")
        for name, text in inspection_csvs():
            pack.writestr(f"inspection-pack/{name}", text.encode("utf-8"))
        for d in docs:
            path = document_path(d)
            if not d["stored_name"] or not os.path.isfile(path):
                missing.append(d["ref"])
                continue
            name = f"{d['doc_date'] or d['entered_at'][:10]} {safe_file_name(d['title'])} ({d['ref']}){d['extension']}"
            # Photos and PDFs are already compressed, so they're stored as they are.
            pack.write(path, f"documents/{safe_file_name(d['category'])}/{name}", compress_type=zipfile.ZIP_STORED)
        if missing:
            pack.writestr("MISSING-FILES.txt", "These documents' files couldn't be found:\r\n" + "\r\n".join(missing))
    log_history("pack", 0, "everything downloaded", {"Documents": str(len(docs) - len(missing)),
                                                     **({"Missing files": ", ".join(missing)} if missing else {})})
    backup.seek(0)
    return send_file(backup, mimetype="application/zip", as_attachment=True,
                     download_name=f"bakery-records-{today().isoformat()}.zip")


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
        doc_choices, doc_errors = read_purchase_documents(request)
        errors += doc_errors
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
                docs_changed = save_purchase_documents(record_id, row, values, doc_choices)
            if row is None:
                flash(f"Saved as {purchase_ref(record_id)}.")
            else:
                flash("Changes saved." if changed or docs_changed else "Nothing was changed.")
            return redirect(url_for("biz.purchase_detail", purchase_id=record_id))
        current = request.form
    elif row:
        current = {f.name: f.form_value(row[f.name]) for f in PURCHASE_FIELDS}
        current["supplier_id"] = str(row["supplier_id"] or "")
        for column, _upload, link_name, _category, _label in PURCHASE_DOCUMENTS:
            current[link_name] = str(row[column] or "")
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
        receipt_docs=documents_for_picking("Receipts and invoices", row["document_id"] if row else None),
        label_docs=documents_for_picking("Ingredient labels and specs", row["label_document_id"] if row else None),
    )


# The documents a purchase can link to: (column, upload box, "pick existing" box, category, name).
PURCHASE_DOCUMENTS = [
    ("document_id", "receipt_photo", "receipt_link", "Receipts and invoices", "Receipt"),
    ("label_document_id", "label_photo", "label_link", "Ingredient labels and specs", "Label"),
]


def linked_documents(purchase):
    """[(name, document)] for a purchase's receipt and label, if they're linked and not deleted."""
    found = []
    for column, _upload, _link, _category, label in PURCHASE_DOCUMENTS:
        if purchase[column]:
            row = db().execute("SELECT * FROM documents WHERE id = ? AND removed = 0", (purchase[column],)).fetchone()
            if row:
                found.append((label, document_view(row)))
    return found


def read_purchase_documents(req):
    """Check the receipt and label boxes on the purchase form before anything is saved.
    For each: a new upload, or an existing document picked from the list (or none)."""
    choices, errors = {}, []
    for column, upload_name, link_name, _category, label in PURCHASE_DOCUMENTS:
        upload = req.files.get(upload_name)
        try:
            extension = check_upload(upload)
        except UploadProblem as error:
            errors.append(f"{label} photo: {error}")
            extension = None
        link_id = None
        raw = (req.form.get(link_name) or "").strip()
        if raw:
            try:
                link_id = int(raw)
            except ValueError:
                link_id = -1
            if not db().execute("SELECT 1 FROM documents WHERE id = ? AND removed = 0", (link_id,)).fetchone():
                errors.append(f"That {label.lower()} document can't be found. Please choose another.")
        choices[column] = (upload, extension, link_id)
    return choices, errors


def save_purchase_documents(record_id, row, values, choices):
    changed = False
    for column, _upload, _link, category, label in PURCHASE_DOCUMENTS:
        upload, extension, link_id = choices[column]
        old_id = row[column] if row else None
        new_id = (save_document(upload, extension, f"{label} - {purchase_ref(record_id)} {values['product']}",
                                category, values["bought_on"]) if extension else link_id)
        if new_id != old_id:
            db().execute(f"UPDATE purchases SET {column} = ? WHERE id = ?", (new_id, record_id))
            log_history("purchase", record_id, "edited", {f"{label} document": [doc_ref(old_id), doc_ref(new_id)]})
            changed = True
    return changed


@bp.get("/purchases/<int:purchase_id>")
def purchase_detail(purchase_id):
    purchase = find_purchase(purchase_id)
    low_stock([p for p in all_purchases() if p["id"] == purchase_id] or [purchase])
    movements = db().execute(
        "SELECT * FROM stock_movements WHERE purchase_id = ? ORDER BY id", (purchase_id,)
    ).fetchall()
    document = linked_documents(purchase)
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
         "Date", "Stored", "Receipt reference", "Receipt document", "Label document", "Used", "Remaining", "Status", "Notes",
         "Removed"],
        [[p["ref"], p["entered_at"], p["bought_on"], p["supplier_name"] or "", p["product"], p["brand"],
          plain(p["pack_size"]), p["unit"], plain(p["packs"]), plain(p["total_qty"]), f"{p['total_pence'] / 100:.2f}",
          f"{p['unit_cost']:.5f}", p["lot_code"], p["date_label"], p["expiry_date"], p["storage"],
          p["receipt_ref"], doc_ref(p["document_id"]), doc_ref(p["label_document_id"]),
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
# Recipes and costing
# ----------------------------------------------------------------------------

RECIPE_FIELDS = [
    Field("items_per_batch", "How many one batch makes", kind="number",
          hint="Count what goes into boxes: rolls, cookies, or traybake squares."),
    Field("notes", "Notes", kind="textarea", required=False, max_len=1000,
          hint="Anything useful, e.g. tin size or oven temperature."),
]


def find_product(product_id):
    for product in core.products:
        if product["id"] == product_id:
            return product
    abort(404)


def ingredient_key(name, unit):
    return name.strip().lower(), unit


def latest_prices():
    """The most recent purchase of each ingredient, keyed by (name in lower case, unit).
    Recipes are costed at this price."""
    latest = {}
    for p in all_purchases():  # newest first
        latest.setdefault(ingredient_key(p["product"], p["unit"]), p)
    return latest


def recipe_for(product_id):
    recipe = db().execute("SELECT * FROM recipes WHERE product_id = ?", (product_id,)).fetchone()
    lines = []
    if recipe:
        lines = db().execute(
            "SELECT * FROM recipe_ingredients WHERE recipe_id = ? ORDER BY id", (recipe["id"],)
        ).fetchall()
    return recipe, lines


def cost_recipe(recipe, lines, prices):
    """Cost of one batch and one item, at the latest purchase prices.
    "missing" lists ingredients with no purchase to take a price from."""
    costed, missing, batch_pence = [], [], 0.0
    units_bought = {}
    for key in prices:
        units_bought.setdefault(key[0], []).append(key[1])
    for line in lines:
        key = ingredient_key(line["ingredient"], line["unit"])
        purchase = prices.get(key)
        cost = line["quantity"] * purchase["unit_cost"] * 100 if purchase else None
        problem = ""
        if purchase is None:
            other_units = units_bought.get(key[0])
            problem = (f"bought in {' and '.join(other_units)}, not {line['unit']}" if other_units
                       else "no purchase logged yet")
            missing.append(f"{line['ingredient']} ({problem})")
        else:
            batch_pence += cost
        costed.append({"line": line, "purchase": purchase, "cost_pence": cost, "problem": problem})
    items = recipe["items_per_batch"] if recipe else 0
    complete = bool(recipe and lines and not missing)
    return {
        "recipe": recipe,
        "lines": costed,
        "missing": missing,
        "complete": complete,
        "batch_pence": batch_pence if complete else None,
        "item_pence": batch_pence / items if complete and items else None,
    }


def packaging_rows(include_removed=False):
    where = "" if include_removed else " WHERE removed = 0"
    return db().execute(f"SELECT * FROM packaging{where} ORDER BY box_size, id").fetchall()


def packaging_costs():
    """Packaging cost of one box, for each box size."""
    costs = {size: 0.0 for size in core.box_sizes}
    for row in packaging_rows():
        costs[row["box_size"]] = costs.get(row["box_size"], 0.0) + row["cost_pence"]
    return costs


def margin_table():
    """Every product and box size: price, costs, profit and margin."""
    prices = latest_prices()
    packaging = packaging_costs()
    table = []
    for product in core.products:
        costing = cost_recipe(*recipe_for(product["id"]), prices)
        boxes = []
        for size in core.box_sizes:
            price = round(product["prices"][size] * 100)
            ingredients = costing["item_pence"] * size if costing["item_pence"] is not None else None
            pack = packaging.get(size, 0.0)
            total = ingredients + pack if ingredients is not None else None
            profit = price - total if total is not None else None
            margin = profit / price * 100 if profit is not None and price else None
            boxes.append({
                "size": size, "price_pence": price, "ingredient_pence": ingredients, "packaging_pence": pack,
                "total_pence": total, "profit_pence": profit, "margin": margin,
                "below_target": margin is not None and margin < TARGET_MARGIN_PERCENT,
            })
        table.append({"product": product, "costing": costing, "boxes": boxes})
    return table


@bp.get("/recipes")
def recipes():
    prices = latest_prices()
    rows = [{"product": p, "costing": cost_recipe(*recipe_for(p["id"]), prices)} for p in core.products]
    return render_template("business/recipes.html", rows=rows, kind_labels=core.kind_labels)


@bp.get("/recipes/<product_id>")
def recipe_detail(product_id):
    product = find_product(product_id)
    recipe, lines = recipe_for(product_id)
    return render_template(
        "business/recipe.html", product=product, costing=cost_recipe(recipe, lines, latest_prices()),
        history=history_for("recipe", recipe["id"]) if recipe else [], kind_labels=core.kind_labels,
    )


def read_recipe_lines(form):
    """The ingredient rows from the recipe form. Blank rows are skipped."""
    lines, errors, seen = [], [], set()
    names, quantities, units = form.getlist("ingredient"), form.getlist("quantity"), form.getlist("unit")
    for name, quantity, unit in zip(names, quantities, units):
        name, quantity = name.strip(), quantity.strip().replace(",", "")
        if not name and not quantity:
            continue
        if not name:
            errors.append(f"A row has an amount ({quantity}) but no ingredient name.")
            continue
        if len(name) > 100:
            errors.append(f"“{name[:30]}…” is too long for an ingredient name.")
            continue
        try:
            amount = float(quantity)
        except ValueError:
            amount = 0
        if not amount > 0:
            errors.append(f"Please give an amount for {name}, as a number more than 0.")
            continue
        if unit not in UNITS:
            errors.append(f"Please choose a unit for {name}.")
            continue
        key = ingredient_key(name, unit)
        if key in seen:
            errors.append(f"{name} is listed twice. Please add the amounts together on one row.")
            continue
        seen.add(key)
        lines.append({"ingredient": name, "unit": unit, "quantity": amount})
    return lines, errors


def line_text(line):
    return f"{number_text(line['quantity'])} {line['unit']}"


@bp.route("/recipes/<product_id>/edit", methods=["GET", "POST"])
def recipe_form(product_id):
    product = find_product(product_id)
    recipe, old_lines = recipe_for(product_id)
    errors = []
    if request.method == "POST":
        values, errors = read_form(RECIPE_FIELDS, request.form)
        lines, line_errors = read_recipe_lines(request.form)
        errors += line_errors
        if not lines and not line_errors:
            errors.append("Please add at least one ingredient.")
        if not errors:
            with transaction(db()):
                if recipe is None:
                    recipe_id = insert_record(
                        "recipes", "recipe", RECIPE_FIELDS, {"product_id": product_id, **values},
                        {"Product": product["name"], **{l["ingredient"]: line_text(l) for l in lines}},
                    )
                else:
                    recipe_id = recipe["id"]
                    before = {ingredient_key(l["ingredient"], l["unit"]): l for l in old_lines}
                    after = {ingredient_key(l["ingredient"], l["unit"]): l for l in lines}
                    changes = {}
                    for key in before.keys() | after.keys():
                        old, new = before.get(key), after.get(key)
                        old_text, new_text = (line_text(old) if old else ""), (line_text(new) if new else "")
                        if old_text != new_text or (old and new and old["ingredient"] != new["ingredient"]):
                            changes[(new or old)["ingredient"]] = [old_text, new_text]
                    update_record("recipes", "recipe", RECIPE_FIELDS, recipe, values, changes)
                db().execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (recipe_id,))
                db().executemany(
                    "INSERT INTO recipe_ingredients (recipe_id, ingredient, unit, quantity) VALUES (?, ?, ?, ?)",
                    [(recipe_id, l["ingredient"], l["unit"], l["quantity"]) for l in lines],
                )
            flash("Recipe saved.")
            return redirect(url_for("biz.recipe_detail", product_id=product_id))
        current = request.form
        rows = [{"ingredient": n, "quantity": q, "unit": u} for n, q, u in
                zip(request.form.getlist("ingredient"), request.form.getlist("quantity"), request.form.getlist("unit"))]
    else:
        current = {f.name: f.form_value(recipe[f.name]) for f in RECIPE_FIELDS} if recipe else {}
        rows = [{"ingredient": l["ingredient"], "quantity": number_text(l["quantity"], commas=False),
                 "unit": l["unit"]} for l in old_lines]
    rows = [r for r in rows if r["ingredient"] or r["quantity"]]
    rows += [{"ingredient": "", "quantity": "", "unit": ""}] * 3
    known = sorted({(p["product"], p["unit"]) for p in latest_prices().values()}, key=lambda k: k[0].lower())
    return render_template(
        "business/recipe_form.html", product=product, recipe=recipe, fields=RECIPE_FIELDS, values=current,
        rows=rows, errors=errors, units=UNITS, known=known, kind_labels=core.kind_labels,
    )


@bp.get("/recipes.csv")
def recipes_csv():
    prices = latest_prices()
    out = []
    for product in core.products:
        costing = cost_recipe(*recipe_for(product["id"]), prices)
        recipe = costing["recipe"]
        for item in costing["lines"]:
            line, purchase = item["line"], item["purchase"]
            out.append([
                product["name"], plain(recipe["items_per_batch"]), line["ingredient"], plain(line["quantity"]),
                line["unit"], purchase["ref"] if purchase else "", purchase["bought_on"] if purchase else "",
                f"{purchase['unit_cost']:.5f}" if purchase else "",
                f"{item['cost_pence'] / 100:.2f}" if item["cost_pence"] is not None else item["problem"],
            ])
    return csv_response(
        "recipes",
        ["Product", "Makes per batch", "Ingredient", "Quantity per batch", "Unit", "Priced from purchase",
         "Purchase date", "Cost per unit (£)", "Cost per batch (£)"],
        out,
    )


# ----------------------------------------------------------------------------
# Packaging (settings page) and margins
# ----------------------------------------------------------------------------

PACKAGING_FIELDS = [
    Field("item", "Item", max_len=100, hint="e.g. Box, Sticker, Card, Ribbon"),
    Field("cost_pence", "Cost for one box (£)", kind="price",
          hint="e.g. 0.45. For 200 stickers costing £5, that's 0.025 each."),
]


@bp.get("/settings")
def settings():
    rows = packaging_rows()
    by_size = {size: [r for r in rows if r["box_size"] == size] for size in core.box_sizes}
    return render_template(
        "business/settings.html", by_size=by_size, totals=packaging_costs(), fields=PACKAGING_FIELDS,
        target=TARGET_MARGIN_PERCENT, low_percent=LOW_STOCK_PERCENT, use_soon_days=USE_SOON_DAYS,
        documents_path=core.documents_path, split=PROFIT_SPLIT, split_problem=PROFIT_SPLIT_PROBLEM,
        fridge_max=FRIDGE_MAX_C, freezer_max=FREEZER_MAX_C,
    )


@bp.post("/settings/packaging/add")
def packaging_add():
    size = request.form.get("box_size", type=int)
    if size not in core.box_sizes:
        abort(400)
    values, errors = read_form(PACKAGING_FIELDS, request.form)
    if errors:
        flash(" ".join(errors))
    else:
        with transaction(db()):
            insert_record("packaging", "packaging", PACKAGING_FIELDS, {"box_size": size, **values},
                          {"Box size": f"box of {size}"})
        flash(f"{values['item']} added to the box of {size}.")
    return redirect(url_for("biz.settings") + f"#box-{size}")


@bp.post("/settings/packaging/<int:item_id>/edit")
def packaging_edit(item_id):
    row = db().execute("SELECT * FROM packaging WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        abort(404)
    values, errors = read_form(PACKAGING_FIELDS, request.form)
    if errors:
        flash(" ".join(errors))
    else:
        with transaction(db()):
            changed = update_record("packaging", "packaging", PACKAGING_FIELDS, row, values)
        flash("Saved." if changed else "Nothing was changed.")
    return redirect(url_for("biz.settings") + f"#box-{row['box_size']}")


@bp.post("/settings/packaging/<int:item_id>/remove")
def packaging_remove(item_id):
    row = db().execute("SELECT * FROM packaging WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        abort(404)
    with transaction(db()):
        set_removed("packaging", "packaging", item_id, True)
    flash(f"{row['item']} removed from the box of {row['box_size']}.")
    return redirect(url_for("biz.settings") + f"#box-{row['box_size']}")


@bp.get("/packaging.csv")
def packaging_csv():
    return csv_response(
        "packaging",
        ["Box size", "Item", "Cost per box (£)", "Entered at", "Removed"],
        [[r["box_size"], r["item"], f"{r['cost_pence'] / 100:.4f}", r["entered_at"], "Yes" if r["removed"] else ""]
         for r in packaging_rows(include_removed=True)],
    )


@bp.get("/margins")
def margins():
    return render_template("business/margins.html", table=margin_table(), target=TARGET_MARGIN_PERCENT)


@bp.get("/margins.csv")
def margins_csv():
    def pounds(pence):
        return "" if pence is None else f"{pence / 100:.2f}"

    out = []
    for row in margin_table():
        for box in row["boxes"]:
            out.append([
                row["product"]["name"], box["size"], pounds(box["price_pence"]), pounds(box["ingredient_pence"]),
                pounds(box["packaging_pence"]), pounds(box["total_pence"]), pounds(box["profit_pence"]),
                "" if box["margin"] is None else f"{box['margin']:.1f}",
                "Yes" if box["below_target"] else ("" if box["margin"] is not None else "Recipe not costed"),
            ])
    return csv_response(
        "margins",
        ["Product", "Box size", "Selling price (£)", "Ingredient cost (£)", "Packaging cost (£)",
         "Total cost (£)", "Profit (£)", "Margin %", f"Below {TARGET_MARGIN_PERCENT:g}% target"],
        out,
    )


def margin_warnings():
    below, uncosted = [], []
    for row in margin_table():
        if not row["costing"]["complete"]:
            uncosted.append(row)
        below += [{"product": row["product"], **box} for box in row["boxes"] if box["below_target"]]
    return {"below": below, "uncosted": uncosted}


# ----------------------------------------------------------------------------
# Batches (what was baked, from which ingredients)
# ----------------------------------------------------------------------------

BATCH_FIELDS = [
    Field("baked_on", "Date baked", kind="date", no_future=True),
    Field("quantity_made", "How many you made", kind="number",
          hint="Rolls, cookies, or traybake squares - the same as you count them in boxes."),
    Field("notes", "Notes", kind="textarea", required=False, max_len=500),
]

# Orders can be linked to batches baked up to this many days before their collection day.
BATCH_PICK_DAYS = 14


def batch_ref(batch_id):
    return f"B-{batch_id:03d}"


BATCH_QUERY = (
    "SELECT b.*, "
    # Cost of the ingredients actually used, at what was paid for each purchase.
    "COALESCE((SELECT SUM(m.amount * p.total_pence / (p.pack_size * p.packs)) FROM stock_movements m "
    "  JOIN purchases p ON p.id = m.purchase_id WHERE m.batch_id = b.id), 0) AS cost_pence, "
    "COALESCE((SELECT SUM(i.box_size * i.quantity) FROM order_items i JOIN orders o ON o.id = i.order_id "
    "  WHERE i.batch_id = b.id AND o.cancelled = 0), 0) AS assigned "
    "FROM batches b"
)


def batch_view(row):
    b = dict(row)
    b["ref"] = batch_ref(row["id"])
    b["item_pence"] = row["cost_pence"] / row["quantity_made"] if row["quantity_made"] else None
    b["over_assigned"] = row["assigned"] > row["quantity_made"] + 1e-6
    return b


def find_batch(batch_id):
    row = db().execute(BATCH_QUERY + " WHERE b.id = ?", (batch_id,)).fetchone()
    if row is None:
        abort(404)
    return batch_view(row)


def batch_ingredients(batch_id):
    """What each purchase gave to a batch (net of any corrections)."""
    rows = db().execute(
        "SELECT m.purchase_id, SUM(m.amount) AS amount FROM stock_movements m "
        "WHERE m.batch_id = ? GROUP BY m.purchase_id HAVING SUM(m.amount) > 1e-9 ORDER BY MIN(m.id)",
        (batch_id,),
    ).fetchall()
    used = []
    for row in rows:
        p = find_purchase(row["purchase_id"])
        used.append({"purchase": p, "amount": row["amount"], "cost_pence": row["amount"] * p["unit_cost"] * 100})
    return used


def usable_stock(baked_on):
    """Purchases that could have gone into a bake on that day: bought by then, still in date
    then, and with some left. Oldest date first, so the oldest stock is used first."""
    stock = [
        p for p in all_purchases()
        if not p["used_up"] and p["bought_on"] <= baked_on and p["expiry_date"] >= baked_on
    ]
    return sorted(stock, key=lambda p: (p["expiry_date"], p["bought_on"], p["id"]))


def rounded(amount, unit):
    return round(amount, 2 if unit == "items" else 1)


def ingredient_plan(product_id, made, stock):
    """For each recipe ingredient: how much is needed for this many, and how much to take
    from each in-date purchase, oldest first."""
    recipe, lines = recipe_for(product_id)
    groups = []
    if recipe and recipe["items_per_batch"]:
        scale = made / recipe["items_per_batch"]
        for line in lines:
            need = rounded(line["quantity"] * scale, line["unit"])
            key = ingredient_key(line["ingredient"], line["unit"])
            left, options = need, []
            for p in stock:
                if ingredient_key(p["product"], p["unit"]) != key:
                    continue
                take = rounded(min(left, p["remaining"]), p["unit"]) if left > 0 else 0
                options.append({"purchase": p, "amount": take})
                left -= take
            groups.append({"ingredient": line["ingredient"], "unit": line["unit"], "need": need,
                           "short": rounded(left, line["unit"]) if left > 1e-6 else 0, "options": options})
    return recipe, groups


@bp.get("/batches")
def batches():
    rows = [batch_view(r) for r in db().execute(BATCH_QUERY + " ORDER BY b.baked_on DESC, b.id DESC LIMIT 200")]
    return render_template("business/batches.html", batches=rows, kind_labels=core.kind_labels,
                           products={p["id"]: p for p in core.products})


@bp.get("/batches/new")
def batch_new():
    """Step 1: what, when and how many."""
    product_id = request.args.get("product_id", "")
    values = {"baked_on": today().isoformat(), **request.args.to_dict()}
    if product_id and "quantity_made" not in request.args:
        recipe, _lines = recipe_for(product_id)
        if recipe:
            values["quantity_made"] = number_text(recipe["items_per_batch"], commas=False)
    return render_template("business/batch_new.html", products=core.products, fields=BATCH_FIELDS,
                           values=values, errors=[])


@bp.route("/batches/new/ingredients", methods=["GET", "POST"])
def batch_ingredients_form():
    """Step 2: which ingredient purchases were used. Saving creates the batch and takes the stock out."""
    form = request.form if request.method == "POST" else request.args
    product_id = form.get("product_id", "")
    product = next((p for p in core.products if p["id"] == product_id), None)
    values, errors = read_form(BATCH_FIELDS, form)
    if product is None:
        errors.insert(0, "Please choose what you baked.")
    if errors and request.method == "GET":
        return render_template("business/batch_new.html", products=core.products, fields=BATCH_FIELDS,
                               values=form, errors=errors)
    stock = usable_stock(values["baked_on"]) if values.get("baked_on") else []
    recipe, groups = ingredient_plan(product_id, values["quantity_made"], stock) if not errors else (None, [])
    entered = {}

    if request.method == "POST":
        amounts, problems = read_batch_amounts(form, {p["id"]: p for p in stock})
        errors += problems
        entered = {key: form.get(key, "") for key in form if key.startswith("use_")}
        if not amounts and not problems:
            errors.append("Please enter how much of at least one ingredient you used.")
        if not errors:
            with transaction(db()):
                batch_id = insert_record(
                    "batches", "batch", BATCH_FIELDS,
                    {"product_id": product_id, "product_name": product["name"], **values},
                    {"Product": product["name"]},
                )
                for purchase_id, amount in amounts.items():
                    use_in_batch(batch_id, stock_by_id(stock)[purchase_id], amount)
            flash(f"Saved as batch {batch_ref(batch_id)}. The ingredients have been taken out of stock.")
            return redirect(url_for("biz.batch_detail", batch_id=batch_id))

    picker = picker_data(values.get("baked_on") or today().isoformat())
    for group in groups:  # say why stock of a recipe ingredient can't be used
        name = group["ingredient"].strip().lower()
        group["blocked"] = [o for o in picker["others"] if o["product"].strip().lower() == name][:5]
    return render_template(
        "business/batch_ingredients.html", product=product, values=values, form=form, recipe=recipe,
        groups=groups, entered=entered, errors=errors, kind_labels=core.kind_labels,
        picker=picker, **quick_purchase_context(),
    )


def stock_by_id(stock):
    return {p["id"]: p for p in stock}


def picker_item(p):
    """What the ingredient search box needs to know about one usable purchase."""
    return {
        "id": p["id"], "ref": p["ref"], "product": p["product"], "brand": p["brand"], "unit": p["unit"],
        "remaining": p["remaining"], "remaining_text": qty_filter(p["remaining"], p["unit"]),
        "date_text": f"{p['date_label'].lower()} {day_filter(p['expiry_date'])}", "lot": p["lot_code"],
        "supplier": p["supplier_name"] or "",
    }


def unusable_reason(p, baked_on):
    if p["used_up"]:
        return "used up"
    if p["bought_on"] > baked_on:
        return f"bought {day_filter(p['bought_on'])}, after the bake"
    return f"{p['date_label'].lower()} {day_filter(p['expiry_date'])}, out of date for the bake"


def picker_data(baked_on):
    """Everything the ingredient search box searches: purchases usable on the bake day
    (oldest date first), and the rest with the reason they can't be used."""
    usable = usable_stock(baked_on)
    usable_ids = {p["id"] for p in usable}
    others = [{"ref": p["ref"], "product": p["product"], "brand": p["brand"], "lot": p["lot_code"],
               "reason": unusable_reason(p, baked_on)}
              for p in all_purchases() if p["id"] not in usable_ids]
    return {"baked_on": baked_on, "baked_text": day_filter(baked_on),
            "usable": [picker_item(p) for p in usable], "others": others}


# The boxes on the quick "Log new purchase" form shown on batch pages (notes and receipt
# reference can be added later from the purchase's own page).
QUICK_PURCHASE_FIELDS = [f for f in PURCHASE_FIELDS if f.name not in ("notes", "receipt_ref")]


def quick_purchase_context():
    return {"quick_fields": {f.name: f for f in QUICK_PURCHASE_FIELDS}, "quick_suppliers": active_suppliers(),
            "quick_suggestions": product_suggestions()}


@bp.post("/purchases/quick")
def purchase_quick():
    """Log a purchase from a batch page without leaving it. Answers in JSON.
    The purchase is only saved if it can be used for that bake."""
    form = request.form
    baked_on = form.get("for_baked_on", "")
    try:
        date.fromisoformat(baked_on)
    except ValueError:
        return {"ok": False, "errors": ["The bake date is missing. Please reload the page."]}, 400
    values, errors = read_form(QUICK_PURCHASE_FIELDS, form)
    supplier_id, new_supplier, problem = choose_supplier(form)
    if problem:
        errors.insert(0, problem)
    if not errors:
        if values["bought_on"] > baked_on:
            errors.append(f"It was bought after the bake ({day_filter(baked_on)}), so it can't have gone into it. "
                          "Log it on the Ingredients page instead.")
        if values["expiry_date"] < baked_on:
            errors.append(f"It was out of date on the bake day ({day_filter(baked_on)}), so it can't be used.")
    if errors:
        return {"ok": False, "errors": errors}, 400
    with transaction(db()):
        if new_supplier:
            supplier_id = insert_record("suppliers", "supplier", SUPPLIER_FIELDS, {"name": new_supplier})
        values["supplier_id"] = supplier_id
        record_id = insert_record("purchases", "purchase", PURCHASE_FIELDS, values,
                                  {"Supplier": supplier_name(supplier_id), "Logged from": "a batch page"})
    return {"ok": True, "purchase": picker_item(find_purchase(record_id))}


def read_batch_amounts(form, usable):
    """Amounts typed in against each purchase ("use_<id>"), plus any extra rows. Returns ({id: amount}, errors)."""
    amounts, errors = {}, []
    pairs = [(key[4:], value) for key, value in form.items(multi=True) if key.startswith("use_")]
    searches = form.getlist("extra_search")
    for index, (raw_id, raw_amount) in enumerate(zip(form.getlist("extra_purchase"), form.getlist("extra_amount"))):
        typed = searches[index].strip() if index < len(searches) else ""
        if (raw_amount or "").strip() and not raw_id:
            what = f"“{typed}”" if typed else "an ingredient"
            errors.append(f"You entered {raw_amount.strip()} for {what} but didn't pick a purchase from the list. "
                          "Tap one of the matches, or use “+ Log new purchase”.")
            continue
        pairs.append((raw_id, raw_amount))
    for raw_id, raw_amount in pairs:
        raw_amount = (raw_amount or "").strip().replace(",", "")
        if not raw_amount or not raw_id:
            continue
        try:
            purchase_id, amount = int(raw_id), float(raw_amount)
        except ValueError:
            errors.append(f"“{raw_amount}” isn't a number.")
            continue
        if amount < 0:
            errors.append("Amounts can't be less than 0.")
            continue
        if amount == 0:
            continue
        if purchase_id not in usable:
            errors.append(f"{purchase_ref(purchase_id)} can't be used: it's out of date, used up, "
                          "or was bought after the bake date.")
            continue
        amounts[purchase_id] = amounts.get(purchase_id, 0) + amount
    for purchase_id, amount in amounts.items():
        p = usable[purchase_id]
        if amount > p["remaining"] + 1e-6:
            errors.append(f"{p['ref']} {p['product']} only has {number_text(p['remaining'])} {p['unit']} left, "
                          f"not {number_text(amount)}.")
    return amounts, errors


def use_in_batch(batch_id, purchase, amount):
    """Take stock out of a purchase for a batch, and note it on both records."""
    reason = f"Used in batch {batch_ref(batch_id)}"
    cursor = db().execute(
        "INSERT INTO stock_movements (purchase_id, amount, reason, batch_id, entered_at) VALUES (?, ?, ?, ?, ?)",
        (purchase["id"], amount, reason, batch_id, stamp()),
    )
    amount_text = f"{number_text(amount)} {purchase['unit']}"
    log_history("purchase", purchase["id"], "stock", {"Taken out": amount_text, "Reason": reason})
    log_history("stock", cursor.lastrowid, "created",
                {"Purchase": purchase["ref"], "Taken out": amount_text, "Reason": reason})
    log_history("batch", batch_id, "ingredient used",
                {"Ingredient": f"{purchase['ref']} {purchase['product']}", "Amount": amount_text})


def batch_orders(batch_id):
    rows = db().execute(
        "SELECT o.*, i.product_name, i.box_size, i.quantity, i.id AS item_id FROM order_items i "
        "JOIN orders o ON o.id = i.order_id WHERE i.batch_id = ? ORDER BY o.week_start, o.id",
        (batch_id,),
    ).fetchall()
    return [{**dict(r), "supplied_on": core.collection_date(date.fromisoformat(r["week_start"])).isoformat()}
            for r in rows]


@bp.get("/batches/<int:batch_id>")
def batch_detail(batch_id):
    batch = find_batch(batch_id)
    stock = usable_stock(batch["baked_on"]) if not batch["removed"] else []
    return render_template(
        "business/batch.html", b=batch, used=batch_ingredients(batch_id), orders=batch_orders(batch_id),
        history=history_for("batch", batch_id), stock=stock, fields=BATCH_FIELDS,
        kind_labels=core.kind_labels, collection_date=core.collection_date,
        picker=picker_data(batch["baked_on"]) if not batch["removed"] else None, **quick_purchase_context(),
    )


@bp.route("/batches/<int:batch_id>/edit", methods=["GET", "POST"])
def batch_edit(batch_id):
    batch = find_batch(batch_id)
    fields = BATCH_FIELDS[1:]  # the bake date can't change: it decided which stock was in date
    errors = []
    if request.method == "POST":
        values, errors = read_form(fields, request.form)
        if not errors:
            with transaction(db()):
                changed = update_record("batches", "batch", fields, batch, values)
            flash("Changes saved." if changed else "Nothing was changed.")
            return redirect(url_for("biz.batch_detail", batch_id=batch_id))
        current = request.form
    else:
        current = {f.name: f.form_value(batch[f.name]) for f in fields}
    return render_template("business/batch_edit.html", b=batch, fields=fields, values=current, errors=errors)


@bp.post("/batches/<int:batch_id>/add-ingredient")
def batch_add_ingredient(batch_id):
    batch = find_batch(batch_id)
    if batch["removed"]:
        abort(400)
    usable = stock_by_id(usable_stock(batch["baked_on"]))
    amounts, errors = read_batch_amounts(request.form, usable)
    if errors or not amounts:
        flash(" ".join(errors) or "Please choose an ingredient and how much.")
    else:
        with transaction(db()):
            for purchase_id, amount in amounts.items():
                use_in_batch(batch_id, usable[purchase_id], amount)
        flash("Added, and taken out of stock.")
    return redirect(url_for("biz.batch_detail", batch_id=batch_id))


@bp.post("/batches/<int:batch_id>/void")
def batch_void(batch_id):
    """Cancel a batch entered by mistake: its ingredients go back into stock. It stays in the history."""
    batch = find_batch(batch_id)
    if batch["removed"]:
        flash("This batch was already cancelled.")
    elif batch_orders(batch_id):
        flash("Orders are linked to this batch. Move them to another batch first.")
    else:
        with transaction(db()):
            reason = f"Batch {batch['ref']} cancelled - put back"
            for item in batch_ingredients(batch_id):
                db().execute(
                    "INSERT INTO stock_movements (purchase_id, amount, reason, batch_id, entered_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (item["purchase"]["id"], -item["amount"], reason, batch_id, stamp()),
                )
                log_history("purchase", item["purchase"]["id"], "stock",
                            {"Put back": f"{number_text(item['amount'])} {item['purchase']['unit']}", "Reason": reason})
            set_removed("batches", "batch", batch_id, True)
        flash(f"Batch {batch['ref']} cancelled. Its ingredients are back in stock.")
    return redirect(url_for("biz.batch_detail", batch_id=batch_id))


@bp.get("/batches.csv")
def batches_csv():
    rows = [batch_view(r) for r in db().execute(BATCH_QUERY + " ORDER BY b.id")]
    return csv_response(
        "batches",
        ["Batch", "Entered at", "Date baked", "Product", "Quantity made", "Ingredient cost (£)",
         "Cost per item (£)", "Quantity in orders", "Notes", "Cancelled"],
        [[b["ref"], b["entered_at"], b["baked_on"], b["product_name"], plain(b["quantity_made"]),
          f"{b['cost_pence'] / 100:.2f}", f"{b['item_pence'] / 100:.3f}" if b["item_pence"] is not None else "",
          plain(b["assigned"]), b["notes"], "Yes" if b["removed"] else ""] for b in rows],
    )


@bp.get("/batch-ingredients.csv")
def batch_ingredients_csv():
    rows = db().execute(
        "SELECT b.id AS batch_id, b.baked_on, b.product_name, b.removed, p.id AS purchase_id, p.product, "
        "p.brand, p.lot_code, p.date_kind, p.expiry_date, p.unit, s.name AS supplier, SUM(m.amount) AS amount "
        "FROM stock_movements m JOIN batches b ON b.id = m.batch_id JOIN purchases p ON p.id = m.purchase_id "
        "LEFT JOIN suppliers s ON s.id = p.supplier_id GROUP BY m.batch_id, m.purchase_id ORDER BY b.id, MIN(m.id)"
    ).fetchall()
    return csv_response(
        "batch-ingredients",
        ["Batch", "Date baked", "Product baked", "Ingredient purchase", "Ingredient", "Brand", "Supplier",
         "Batch/lot code", "Date type", "Date", "Amount used", "Unit", "Batch cancelled"],
        [[batch_ref(r["batch_id"]), r["baked_on"], r["product_name"], purchase_ref(r["purchase_id"]), r["product"],
          r["brand"], r["supplier"] or "", r["lot_code"], DATE_KINDS.get(r["date_kind"], ""), r["expiry_date"],
          plain(r["amount"]), r["unit"], "Yes" if r["removed"] else ""] for r in rows],
    )


# ----------------------------------------------------------------------------
# Linking orders to batches (shown on the admin orders page)
# ----------------------------------------------------------------------------

def order_batch_context(week_start):
    """Extra things the admin orders page needs to show and pick batches."""
    supplied = core.collection_date(week_start)
    earliest = (supplied - timedelta(days=BATCH_PICK_DAYS)).isoformat()
    rows = db().execute(
        "SELECT * FROM batches WHERE removed = 0 AND baked_on BETWEEN ? AND ? ORDER BY baked_on DESC, id DESC",
        (earliest, supplied.isoformat()),
    ).fetchall()
    options = {}
    for row in rows:
        options.setdefault(row["product_id"], []).append({"id": row["id"], "ref": batch_ref(row["id"]),
                                                          "baked_on": row["baked_on"]})
    # Boxes this week not linked to a batch yet, per product.
    unassigned = db().execute(
        "SELECT i.product_id, MAX(i.product_name) AS name, SUM(i.quantity) AS boxes FROM order_items i "
        "JOIN orders o ON o.id = i.order_id WHERE o.week_start = ? AND o.cancelled = 0 AND i.batch_id IS NULL "
        "GROUP BY i.product_id ORDER BY name",
        (week_start.isoformat(),),
    ).fetchall()
    all_refs = {row["id"]: batch_ref(row["id"]) for row in db().execute("SELECT id FROM batches")}
    return {"batch_options": options, "batch_refs": all_refs, "unassigned_boxes": unassigned}


def admin_week_url(week_start, order_id=None):
    return url_for("admin", week=week_start) + (f"#order-{order_id}" if order_id else "")


def valid_batch_for(product_id, raw_batch_id):
    """The batch id if it's a real, not-cancelled batch of this product; 0 for 'none'; None if not allowed."""
    if raw_batch_id in ("", "0", None):
        return 0
    try:
        batch_id = int(raw_batch_id)
    except ValueError:
        return None
    row = db().execute("SELECT product_id, removed FROM batches WHERE id = ?", (batch_id,)).fetchone()
    if row is None or row["removed"] or row["product_id"] != product_id:
        return None
    return batch_id


def set_item_batch(item, batch_id):
    old = batch_ref(item["batch_id"]) if item["batch_id"] else ""
    new = batch_ref(batch_id) if batch_id else ""
    if old == new:
        return False
    db().execute("UPDATE order_items SET batch_id = ? WHERE id = ?", (batch_id or None, item["id"]))
    log_history("order", item["order_id"], "edited",
                {f"Batch for {item['product_name']} (box of {item['box_size']})": [old, new]})
    return True


@bp.post("/order-item/<int:item_id>/batch")
def order_item_batch(item_id):
    item = db().execute(
        "SELECT i.*, o.week_start FROM order_items i JOIN orders o ON o.id = i.order_id WHERE i.id = ?", (item_id,)
    ).fetchone()
    if item is None:
        abort(404)
    batch_id = valid_batch_for(item["product_id"], request.form.get("batch_id"))
    if batch_id is None:
        flash("That batch can't be used for this product.")
    else:
        with transaction(db()):
            if set_item_batch(item, batch_id):
                flash(f"{core.reference(item['order_id'])}: batch saved.")
    return redirect(admin_week_url(item["week_start"], item["order_id"]))


@bp.post("/orders/assign-batch")
def orders_assign_batch():
    """Link every not-yet-linked box of one product in a week to one batch."""
    week = request.form.get("week", "")
    product_id = request.form.get("product_id", "")
    batch_id = valid_batch_for(product_id, request.form.get("batch_id"))
    if not batch_id:
        flash("Please choose a batch.")
        return redirect(admin_week_url(week))
    items = db().execute(
        "SELECT i.* FROM order_items i JOIN orders o ON o.id = i.order_id "
        "WHERE o.week_start = ? AND o.cancelled = 0 AND i.batch_id IS NULL AND i.product_id = ?",
        (week, product_id),
    ).fetchall()
    with transaction(db()):
        for item in items:
            set_item_batch(item, batch_id)
    flash(f"{len(items)} order line{'' if len(items) == 1 else 's'} linked to batch {batch_ref(batch_id)}.")
    return redirect(admin_week_url(week))


# ----------------------------------------------------------------------------
# Traceability
# ----------------------------------------------------------------------------

def trace(query):
    """Follow the chain from an ingredient purchase, batch or order reference.
    Returns None if the reference wasn't understood, or a dict with the purchases,
    batches and orders in the chain, plus where the search started."""
    text = query.strip().upper().replace(" ", "")
    prefix = re.escape(core.reference_prefix.upper())
    match = re.fullmatch(rf"(ING|B|{prefix})-?0*(\d+)", text)
    if not match:
        return None
    kind, number = match.group(1), int(match.group(2))
    purchase_ids, batch_ids, order_ids = set(), set(), set()

    if kind == "ING":
        if not db().execute("SELECT 1 FROM purchases WHERE id = ?", (number,)).fetchone():
            return {"start": "purchase", "missing": purchase_ref(number)}
        purchase_ids.add(number)
        batch_ids = {r[0] for r in db().execute(
            "SELECT batch_id FROM stock_movements WHERE purchase_id = ? AND batch_id IS NOT NULL "
            "GROUP BY batch_id HAVING SUM(amount) > 1e-9", (number,))}
    elif kind == "B":
        if not db().execute("SELECT 1 FROM batches WHERE id = ?", (number,)).fetchone():
            return {"start": "batch", "missing": batch_ref(number)}
        batch_ids.add(number)
    else:
        if not db().execute("SELECT 1 FROM orders WHERE id = ?", (number,)).fetchone():
            return {"start": "order", "missing": core.reference(number)}
        order_ids.add(number)
        batch_ids = {r[0] for r in db().execute(
            "SELECT DISTINCT batch_id FROM order_items WHERE order_id = ? AND batch_id IS NOT NULL", (number,))}

    if kind != "ING":
        for batch_id in batch_ids:
            purchase_ids |= {r[0] for r in db().execute(
                "SELECT purchase_id FROM stock_movements WHERE batch_id = ? GROUP BY purchase_id "
                "HAVING SUM(amount) > 1e-9", (batch_id,))}
    if kind in ("ING", "B") and batch_ids:  # an order trace shows just that order
        marks = ",".join("?" * len(batch_ids))
        order_ids |= {r[0] for r in db().execute(
            f"SELECT DISTINCT order_id FROM order_items WHERE batch_id IN ({marks})", list(batch_ids))}

    batches_found = []
    for batch_id in sorted(batch_ids):
        b = find_batch(batch_id)
        b["used"] = [u for u in batch_ingredients(batch_id) if kind != "ING" or u["purchase"]["id"] in purchase_ids]
        batches_found.append(b)
    orders_found = []
    for order_id in sorted(order_ids):
        order = dict(db().execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
        order["ref"] = core.reference(order_id)
        order["supplied_on"] = core.collection_date(date.fromisoformat(order["week_start"])).isoformat()
        order["lines"] = db().execute(
            "SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order_id,)).fetchall()
        orders_found.append(order)
    return {
        "start": {"ING": "purchase", "B": "batch"}.get(kind, "order"),
        "ref": {"ING": purchase_ref, "B": batch_ref}.get(kind, core.reference)(number),
        "purchases": [{**p, "documents": linked_documents(p)} for p in map(find_purchase, sorted(purchase_ids))],
        "batches": batches_found,
        "orders": orders_found,
    }


def trace_matches(query):
    """For text that isn't a reference: purchases whose lot code, product or brand match, and batches of matching products."""
    needle = f"%{query.strip()}%"
    purchases = db().execute(
        PURCHASE_QUERY + " WHERE p.lot_code LIKE ? OR p.product LIKE ? OR p.brand LIKE ? "
        "ORDER BY p.bought_on DESC LIMIT 50", (needle, needle, needle),
    ).fetchall()
    on_day = today()
    found_batches = db().execute(
        BATCH_QUERY + " WHERE b.product_name LIKE ? ORDER BY b.baked_on DESC LIMIT 50", (needle,)
    ).fetchall()
    orders = db().execute(
        "SELECT id, name, week_start FROM orders WHERE name LIKE ? ORDER BY id DESC LIMIT 50", (needle,)
    ).fetchall()
    return {
        "purchases": [purchase_view(r, on_day) for r in purchases],
        "batches": [batch_view(r) for r in found_batches],
        "orders": [{"ref": core.reference(r["id"]), "name": r["name"], "week_start": r["week_start"]} for r in orders],
    }


@bp.get("/trace")
def trace_page():
    query = request.args.get("q", "").strip()[:100]
    result = trace(query) if query else None
    matches = trace_matches(query) if query and result is None else None
    return render_template("business/trace.html", query=query, result=result, matches=matches,
                           kind_labels=core.kind_labels, reference_prefix=core.reference_prefix)


@bp.get("/trace.csv")
def trace_csv():
    query = request.args.get("q", "")
    result = trace(query)
    if not result or "missing" in result:
        abort(404)
    rows = []
    by_batch = {}
    for order in result["orders"]:
        for item in order["lines"]:
            if item["batch_id"]:
                by_batch.setdefault(item["batch_id"], []).append((order, item))
    for b in result["batches"]:
        links = by_batch.get(b["id"]) or [(None, None)]
        for used in b["used"] or [None]:
            p = used["purchase"] if used else None
            for order, item in links:
                rows.append([
                    p["ref"] if p else "", p["product"] if p else "", p["lot_code"] if p else "",
                    p["supplier_name"] or "" if p else "", p["expiry_date"] if p else "",
                    plain(used["amount"]) + " " + p["unit"] if p else "",
                    b["ref"], b["baked_on"], b["product_name"], "Yes" if b["removed"] else "",
                    order["ref"] if order else "", order["name"] if order else "",
                    order["phone"] if order else "",
                    full_address_text(order) if order else "",
                    f"{item['quantity']} x box of {item['box_size']}" if item else "",
                    order["supplied_on"] if order else "",
                    ("Cancelled" if order["cancelled"] else ("Supplied" if order["collected"] else "Not yet supplied"))
                    if order else "",
                ])
    for order in result["orders"]:  # order lines not linked to a batch yet
        for item in order["lines"]:
            if not item["batch_id"]:
                rows.append(["", "", "", "", "", "", "(no batch linked)", "", item["product_name"], "",
                             order["ref"], order["name"], order["phone"], full_address_text(order),
                             f"{item['quantity']} x box of {item['box_size']}", order["supplied_on"],
                             "Cancelled" if order["cancelled"] else ""])
    return csv_response(
        f"trace-{result['ref']}",
        ["Ingredient purchase", "Ingredient", "Lot code", "Supplier", "Best-before/use-by", "Amount used",
         "Batch", "Date baked", "Product", "Batch cancelled", "Order", "Customer", "Phone", "Address",
         "Boxes", "Date supplied", "Status"],
        rows,
    )


def full_address_text(order):
    if order.get("method") == "delivery":
        return f"{order['address1']}, {order['town']}, {order['postcode']}"
    return "Collection"


# ----------------------------------------------------------------------------
# Other costs
# ----------------------------------------------------------------------------

COST_CATEGORIES = {
    "packaging-stock": "Packaging stock",
    "equipment": "Equipment",
    "card-fees": "Card fees",
    "other": "Other",
}

# Only the bakery's own costs belong here - never the website's.
NOT_BAKERY_COSTS = re.compile(r"\b(hosting|domain|web ?site)\b", re.IGNORECASE)

COST_FIELDS = [
    Field("cost_on", "Date", kind="date", no_future=True),
    Field("category", "Category", kind="select", choices=COST_CATEGORIES),
    Field("description", "What it was", max_len=200, hint="e.g. 100 kraft boxes, new mixer bowl, SumUp fees for November"),
    Field("amount_pence", "Amount (£)", kind="money"),
]


def cost_ref(cost_id):
    return f"C-{cost_id:03d}"


def find_cost(cost_id):
    row = db().execute("SELECT * FROM other_costs WHERE id = ?", (cost_id,)).fetchone()
    if row is None:
        abort(404)
    return row


@bp.get("/costs")
def costs():
    show_removed = request.args.get("show") == "removed"
    rows = db().execute(
        "SELECT * FROM other_costs WHERE removed = ? ORDER BY cost_on DESC, id DESC LIMIT 500", (int(show_removed),)
    ).fetchall()
    month_start = today().replace(day=1).isoformat()
    month_total = sum(r["amount_pence"] for r in rows if r["cost_on"] >= month_start and not r["removed"])
    return render_template("business/costs.html", costs=rows, categories=COST_CATEGORIES,
                           month_total=month_total, show_removed=show_removed)


@bp.route("/costs/new", methods=["GET", "POST"])
@bp.route("/costs/<int:cost_id>/edit", methods=["GET", "POST"])
def cost_form(cost_id=None):
    row = find_cost(cost_id) if cost_id is not None else None
    errors = []
    if request.method == "POST":
        values, errors = read_form(COST_FIELDS, request.form)
        if values.get("description") and NOT_BAKERY_COSTS.search(values["description"]):
            errors.append("Website hosting and domain costs aren't counted here - only the bakery's own costs.")
        upload = request.files.get("receipt_photo")
        try:
            extension = check_upload(upload)
        except UploadProblem as error:
            errors.append(str(error))
            extension = None
        if not errors:
            with transaction(db()):
                if row is None:
                    record_id = insert_record("other_costs", "cost", COST_FIELDS, values)
                    changed = True
                else:
                    record_id = row["id"]
                    changed = update_record("other_costs", "cost", COST_FIELDS, row, values)
                if extension:
                    doc_id = save_document(upload, extension, f"Receipt - {cost_ref(record_id)} {values['description']}",
                                           "Receipts and invoices", values["cost_on"])
                    db().execute("UPDATE other_costs SET document_id = ? WHERE id = ?", (doc_id, record_id))
                    old = f"DOC-{row['document_id']:03d}" if row and row["document_id"] else ""
                    log_history("cost", record_id, "edited", {"Receipt photo": [old, f"DOC-{doc_id:03d}"]})
            flash(f"Saved as {cost_ref(record_id)}." if row is None else
                  ("Changes saved." if changed or extension else "Nothing was changed."))
            return redirect(url_for("biz.costs"))
        current = request.form
    elif row:
        current = {f.name: f.form_value(row[f.name]) for f in COST_FIELDS}
    else:
        current = {"cost_on": today().isoformat()}
    return render_template("business/cost_form.html", row=row, fields=COST_FIELDS, values=current, errors=errors,
                           history=history_for("cost", row["id"]) if row else [])


@bp.post("/costs/<int:cost_id>/remove")
def cost_remove(cost_id):
    row = find_cost(cost_id)
    with transaction(db()):
        set_removed("other_costs", "cost", cost_id, not row["removed"])
    flash(f"{cost_ref(cost_id)} " + ("restored." if row["removed"] else "removed. It's kept in the history."))
    return redirect(url_for("biz.costs"))


@bp.get("/costs.csv")
def costs_csv():
    rows = db().execute("SELECT * FROM other_costs ORDER BY cost_on, id").fetchall()
    return csv_response(
        "other-costs",
        ["Cost ID", "Entered at", "Date", "Category", "Description", "Amount (£)", "Receipt document", "Removed"],
        [[cost_ref(r["id"]), r["entered_at"], r["cost_on"], COST_CATEGORIES.get(r["category"], r["category"]),
          r["description"], f"{r['amount_pence'] / 100:.2f}", f"DOC-{r['document_id']:03d}" if r["document_id"] else "",
          "Yes" if r["removed"] else ""] for r in rows],
    )


# ----------------------------------------------------------------------------
# Profit report
# ----------------------------------------------------------------------------

def period_bounds(view, day):
    """The first and last day of the week (Monday-Sunday) or month containing a day."""
    if view == "month":
        start = day.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    else:
        start = day - timedelta(days=day.weekday())
        end = start + timedelta(days=6)
    return start, end


def supplied_on(order):
    """The collection or delivery day of an order. Profit counts the order on this day."""
    return core.collection_date(date.fromisoformat(order["week_start"]))


def profit_week(order):
    """The Monday of the profit week an order counts in."""
    return period_bounds("week", supplied_on(order))[0]


def previous_period(view, start):
    return period_bounds(view, start - timedelta(days=1))[0]


def period_label(view, start, end):
    if view == "month":
        return f"{start:%B %Y}"
    return f"Week of {start.day} {start:%b %Y}"


def period_report(view, start, end):
    """Money in and out for one period.

    Income: paid orders, not cancelled, counted on their collection/delivery day.
    Ingredients: what batches baked in the period actually used, at what was paid.
    Packaging and fuel: for every order supplied in the period (not cancelled),
      packaging at the Settings cost per box, fuel as worked out when ordered.
    Other costs: logged in the period. Packaging stock is shown but not counted,
      because packaging is counted as it's used (like ingredients).
    """
    first, last = start.isoformat(), end.isoformat()
    week_from = (start - timedelta(days=6)).isoformat()
    orders = [
        o for o in db().execute(
            "SELECT * FROM orders WHERE cancelled = 0 AND week_start BETWEEN ? AND ?", (week_from, last)
        ).fetchall()
        if first <= core.collection_date(date.fromisoformat(o["week_start"])).isoformat() <= last
    ]
    income = sum(o["total_pence"] for o in orders if o["paid"])
    paid_orders = [{"id": o["id"], "ref": core.reference(o["id"]), "name": o["name"], "total": o["total_pence"],
                    "supplied_on": supplied_on(o).isoformat(), "week_start": o["week_start"]}
                   for o in orders if o["paid"]]
    unpaid = sum(o["total_pence"] for o in orders if not o["paid"])

    pack_costs = packaging_costs()
    packaging = 0.0
    boxes = 0
    if orders:
        marks = ",".join("?" * len(orders))
        for item in db().execute(
            f"SELECT box_size, quantity FROM order_items WHERE order_id IN ({marks})", [o["id"] for o in orders]
        ):
            packaging += pack_costs.get(item["box_size"], 0) * item["quantity"]
            boxes += item["quantity"]
    deliveries = [o for o in orders if o["method"] == "delivery"]
    fuel = sum(o["fuel_pence"] or 0 for o in deliveries)
    fuel_missing = sum(1 for o in deliveries if o["fuel_pence"] is None)

    ingredient_sql = (
        "SELECT COALESCE(SUM(m.amount * p.total_pence / (p.pack_size * p.packs)), 0) FROM stock_movements m "
        "JOIN purchases p ON p.id = m.purchase_id "
    )
    ingredients = db().execute(
        ingredient_sql + "JOIN batches b ON b.id = m.batch_id WHERE b.baked_on BETWEEN ? AND ?", (first, last)
    ).fetchone()[0]
    # Shown for information only: stock taken out by hand (thrown away, etc.), by the day it was recorded.
    wasted = db().execute(
        ingredient_sql + "WHERE m.batch_id IS NULL AND substr(m.entered_at, 1, 10) BETWEEN ? AND ?", (first, last)
    ).fetchone()[0]

    other_rows = db().execute(
        "SELECT category, SUM(amount_pence) AS total FROM other_costs WHERE removed = 0 AND cost_on BETWEEN ? AND ? "
        "GROUP BY category", (first, last)
    ).fetchall()
    other_by_category = {key: 0 for key in COST_CATEGORIES}
    for row in other_rows:
        other_by_category[row["category"]] = row["total"]
    packaging_stock = other_by_category.pop("packaging-stock", 0)
    other = sum(other_by_category.values())

    costs_total = ingredients + packaging + fuel + other
    profit = income - costs_total
    split = []
    if PROFIT_SPLIT and profit > 0:
        split = [{"name": name, "percent": percent, "pence": profit * percent / 100} for name, percent in PROFIT_SPLIT]
    return {
        "view": view, "start": start, "end": end, "label": period_label(view, start, end),
        "orders": len(orders), "boxes": boxes, "income": income, "unpaid": unpaid, "paid_orders": paid_orders,
        "ingredients": ingredients, "packaging": packaging, "fuel": fuel, "fuel_missing": fuel_missing,
        "deliveries": len(deliveries), "other": other,
        "other_by_category": {COST_CATEGORIES[k]: v for k, v in other_by_category.items()},
        "packaging_stock": packaging_stock, "wasted": wasted, "costs": costs_total, "profit": profit,
        "margin": profit / income * 100 if income else None, "split": split,
    }


@bp.get("/profit")
def profit():
    view = "month" if request.args.get("view") == "month" else "week"
    try:
        chosen = date.fromisoformat(request.args.get("start", ""))
    except ValueError:
        chosen = today()
    start, end = period_bounds(view, chosen)
    report = period_report(view, start, end)
    recent, cursor = [], period_bounds(view, today())[0]
    for _ in range(12 if view == "month" else 8):
        recent.append(period_report(view, *period_bounds(view, cursor)))
        cursor = previous_period(view, cursor)
    # Paid orders that count somewhere else, newest first, so it's clear where each one went.
    counted_here = {o["id"] for o in report["paid_orders"]}
    elsewhere = []
    for o in db().execute("SELECT * FROM orders WHERE paid = 1 AND cancelled = 0 ORDER BY id DESC LIMIT 60"):
        if o["id"] not in counted_here and len(elsewhere) < 10:
            elsewhere.append({"id": o["id"], "ref": core.reference(o["id"]), "name": o["name"], "total": o["total_pence"],
                              "supplied_on": supplied_on(o).isoformat(), "week_start": o["week_start"],
                              "profit_week": profit_week(o).isoformat(),
                              "later": supplied_on(o) > end})
    return render_template(
        "business/profit.html", r=report, view=view, recent=recent, elsewhere=elsewhere,
        prev_start=previous_period(view, start), next_start=end + timedelta(days=1),
        is_current=start == period_bounds(view, today())[0],
        split_problem=PROFIT_SPLIT_PROBLEM, split_set=bool(PROFIT_SPLIT), target=TARGET_MARGIN_PERCENT,
    )


@bp.get("/profit.csv")
def profit_csv():
    view = "month" if request.args.get("view") == "month" else "week"
    reports, cursor = [], period_bounds(view, today())[0]
    for _ in range(24 if view == "month" else 52):
        reports.append(period_report(view, *period_bounds(view, cursor)))
        cursor = previous_period(view, cursor)
    pots = [name for name, _percent in PROFIT_SPLIT]

    def pounds(pence):
        return f"{pence / 100:.2f}"

    return csv_response(
        f"profit-{'monthly' if view == 'month' else 'weekly'}",
        ["Period", "From", "To", "Orders", "Boxes", "Income from paid orders (£)", "Not yet paid (£)",
         "Ingredients used (£)", "Packaging used (£)", "Delivery fuel (£)", "Other costs (£)", "Total costs (£)",
         "Profit (£)", "Margin %", "Packaging stock bought - not counted (£)",
         "Ingredients thrown away - not counted (£)"] + [f"{name} (£)" for name in pots],
        [[r["label"], r["start"].isoformat(), r["end"].isoformat(), r["orders"], r["boxes"], pounds(r["income"]),
          pounds(r["unpaid"]), pounds(r["ingredients"]), pounds(r["packaging"]), pounds(r["fuel"]),
          pounds(r["other"]), pounds(r["costs"]), pounds(r["profit"]),
          "" if r["margin"] is None else f"{r['margin']:.1f}", pounds(r["packaging_stock"]), pounds(r["wasted"])]
         + [pounds(s["pence"]) for s in r["split"]] + ([""] * len(pots) if not r["split"] else [])
         for r in reports],
    )


# ----------------------------------------------------------------------------
# Allergen matrix (drives the allergen text on the order form)
# ----------------------------------------------------------------------------

# The 14 major allergens, in the order they're listed in UK food law guidance.
ALLERGENS = {
    "gluten": "Cereals containing gluten",
    "crustaceans": "Crustaceans",
    "eggs": "Eggs",
    "fish": "Fish",
    "peanuts": "Peanuts",
    "soybeans": "Soybeans",
    "milk": "Milk",
    "nuts": "Nuts",
    "celery": "Celery",
    "mustard": "Mustard",
    "sesame": "Sesame",
    "sulphites": "Sulphites",
    "lupin": "Lupin",
    "molluscs": "Molluscs",
}

ALLERGEN_DETAILS_FIELD = Field("details", "Extra detail for customers", required=False, max_len=200)


def allergen_rows():
    """{product_id: row} for products that have had their allergens set."""
    return {r["product_id"]: r for r in db().execute("SELECT * FROM product_allergens")}


def allergen_set(row):
    return {key for key in (row["allergens"] or "").split(",") if key in ALLERGENS} if row else set()


def allergen_text(row):
    """The sentence customers see on the order form."""
    if row is None:
        return "Please ask us about allergens before ordering."
    contains = [ALLERGENS[key].lower() for key in ALLERGENS if key in allergen_set(row)]
    text = ("Contains " + ", ".join(contains) + ".") if contains else "None of the 14 major allergens."
    if row["details"]:
        text += " " + row["details"].rstrip(".") + "."
    return text


def allergen_texts(db_connection=None):
    """Allergen text for each product on the order form. Called from app.py."""
    rows = {r["product_id"]: r for r in (db_connection or db()).execute("SELECT * FROM product_allergens")}
    return {p["id"]: allergen_text(rows.get(p["id"])) for p in core.products}


def products_missing_allergens():
    rows = allergen_rows()
    return [p for p in core.products if p["id"] not in rows]


@bp.route("/allergens", methods=["GET", "POST"])
def allergens():
    rows = allergen_rows()
    errors = []
    if request.method == "POST":
        form = request.form
        updates = []
        for product in core.products:
            ticked = {key for key in ALLERGENS if form.get(f"a_{product['id']}_{key}")}
            details, error = ALLERGEN_DETAILS_FIELD.parse({"details": form.get(f"details_{product['id']}", "")})
            if error:
                errors.append(f"{product['name']}: {error}")
            updates.append((product, ticked, details))
        if not errors:
            saved = 0
            with transaction(db()):
                for product, ticked, details in updates:
                    row = rows.get(product["id"])
                    value = ",".join(key for key in ALLERGENS if key in ticked)
                    if row is None:
                        cursor = db().execute(
                            "INSERT INTO product_allergens (product_id, allergens, details, entered_at) VALUES (?, ?, ?, ?)",
                            (product["id"], value, details, stamp()),
                        )
                        log_history("allergens", cursor.lastrowid, "created", {
                            "Product": product["name"],
                            "Contains": ", ".join(ALLERGENS[k] for k in ALLERGENS if k in ticked) or "none of the 14",
                            **({"Detail": details} if details else {}),
                        })
                        saved += 1
                        continue
                    before = allergen_set(row)
                    changes = {ALLERGENS[k]: ["Yes" if k in before else "No", "Yes" if k in ticked else "No"]
                               for k in ALLERGENS if (k in before) != (k in ticked)}
                    if (row["details"] or "") != details:
                        changes["Detail"] = [row["details"], details]
                    if changes:
                        db().execute("UPDATE product_allergens SET allergens = ?, details = ? WHERE id = ?",
                                     (value, details, row["id"]))
                        log_history("allergens", row["id"], "edited", {"Product": product["name"], **changes})
                        saved += 1
            flash(f"Allergens saved for {saved} product{'' if saved == 1 else 's'}. The order form now shows them."
                  if saved else "Nothing was changed.")
            return redirect(url_for("biz.allergens"))
    texts = {p["id"]: allergen_text(rows.get(p["id"])) for p in core.products}
    history = []
    for row in rows.values():
        history += history_for("allergens", row["id"])
    history.sort(key=lambda e: e["id"], reverse=True)
    return render_template(
        "business/allergens.html", products=core.products, allergens=ALLERGENS, rows=rows,
        ticked={pid: allergen_set(row) for pid, row in rows.items()}, texts=texts, errors=errors,
        form=request.form if request.method == "POST" else None, history=history[:30],
    )


@bp.get("/allergens.csv")
def allergens_csv():
    rows = allergen_rows()
    return csv_response(
        "allergens",
        ["Product", "Set", *ALLERGENS.values(), "Extra detail", "Shown to customers", "First entered at"],
        [[p["name"], "Yes" if p["id"] in rows else "NOT SET",
          *[("Yes" if k in allergen_set(rows.get(p["id"])) else "") for k in ALLERGENS],
          rows[p["id"]]["details"] if p["id"] in rows else "", allergen_text(rows.get(p["id"])),
          rows[p["id"]]["entered_at"] if p["id"] in rows else ""] for p in core.products],
    )


# ----------------------------------------------------------------------------
# Cleaning and temperature logs
# ----------------------------------------------------------------------------

CLEANING_TASKS = ["Worktops", "Sink and taps", "Fridge", "Freezer", "Oven and hob", "Mixer",
                  "Utensils and tins", "Floor", "Bins", "Hand-washing area", "Deep clean of kitchen"]

CLEANING_FIELDS = [
    Field("task", "What you cleaned", max_len=150, suggestions=CLEANING_TASKS),
    Field("method", "How", required=False, max_len=200, hint="e.g. hot soapy water, then antibacterial spray"),
    Field("done_by", "Done by", required=False, max_len=80),
    Field("notes", "Notes", kind="textarea", required=False, max_len=500,
          hint="If you're logging something done earlier, say when here."),
]

APPLIANCE_KINDS = {"fridge": "Fridge", "freezer": "Freezer"}

TEMPERATURE_FIELDS = [
    Field("appliance", "Which fridge or freezer", max_len=80, hint="e.g. Kitchen fridge, Garage freezer"),
    Field("kind", "Type", kind="select", choices=APPLIANCE_KINDS),
    Field("temperature", "Temperature (°C)", kind="temperature", hint="For a freezer this is minus, e.g. -19."),
    Field("action", "What you did about it", kind="textarea", required=False, max_len=500,
          hint="Needed if it's too warm, e.g. turned it colder, moved the food, checked again in an hour."),
    Field("checked_by", "Checked by", required=False, max_len=80),
]


def temperature_limit(kind):
    return FRIDGE_MAX_C if kind == "fridge" else FREEZER_MAX_C


def too_warm(kind, temperature):
    return temperature > temperature_limit(kind) + 1e-9


def log_entries(table, include_removed=False, limit=300):
    where = "" if include_removed else " WHERE removed = 0"
    return db().execute(f"SELECT * FROM {table}{where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def last_value(table, column):
    row = db().execute(f"SELECT {column} FROM {table} WHERE removed = 0 AND {column} != '' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else ""


def appliances():
    """Every fridge and freezer logged before, with its type and latest reading."""
    found = {}
    for row in log_entries("temperature_log", limit=2000):
        key = row["appliance"].strip().lower()
        if key not in found:
            found[key] = {"name": row["appliance"], "kind": row["kind"], "latest": row,
                          "too_warm": too_warm(row["kind"], row["temperature"])}
    return sorted(found.values(), key=lambda a: a["name"].lower())


def log_page(table, record_type, fields, template, extra_check=None, defaults=None, **context):
    """The list-and-add page shared by the cleaning and temperature logs."""
    errors = []
    if request.method == "POST":
        values, errors = read_form(fields, request.form)
        if not errors and extra_check:
            errors += extra_check(values)
        if not errors:
            with transaction(db()):
                record_id = insert_record(table, record_type, fields, values)
            flash("Saved at " + when_filter(stamp()) + ".")
            return redirect(url_for(request.endpoint) + f"#entry-{record_id}")
        current = request.form
    else:
        current = defaults or {}
    show_removed = request.args.get("show") == "removed"
    entries = [e for e in log_entries(table, include_removed=show_removed) if bool(e["removed"]) == show_removed]
    return render_template(template, fields=fields, values=current, errors=errors, entries=entries,
                           show_removed=show_removed, **context)


def log_edit(table, record_type, fields, entry_id, back_endpoint, title, extra_check=None):
    row = db().execute(f"SELECT * FROM {table} WHERE id = ?", (entry_id,)).fetchone()
    if row is None:
        abort(404)
    errors = []
    if request.method == "POST":
        if request.form.get("remove") == "1":
            with transaction(db()):
                set_removed(table, record_type, entry_id, not row["removed"])
            flash("Restored." if row["removed"] else "Removed. It's kept in the edit history.")
            return redirect(url_for(back_endpoint))
        values, errors = read_form(fields, request.form)
        if not errors and extra_check:
            errors += extra_check(values)
        if not errors:
            with transaction(db()):
                changed = update_record(table, record_type, fields, row, values)
            flash("Changes saved." if changed else "Nothing was changed.")
            return redirect(url_for(back_endpoint) + f"#entry-{entry_id}")
        current = request.form
    else:
        current = {f.name: f.form_value(row[f.name]) for f in fields}
    return render_template("business/log_edit.html", row=row, fields=fields, values=current, errors=errors,
                           history=history_for(record_type, entry_id), back=url_for(back_endpoint), title=title)


@bp.route("/cleaning", methods=["GET", "POST"])
def cleaning():
    return log_page("cleaning_log", "cleaning", CLEANING_FIELDS, "business/cleaning.html",
                    defaults={"done_by": last_value("cleaning_log", "done_by")})


@bp.route("/cleaning/<int:entry_id>/edit", methods=["GET", "POST"])
def cleaning_edit(entry_id):
    return log_edit("cleaning_log", "cleaning", CLEANING_FIELDS, entry_id, "biz.cleaning", "cleaning entry")


@bp.get("/cleaning.csv")
def cleaning_csv():
    return csv_response(
        "cleaning-log",
        ["Entry", "Done at (time entered)", "What was cleaned", "How", "Done by", "Notes", "Removed"],
        [[f"CL-{r['id']:03d}", r["entered_at"], r["task"], r["method"], r["done_by"], r["notes"],
          "Yes" if r["removed"] else ""] for r in reversed(log_entries("cleaning_log", True, 100000))],
    )


def check_temperature(values):
    if too_warm(values["kind"], values["temperature"]) and not values.get("action"):
        limit = temperature_limit(values["kind"])
        return [f"That's warmer than {limit:g}°C, which is too warm for a {values['kind']}. "
                "Please say what you did about it, then save."]
    return []


@bp.route("/temperatures", methods=["GET", "POST"])
def temperatures():
    known = appliances()
    return log_page(
        "temperature_log", "temperature", TEMPERATURE_FIELDS, "business/temperatures.html",
        extra_check=check_temperature,
        defaults={"checked_by": last_value("temperature_log", "checked_by"),
                  "appliance": known[0]["name"] if known else "", "kind": known[0]["kind"] if known else ""},
        appliances=known, fridge_max=FRIDGE_MAX_C, freezer_max=FREEZER_MAX_C, too_warm=too_warm,
        kinds=APPLIANCE_KINDS,
    )


@bp.route("/temperatures/<int:entry_id>/edit", methods=["GET", "POST"])
def temperature_edit(entry_id):
    return log_edit("temperature_log", "temperature", TEMPERATURE_FIELDS, entry_id, "biz.temperatures",
                    "temperature check", extra_check=check_temperature)


@bp.get("/temperatures.csv")
def temperatures_csv():
    return csv_response(
        "temperature-log",
        ["Entry", "Checked at (time entered)", "Fridge or freezer", "Type", "Temperature (°C)", "Limit (°C)",
         "Too warm", "What was done", "Checked by", "Removed"],
        [[f"T-{r['id']:03d}", r["entered_at"], r["appliance"], APPLIANCE_KINDS.get(r["kind"], r["kind"]),
          plain(r["temperature"]), f"{temperature_limit(r['kind']):g}",
          "YES" if too_warm(r["kind"], r["temperature"]) else "", r["action"], r["checked_by"],
          "Yes" if r["removed"] else ""] for r in reversed(log_entries("temperature_log", True, 100000))],
    )


# ----------------------------------------------------------------------------
# Orders CSV and the inspection pack
# ----------------------------------------------------------------------------

@bp.get("/orders.csv")
def orders_csv():
    rows = db().execute(
        "SELECT o.*, i.product_name, i.box_size, i.quantity, i.line_pence, i.batch_id FROM orders o "
        "LEFT JOIN order_items i ON i.order_id = o.id ORDER BY o.id, i.id"
    ).fetchall()
    return csv_response(
        "orders",
        ["Order", "Ordered at", "Customer", "Phone", "Email", "Collection or delivery", "Address", "Postcode",
         "Date supplied", "Slot", "Product", "Box size", "Boxes", "Line price (£)", "Batch", "Order total (£)",
         "Paid", "Collected/delivered", "Cancelled", "Notes"],
        [[core.reference(r["id"]), r["created_at"], r["name"], r["phone"], r["email"], r["method"],
          f"{r['address1']}, {r['town']}" if r["method"] == "delivery" else "", r["postcode"],
          supplied_on(r).isoformat(), r["slot"], r["product_name"] or "", r["box_size"] or "", r["quantity"] or "",
          f"{r['line_pence'] / 100:.2f}" if r["line_pence"] is not None else "",
          batch_ref(r["batch_id"]) if r["batch_id"] else "", f"{r['total_pence'] / 100:.2f}",
          "Yes" if r["paid"] else "", "Yes" if r["collected"] else "", "Yes" if r["cancelled"] else "",
          r["notes"]] for r in rows],
    )


# Every file in the inspection pack: (file name, the page that makes it, what it is).
INSPECTION_FILES = [
    ("orders.csv", "orders_csv", "Every order line, with customer, date supplied and the batch it came from."),
    ("batches.csv", "batches_csv", "Every bake: date, product, quantity and cost."),
    ("batch-ingredients.csv", "batch_ingredients_csv", "Which ingredient purchases went into each batch."),
    ("ingredient-purchases.csv", "purchases_csv", "Every ingredient bought: supplier, lot code, dates, storage."),
    ("stock-movements.csv", "stock_movements_csv", "Stock taken out: used in batches, thrown away, corrections."),
    ("suppliers.csv", "suppliers_csv", "Suppliers and their contact details."),
    ("allergens.csv", "allergens_csv", "The 14 major allergens in each product, as shown to customers."),
    ("recipes.csv", "recipes_csv", "Ingredients in each recipe."),
    ("cleaning-log.csv", "cleaning_csv", "Cleaning records, timed when entered."),
    ("temperature-log.csv", "temperatures_csv", "Fridge and freezer checks, timed when entered."),
    ("documents.csv", "documents_csv", "Business documents: certificates, insurance, receipts, labels."),
    ("edit-history.csv", "history_csv", "Every record added, changed or removed, with the time."),
]


def inspection_csvs():
    """[(file name, CSV text)] for the inspection pack."""
    files = []
    for name, view, _about in INSPECTION_FILES:
        response = globals()[view]()
        files.append((name, response.get_data(as_text=True)))
    return files


def inspection_readme():
    lines = [
        "Inspection pack - Cynthia's Homemade Tea Cakes",
        f"Made {when_filter(stamp())}.",
        "",
        "Every record keeps the real date and time it was entered. Changes are listed in edit-history.csv.",
        "Records removed by mistake are kept and marked 'Removed'.",
        "",
    ]
    lines += [f"{name}: {about}" for name, _view, about in INSPECTION_FILES]
    return "\r\n".join(lines) + "\r\n"


@bp.get("/inspection-pack.zip")
def inspection_pack():
    import zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as pack:
        pack.writestr("README.txt", inspection_readme())
        for name, text in inspection_csvs():
            pack.writestr(name, text.encode("utf-8"))
    log_history("pack", 0, "downloaded")
    return Response(buffer.getvalue(), mimetype="application/zip", headers={
        "Content-Disposition": f'attachment; filename="inspection-pack-{today().isoformat()}.zip"'})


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
        return url_for("biz.document_detail", doc_id=record_id), doc_ref(record_id)
    if record_type == "recipe":
        row = db().execute("SELECT product_id FROM recipes WHERE id = ?", (record_id,)).fetchone()
        if row:
            name = next((p["name"] for p in core.products if p["id"] == row["product_id"]), row["product_id"])
            return url_for("biz.recipe_detail", product_id=row["product_id"]), name
    if record_type == "packaging":
        row = db().execute("SELECT item, box_size FROM packaging WHERE id = ?", (record_id,)).fetchone()
        if row:
            return url_for("biz.settings") + f"#box-{row['box_size']}", f"{row['item']} (box of {row['box_size']})"
    if record_type == "batch":
        return url_for("biz.batch_detail", batch_id=record_id), batch_ref(record_id)
    if record_type == "cost":
        return url_for("biz.cost_form", cost_id=record_id), cost_ref(record_id)
    if record_type == "allergens":
        row = db().execute("SELECT product_id FROM product_allergens WHERE id = ?", (record_id,)).fetchone()
        name = next((p["name"] for p in core.products if row and p["id"] == row["product_id"]), "")
        return url_for("biz.allergens"), name
    if record_type == "cleaning":
        return url_for("biz.cleaning_edit", entry_id=record_id), f"CL-{record_id:03d}"
    if record_type == "temperature":
        return url_for("biz.temperature_edit", entry_id=record_id), f"T-{record_id:03d}"
    if record_type == "pack":
        return None, ""
    if record_type == "stock":
        return None, f"stock movement {record_id}"
    if record_type == "order":
        return url_for("biz.trace_page", q=core.reference(record_id)), core.reference(record_id)
    return None, f"#{record_id}"


@bp.app_context_processor
def business_template_values():
    return {"record_link": record_link, "purchase_ref": purchase_ref, "supplier_ref": supplier_ref,
            "batch_ref": batch_ref, "profit_week": profit_week, "supplied_on": supplied_on}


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
                           use_soon_days=USE_SOON_DAYS, margins=margin_warnings(), target=TARGET_MARGIN_PERCENT,
                           this_week=period_report("week", *period_bounds("week", today())),
                           this_month=period_report("month", *period_bounds("month", today())),
                           split_problem=PROFIT_SPLIT_PROBLEM, missing_allergens=products_missing_allergens(),
                           warm=[a for a in appliances() if a["too_warm"]],
                           last_temperature=last_entry("temperature_log"), last_cleaning=last_entry("cleaning_log"),
                           fridge_max=FRIDGE_MAX_C, freezer_max=FREEZER_MAX_C, expiring=expiring_documents(),
                           expiry_days=DOCUMENT_EXPIRY_WARNING_DAYS)


def last_entry(table):
    return db().execute(f"SELECT * FROM {table} WHERE removed = 0 ORDER BY id DESC LIMIT 1").fetchone()
