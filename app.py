import base64
import hmac
import json
import mimetypes
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder="static")

MAX_FILE_BYTES = 15 * 1024 * 1024  # 15 MB
ALLOWED_MIME_TYPES = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
}
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
FREE_DAILY_LIMIT = int(os.environ.get("FREE_DAILY_LIMIT", "5"))
RATE_WINDOW_SECONDS = 24 * 60 * 60

_ip_usage = defaultdict(list)
_license_cache = {}  # key -> expires_at_ts

MODE_PROMPTS = {
    "statement": (
        "Extract every transaction from this bank or credit card statement. "
        "If the page is an account summary without individual dated transactions, extract the financial summary line items "
        "(such as Previous Balance, Payments, New Purchases, Cash Advances, Fees, Interest, New Balance) using the statement closing/due date. "
        "Return a JSON object with keys: "
        '"columns" (exact array: ["Date", "Description", "Category", "Amount", "Type", "Balance"]), '
        '"rows" (array of string arrays matching the columns; use YYYY-MM-DD for dates, plain numbers without currency symbols for Amount/Balance, and "Debit" or "Credit" for Type), '
        'and "summary" (short 1-sentence summary of the statement).'
    ),
    "invoice": (
        "Extract every line item from this invoice or receipt. "
        "Return a JSON object with keys: "
        '"columns" (exact array: ["Vendor", "Date", "Invoice #", "Item Description", "Qty", "Unit Price", "Tax", "Total", "Currency"]), '
        '"rows" (array of string arrays matching the columns; repeat Vendor/Date/Invoice #/Currency on each line item row, use plain numbers for numeric fields), '
        'and "summary" (short 1-sentence summary including vendor and total).'
    ),
    "table": (
        "Extract all tabular data from this document as cleanly as possible. "
        "Return a JSON object with keys: "
        '"columns" (array of detected column header strings), '
        '"rows" (array of string arrays matching the columns, one row per record), '
        'and "summary" (short 1-sentence description of the extracted table).'
    ),
    "auto": (
        "First classify this document as either 'statement' (bank/credit card statement), "
        "'invoice' (invoice or receipt), or 'table' (any other tabular document). "
        "Then extract all line items/transactions: "
        "- If 'statement', use columns [\"Date\", \"Description\", \"Category\", \"Amount\", \"Type\", \"Balance\"] "
        "(if it is a statement summary without dated transactions, extract the summary line items using the closing date; use YYYY-MM-DD, plain numbers, and Debit/Credit). "
        "- If 'invoice', use columns [\"Vendor\", \"Date\", \"Invoice #\", \"Item Description\", \"Qty\", \"Unit Price\", \"Tax\", \"Total\", \"Currency\"]. "
        "- If 'table', auto-detect the cleanest column headers. "
        'Return a JSON object with keys: "doc_type" ("statement", "invoice", or "table"), "columns", "rows", and "summary".'
    ),
}

SAMPLE_DATA = {
    "statement": {
        "columns": ["Date", "Description", "Category", "Amount", "Type", "Balance"],
        "rows": [
            ["2026-11-02", "STRIPE TRANSFER #4821", "Income", "2450.00", "Credit", "8420.50"],
            ["2026-11-03", "AWS CLOUD SERVICES", "Software", "48.20", "Debit", "8372.30"],
            ["2026-11-05", "OFFICE DEPOT #119", "Supplies", "134.95", "Debit", "8237.35"],
            ["2026-11-08", "GUSTO PAYROLL", "Payroll", "1850.00", "Debit", "6387.35"],
            ["2026-11-12", "ACME CONSULTING INV-104", "Income", "1200.00", "Credit", "7587.35"],
        ],
        "summary": "Sample business checking statement with 5 transactions (2 credits, 3 debits).",
    },
    "invoice": {
        "columns": ["Vendor", "Date", "Invoice #", "Item Description", "Qty", "Unit Price", "Tax", "Total", "Currency"],
        "rows": [
            ["Northwind Supply Co.", "2026-11-14", "INV-2094", "Thermal Receipt Paper (50-pack)", "2", "34.00", "5.44", "73.44", "USD"],
            ["Northwind Supply Co.", "2026-11-14", "INV-2094", "Shipping Labels 4x6 (1000ct)", "4", "18.50", "5.92", "79.92", "USD"],
            ["Northwind Supply Co.", "2026-11-14", "INV-2094", "Priority Ground Shipping", "1", "15.00", "0.00", "15.00", "USD"],
        ],
        "summary": "Sample supplier invoice from Northwind Supply Co. totaling $168.36 USD.",
    },
    "table": {
        "columns": ["SKU", "Product Name", "Stock", "Reorder Level", "Unit Cost"],
        "rows": [
            ["SKU-101", "Wireless Barcode Scanner", "14", "10", "42.00"],
            ["SKU-102", "USB-C Receipt Printer", "4", "8", "129.00"],
            ["SKU-103", "Heavy Duty Cash Drawer", "9", "5", "85.50"],
        ],
        "summary": "Sample inventory table with 3 products and 5 columns.",
    },
}


def call_gemini_extract(file_bytes: bytes, mime_type: str, mode: str, api_key: str) -> dict:
    """Send document bytes to Gemini REST API and parse the structured JSON table."""
    prompt = MODE_PROMPTS.get(mode, MODE_PROMPTS["table"])
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={api_key}"
    )

    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": base64.b64encode(file_bytes).decode("ascii"),
                        }
                    },
                    {"text": prompt},
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    body = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt == 0:
                time.sleep(2)
                continue
            raise RuntimeError(f"Gemini API error ({exc.code}): {err_text}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Network error contacting Gemini API: {exc.reason}") from exc

    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini returned no candidates. Try a clearer document or image.")

    parts = candidates[0].get("content", {}).get("parts", [])
    raw_text = "".join(part.get("text", "") for part in parts).strip()
    if not raw_text:
        raise RuntimeError("Gemini returned an empty response.")

    parsed = json.loads(raw_text)
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        parsed = parsed[0]
    if not isinstance(parsed, dict) or "columns" not in parsed or "rows" not in parsed:
        raise RuntimeError("AI response did not match expected table format.")

    columns = [str(c) for c in parsed.get("columns", [])]
    norm_rows = []
    for row in parsed.get("rows", []):
        if isinstance(row, dict):
            str_row = ["" if row.get(col) is None else str(row.get(col)) for col in columns]
        elif isinstance(row, list):
            str_row = ["" if v is None else str(v) for v in row]
        else:
            continue

        if len(str_row) < len(columns):
            str_row.extend([""] * (len(columns) - len(str_row)))
        elif len(str_row) > len(columns):
            str_row = str_row[:len(columns)]
        norm_rows.append(str_row)

    if norm_rows:
        non_empty_indices = [
            idx for idx in range(len(columns))
            if any(row[idx].strip() for row in norm_rows)
        ]
        if non_empty_indices:
            columns = [columns[idx] for idx in non_empty_indices]
            norm_rows = [[row[idx] for idx in non_empty_indices] for row in norm_rows]

    doc_type = str(parsed.get("doc_type") or mode).lower()
    if doc_type not in {"statement", "invoice", "table"}:
        doc_type = "table"

    return {
        "doc_type": doc_type,
        "columns": columns,
        "rows": norm_rows,
        "summary": str(parsed.get("summary") or ""),
    }


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "has_server_key": bool(os.environ.get("GEMINI_API_KEY"))})


@app.route("/api/config")
def config():
    return jsonify({
        "has_server_key": bool(os.environ.get("GEMINI_API_KEY")),
        "checkout_url": os.environ.get("CHECKOUT_URL", "#checkout"),
    })


def verify_license_key(key: str) -> bool:
    """Verify a Pro license key against PRO_LICENSE_KEYS or Gumroad (with short cache)."""
    cleaned = key.strip()
    if not cleaned:
        return False

    now = time.time()
    cached_until = _license_cache.get(cleaned)
    if cached_until and cached_until > now:
        return True

    env_keys = [k.strip() for k in os.environ.get("PRO_LICENSE_KEYS", "").split(",") if k.strip()]
    if any(hmac.compare_digest(cleaned, valid) for valid in env_keys):
        _license_cache[cleaned] = now + 600
        return True

    gumroad_id = os.environ.get("GUMROAD_PRODUCT_ID", "").strip()
    if gumroad_id:
        data = urllib.parse.urlencode({
            "product_id": gumroad_id,
            "license_key": cleaned,
        }).encode("utf-8")
        req = urllib.request.Request("https://api.gumroad.com/v2/licenses/verify", data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                ok = bool(res.get("success")) and not res.get("purchase", {}).get("refunded", False)
                if ok:
                    _license_cache[cleaned] = now + 600
                return ok
        except Exception:
            return False

    return False


def get_client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def check_and_record_ip_quota(ip: str) -> bool:
    """Return True if under daily free limit, False if exceeded."""
    now = time.time()
    cutoff = now - RATE_WINDOW_SECONDS
    recent = [ts for ts in _ip_usage[ip] if ts > cutoff]
    if len(recent) >= FREE_DAILY_LIMIT:
        _ip_usage[ip] = recent
        return False
    recent.append(now)
    _ip_usage[ip] = recent
    return True


@app.route("/api/verify-license", methods=["POST"])
def verify_license():
    body = request.get_json(silent=True) or {}
    key = str(body.get("license_key") or "")
    if verify_license_key(key):
        return jsonify({"valid": True})
    return jsonify({"valid": False, "error": "Invalid license key."}), 400


@app.route("/api/sample")
def sample():
    mode = request.args.get("mode", "statement")
    return jsonify(SAMPLE_DATA.get(mode, SAMPLE_DATA["statement"]))


@app.route("/api/extract", methods=["POST"])
def extract():
    if "file" not in request.files:
        return jsonify({"error": "No file uploaded."}), 400

    uploaded = request.files["file"]
    if not uploaded.filename:
        return jsonify({"error": "Empty filename."}), 400

    file_bytes = uploaded.read()
    if not file_bytes:
        return jsonify({"error": "Uploaded file is empty."}), 400
    if len(file_bytes) > MAX_FILE_BYTES:
        return jsonify({"error": "File exceeds 15 MB limit."}), 400

    mime_type = uploaded.mimetype or mimetypes.guess_type(uploaded.filename)[0] or ""
    if mime_type == "image/jpg":
        mime_type = "image/jpeg"
    if mime_type not in ALLOWED_MIME_TYPES:
        return jsonify({"error": f"Unsupported file type: {mime_type}. Use PDF, PNG, JPG, or WEBP."}), 400

    mode = request.form.get("mode", "statement")
    user_api_key = (request.form.get("api_key") or "").strip()
    license_key = (request.form.get("license_key") or "").strip()
    api_key = user_api_key or (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return jsonify({
            "error": "Missing Gemini API key. Add GEMINI_API_KEY on the server or paste a free key in Settings."
        }), 400

    # Enforce server-side daily free limit unless user supplied their own key or a valid Pro license
    if not user_api_key and not verify_license_key(license_key):
        if not check_and_record_ip_quota(get_client_ip()):
            return jsonify({
                "error": "Daily free limit reached. Upgrade to CleanSheet Pro for unlimited extractions."
            }), 429

    try:
        result = call_gemini_extract(file_bytes, mime_type, mode, api_key)
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="127.0.0.1", port=port, debug=True)
