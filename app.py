# -*- coding: utf-8 -*-
"""
Fard PDF Portal - Final Backend (PIN-persistence fixed)
"""

import io, os, re, json, uuid, time, base64, random, hashlib, traceback, threading, requests
from pathlib import Path
from datetime import datetime, timedelta
from urllib.parse import quote

import gspread
from google.oauth2.service_account import Credentials
from flask import Flask, render_template, request, jsonify, session, send_file

try:
    import pymupdf as fitz
except ImportError:
    import fitz

# ================= CONFIG =================
BASE_DIR = Path(__file__).resolve().parent
FARD_PATH = BASE_DIR / "Fard.pdf"
RECEIPT_TEMPLATE_PATH = BASE_DIR / "Receipt.pdf"

QR_XREF = 50
TICK_XREF = 45
WM_RAW = b"(Not For Legal Purpose)Tj"
WM_EMPTY = b"()Tj"
ERASE_PAD = 1.5

PRICE_PER_PAGE = 10
RECEIPT_PRICE_PER_PAGE = 25
MAX_UPLOAD = 60 * 1024 * 1024
RECHARGE_EXPIRY_SECONDS = 300

UPI_ID = (os.environ.get("UPI_ID") or "deepurajpal57070-1@okaxis").strip()
UPI_NAME = (os.environ.get("UPI_NAME") or "Deepu Rajpal").strip()

SHEET_ID = os.environ.get("SHEET_ID", "")
CRED_JSON = os.environ.get("GOOGLE_CREDENTIALS", "")
APPS_SCRIPT_URL = os.environ.get("APPS_SCRIPT_URL", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_ADMIN_CHAT_ID = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
ADMIN_PIN = os.environ.get("ADMIN_PIN", "")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me-in-production")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("COOKIE_SECURE", "1") == "1"
app.config["SESSION_COOKIE_SAMESITE"] = os.environ.get("COOKIE_SAMESITE", "None")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

# ================= PENDING RECHARGE STORE =================
_recharge_lock = threading.Lock()
pending_recharges = {}

def _cleanup_expired_orders():
    now = time.time()
    with _recharge_lock:
        for oid, ord_data in list(pending_recharges.items()):
            if ord_data["status"] == "pending" and now > ord_data["expires_ts"]:
                ord_data["status"] = "expired"

# ================= SHEET PLUMBING =================
_sheet_cache = {"data": None, "ts": 0}
CACHE_TTL = 10

def _auth_creds():
    if CRED_JSON:
        return Credentials.from_service_account_info(json.loads(CRED_JSON), scopes=SCOPES)
    return Credentials.from_service_account_file(str(BASE_DIR / "credentials.json"), scopes=SCOPES)

_client_obj = None
def _client():
    global _client_obj
    if _client_obj is None:
        _client_obj = gspread.authorize(_auth_creds())
    return _client_obj

def get_gsheet():
    return _client().open_by_key(SHEET_ID).sheet1

def get_transactions_sheet():
    sh = _client().open_by_key(SHEET_ID)
    try:
        return sh.worksheet("Transactions")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Transactions", rows=2000, cols=15)
        ws.append_row([
            "Tx ID", "User ID", "Name", "Mobile", "Gmail", "Date & Time",
            "Filename", "Pages", "Price/Page", "Total Cost",
            "Wallet Before", "Wallet After", "Status", "PIN"
        ])
        return ws

def _get_recharge_sheet():
    sh = _client().open_by_key(SHEET_ID)
    try:
        ws = sh.worksheet("Recharge")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Recharge", rows=2000, cols=16)
        ws.append_row([
            "Created At", "Order ID", "User ID", "Full Name", "Father Name",
            "Mobile", "Gmail", "Address", "Base Amount", "Payable Amount",
            "Status", "Expires At", "Matched At", "UTR / SMS"
        ])
    return ws

def _headers():
    try:
        return [str(h).strip() for h in get_gsheet().row_values(1)]
    except Exception:
        return []

def _find_col(name_list):
    """Return 1-based col index for first matching header name (case-insensitive)."""
    if isinstance(name_list, str):
        name_list = [name_list]
    lnames = {n.strip().lower() for n in name_list}
    for i, h in enumerate(_headers(), start=1):
        if h.strip().lower() in lnames:
            return i
    return None

def _resolve_pin_cols():
    """Find the sheet columns for pin_hash and has_pin.
    Uses header name matching first, then falls back to numeric positions."""
    pin_hash_col = _find_col(["pin_hash", "pinhash", "pin hash", "pin"])
    has_pin_col  = _find_col(["has_pin", "haspin", "has pin", "pin_set", "pinset", "pin set"])
    # Fallbacks — adjust if your sheet header naming differs
    if pin_hash_col is None:
        pin_hash_col = 10
    if has_pin_col is None:
        has_pin_col = 11
    return {"pin_hash": pin_hash_col, "has_pin": has_pin_col}

def _resolve_otp_cols():
    otp_hash_col = _find_col(["otp_hash", "otphash", "otp hash", "otp", "otp_code"])
    otp_exp_col  = _find_col(["otp_expiry", "otpexpiry", "otp expiry", "otp_exp"])
    if otp_hash_col is None:
        otp_hash_col = 12
    if otp_exp_col is None:
        otp_exp_col = 13
    return {"otp_hash": otp_hash_col, "otp_expiry": otp_exp_col}

def _resolve_pwd_col():
    return _find_col(["password", "password_hash", "pass", "pwd"]) or 7

def _resolve_verified_col():
    return _find_col(["verified", "is_verified", "verify", "email_verified"]) or 14

def _resolve_wallet_col():
    return _find_col(["wallet", "balance", "wallet_balance"]) or 8

def get_all_users(force=False):
    now = time.time()
    if not force and _sheet_cache["data"] is not None and (now - _sheet_cache["ts"]) < CACHE_TTL:
        return _sheet_cache["data"]
    data = get_gsheet().get_all_records()
    _sheet_cache["data"] = data
    _sheet_cache["ts"] = now
    return data

def invalidate_cache():
    _sheet_cache["data"] = None
    _sheet_cache["ts"] = 0

def hash_password(pw):
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()

def find_user_by_mobile(mobile):
    for i, rec in enumerate(get_all_users(), start=2):
        if str(rec.get("mobile", "")).strip() == str(mobile).strip():
            rec["_row"] = i
            return rec
    return None

def find_user_by_id(uid):
    for i, rec in enumerate(get_all_users(), start=2):
        if str(rec.get("user_id", "")) == str(uid):
            rec["_row"] = i
            return rec
    return None

def find_user_by_email(email):
    for i, rec in enumerate(get_all_users(), start=2):
        if str(rec.get("gmail", "")).strip().lower() == str(email).strip().lower():
            rec["_row"] = i
            return rec
    return None

def update_wallet(row, bal):
    get_gsheet().update_cell(row, _resolve_wallet_col(), float(bal))
    invalidate_cache()

def generate_user_id():
    users = get_all_users(force=True)
    max_num = 0
    for rec in users:
        uid = str(rec.get("user_id", ""))
        m = re.match(r"PLRS(\d+)", uid)
        if m:
            num = int(m.group(1))
            if num > max_num:
                max_num = num
    return f"PLRS{max_num + 1:05d}"

def create_user(d):
    uid = generate_user_id()
    otp = str(random.randint(100000, 999999))
    otp_hash = hashlib.sha256(otp.encode()).hexdigest()
    expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

    get_gsheet().append_row([
        uid, d["name"], d["father_name"], d["mobile"], d["gmail"],
        d["address"], hash_password(d["password"]), 0,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "", "", otp_hash, expiry, 0, "", ""
    ])
    invalidate_cache()
    return uid, otp

def mark_verified(row):
    sh = get_gsheet()
    otp_cols = _resolve_otp_cols()
    sh.update_cell(row, _resolve_verified_col(), 1)
    sh.update_cell(row, otp_cols["otp_hash"], "")
    sh.update_cell(row, otp_cols["otp_expiry"], "")
    invalidate_cache()

def log_transaction(user, filename, pages, price_per_page, total_cost,
                    wallet_before, wallet_after, status="success", pin=None):
    try:
        tx_sheet = get_transactions_sheet()
        tx_id = str(uuid.uuid4())[:10]
        tx_sheet.append_row([
            tx_id, user.get("user_id", ""), user.get("name", ""),
            user.get("mobile", ""), user.get("gmail", ""),
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            filename, pages, price_per_page, total_cost,
            wallet_before, wallet_after, status, pin or ""
        ])
        return tx_id
    except Exception:
        traceback.print_exc()
        return None

# ================= ★★★ PIN PERSISTENCE (THE FIX) ★★★ =================
def user_has_pin(rec):
    """Robustly determine if the user has a PIN set — reads from any
    pin-related column."""
    if not rec:
        return False
    # 1. Explicit flag columns
    for k, v in rec.items():
        kl = str(k).strip().lower()
        if kl in ("has_pin", "haspin", "has pin", "pin_set", "pinset", "pin set"):
            sv = str(v).strip().lower()
            if sv in ("1", "true", "yes", "y", "set", "on"):
                return True
    # 2. Any pin-hash column with non-empty value
    for k, v in rec.items():
        kl = str(k).strip().lower()
        if "pin" in kl and "hash" in kl and str(v).strip():
            return True
    # 3. Fallback — column literally named "pin"
    for k, v in rec.items():
        kl = str(k).strip().lower()
        if kl == "pin" and str(v).strip():
            return True
    return False

def verify_user_pin(rec, pin_plain):
    """Verify a plaintext PIN against the stored hash."""
    if not rec or not pin_plain:
        return False
    stored = None
    for k, v in rec.items():
        kl = str(k).strip().lower()
        if "pin" in kl and "hash" in kl and str(v).strip():
            stored = str(v).strip()
            break
        if kl == "pin" and str(v).strip():
            stored = str(v).strip()
            break
    if not stored:
        return False
    return stored == hash_password(pin_plain)

def save_user_pin(user_rec, pin_plain):
    """Persist PIN hash + set has_pin flag. Uses header-based column lookup
    with numeric fallback, updates both fields, then invalidates cache."""
    sh = get_gsheet()
    cols = _resolve_pin_cols()
    row = user_rec["_row"]
    pin_hash = hash_password(pin_plain)

    # Write pin hash
    sh.update_cell(row, cols["pin_hash"], pin_hash)
    # Set has_pin flag
    sh.update_cell(row, cols["has_pin"], 1)

    # Invalidate cache so /api/me immediately returns has_pin: true
    invalidate_cache()

    # Safety: re-read to verify persistence (log if something is wrong)
    try:
        u2 = find_user_by_id(user_rec.get("user_id"))
        if u2 and not user_has_pin(u2):
            print(f"[WARN] PIN saved but has_pin still false for {user_rec.get('user_id')}. "
                  f"Check columns: pin_hash={cols['pin_hash']}, has_pin={cols['has_pin']}")
    except Exception:
        pass

# ================= VALIDATION =================
def validate_mobile(m):
    return bool(re.fullmatch(r"[6-9]\d{9}", str(m).strip()))

def validate_gmail(e):
    e = str(e).strip().lower()
    return bool(re.fullmatch(r"[a-z0-9._%+-]+@gmail\.com", e))

def validate_password(pw):
    pw = str(pw)
    if len(pw) < 8:
        return False, "ਪਾਸਵਰਡ ਘੱਟੋ-ਘੱਟ 8 ਅੱਖਰਾਂ ਦਾ ਹੋਵੇ"
    if not re.search(r"[A-Za-z]", pw):
        return False, "ਪਾਸਵਰਡ ਵਿੱਚ ਅੱਖਰ ਹੋਣੇ ਚਾਹੀਦੇ ਹਨ"
    if not re.search(r"\d", pw):
        return False, "ਪਾਸਵਰਡ ਵਿੱਚ ਨੰਬਰ ਹੋਣਾ ਚਾਹੀਦਾ ਹੈ"
    return True, ""

# ================= OTP VIA APPS SCRIPT =================
def send_otp_email(to_email, otp_code, purpose="verify"):
    if not APPS_SCRIPT_URL:
        raise RuntimeError("APPS_SCRIPT_URL not configured")
    r = requests.post(
        APPS_SCRIPT_URL,
        json={"to": to_email, "otp": otp_code, "purpose": purpose},
        timeout=20
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Apps Script error {r.status_code}: {r.text[:200]}")

# ================= PDF PROCESSING =================
def is_unverified_fard(doc):
    for pno in range(doc.page_count):
        page = doc[pno]
        for info in page.get_image_info(xrefs=True):
            r = fitz.Rect(info["bbox"])
            if r.width <= 10 or r.height <= 10:
                continue
            if 30 <= r.width <= 150 and 30 <= r.height <= 150:
                aspect = r.width / max(r.height, 1e-6)
                if 0.8 <= aspect <= 1.25:
                    return False
    full_text = "\n".join(doc[p].get_text() for p in range(doc.page_count)).lower()
    if "ਗੈਰ ਪ੍ਰਮਾਣਿਤ" in full_text or "ਗੈਰ-ਪ੍ਰਮਾਣਿਤ" in full_text or "ਪ੍ਰਮਾਣਿਤ ਨਹੀਂ" in full_text:
        return True
    if "qr" not in full_text and "scan" not in full_text:
        return True
    return False

def remove_watermark(doc):
    for pno in range(doc.page_count):
        page = doc[pno]
        for xref in page.get_contents():
            try:
                data = doc.xref_stream(xref)
            except Exception:
                continue
            if not data:
                continue
            if WM_RAW in data:
                doc.update_stream(xref, data.replace(WM_RAW, WM_EMPTY))
            else:
                pattern = re.compile(rb"\(\s*Not\s+For\s+Legal\s+Purpose\s*\)\s*Tj")
                new_data, n = pattern.subn(b"()Tj", data)
                if n:
                    doc.update_stream(xref, new_data)
        try:
            doc.reload_page(page)
        except Exception:
            pass

def extract_upper_date_from_text(txt):
    if not txt:
        return None
    m = re.search(r"upto date\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", txt, re.IGNORECASE)
    if not m:
        m = re.search(r"ਮਿਤੀ\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", txt)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None

def extract_tx_no_from_text(txt):
    if not txt:
        return None
    norm = re.sub(r"\s*[-–—]\s*", "-", txt)
    m = re.search(r"\b(LRF\d{2}-\d{4,})\b", norm, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    m = re.search(
        r"(?:ਟ੍ਰਾਂਜੈਕਸ਼ਨ\s*ਨੰ\.?|ਟ੍ਰਾਂਸੈਕਸ਼ਨ\s*ਨੰ\.?|Transaction\s*(?:No|Number|ID)?\.?)\s*[:：\-]?\s*([A-Za-z0-9]+-[A-Za-z0-9]+)",
        norm, re.IGNORECASE
    )
    if m:
        return m.group(1).upper()
    m = re.search(r"\b([A-Z]{2,5}\d{0,2}-\d{5,})\b", norm)
    if m:
        return m.group(1).upper()
    return None

def replace_dates_in_pdf_objects(doc, new_date_str):
    replaced = False
    old_pat_ascii = re.compile(rb"(?<!\d)\d{4}\.\d{1,2}\.\d{1,2}(?!\d)")
    new_b = new_date_str.encode("ascii")
    new_hex_b = new_date_str.encode("ascii").hex().encode("ascii")

    def hex_repl(m):
        try:
            hex_str = re.sub(rb"\s+", b"", m.group(1)).decode("ascii")
            raw = bytes.fromhex(hex_str)
            if re.fullmatch(rb"\d{4}\.\d{1,2}\.\d{1,2}", raw):
                return b"<" + new_hex_b + b">"
        except Exception:
            pass
        return m.group(0)

    for pno in range(doc.page_count):
        page = doc[pno]
        try:
            for annot in page.annots():
                content = annot.info.get("content", "") or ""
                if content and re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", content):
                    new_content = re.sub(r"\d{4}\.\d{1,2}\.\d{1,2}", new_date_str, content)
                    annot.set_info(content=new_content)
                    replaced = True
                try:
                    t, v = doc.xref_get_key(annot.xref, "RC")
                    if t != "null" and v and re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", v):
                        nv = re.sub(r"\d{4}\.\d{1,2}\.\d{1,2}", new_date_str, v)
                        doc.xref_set_key(annot.xref, "RC", nv)
                        replaced = True
                except Exception:
                    pass
                try:
                    ap_type, ap_val = doc.xref_get_key(annot.xref, "AP/N")
                    ap_xref = None
                    if ap_type == "xref":
                        ap_xref = int(ap_val.split()[0])
                    elif ap_type == "dict":
                        m = re.search(r"/N\s+(\d+)\s+0\s+R", ap_val)
                        if m:
                            ap_xref = int(m.group(1))
                    if ap_xref:
                        stream = doc.xref_stream(ap_xref)
                        if stream:
                            nstream = old_pat_ascii.sub(new_b, stream)
                            nstream = re.sub(rb"<([0-9a-fA-F\s]+)>", hex_repl, nstream)
                            if nstream != stream:
                                doc.update_stream(ap_xref, nstream)
                                replaced = True
                except Exception:
                    pass
        except Exception:
            pass

        for xref in page.get_contents():
            try:
                stream = doc.xref_stream(xref)
                if not stream:
                    continue
                nstream = old_pat_ascii.sub(new_b, stream)
                nstream = re.sub(rb"<([0-9a-fA-F\s]+)>", hex_repl, nstream)
                if nstream != stream:
                    doc.update_stream(xref, nstream)
                    replaced = True
            except Exception:
                pass
        try:
            doc.reload_page(page)
        except Exception:
            pass
    return replaced

def count_pages(data):
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        return doc.page_count
    finally:
        doc.close()

def process_pdf(data):
    """Validate, strip watermark, normalize dates. Returns processed PDF bytes."""
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise RuntimeError("Password protected PDF")
        if is_unverified_fard(doc):
            raise RuntimeError("ਇਹ ਗੈਰ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਹੈ (QR ਕੋਡ ਨਹੀਂ ਮਿਲਿਆ)। ਕਿਰਪਾ ਕਰਕੇ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਅੱਪਲੋਡ ਕਰੋ।")

        all_text = "\n".join(doc[p].get_text() for p in range(doc.page_count))
        date_tuple = extract_upper_date_from_text(all_text)

        remove_watermark(doc)

        if date_tuple:
            dd, mm, yyyy = date_tuple
            new_date_str = f"{int(yyyy):04d}.{int(mm):02d}.{int(dd):02d}"
            replace_dates_in_pdf_objects(doc, new_date_str)

        buf = io.BytesIO()
        doc.save(buf, garbage=3, deflate=True)
        return buf.getvalue()
    finally:
        doc.close()

def render_first_page_png(pdf_bytes, dpi=110):
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        pix = doc[0].get_pixmap(dpi=dpi)
        return pix.tobytes("png")
    finally:
        doc.close()

def generate_receipt_pdf(tx_no, applicant_name, applicant_mobile, pages,
                        total_cost, user_rec):
    """Generate a simple text receipt."""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 60
    page.insert_text((50, y), "Fard Portal - Receipt", fontsize=20, fontname="helv")
    y += 30
    page.insert_text((50, y), f"Receipt No: {tx_no}", fontsize=12, fontname="helv"); y += 22
    page.insert_text((50, y), f"Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", fontsize=11, fontname="helv"); y += 25
    page.insert_text((50, y), f"User ID: {user_rec.get('user_id', '')}", fontsize=11, fontname="helv"); y += 20
    page.insert_text((50, y), f"Applicant Name: {applicant_name}", fontsize=11, fontname="helv"); y += 20
    page.insert_text((50, y), f"Applicant Mobile: {applicant_mobile}", fontsize=11, fontname="helv"); y += 20
    page.insert_text((50, y), f"Pages: {pages}", fontsize=11, fontname="helv"); y += 20
    page.insert_text((50, y), f"Price/Page: Rs. {PRICE_PER_PAGE}", fontsize=11, fontname="helv"); y += 20
    page.insert_text((50, y), f"Total: Rs. {total_cost}", fontsize=13, fontname="helv"); y += 30
    page.insert_text((50, y), "Note: This is a computer-generated receipt.", fontsize=10, fontname="helv")

    buf = io.BytesIO()
    doc.save(buf, garbage=3, deflate=True)
    doc.close()
    return buf.getvalue()

def generate_tx_no():
    now = datetime.now()
    yy = now.strftime("%y")
    seq = str(random.randint(10000000, 99999999))
    return f"LRF{yy}-{seq}"

# ================= SESSION HELPERS =================
def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    return find_user_by_id(uid)

# ================= ROUTES =================
@app.route("/")
def root():
    return render_template("index.html")

@app.route("/healthz")
def healthz():
    return jsonify({"ok": True})

# ---- AUTH ----
@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    father_name = (data.get("father_name") or "").strip()
    mobile = (data.get("mobile") or "").strip()
    gmail = (data.get("gmail") or "").strip()
    address = (data.get("address") or "").strip()
    password = (data.get("password") or "").strip()

    if not all([name, father_name, mobile, gmail, address, password]):
        return jsonify({"ok": False, "error": "ਸਾਰੇ ਖੇਤਰ ਭਰੋ"})
    if not validate_mobile(mobile):
        return jsonify({"ok": False, "error": "ਮੋਬਾਈਲ ਨੰਬਰ 10 ਅੰਕਾਂ ਦਾ ਹੋਵੇ (6-9 ਨਾਲ ਸ਼ੁਰੂ)"})
    if not validate_gmail(gmail):
        return jsonify({"ok": False, "error": "ਸਹੀ Gmail ਪਤਾ ਭਰੋ"})
    ok, err = validate_password(password)
    if not ok:
        return jsonify({"ok": False, "error": err})
    if find_user_by_mobile(mobile):
        return jsonify({"ok": False, "error": "ਇਹ ਮੋਬਾਈਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"})
    if find_user_by_email(gmail):
        return jsonify({"ok": False, "error": "ਇਹ Gmail ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"})

    uid, otp = create_user({
        "name": name, "father_name": father_name,
        "mobile": mobile, "gmail": gmail,
        "address": address, "password": password,
    })

    try:
        send_otp_email(gmail, otp, "verify")
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": "OTP email failed: " + str(e)})

    return jsonify({"ok": True, "email": gmail, "need_verify": True})

@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json() or {}
    identifier = (data.get("identifier") or "").strip()
    password = (data.get("password") or "").strip()

    user = find_user_by_email(identifier) if "@" in identifier else find_user_by_mobile(identifier)
    if not user:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})

    pwd_col = _resolve_pwd_col()
    stored_pwd = user.get("password") or user.get("password_hash") or ""
    if str(stored_pwd) != hash_password(password):
        return jsonify({"ok": False, "error": "ਪਾਸਵਰਡ ਗਲਤ ਹੈ"})

    verified = str(user.get("verified", "0")).strip().lower()
    if verified not in ("1", "true", "yes"):
        return jsonify({"ok": False, "need_verify": True, "email": user.get("gmail", "")})

    session["user_id"] = user.get("user_id")
    session.permanent = True
    invalidate_cache()
    return jsonify({"ok": True})

@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})

@app.route("/api/me", methods=["GET"])
def api_me():
    u = current_user()
    if not u:
        return jsonify({"ok": False})
    return jsonify({
        "ok": True,
        "user": {
            "user_id": u.get("user_id", ""),
            "name": u.get("name", ""),
            "wallet": float(u.get("wallet") or 0),
            "has_pin": user_has_pin(u),   # ← robust check
        }
    })

# ---- EMAIL VERIFY ----
@app.route("/api/verify-email", methods=["POST"])
def api_verify_email():
    data = request.get_json() or {}
    email = (data.get("email") or "").strip()
    otp = (data.get("otp") or "").strip()

    user = find_user_by_email(email)
    if not user:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})

    otp_cols = _resolve_otp_cols()
    stored_hash = str(user.get("otp_hash", "") or user.get("otp", "")).strip()
    expiry_str = str(user.get("otp_expiry", "") or user.get("otp_exp", "")).strip()

    if not stored_hash:
        return jsonify({"ok": False, "error": "OTP ਖਤਮ ਹੋ ਗਿਆ"})
    if hash_password(otp) != stored_hash:
        return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"})

    try:
        expiry = datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
        if datetime.now() > expiry:
            return jsonify({"ok": False, "error": "OTP ਮਿਆਦ ਖਤਮ"})
    except Exception:
        pass

    mark_verified(user["_row"])
    return jsonify({"ok": True})

@app.route("/api/resend-verify", methods=["POST"])
def api_resend_verify():
    data = request.get_json() or {}
    email = (data.get("email") or "").strip()
    user = find_user_by_email(email)
    if not user:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})

    otp = str(random.randint(100000, 999999))
    otp_hash = hashlib.sha256(otp.encode()).hexdigest()
    expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

    sh = get_gsheet()
    otp_cols = _resolve_otp_cols()
    sh.update_cell(user["_row"], otp_cols["otp_hash"], otp_hash)
    sh.update_cell(user["_row"], otp_cols["otp_expiry"], expiry)
    invalidate_cache()

    try:
        send_otp_email(email, otp, "verify")
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})
    return jsonify({"ok": True, "message": "OTP ਦੁਬਾਰਾ ਭੇਜਿਆ ਗਿਆ"})

# ---- FORGOT PASSWORD ----
@app.route("/api/forgot-password", methods=["POST"])
def api_forgot_password():
    data = request.get_json() or {}
    email = (data.get("email") or "").strip()
    user = find_user_by_email(email)
    if not user:
        return jsonify({"ok": False, "error": "ਇਹ Gmail ਰਜਿਸਟਰਡ ਨਹੀਂ"})

    otp = str(random.randint(100000, 999999))
    otp_hash = hashlib.sha256(otp.encode()).hexdigest()
    expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

    sh = get_gsheet()
    otp_cols = _resolve_otp_cols()
    sh.update_cell(user["_row"], otp_cols["otp_hash"], otp_hash)
    sh.update_cell(user["_row"], otp_cols["otp_expiry"], expiry)
    invalidate_cache()

    try:
        send_otp_email(email, otp, "forgot")
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})
    return jsonify({"ok": True})

@app.route("/api/verify-otp", methods=["POST"])
def api_verify_otp():
    data = request.get_json() or {}
    email = (data.get("email") or "").strip()
    otp = (data.get("otp") or "").strip()
    user = find_user_by_email(email)
    if not user:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})

    stored_hash = str(user.get("otp_hash", "") or user.get("otp", "")).strip()
    if hash_password(otp) != stored_hash:
        return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"})
    try:
        expiry = datetime.strptime(str(user.get("otp_expiry", "") or user.get("otp_exp", "")).strip(),
                                  "%Y-%m-%d %H:%M:%S")
        if datetime.now() > expiry:
            return jsonify({"ok": False, "error": "OTP ਮਿਆਦ ਖਤਮ"})
    except Exception:
        pass
    return jsonify({"ok": True})

@app.route("/api/reset-password", methods=["POST"])
def api_reset_password():
    data = request.get_json() or {}
    email = (data.get("email") or "").strip()
    otp = (data.get("otp") or "").strip()
    password = (data.get("password") or "").strip()

    user = find_user_by_email(email)
    if not user:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})

    stored_hash = str(user.get("otp_hash", "") or user.get("otp", "")).strip()
    if hash_password(otp) != stored_hash:
        return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"})
    ok, err = validate_password(password)
    if not ok:
        return jsonify({"ok": False, "error": err})

    sh = get_gsheet()
    otp_cols = _resolve_otp_cols()
    sh.update_cell(user["_row"], _resolve_pwd_col(), hash_password(password))
    sh.update_cell(user["_row"], otp_cols["otp_hash"], "")
    sh.update_cell(user["_row"], otp_cols["otp_expiry"], "")
    invalidate_cache()
    return jsonify({"ok": True})

# ---- SETUP PIN (★★★ FIXED ★★★) ----
@app.route("/api/setup-pin", methods=["POST"])
def api_setup_pin():
    u = current_user()
    if not u:
        return jsonify({"ok": False, "error": "Login required"}), 401
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin", "")).strip()
    if not re.fullmatch(r"\d{6}", pin):
        return jsonify({"ok": False, "error": "PIN 6 ਅੰਕਾਂ ਦਾ ਹੋਵੇ"})
    try:
        save_user_pin(u, pin)
        # Confirm the write
        u2 = find_user_by_id(u.get("user_id"))
        return jsonify({"ok": True, "has_pin": user_has_pin(u2) if u2 else True})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})

# ---- RECHARGE ----
@app.route("/api/recharge/create", methods=["POST"])
def api_recharge_create():
    u = current_user()
    if not u:
        return jsonify({"ok": False, "error": "Login required"}), 401
    data = request.get_json() or {}
    try:
        amount = float(data.get("amount", 0))
    except Exception:
        return jsonify({"ok": False, "error": "Invalid amount"})
    if amount < 300:
        return jsonify({"ok": False, "error": "ਘੱਟੋ-ਘੱਟ ₹300 ਦਾ ਰੀਚਾਰਜ ਕਰੋ"})
    if amount > 50000:
        return jsonify({"ok": False, "error": "ਵੱਧ ਤੋਂ ਵੱਧ ₹50000 ਤੱਕ"})

    _cleanup_expired_orders()
    now = time.time()
    expires_ts = now + RECHARGE_EXPIRY_SECONDS

    with _recharge_lock:
        used_paise = set()
        for o in pending_recharges.values():
            if o["status"] == "pending" and o["expires_ts"] > now:
                p = int(round((float(o["payable_amount"]) - int(float(o["base_amount"]))) * 100))
                used_paise.add(p)
        available = [p for p in range(1, 100) if p not in used_paise]
        if not available:
            return jsonify({"ok": False, "error": "ਬਹੁਤ ਸਾਰੇ pending, 1 min ਬਾਅਦ ਕੋਸ਼ਿਸ਼ ਕਰੋ"})
        paise = random.choice(available)
        payable_amount = round(int(round(amount)) + (paise / 100.0), 2)

        order_id = "RC" + str(int(now))[-6:] + str(random.randint(1000, 9999))
        order = {
            "order_id": order_id,
            "user_id": str(u.get("user_id", "")),
            "name": u.get("name", ""),
            "mobile": u.get("mobile", ""),
            "row": u.get("_row"),
            "base_amount": amount,
            "payable_amount": payable_amount,
            "created_ts": now,
            "expires_ts": expires_ts,
            "status": "pending",
            "matched_ts": None,
        }
        pending_recharges[order_id] = order

    try:
        ws = _get_recharge_sheet()
        ws.append_row([
            datetime.fromtimestamp(order["created_ts"]).strftime("%Y-%m-%d %H:%M:%S"),
            order_id, u.get("user_id", ""), u.get("name", ""), u.get("father_name", ""),
            u.get("mobile", ""), u.get("gmail", ""), u.get("address", ""),
            float(amount), float(payable_amount), "pending",
            datetime.fromtimestamp(expires_ts).strftime("%Y-%m-%d %H:%M:%S"), "", ""
        ])
    except Exception:
        traceback.print_exc()

    upi_uri = (
        f"upi://pay?pa={quote(UPI_ID, safe='@')}"
        f"&pn={quote(UPI_NAME)}"
        f"&am={payable_amount:.2f}&cu=INR&tn={quote(order_id)}"
    )

    return jsonify({
        "ok": True,
        "order_id": order_id,
        "payable_amount": payable_amount,
        "base_amount": amount,
        "upi_uri": upi_uri,
        "expires_in": RECHARGE_EXPIRY_SECONDS,
    })

@app.route("/api/recharge/status", methods=["GET"])
def api_recharge_status():
    u = current_user()
    if not u:
        return jsonify({"ok": False, "error": "Login required"}), 401
    order_id = request.args.get("order_id", "").strip()
    _cleanup_expired_orders()
    with _recharge_lock:
        order = pending_recharges.get(order_id)
        if not order:
            return jsonify({"ok": False, "error": "Order not found"})
        if str(order.get("user_id")) != str(u.get("user_id")):
            return jsonify({"ok": False, "error": "Unauthorized"})
        status = order["status"]
        base_amount = order["base_amount"]
    u2 = find_user_by_id(u.get("user_id"))
    wallet = float(u2.get("wallet", 0)) if u2 else 0
    return jsonify({"ok": True, "status": status, "base_amount": base_amount, "wallet": wallet})

@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    try:
        update = request.get_json(silent=True) or {}
        message = update.get("message") or update.get("edited_message") or {}
        text = (message.get("text") or "").strip()
        if not text:
            return jsonify({"ok": True})

        m = re.search(r"(?:Rs\.?\s*|₹\s*)(\d+(?:\.\d{1,2})?)", text)
        if not m:
            return jsonify({"ok": True})
        amount = float(m.group(1))

        _cleanup_expired_orders()
        matched = None
        with _recharge_lock:
            for oid, o in list(pending_recharges.items()):
                if o["status"] == "pending" and abs(float(o["payable_amount"]) - amount) < 0.01:
                    matched = o
                    o["status"] = "completed"
                    o["matched_ts"] = time.time()
                    break

        if matched:
            user = find_user_by_id(matched["user_id"])
            if user:
                new_bal = float(user.get("wallet", 0)) + float(matched["base_amount"])
                update_wallet(user["_row"], new_bal)
                try:
                    ws = _get_recharge_sheet()
                    recs = ws.get_all_records()
                    for idx, r in enumerate(recs, start=2):
                        if str(r.get("Order ID", "")).strip() == matched["order_id"]:
                            ws.update_cell(idx, 11, "completed")
                            ws.update_cell(idx, 13, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                            ws.update_cell(idx, 14, text[:500])
                            break
                except Exception:
                    traceback.print_exc()
        return jsonify({"ok": True})
    except Exception:
        traceback.print_exc()
        return jsonify({"ok": True})

# ---- PDF PREVIEW ----
@app.route("/api/preview", methods=["POST"])
def api_preview():
    u = current_user()
    if not u:
        return jsonify({"ok": False, "error": "Login required"}), 401
    f = request.files.get("pdf_file")
    if not f:
        return jsonify({"ok": False, "error": "PDF missing"})
    pin = request.form.get("pin", "").strip()
    if not verify_user_pin(u, pin):
        return jsonify({"ok": False, "error": "PIN ਗਲਤ ਹੈ"})

    data = f.read()
    try:
        pages = count_pages(data)
    except Exception:
        return jsonify({"ok": False, "error": "PDF ਪੜ੍ਹਿਆ ਨਹੀਂ ਜਾ ਸਕਿਆ"})
    total = pages * PRICE_PER_PAGE
    if float(u.get("wallet") or 0) < total:
        return jsonify({"ok": False, "error": f"ਵਾਲਿਟ ਵਿੱਚ ਕਾਫ਼ੀ ਬੈਲੰਸ ਨਹੀਂ। ਲੋੜੀਂਦਾ: ₹{total}"})

    try:
        processed = process_pdf(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

    try:
        png = render_first_page_png(processed, dpi=110)
    except Exception as e:
        return jsonify({"ok": False, "error": "Preview error: " + str(e)})

    return jsonify({
        "ok": True,
        "preview_b64": base64.b64encode(png).decode("ascii"),
        "pages": pages,
        "total": total,
    })

# ---- FINAL UPLOAD ----
@app.route("/upload", methods=["POST"])
def upload_final():
    u = current_user()
    if not u:
        return jsonify({"ok": False, "error": "Login required"}), 401
    f = request.files.get("pdf_file")
    if not f:
        return jsonify({"ok": False, "error": "PDF missing"})
    pin = request.form.get("pin", "").strip()
    applicant_name = (request.form.get("applicant_name") or "").strip()
    applicant_mobile = (request.form.get("applicant_mobile") or "").strip()

    if not applicant_name:
        return jsonify({"ok": False, "error": "ਕਿਰਪਾ ਕਰਕੇ ਬਿਨੈਕਾਰ ਦਾ ਨਾਮ ਭਰੋ"})
    if not validate_mobile(applicant_mobile):
        return jsonify({"ok": False, "error": "ਕਿਰਪਾ ਕਰਕੇ 10 ਅੰਕਾਂ ਦਾ ਸਹੀ ਮੋਬਾਈਲ ਨੰਬਰ ਭਰੋ"})
    if not verify_user_pin(u, pin):
        return jsonify({"ok": False, "error": "PIN ਗਲਤ ਹੈ"})

    data = f.read()
    try:
        pages = count_pages(data)
    except Exception:
        return jsonify({"ok": False, "error": "PDF ਪੜ੍ਹਿਆ ਨਹੀਂ ਜਾ ਸਕਿਆ"})
    total_cost = pages * PRICE_PER_PAGE
    wallet_before = float(u.get("wallet") or 0)
    if wallet_before < total_cost:
        return jsonify({"ok": False, "error": f"ਵਾਲਿਟ ਵਿੱਚ ਕਾਫ਼ੀ ਬੈਲੰਸ ਨਹੀਂ। ਲੋੜੀਂਦਾ: ₹{total_cost}"})

    try:
        processed = process_pdf(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

    all_text = ""
    try:
        d2 = fitz.open(stream=data, filetype="pdf")
        try:
            all_text = "\n".join(d2[p].get_text() for p in range(d2.page_count))
        finally:
            d2.close()
    except Exception:
        pass
    tx_no = extract_tx_no_from_text(all_text) or generate_tx_no()

    receipt_pdf = generate_receipt_pdf(tx_no, applicant_name, applicant_mobile,
                                       pages, total_cost, u)

    wallet_after = wallet_before - total_cost
    update_wallet(u["_row"], wallet_after)
    log_transaction(u, f.filename or "upload.pdf", pages, PRICE_PER_PAGE,
                    total_cost, wallet_before, wallet_after, "success", pin)

    return jsonify({
        "ok": True,
        "tx_no": tx_no,
        "fard_b64": base64.b64encode(processed).decode("ascii"),
        "fard_filename": f"Fard_{tx_no}.pdf",
        "receipt_b64": base64.b64encode(receipt_pdf).decode("ascii"),
        "receipt_filename": f"Receipt_{tx_no}.pdf",
    })

# ================= RENDER KEEP-ALIVE =================
_keep_alive_started = False
def _keep_alive_loop():
    url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if not url:
        return
    ping_url = url.rstrip("/") + "/healthz"
    time.sleep(20)
    while True:
        try:
            requests.get(ping_url, timeout=30)
        except Exception:
            pass
        time.sleep(600)

def start_keep_alive():
    global _keep_alive_started
    if _keep_alive_started:
        return
    if os.environ.get("RENDER_EXTERNAL_URL"):
        _keep_alive_started = True
        threading.Thread(target=_keep_alive_loop, daemon=True).start()

start_keep_alive()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
