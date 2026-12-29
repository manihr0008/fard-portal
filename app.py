# -*- coding: utf-8 -*-
"""
Fard PDF Portal - Final Backend (Powerful / Strong / Perfect)
- Wallet Recharge with Plans + Custom amount
- Unique paise QR amount (e.g. 500.45), 5 min expiry
- Dynamic QR per order (base64 + /qr/<order_id>.png)
- Telegram webhook auto-detects forwarded bank/UPI SMS & auto-credits wallet
- Fard PDF (QR, full-width tick/signature box, DATE ALWAYS UPDATED)
- Receipt.pdf clean edit (1 page = 25.00) with IST timezone
- Sheet exact columns + OTP + PIN + PLRS IDs
- One-time account per mobile/email
- PIN update requires old PIN
- PWA: manifest.webmanifest, sw.js, assetlinks.json
"""

import io
import os
import re
import json
import uuid
import time
import base64
import random
import hashlib
import traceback
import threading
import requests
from pathlib import Path
from datetime import datetime, timedelta, timezone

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
QR_IMAGE_PATH = BASE_DIR / "qr.png"

QR_XREF = 50
TICK_XREF = 45
WM_RAW = b"(Not For Legal Purpose)Tj"
WM_EMPTY = b"()Tj"
ERASE_PAD = 1.5

PRICE_PER_PAGE = 10
RECEIPT_PRICE_PER_PAGE = 25
MAX_UPLOAD = 60 * 1024 * 1024

RECHARGE_EXPIRY_SECONDS = 300
UPI_ID = os.environ.get("UPI_ID", "").strip()
UPI_NAME = os.environ.get("UPI_NAME", "Online Service Portal").strip()

SHEET_ID = os.environ.get("SHEET_ID", "")
CRED_JSON = os.environ.get("GOOGLE_CREDENTIALS", "")
APPS_SCRIPT_URL = os.environ.get("APPS_SCRIPT_URL", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_ADMIN_CHAT_ID = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
ADMIN_PIN = os.environ.get("ADMIN_PIN", "")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# ---- IST timezone ----
IST_TZ = timezone(timedelta(hours=5, minutes=30))

def now_ist():
    """Current time in India (UTC+5:30)."""
    return datetime.now(IST_TZ)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me-in-production")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("COOKIE_SECURE", "1") == "1"
app.config["SESSION_COOKIE_SAMESITE"] = os.environ.get("COOKIE_SAMESITE", "None")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

# ================= DYNAMIC QR GENERATION =================
def make_qr_png_bytes(uri):
    if not uri:
        return None
    try:
        import segno
        buf = io.BytesIO()
        segno.make(uri, error="m").save(buf, kind="png", scale=4, border=1)
        return buf.getvalue()
    except Exception:
        pass
    try:
        import qrcode
        img = qrcode.make(uri)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        pass
    return None

def make_qr_png_b64(uri):
    png = make_qr_png_bytes(uri)
    if png is None:
        return None
    return base64.b64encode(png).decode("ascii")

# ================= PENDING RECHARGE STORE =================
_recharge_lock = threading.Lock()
pending_recharges = {}

def _cleanup_expired_orders():
    now = time.time()
    with _recharge_lock:
        for oid, ord_data in list(pending_recharges.items()):
            if ord_data["status"] == "pending" and now > ord_data["expires_ts"]:
                ord_data["status"] = "expired"

def create_recharge_order(user_rec, base_amount):
    _cleanup_expired_orders()
    base_amount = round(float(base_amount), 2)
    if base_amount < 300:
        raise ValueError("ਘੱਟੋ-ਘੱਟ ₹300 ਦਾ ਰੀਚਾਰਜ ਕਰੋ")
    if base_amount > 50000:
        raise ValueError("ਵੱਧ ਤੋਂ ਵੱਧ ₹50000 ਤੱਕ ਰੀਚਾਰਜ ਕਰ ਸਕਦੇ ਹੋ")

    now = time.time()
    expires_ts = now + RECHARGE_EXPIRY_SECONDS

    with _recharge_lock:
        used_paise = set()
        for o in pending_recharges.values():
            if o["status"] == "pending" and o["expires_ts"] > now:
                paise = int(round((float(o["payable_amount"]) - int(float(o["base_amount"]))) * 100))
                used_paise.add(paise)

        available = [p for p in range(1, 100) if p not in used_paise]
        if not available:
            raise RuntimeError("ਇਸ ਵੇਲੇ ਬਹੁਤ ਸਾਰੇ ਪੇਮੈਂਟ ਪੈਂਡਿੰਗ ਹਨ, 1 ਮਿੰਟ ਬਾਅਦ ਕੋਸ਼ਿਸ਼ ਕਰੋ")
        paise = random.choice(available)
        payable_amount = round(int(round(base_amount)) + (paise / 100.0), 2)
        order_id = "RC" + str(int(now))[-6:] + str(random.randint(1000, 9999))

    upi_uri = ""
    qr_png = None
    if UPI_ID:
        upi_uri = (
            f"upi://pay?pa={UPI_ID}&pn={UPI_NAME}"
            f"&am={payable_amount:.2f}&cu=INR&tn={order_id}"
        )
        qr_png = make_qr_png_bytes(upi_uri)

    order = {
        "order_id": order_id,
        "user_id": str(user_rec.get("user_id", "")),
        "name": user_rec.get("name", ""),
        "mobile": user_rec.get("mobile", ""),
        "row": user_rec.get("_row"),
        "base_amount": base_amount,
        "payable_amount": payable_amount,
        "created_ts": now,
        "expires_ts": expires_ts,
        "status": "pending",
        "matched_ts": None,
        "qr_png_bytes": qr_png,
    }
    with _recharge_lock:
        pending_recharges[order_id] = order
    return order, upi_uri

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
        t = threading.Thread(target=_keep_alive_loop, daemon=True)
        t.start()

start_keep_alive()

# ================= SHEET CACHE =================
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
    return _client().open_by_key(SHEET_ID).worksheet("Transactions")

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
    get_gsheet().update_cell(row, 8, bal)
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
    expiry = (now_ist() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

    get_gsheet().append_row([
        uid, d["name"], d["father_name"], d["mobile"], d["gmail"],
        d["address"], hash_password(d["password"]), 0,
        now_ist().strftime("%Y-%m-%d %H:%M:%S"),
        "", "", otp_hash, expiry, 0, ""
    ])
    invalidate_cache()
    return uid, otp

def mark_verified(row):
    sh = get_gsheet()
    sh.update_cell(row, 14, 1)
    sh.update_cell(row, 12, "")
    sh.update_cell(row, 13, "")
    invalidate_cache()

def log_transaction(user, filename, pages, price_per_page, total_cost,
                    wallet_before, wallet_after, status="success", pin=None):
    try:
        tx_sheet = get_transactions_sheet()
        tx_id = str(uuid.uuid4())[:10]
        tx_sheet.append_row([
            tx_id, user.get("user_id", ""), user.get("name", ""),
            user.get("mobile", ""), user.get("gmail", ""),
            now_ist().strftime("%Y-%m-%d %H:%M:%S"),
            filename, pages, price_per_page, total_cost,
            wallet_before, wallet_after, status, pin or ""
        ])
        return tx_id
    except Exception:
        traceback.print_exc()
        return None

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

# ================= FARD PROCESSING =================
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
    full_text = ""
    for pno in range(doc.page_count):
        full_text += doc[pno].get_text()
    low = full_text.lower()
    if "ਗੈਰ ਪ੍ਰਮਾਣਿਤ" in low or "ਗੈਰ-ਪ੍ਰਮਾਣਿਤ" in low or "ਪ੍ਰਮਾਣਿਤ ਨਹੀਂ" in low:
        return True
    if "qr" not in low and "scan" not in low:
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

def find_this_fard_bottom(page, ref_h, limit_y=None):
    bottom = None
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l.get("spans", []):
                t = s.get("text", "")
                low = t.lower()
                if ("halka patwari" in low or "upto date" in low or
                    "record updated" in low or "is as per record" in low or
                    "ਮਾਲ ਰਿਕਾਰਡ" in t):
                    r = fitz.Rect(s["bbox"])
                    if r.y0 > ref_h * 0.3:
                        if limit_y is not None and r.y0 > limit_y:
                            continue
                        bottom = r.y1 if bottom is None else max(bottom, r.y1)
    return bottom

def extract_reference():
    if not FARD_PATH.is_file():
        raise RuntimeError("Fard.pdf missing on server")
    ref_doc = fitz.open(str(FARD_PATH))
    try:
        page = ref_doc[0]
        ref_w, ref_h = page.rect.width, page.rect.height
        qr_bytes = None
        qr_bbox = None
        tick_bbox = None

        for info in page.get_image_info(xrefs=True):
            xr = info.get("xref", 0)
            if xr == QR_XREF and qr_bytes is None:
                try:
                    qr_bytes = ref_doc.extract_image(xr)["image"]
                    qr_bbox = fitz.Rect(info["bbox"])
                except Exception:
                    pass

        if qr_bytes is None:
            for info in page.get_image_info(xrefs=True):
                xr = info.get("xref", 0)
                w_px = info.get("width", 0)
                h_px = info.get("height", 0)
                if abs(w_px - 784) < 150 and abs(h_px - 784) < 150:
                    try:
                        qr_bytes = ref_doc.extract_image(xr)["image"]
                        qr_bbox = fitz.Rect(info["bbox"])
                        break
                    except Exception:
                        pass

        for info in page.get_image_info(xrefs=True):
            xr = info.get("xref", 0)
            if xr == TICK_XREF:
                tick_bbox = fitz.Rect(info["bbox"])
                break
        if tick_bbox is None:
            for info in page.get_image_info(xrefs=True):
                r = fitz.Rect(info["bbox"])
                if r.width > 80 and r.width > r.height * 1.3:
                    tick_bbox = r
                    break

        sig_rect = fitz.Rect(tick_bbox) if tick_bbox is not None else None
        sig_valid_rect = None
        kw = ("Signature valid", "Digitally signed", "Date:", "Reason:", "Location:",
              "Directorate of Land Records", "Punjab")

        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l.get("spans", []):
                    t = s.get("text", "")
                    if not t.strip():
                        continue
                    if "Signature valid" in t:
                        sig_valid_rect = fitz.Rect(s["bbox"])
                    near_tick = tick_bbox is not None and fitz.Rect(s["bbox"]).intersects(
                        tick_bbox + (-150, -80, 150, 80))
                    if any(k.lower() in t.lower() for k in kw) or near_tick:
                        r = fitz.Rect(s["bbox"])
                        if r.y0 > ref_h * 0.4:
                            sig_rect = r if sig_rect is None else (sig_rect | r)

        fallback_date_rect = None
        fallback_baseline_y = None
        fallback_fs = None

        # ---- Method 1: annotation content ----
        try:
            for annot in page.annots():
                r = fitz.Rect(annot.rect)
                content = annot.info.get("content", "") or ""
                if r.y0 > ref_h * 0.45:
                    near_tick = tick_bbox is not None and r.intersects(
                        tick_bbox + (-150, -80, 150, 80))
                    if near_tick or any(k.lower() in content.lower() for k in kw):
                        sig_rect = r if sig_rect is None else (sig_rect | r)
                        if content and not fallback_date_rect:
                            lines = content.splitlines()
                            N = max(len(lines), 1)
                            has_sig_valid = any("Signature valid" in ln for ln in lines)
                            first_h = r.height * 0.28 if (has_sig_valid and N > 1) else r.height / N
                            rest_h = (r.height - first_h) / max(N - 1, 1)
                            for i, ln in enumerate(lines):
                                m = re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", ln)
                                if not m:
                                    continue
                                if i == 0:
                                    ly0 = r.y0
                                    lh = first_h
                                else:
                                    ly0 = r.y0 + first_h + (i - 1) * rest_h
                                    lh = rest_h
                                ly1 = ly0 + lh
                                fs = max(4.0, lh * 0.65)
                                prefix = ln[:m.start()]
                                pw = fitz.get_text_length(prefix, fontname="helv", fontsize=fs)
                                dw = fitz.get_text_length(m.group(0), fontname="helv", fontsize=fs)
                                x0 = r.x0 + 2 + pw
                                fallback_date_rect = fitz.Rect(
                                    x0, ly0 + lh * 0.12, x0 + dw, ly1 - lh * 0.12)
                                fallback_baseline_y = ly1 - lh * 0.22
                                fallback_fs = fs
                                break
        except Exception:
            pass

        # ---- Method 2: rawdict extraction (exact) ----
        if fallback_date_rect is None:
            raw = page.get_text("rawdict")
            for b in raw.get("blocks", []):
                for l in b.get("lines", []):
                    line_chars = []
                    for s in l.get("spans", []):
                        fs = s.get("size", 7)
                        for ch in s.get("chars", []):
                            line_chars.append((ch["c"], fitz.Rect(ch["bbox"]), ch["origin"], fs))
                    if not line_chars:
                        continue
                    line_str = "".join(c[0] for c in line_chars)
                    m = re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", line_str)
                    if m and line_chars[m.start()][1].y0 > ref_h * 0.45:
                        matched = line_chars[m.start():m.end()]
                        rect = fitz.Rect(matched[0][1])
                        for c in matched[1:]:
                            rect |= c[1]
                        fallback_date_rect = rect
                        fallback_baseline_y = matched[0][2][1]
                        fallback_fs = max(4.0, matched[0][3])
                        sig_rect = rect if sig_rect is None else (sig_rect | rect)
                        break
                if fallback_date_rect:
                    break

        upper_date = extract_upper_date_from_text(page.get_text())
        limit_y = (sig_valid_rect.y0 if sig_valid_rect is not None
                   else (sig_rect.y0 if sig_rect else None))
        this_fard_bottom = find_this_fard_bottom(page, ref_h, limit_y=limit_y)
    finally:
        ref_doc.close()

    if not qr_bytes:
        raise RuntimeError("QR image not found")
    if qr_bbox is None:
        qr_bbox = fitz.Rect(610, 776, 680, 846)
    if sig_rect is None:
        sig_rect = fitz.Rect(600, 760, 960, 860)

    x0 = max(0.0, sig_rect.x0 - 20.0)
    x1 = ref_w - 1.0
    y1 = min(ref_h, sig_rect.y1 + 20.0)

    desired_y0 = sig_rect.y0 - 10.0
    if sig_valid_rect is not None:
        desired_y0 = min(desired_y0, sig_valid_rect.y0 - 10.0)
    min_y0 = (this_fard_bottom + 2.5) if this_fard_bottom is not None else 0.0
    y0 = max(0.0, desired_y0, min_y0)
    if y0 >= y1 - 2.0:
        y0 = max(0.0, sig_rect.y0 - 2.0)

    if qr_bbox is not None and (y0 < qr_bbox.y1 and y1 > qr_bbox.y0):
        if x0 < qr_bbox.x1 + 5.0:
            x0 = qr_bbox.x1 + 5.0

    sig_rect = fitz.Rect(x0, y0, x1, y1)

    return (qr_bytes, qr_bbox, ref_w, ref_h, upper_date, sig_rect,
            fallback_date_rect, fallback_baseline_y, fallback_fs)

def find_existing_qr(page):
    ph = page.rect.height
    best = None
    for info in page.get_image_info(xrefs=True):
        r = fitz.Rect(info["bbox"])
        if r.width <= 10 or r.height <= 10:
            continue
        if 40 <= r.width <= 110 and 40 <= r.height <= 110:
            aspect = r.width / max(r.height, 1e-6)
            if 0.8 <= aspect <= 1.25 and r.y0 > ph * 0.65:
                if best is None or r.width * r.height > best.width * best.height:
                    best = r
    return best

def compute_qr_placement(page, qr_bbox_ref, ref_w, ref_h):
    pw, ph = page.rect.width, page.rect.height
    sx, sy = pw / ref_w, ph / ref_h
    existing = find_existing_qr(page)
    if existing:
        qr_rect = existing
        erase_rect = fitz.Rect(
            existing.x0 - ERASE_PAD, existing.y0 - ERASE_PAD,
            existing.x1 + ERASE_PAD, existing.y1 + ERASE_PAD
        )
    else:
        qr_rect = fitz.Rect(
            qr_bbox_ref.x0 * sx, qr_bbox_ref.y0 * sy,
            qr_bbox_ref.x1 * sx, qr_bbox_ref.y1 * sy
        )
        erase_rect = None
    return qr_rect, erase_rect

def count_pages(data):
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        return doc.page_count
    finally:
        doc.close()

def replace_dates_in_pdf_objects(ref_doc, new_date_str):
    """Best-effort stream-level replacement (helps when fonts use ASCII)."""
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

    page = ref_doc[0]
    try:
        for annot in page.annots():
            content = annot.info.get("content", "") or ""
            if content and re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", content):
                new_content = re.sub(r"\d{4}\.\d{1,2}\.\d{1,2}", new_date_str, content)
                annot.set_info(content=new_content)
                replaced = True
            try:
                t, v = ref_doc.xref_get_key(annot.xref, "RC")
                if t != "null" and v and re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", v):
                    nv = re.sub(r"\d{4}\.\d{1,2}\.\d{1,2}", new_date_str, v)
                    ref_doc.xref_set_key(annot.xref, "RC", nv)
                    replaced = True
            except Exception:
                pass
            for ap_key in ("AP/N", "AP/R", "AP/D"):
                try:
                    ap_type, ap_val = ref_doc.xref_get_key(annot.xref, ap_key)
                    ap_xref = None
                    if ap_type == "xref":
                        ap_xref = int(ap_val.split()[0])
                    elif ap_type == "dict":
                        m = re.search(r"/N\s+(\d+)\s+0\s+R", ap_val)
                        if m:
                            ap_xref = int(m.group(1))
                    if ap_xref:
                        stream = ref_doc.xref_stream(ap_xref)
                        if stream:
                            nstream = old_pat_ascii.sub(new_b, stream)
                            nstream = re.sub(rb"<([0-9a-fA-F\s]+)>", hex_repl, nstream)
                            if nstream != stream:
                                ref_doc.update_stream(ap_xref, nstream)
                                replaced = True
                except Exception:
                    pass
    except Exception:
        pass

    for xref in page.get_contents():
        try:
            stream = ref_doc.xref_stream(xref)
            if not stream:
                continue
            nstream = old_pat_ascii.sub(new_b, stream)
            nstream = re.sub(rb"<([0-9a-fA-F\s]+)>", hex_repl, nstream)
            if nstream != stream:
                ref_doc.update_stream(xref, nstream)
                replaced = True
        except Exception:
            pass
    try:
        ref_doc.reload_page(page)
    except Exception:
        pass
    return replaced

def replace_date_on_output(page, target_sig, sig_rect,
                           date_rect_ref, baseline_ref, fs_ref, date_tuple):
    """
    ALWAYS visually replace the date on the output signature.
    Tries (A) exact detection on output, (B) mapped reference rect,
    (C) default proportional position. Erases generously + redraws.
    """
    if not date_tuple:
        return
    dd, mm, yyyy = date_tuple
    new_date_str = f"{int(yyyy):04d}.{int(mm):02d}.{int(dd):02d}"

    date_rect_out = None
    baseline_out = None
    fs_out = None

    # Method A: exact position from output text (best)
    try:
        raw = page.get_text("rawdict", clip=target_sig)
        for b in raw.get("blocks", []):
            for l in b.get("lines", []):
                line_chars = []
                for s in l.get("spans", []):
                    sz = s.get("size", 7)
                    for ch in s.get("chars", []):
                        line_chars.append(
                            (ch["c"], fitz.Rect(ch["bbox"]), ch["origin"], sz))
                if not line_chars:
                    continue
                line_str = "".join(c[0] for c in line_chars)
                m = re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", line_str)
                if m:
                    matched = line_chars[m.start():m.end()]
                    rect = fitz.Rect(matched[0][1])
                    for c in matched[1:]:
                        rect |= c[1]
                    date_rect_out = rect
                    baseline_out = matched[0][2][1]
                    fs_out = max(4.0, min(9.0, matched[0][3]))
                    break
            if date_rect_out:
                break
    except Exception:
        pass

    # Method B: mapped from reference rect
    if date_rect_out is None and date_rect_ref is not None:
        try:
            kx = target_sig.width / max(sig_rect.width, 1e-6)
            ky = target_sig.height / max(sig_rect.height, 1e-6)
            date_rect_out = fitz.Rect(
                target_sig.x0 + (date_rect_ref.x0 - sig_rect.x0) * kx,
                target_sig.y0 + (date_rect_ref.y0 - sig_rect.y0) * ky,
                target_sig.x0 + (date_rect_ref.x1 - sig_rect.x0) * kx,
                target_sig.y0 + (date_rect_ref.y1 - sig_rect.y0) * ky
            )
            if baseline_ref is not None:
                baseline_out = target_sig.y0 + (baseline_ref - sig_rect.y0) * ky
            if fs_ref is not None:
                fs_out = max(4.0, min(8.0, fs_ref * ky))
        except Exception:
            date_rect_out = None

    # Method C: default proportional position
    if date_rect_out is None:
        date_rect_out = fitz.Rect(
            target_sig.x0 + target_sig.width * 0.15,
            target_sig.y0 + target_sig.height * 0.38,
            target_sig.x0 + target_sig.width * 0.65,
            target_sig.y0 + target_sig.height * 0.62
        )

    if fs_out is None:
        fs_out = max(4.5, min(8.0, date_rect_out.height * 0.65))
    if baseline_out is None:
        baseline_out = date_rect_out.y1 - fs_out * 0.22

    # Generous erase so old date is fully covered
    erase = date_rect_out + (-1.8, -1.8, 1.8, 1.8)
    page.draw_rect(erase, color=None, fill=(1, 1, 1), overlay=True)

    # Draw new date
    try:
        page.insert_text(
            fitz.Point(date_rect_out.x0 + 0.3, baseline_out),
            new_date_str,
            fontsize=fs_out,
            fontname="helv",
            color=(0, 0, 0),
            overlay=True
        )
    except Exception:
        traceback.print_exc()

def process_pdf(data):
    (qr_bytes, qr_bbox_ref, ref_w, ref_h, upper_date_ref, sig_rect,
     fallback_date_rect, fallback_baseline_y, fallback_fs) = extract_reference()
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise RuntimeError("Password protected PDF")
        if is_unverified_fard(doc):
            raise RuntimeError(
                "ਇਹ ਗੈਰ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਹੈ (QR ਕੋਡ ਨਹੀਂ ਮਿਲਿਆ)। ਕਿਰਪਾ ਕਰਕੇ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਅੱਪਲੋਡ ਕਰੋ।")

        all_text = "\n".join(doc[p].get_text() for p in range(doc.page_count))
        date_tuple = extract_upper_date_from_text(all_text) or upper_date_ref
        tx_no = extract_tx_no_from_text(all_text)
        remove_watermark(doc)

        new_date_str = None
        if date_tuple:
            dd, mm, yyyy = date_tuple
            new_date_str = f"{int(yyyy):04d}.{int(mm):02d}.{int(dd):02d}"

        # Prepare modified reference (best-effort stream replacement)
        ref_doc = fitz.open(str(FARD_PATH))
        try:
            if new_date_str:
                replace_dates_in_pdf_objects(ref_doc, new_date_str)
            try:
                ref_doc.bake()
            except Exception:
                pass
            try:
                ref_doc.reload_page(ref_doc[0])
            except Exception:
                pass
            ref_buf = io.BytesIO()
            ref_doc.save(ref_buf, garbage=3, deflate=True)
        finally:
            ref_doc.close()

        ref_doc2 = fitz.open(stream=ref_buf.getvalue(), filetype="pdf")
        try:
            for pno in range(doc.page_count):
                page = doc[pno]
                pw, ph = page.rect.width, page.rect.height
                sx, sy = pw / ref_w, ph / ref_h

                qr_rect, erase_rect = compute_qr_placement(
                    page, qr_bbox_ref, ref_w, ref_h)
                if erase_rect:
                    page.draw_rect(erase_rect, color=None, fill=(1, 1, 1), overlay=True)
                page.insert_image(qr_rect, stream=qr_bytes, overlay=True,
                                  keep_proportion=True)

                if pno == 0:
                    target_sig = fitz.Rect(
                        sig_rect.x0 * sx, sig_rect.y0 * sy,
                        sig_rect.x1 * sx, sig_rect.y1 * sy
                    ) & page.rect
                    if target_sig.width > 1 and target_sig.height > 1:
                        page.draw_rect(target_sig, color=None, fill=(1, 1, 1),
                                       overlay=True)
                        page.show_pdf_page(target_sig, ref_doc2, 0,
                                           clip=sig_rect, overlay=True)
                        if date_tuple:
                            replace_date_on_output(
                                page, target_sig, sig_rect,
                                fallback_date_rect, fallback_baseline_y,
                                fallback_fs, date_tuple
                            )
        finally:
            ref_doc2.close()

        out = io.BytesIO()
        doc.save(out, garbage=3, deflate=True)
        return out.getvalue(), tx_no
    finally:
        doc.close()

def generate_preview_b64(data):
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        page = doc[0]
        pix = page.get_pixmap(dpi=100)
        return base64.b64encode(pix.tobytes("png")).decode("ascii")
    finally:
        doc.close()

# ================= RECEIPT PDF CLEAN EDITOR =================
def _font_to_base14(font_name, flags=0):
    fn = (font_name or "").lower()
    is_bold = bool(flags & 16) or ("bold" in fn) or ("black" in fn)
    if "times" in fn or "tiro" in fn or "serif" in fn:
        return "tibo" if is_bold else "tiro"
    if "courier" in fn or "mono" in fn:
        return "cobo" if is_bold else "cour"
    return "hebo" if is_bold else "helv"

def _extract_row_groups(page):
    raw = page.get_text("rawdict")
    chars = []
    for b in raw.get("blocks", []):
        for l in b.get("lines", []):
            for s in l.get("spans", []):
                font = s.get("font", "helv")
                flags = s.get("flags", 0)
                size = s.get("size", 9.0)
                for ch in s.get("chars", []):
                    c = ch.get("c", "")
                    if not c:
                        continue
                    bb = fitz.Rect(ch["bbox"])
                    org = ch["origin"]
                    chars.append({
                        "c": c, "bbox": bb, "origin": org,
                        "size": size, "font": font, "flags": flags, "y": org[1]
                    })
    chars.sort(key=lambda x: (round(x["y"] / 6.0), x["bbox"].x0))
    rows = []
    for ch in chars:
        placed = False
        for row in rows:
            if abs(row["y"] - ch["y"]) <= 5.0:
                row["chars"].append(ch)
                placed = True
                break
        if not placed:
            rows.append({"y": ch["y"], "chars": [ch]})
    for row in rows:
        row["chars"].sort(key=lambda x: x["bbox"].x0)
    rows.sort(key=lambda r: r["y"])
    return rows

def _find_label_in_row(row_chars, label_text):
    rtxt = "".join(ch["c"] for ch in row_chars)
    idx = rtxt.find(label_text)
    if idx < 0:
        idx = rtxt.lower().find(label_text.lower())
    if idx < 0:
        return -1, -1
    return idx, idx + len(label_text)

def generate_receipt_pdf(tx_no, applicant_name, mobile, dt_str, fees="25.00"):
    if not RECEIPT_TEMPLATE_PATH.is_file():
        raise RuntimeError("Receipt.pdf template missing on server")

    req_id = str(random.randint(1000000, 9999999))
    bank_txn = str(random.randint(100000000000, 999999999999))
    rcpt_no = str(random.randint(1000000, 9999999))
    mobile_display = f"91{mobile}" if len(str(mobile)) == 10 else str(mobile)

    doc = fitz.open(str(RECEIPT_TEMPLATE_PATH))
    try:
        page = doc[0]
        try:
            for annot in list(page.annots() or []):
                rect = fitz.Rect(annot.rect)
                if rect.y0 > 115:
                    page.delete_annot(annot)
        except Exception:
            pass

        rows = _extract_row_groups(page)
        all_labels = [
            "Request ID:", "Bank Transaction ID:", "Receipt Number:",
            "Receipt Date:", "Fard Transaction No:", "Applicant Name:",
            "Mobile Number:", "Total Fees"
        ]
        replacements = {
            "Request ID:": (req_id, False),
            "Bank Transaction ID:": (bank_txn, False),
            "Receipt Number:": (rcpt_no, False),
            "Receipt Date:": (dt_str, False),
            "Fard Transaction No:": (tx_no, False),
            "Applicant Name:": (applicant_name, False),
            "Mobile Number:": (mobile_display, False),
            "Total Fees": (str(fees), True),
        }

        redact_jobs = []
        insert_jobs = []

        for label, (new_val, right_align) in replacements.items():
            matched_row = None
            l_start, l_end = -1, -1
            for row in rows:
                s_idx, e_idx = _find_label_in_row(row["chars"], label)
                if s_idx >= 0:
                    matched_row = row
                    l_start, l_end = s_idx, e_idx
                    break
            if not matched_row or l_start < 0:
                continue

            row_chars = matched_row["chars"]
            next_label_start = len(row_chars)
            for other_label in all_labels:
                if other_label == label:
                    continue
                os_idx, _ = _find_label_in_row(row_chars, other_label)
                if os_idx >= l_end and os_idx < next_label_start:
                    next_label_start = os_idx

            region_chars = row_chars[l_end:next_label_start]
            while region_chars and region_chars[0]["c"].strip() == "":
                region_chars.pop(0)

            val_chars = []
            for ch in region_chars:
                if ch["c"].strip() == "" and val_chars:
                    val_chars.append(ch)
                elif ch["c"].strip() != "":
                    val_chars.append(ch)
                elif not val_chars:
                    continue
            while val_chars and val_chars[-1]["c"].strip() == "":
                val_chars.pop()
            if not val_chars:
                continue

            old_rect = fitz.Rect(val_chars[0]["bbox"])
            for ch in val_chars[1:]:
                old_rect |= ch["bbox"]

            first_ch = val_chars[0]
            x0 = first_ch["bbox"].x0
            baseline_y = first_ch["origin"][1]
            fs = max(6.0, min(14.0, first_ch["size"]))
            fontname = _font_to_base14(first_ch["font"], first_ch["flags"])

            pad_rect = fitz.Rect(old_rect.x0 - 0.3, old_rect.y0 - 0.3,
                                 old_rect.x1 + 0.5, old_rect.y1 + 0.3)
            redact_jobs.append(pad_rect)

            if right_align:
                tw = fitz.get_text_length(str(new_val), fontname=fontname, fontsize=fs)
                right_edge = min(old_rect.x1 - 1.0, page.rect.width - 36.0)
                draw_x = right_edge - tw
            else:
                draw_x = x0

            insert_jobs.append((fitz.Point(draw_x, baseline_y), str(new_val), fs, fontname))

        if redact_jobs:
            for rect in redact_jobs:
                page.add_redact_annot(rect, fill=False)
            try:
                page.apply_redactions(
                    images=fitz.PDF_REDACT_IMAGE_NONE,
                    graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                    text=fitz.PDF_REDACT_TEXT_REMOVE
                )
            except TypeError:
                page.apply_redactions()

        for pt, text_val, fs, fontname in insert_jobs:
            page.insert_text(pt, text_val, fontsize=fs, fontname=fontname,
                             color=(0, 0, 0), overlay=True)

        out = io.BytesIO()
        doc.save(out, garbage=3, deflate=True)
        return out.getvalue()
    finally:
        doc.close()

# ================= TELEGRAM & SMS AUTO-RECHARGE =================
tg_pending = {}

def tg_send(chat_id, text):
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10
        )
    except Exception:
        traceback.print_exc()

def parse_sms_amounts(text):
    amounts = []
    patterns = [
        r"(?:Rs\.?|INR|₹)\s*([0-9]{1,6}(?:\.[0-9]{1,2})?)",
        r"([0-9]{1,6}(?:\.[0-9]{1,2})?)\s*(?:Rs\.?|INR|₹)",
    ]
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            before = text[:m.start()][-25:]
            if re.search(r"(?:Avl|Avail|Balance|Bal)\s*[:.\-]?\s*$", before,
                         re.IGNORECASE):
                continue
            try:
                amounts.append(round(float(m.group(1)), 2))
            except Exception:
                pass
    return amounts

def try_auto_match_recharge_sms(text, msg_ts):
    _cleanup_expired_orders()
    low = text.lower()
    if any(bad in low for bad in ("debited", "sent rs", "withdrawn", "spent")):
        return None

    amounts = parse_sms_amounts(text)
    if not amounts:
        for m in re.finditer(r"\b(\d{3,5}\.\d{2})\b", text):
            try:
                amounts.append(round(float(m.group(1)), 2))
            except Exception:
                pass
    if not amounts:
        return None

    now = time.time()
    matched = None
    with _recharge_lock:
        for oid, order in list(pending_recharges.items()):
            if order["status"] != "pending":
                continue
            if msg_ts > order["expires_ts"] + 5 or now > order["expires_ts"] + 30:
                order["status"] = "expired"
                continue
            if msg_ts < order["created_ts"] - 30:
                continue
            pay_amt = round(float(order["payable_amount"]), 2)
            for amt in amounts:
                if abs(amt - pay_amt) < 0.005:
                    order["status"] = "completed"
                    order["matched_ts"] = now
                    matched = dict(order)
                    break
            if matched:
                break
    return matched

def credit_matched_recharge(order):
    rec = find_user_by_id(order["user_id"]) or find_user_by_mobile(order["mobile"])
    if not rec:
        return False, "User not found"
    old_wallet = float(rec.get("wallet", 0) or 0)
    base_amount = float(order["base_amount"])
    new_wallet = round(old_wallet + base_amount, 2)
    update_wallet(rec["_row"], new_wallet)
    log_transaction(
        user=rec,
        filename=f"UPI Recharge ({order['order_id']})",
        pages=0,
        price_per_page=0,
        total_cost=base_amount,
        wallet_before=old_wallet,
        wallet_after=new_wallet,
        status="recharge_success",
        pin=""
    )
    return True, new_wallet

@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    data = request.json or {}
    msg = data.get("message") or data.get("edited_message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    msg_ts = msg.get("date") or int(time.time())
    if not chat_id or not text:
        return "ok", 200

    is_admin_chat = (not TELEGRAM_ADMIN_CHAT_ID) or (str(chat_id) == str(TELEGRAM_ADMIN_CHAT_ID))

    if not text.startswith("/"):
        matched_order = try_auto_match_recharge_sms(text, float(msg_ts))
        if matched_order:
            ok, result = credit_matched_recharge(matched_order)
            if ok:
                tg_send(chat_id,
                    f"✅ <b>Auto Wallet Recharge Successful!</b>\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"Order ID: <code>{matched_order['order_id']}</code>\n"
                    f"User: {matched_order['name']} ({matched_order['user_id']})\n"
                    f"Mobile: {matched_order['mobile']}\n"
                    f"Received UPI: <b>₹{matched_order['payable_amount']:.2f}</b>\n"
                    f"Wallet Added: <b>+₹{matched_order['base_amount']:.2f}</b>\n"
                    f"New Balance: <b>₹{result:.2f}</b>\n"
                    f"━━━━━━━━━━━━━━━"
                )
            else:
                tg_send(chat_id, f"⚠️ Payment matched for {matched_order['order_id']} but credit failed: {result}")
            return "ok", 200

    if not is_admin_chat:
        return "ok", 200

    if text == "/id":
        tg_send(chat_id, f"Chat ID: <code>{chat_id}</code>")
        return "ok", 200

    if text == "/start":
        tg_send(chat_id,
            "Fard Portal Admin Bot\n\n"
            "Auto-Recharge: Bank/UPI SMS forward hone par exact amount match karke wallet auto-recharge ho jayega.\n\n"
            "Manual Recharge:\n"
            "1) Mobile number bhejo (10 digits)\n"
            "2) Bot user details dikhayega\n"
            "3) Amount bhejo (jaise 500)\n"
            "4) Admin PIN bhejo\n\n"
            "History:\n"
            "/history &lt;mobile&gt; [dd-mm-yyyy]\n\n"
            "Commands: /id, /cancel"
        )
        return "ok", 200

    if text == "/cancel":
        tg_pending.pop(chat_id, None)
        tg_send(chat_id, "❌ Cancel ho gaya")
        return "ok", 200

    if text.startswith("/history"):
        parts = text.split()
        if len(parts) < 2 or not re.fullmatch(r"[6-9]\d{9}", parts[1]):
            tg_send(chat_id,
                "Format: /history &lt;mobile&gt; [dd-mm-yyyy]\n"
                "Example: /history 9876543210"
            )
            return "ok", 200

        mobile = parts[1]
        target_date = now_ist().date()
        if len(parts) >= 3:
            try:
                target_date = datetime.strptime(parts[2], "%d-%m-%Y").date()
            except Exception:
                tg_send(chat_id, "❌ Date format galat hai. dd-mm-yyyy use karo")
                return "ok", 200

        rec = find_user_by_mobile(mobile)
        if not rec:
            tg_send(chat_id, f"❌ Mobile {mobile} koi user nahi mila")
            return "ok", 200

        try:
            tx_sheet = get_transactions_sheet()
            all_tx = tx_sheet.get_all_records()
        except Exception as e:
            tg_send(chat_id, f"❌ History load nahi hui: {e}")
            return "ok", 200

        user_txs = []
        for tx in all_tx:
            if str(tx.get("mobile", "")).strip() != mobile:
                continue
            dt_str = str(tx.get("datetime", "")).strip()
            try:
                dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
            if dt.date() == target_date:
                user_txs.append((dt, tx))

        user_txs.sort(key=lambda x: x[0], reverse=True)
        wallet = float(rec.get("wallet", 0) or 0)
        date_str = target_date.strftime("%d-%m-%Y")

        header = (
            f"📋 <b>{date_str} ਦੀ ਹਿਸਟਰੀ</b>\n"
            f"👤 {rec.get('name','')} ({rec.get('user_id','')})\n"
            f"📱 {mobile}\n"
            f"━━━━━━━━━━━━━━━\n"
        )
        if not user_txs:
            tg_send(chat_id, header + "\nਇਸ ਦਿਨ ਕੋਈ ਟ੍ਰਾਂਜੈਕਸ਼ਨ ਨਹੀਂ")
            return "ok", 200

        lines = []
        total_spent = 0.0
        for dt, tx in user_txs:
            fname = tx.get("filename", "")
            pages = tx.get("pages", "")
            cost = tx.get("total_cost", 0)
            try:
                cost = float(cost)
            except Exception:
                cost = 0
            wb = tx.get("wallet_before", "")
            wa = tx.get("wallet_after", "")
            pin = tx.get("pin", "")
            status = tx.get("status", "")
            status_icon = "✅" if status in ("success", "recharge_success") else "❌"
            status_pa = "ਸਫਲ" if status in ("success", "recharge_success") else status
            if status == "success":
                total_spent += cost
            lines.append(
                f"\n📄 <b>{fname}</b>\n"
                f"   🕐 {dt.strftime('%H:%M')}\n"
                f"   📑 {pages} ਪੇਜ | ₹{cost}\n"
                f"   💰 ਬਾਲੰਸ: ₹{wb} → ₹{wa}\n"
                f"   🔐 PIN: {pin}\n"
                f"   {status_icon} {status_pa}"
            )

        footer = (
            f"\n━━━━━━━━━━━━━━━\n"
            f"ਕੁੱਲ ਟ੍ਰਾਂਜੈਕਸ਼ਨ: {len(user_txs)}\n"
            f"ਕੁੱਲ ਖਰਚ: ₹{total_spent}\n"
            f"ਮੌਜੂਦਾ ਬਾਲੰਸ: ₹{wallet}"
        )
        full_text = header + "".join(lines) + footer
        if len(full_text) > 3800:
            tg_send(chat_id, header + "".join(lines))
            tg_send(chat_id, footer)
        else:
            tg_send(chat_id, full_text)
        return "ok", 200

    state = tg_pending.get(chat_id)
    if not state:
        if re.fullmatch(r"[6-9]\d{9}", text):
            rec = find_user_by_mobile(text)
            if not rec:
                tg_send(chat_id, f"❌ Mobile {text} koi user nahi mila")
                return "ok", 200
            wallet = float(rec.get("wallet", 0) or 0)
            tg_send(chat_id,
                f"👤 <b>User Details</b>\n"
                f"━━━━━━━━━━━━━━━\n"
                f"ID: <b>{rec.get('user_id','')}</b>\n"
                f"Name: {rec.get('name','')}\n"
                f"Father: {rec.get('father_name','')}\n"
                f"Mobile: {rec.get('mobile','')}\n"
                f"Gmail: {rec.get('gmail','')}\n"
                f"Address: {rec.get('address','')}\n"
                f"Wallet: <b>₹{wallet}</b>\n"
                f"Verified: {'✅' if int(rec.get('is_verified',0) or 0)==1 else '❌'}\n"
                f"━━━━━━━━━━━━━━━\n"
                f"Ab amount bhejo (jaise 1000)"
            )
            tg_pending[chat_id] = {"step": "awaiting_amount", "mobile": text}
            return "ok", 200
        else:
            tg_send(chat_id, "10-digit mobile number bhejo (6-9 se shuru)\n\nYa /cancel likho")
            return "ok", 200

    if state.get("step") == "awaiting_amount":
        try:
            amount = float(text)
            if amount <= 0:
                raise ValueError()
        except Exception:
            tg_send(chat_id, "❌ Amount sahi nahi hai. Number bhejo (jaise 1000)")
            return "ok", 200
        rec = find_user_by_mobile(state["mobile"])
        tg_send(chat_id,
            f"Amount: <b>₹{amount}</b>\n"
            f"User: {rec.get('name','')} ({rec.get('user_id','')})\n\n"
            f"Ab apna <b>Admin PIN</b> bhejo:"
        )
        state["step"] = "awaiting_pin"
        state["amount"] = amount
        tg_pending[chat_id] = state
        return "ok", 200

    if state.get("step") == "awaiting_pin":
        if text != ADMIN_PIN:
            tg_send(chat_id, "❌ PIN galat hai. Dobara bhejo ya /cancel likho")
            return "ok", 200
        info = tg_pending.pop(chat_id)
        rec = find_user_by_mobile(info["mobile"])
        if not rec:
            tg_send(chat_id, "❌ User ab nahi mila")
            return "ok", 200
        try:
            old = float(rec.get("wallet", 0) or 0)
            new = round(old + info["amount"], 2)
            update_wallet(rec["_row"], new)
            tg_send(chat_id,
                f"✅ <b>Wallet Recharge Successful</b>\n"
                f"━━━━━━━━━━━━━━━\n"
                f"User: {rec.get('name','')} ({rec.get('user_id','')})\n"
                f"Added: <b>₹{info['amount']}</b>\n"
                f"Old Balance: ₹{old}\n"
                f"New Balance: <b>₹{new}</b>\n"
                f"━━━━━━━━━━━━━━━"
            )
        except Exception as e:
            tg_send(chat_id, f"❌ Error: {e}")
        return "ok", 200

    return "ok", 200

# ================= ROUTES =================
@app.route("/")
def home():
    return render_template("index.html")

@app.route("/qr.png")
def serve_qr():
    if QR_IMAGE_PATH.is_file():
        return send_file(str(QR_IMAGE_PATH), mimetype="image/png")
    return jsonify({"ok": False, "error": "qr.png not found"}), 404

@app.route("/qr/<order_id>.png")
def serve_order_qr(order_id):
    with _recharge_lock:
        order = pending_recharges.get(order_id)
        if order and order.get("qr_png_bytes"):
            return send_file(
                io.BytesIO(order["qr_png_bytes"]),
                mimetype="image/png",
                download_name=f"qr_{order_id}.png"
            )
    if QR_IMAGE_PATH.is_file():
        return send_file(str(QR_IMAGE_PATH), mimetype="image/png")
    return jsonify({"ok": False, "error": "QR not found"}), 404

# ================= PWA / APP LINKS =================
@app.route("/manifest.webmanifest")
def es_manifest():
    """Serve PWA manifest with correct Content-Type."""
    resp = app.send_static_file("manifest.webmanifest")
    resp.headers["Content-Type"] = "application/manifest+json"
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp

@app.route("/sw.js")
def es_sw():
    """Serve service worker with full scope + no-cache so updates land immediately."""
    resp = app.send_static_file("sw.js")
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp

@app.route("/.well-known/assetlinks.json")
def es_assetlinks():
    """Serve Android App Links / TWA verification file."""
    resp = app.send_static_file("assetlinks.json")
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp

@app.route("/healthz")
def healthz():
    return {
        "ok": True,
        "fard_ready": FARD_PATH.is_file(),
        "receipt_template_ready": RECEIPT_TEMPLATE_PATH.is_file(),
        "qr_png_ready": QR_IMAGE_PATH.is_file(),
        "apps_script": bool(APPS_SCRIPT_URL),
        "telegram": bool(TELEGRAM_BOT_TOKEN),
        "timezone": "IST (UTC+5:30)",
        "pwa": {
            "manifest": (BASE_DIR / "static" / "manifest.webmanifest").is_file(),
            "sw": (BASE_DIR / "static" / "sw.js").is_file(),
            "assetlinks": (BASE_DIR / "static" / "assetlinks.json").is_file(),
        }
    }

@app.route("/api/recharge/create", methods=["POST"])
def recharge_create():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "ਲੌਗਇਨ ਕਰੋ"}), 401
    rec = find_user_by_id(uid)
    if not rec:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404

    d = request.json or {}
    try:
        amount = float(d.get("amount", 0))
    except Exception:
        return jsonify({"ok": False, "error": "ਸਹੀ ਰਕਮ ਭਰੋ"}), 400

    try:
        order, upi_uri = create_recharge_order(rec, amount)
        qr_b64 = None
        if order.get("qr_png_bytes"):
            qr_b64 = base64.b64encode(order["qr_png_bytes"]).decode("ascii")
        return jsonify({
            "ok": True,
            "order_id": order["order_id"],
            "base_amount": order["base_amount"],
            "payable_amount": f"{order['payable_amount']:.2f}",
            "expires_in": RECHARGE_EXPIRY_SECONDS,
            "upi_uri": upi_uri,
            "has_qr_png": QR_IMAGE_PATH.is_file(),
            "qr_b64": qr_b64,
            "qr_url": f"/qr/{order['order_id']}.png",
        })
    except ValueError as ve:
        return jsonify({"ok": False, "error": str(ve)}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/recharge/status", methods=["GET"])
def recharge_status():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "login required"}), 401
    order_id = (request.args.get("order_id") or "").strip()
    _cleanup_expired_orders()
    with _recharge_lock:
        order = pending_recharges.get(order_id)
        if not order or str(order.get("user_id")) != str(uid):
            return jsonify({"ok": False, "error": "Order not found"}), 404
        order_copy = dict(order)

    now = time.time()
    seconds_left = max(0, int(order_copy["expires_ts"] - now))
    rec = find_user_by_id(uid)
    wallet = float(rec.get("wallet", 0) or 0) if rec else 0.0

    return jsonify({
        "ok": True,
        "order_id": order_copy["order_id"],
        "base_amount": order_copy["base_amount"],
        "payable_amount": f"{order_copy['payable_amount']:.2f}",
        "status": order_copy["status"],
        "seconds_left": seconds_left,
        "wallet": wallet
    })

@app.route("/api/register", methods=["POST"])
def register():
    d = request.json or {}
    try:
        name = str(d.get("name", "")).strip()
        father = str(d.get("father_name", "")).strip()
        mobile = str(d.get("mobile", "")).strip()
        gmail = str(d.get("gmail", "")).strip().lower()
        address = str(d.get("address", "")).strip()
        password = str(d.get("password", ""))

        if not name:
            return jsonify({"ok": False, "error": "ਨਾਮ ਭਰੋ"}), 400
        if not father:
            return jsonify({"ok": False, "error": "ਪਿਤਾ ਦਾ ਨਾਮ ਭਰੋ"}), 400
        if not mobile:
            return jsonify({"ok": False, "error": "ਮੋਬਾਈਲ ਨੰਬਰ ਭਰੋ"}), 400
        if not gmail:
            return jsonify({"ok": False, "error": "Gmail ਭਰੋ"}), 400
        if not address:
            return jsonify({"ok": False, "error": "ਪਤਾ ਭਰੋ"}), 400
        if not password:
            return jsonify({"ok": False, "error": "ਪਾਸਵਰਡ ਭਰੋ"}), 400
        if not validate_mobile(mobile):
            return jsonify({"ok": False, "error": "ਮੋਬਾਈਲ ਨੰਬਰ 10 ਅੰਕਾਂ ਦਾ ਹੋਵੇ (6-9 ਨਾਲ ਸ਼ੁਰੂ)"}), 400
        if not validate_gmail(gmail):
            return jsonify({"ok": False, "error": "ਸਹੀ Gmail ਪਤਾ ਭਰੋ (ਜਿਵੇਂ name@gmail.com)"}), 400
        ok, msg = validate_password(password)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 400

        # ---- ONE-TIME ACCOUNT: block duplicate mobile OR email ----
        if find_user_by_mobile(mobile):
            return jsonify({"ok": False, "error": "ਇਹ ਮੋਬਾਈਲ ਨੰਬਰ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ। ਦੁਬਾਰਾ ਅਕਾਊਂਟ ਨਹੀਂ ਬਣ ਸਕਦਾ।"}), 400
        if find_user_by_email(gmail):
            return jsonify({"ok": False, "error": "ਇਹ ਈਮੇਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ। ਦੁਬਾਰਾ ਅਕਾਊਂਟ ਨਹੀਂ ਬਣ ਸਕਦਾ।"}), 400

        uid, otp = create_user({
            "name": name, "father_name": father, "mobile": mobile,
            "gmail": gmail, "address": address, "password": password
        })
        try:
            send_otp_email(gmail, otp, purpose="verify")
        except Exception as mail_err:
            traceback.print_exc()
            return jsonify({"ok": False, "error": f"ਈਮੇਲ ਭੇਜਣ ਵਿੱਚ ਸਮੱਸਿਆ: {mail_err}"}), 500

        return jsonify({
            "ok": True, "user_id": uid,
            "message": "OTP ਤੁਹਾਡੀ ਈਮੇਲ 'ਤੇ ਭੇਜ ਦਿੱਤਾ ਗਿਆ ਹੈ",
            "need_verify": True, "email": gmail
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/verify-email", methods=["POST"])
def verify_email():
    d = request.json or {}
    email = (d.get("email") or "").strip().lower()
    otp = (d.get("otp") or "").strip()
    if not email or not otp:
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਅਤੇ OTP ਭਰੋ"}), 400
    try:
        rec = find_user_by_email(email)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404
        stored_hash = rec.get("verify_code", "")
        expiry_str = rec.get("verify_expiry", "")
        if not stored_hash or not expiry_str:
            return jsonify({"ok": False, "error": "OTP ਬੇਨਤੀ ਨਹੀਂ ਕੀਤੀ"}), 400
        if hashlib.sha256(otp.encode()).hexdigest() != stored_hash:
            return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"}), 400
        expiry = datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
        if now_ist().replace(tzinfo=None) > expiry:
            return jsonify({"ok": False, "error": "OTP ਦੀ ਮਿਆਦ ਖਤਮ"}), 400
        mark_verified(rec["_row"])
        session.permanent = True
        session["user_id"] = rec["user_id"]
        return jsonify({
            "ok": True, "message": "ਈਮੇਲ ਵੈਰੀਫਾਈ ਹੋ ਗਈ",
            "user": {
                "user_id": rec["user_id"], "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0),
                "has_pin": bool(rec.get("payment_pin", ""))
            }
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/resend-verify", methods=["POST"])
def resend_verify():
    email = (request.json or {}).get("email", "").strip().lower()
    if not email:
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਭਰੋ"}), 400
    try:
        rec = find_user_by_email(email)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404
        if int(rec.get("is_verified", 0) or 0) == 1:
            return jsonify({"ok": False, "error": "ਈਮੇਲ ਪਹਿਲਾਂ ਹੀ ਵੈਰੀਫਾਈ ਹੈ"}), 400
        otp = str(random.randint(100000, 999999))
        otp_hash = hashlib.sha256(otp.encode()).hexdigest()
        expiry = (now_ist() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        sh = get_gsheet()
        sh.update_cell(rec["_row"], 12, otp_hash)
        sh.update_cell(rec["_row"], 13, expiry)
        invalidate_cache()
        send_otp_email(email, otp, purpose="verify")
        return jsonify({"ok": True, "message": "ਨਵਾਂ OTP ਭੇਜ ਦਿੱਤਾ ਗਿਆ"})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/login", methods=["POST"])
def login():
    d = request.json or {}
    identifier = str(d.get("identifier", "")).strip()
    password = d.get("password", "")
    try:
        rec = find_user_by_mobile(identifier)
        if not rec and "@" in identifier:
            rec = find_user_by_email(identifier)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 401
        if rec.get("password_hash") != hash_password(password):
            return jsonify({"ok": False, "error": "ਪਾਸਵਰਡ ਗਲਤ"}), 401
        if int(rec.get("is_verified", 0) or 0) != 1:
            return jsonify({
                "ok": False, "error": "ਈਮੇਲ ਵੈਰੀਫਾਈ ਨਹੀਂ ਹੈ",
                "need_verify": True, "email": rec.get("gmail", "")
            }), 403
        session.permanent = True
        session["user_id"] = rec["user_id"]
        return jsonify({
            "ok": True,
            "user": {
                "user_id": rec["user_id"], "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0),
                "has_pin": bool(rec.get("payment_pin", ""))
            }
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/me")
def me():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "login required"}), 401
    try:
        rec = find_user_by_id(uid)
        if not rec:
            return jsonify({"ok": False, "error": "user not found"}), 404
        return jsonify({
            "ok": True,
            "user": {
                "user_id": rec["user_id"], "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0),
                "has_pin": bool(rec.get("payment_pin", ""))
            }
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/logout", methods=["POST"])
def logout():
    session.pop("user_id", None)
    return jsonify({"ok": True})

@app.route("/api/setup-pin", methods=["POST"])
def setup_pin():
    """
    Set or update PIN.
    - First time: only 'pin' required.
    - Update:     'old_pin' + 'pin' both required.
    """
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "login required"}), 401
    d = request.json or {}
    pin = str(d.get("pin", "")).strip()
    old_pin = str(d.get("old_pin", "")).strip()

    if not re.fullmatch(r"\d{6}", pin):
        return jsonify({"ok": False, "error": "ਨਵਾਂ PIN 6 ਅੰਕਾਂ ਦਾ ਹੋਵੇ"}), 400
    try:
        rec = find_user_by_id(uid)
        if not rec:
            return jsonify({"ok": False, "error": "user not found"}), 404
        stored_pin = rec.get("payment_pin", "")
        if stored_pin:
            if not old_pin or not re.fullmatch(r"\d{6}", old_pin):
                return jsonify({"ok": False, "error": "ਪੁਰਾਣਾ PIN 6 ਅੰਕਾਂ ਦਾ ਭਰੋ"}), 400
            if stored_pin != hash_password(old_pin):
                return jsonify({"ok": False, "error": "ਪੁਰਾਣਾ PIN ਗਲਤ ਹੈ"}), 400
            if stored_pin == hash_password(pin):
                return jsonify({"ok": False, "error": "ਨਵਾਂ PIN ਪੁਰਾਣੇ PIN ਤੋਂ ਵੱਖਰਾ ਹੋਵੇ"}), 400

        sh = get_gsheet()
        sh.update_cell(rec["_row"], 15, hash_password(pin))
        invalidate_cache()
        return jsonify({
            "ok": True,
            "message": "PIN ਸੈੱਟ ਹੋ ਗਿਆ" if not stored_pin else "PIN ਬਦਲ ਗਿਆ"
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/forgot-password", methods=["POST"])
def forgot_password():
    email = (request.json or {}).get("email", "").strip().lower()
    if not email:
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਭਰੋ"}), 400
    try:
        rec = find_user_by_email(email)
        if not rec:
            return jsonify({"ok": False, "error": "ਇਹ ਈਮੇਲ ਰਜਿਸਟਰ ਨਹੀਂ ਹੈ"}), 404
        otp = str(random.randint(100000, 999999))
        otp_hash = hashlib.sha256(otp.encode()).hexdigest()
        expiry = (now_ist() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        sh = get_gsheet()
        sh.update_cell(rec["_row"], 10, otp_hash)
        sh.update_cell(rec["_row"], 11, expiry)
        invalidate_cache()
        send_otp_email(email, otp, purpose="reset")
        return jsonify({"ok": True, "message": "OTP ਈਮੇਲ 'ਤੇ ਭੇਜ ਦਿੱਤਾ ਗਿਆ ਹੈ"})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/verify-otp", methods=["POST"])
def verify_otp():
    d = request.json or {}
    email = (d.get("email") or "").strip().lower()
    otp = (d.get("otp") or "").strip()
    if not email or not otp:
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਅਤੇ OTP ਭਰੋ"}), 400
    try:
        rec = find_user_by_email(email)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404
        stored_hash = rec.get("reset_code", "")
        expiry_str = rec.get("reset_expiry", "")
        if not stored_hash or not expiry_str:
            return jsonify({"ok": False, "error": "OTP ਬੇਨਤੀ ਨਹੀਂ ਕੀਤੀ"}), 400
        if hashlib.sha256(otp.encode()).hexdigest() != stored_hash:
            return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"}), 400
        expiry = datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
        if now_ist().replace(tzinfo=None) > expiry:
            return jsonify({"ok": False, "error": "OTP ਦੀ ਮਿਆਦ ਖਤਮ"}), 400
        return jsonify({"ok": True, "message": "OTP ਸਹੀ ਹੈ"})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/reset-password", methods=["POST"])
def reset_password():
    d = request.json or {}
    email = (d.get("email") or "").strip().lower()
    otp = (d.get("otp") or "").strip()
    password = str(d.get("password", ""))
    if not email or not otp or not password:
        return jsonify({"ok": False, "error": "ਸਾਰੇ ਖੇਤਰ ਭਰੋ"}), 400
    ok, msg = validate_password(password)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    try:
        rec = find_user_by_email(email)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404
        stored_hash = rec.get("reset_code", "")
        expiry_str = rec.get("reset_expiry", "")
        if not stored_hash or not expiry_str:
            return jsonify({"ok": False, "error": "OTP ਬੇਨਤੀ ਨਹੀਂ ਕੀਤੀ"}), 400
        if hashlib.sha256(otp.encode()).hexdigest() != stored_hash:
            return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"}), 400
        expiry = datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
        if now_ist().replace(tzinfo=None) > expiry:
            return jsonify({"ok": False, "error": "OTP ਦੀ ਮਿਆਦ ਖਤਮ"}), 400

        sh = get_gsheet()
        sh.update_cell(rec["_row"], 7, hash_password(password))
        sh.update_cell(rec["_row"], 10, "")
        sh.update_cell(rec["_row"], 11, "")
        invalidate_cache()
        return jsonify({"ok": True, "message": "ਪਾਸਵਰਡ ਬਦਲ ਗਿਆ ਹੈ"})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/preview", methods=["POST"])
def preview():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "ਲੌਗਇਨ ਕਰੋ"}), 401
    rec = find_user_by_id(uid)
    if not rec:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404

    pin = str(request.form.get("pin", "")).strip()
    pin_hash = str(rec.get("payment_pin", "")).strip()
    if not pin_hash:
        return jsonify({"ok": False, "error": "ਪਹਿਲਾਂ PIN ਸੈੱਟ ਕਰੋ"}), 400
    if hashlib.sha256(pin.encode()).hexdigest() != pin_hash:
        return jsonify({"ok": False, "error": "PIN ਗਲਤ ਹੈ"}), 401

    if "pdf_file" not in request.files:
        return jsonify({"ok": False, "error": "ਫਾਈਲ ਨਹੀਂ ਮਿਲੀ"}), 400
    f = request.files["pdf_file"]
    data = f.read()
    if not data:
        return jsonify({"ok": False, "error": "ਖਾਲੀ ਫਾਈਲ"}), 400

    try:
        pages = count_pages(data)
        preview_b64 = generate_preview_b64(data)
        total = pages * PRICE_PER_PAGE
        return jsonify({
            "ok": True,
            "pages": pages,
            "total": total,
            "preview_b64": preview_b64
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/upload", methods=["POST"])
def upload():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "ਲੌਗਇਨ ਕਰੋ"}), 401
    rec = find_user_by_id(uid)
    if not rec:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404

    pin = str(request.form.get("pin", "")).strip()
    pin_hash = str(rec.get("payment_pin", "")).strip()
    if not pin_hash:
        return jsonify({"ok": False, "error": "ਪਹਿਲਾਂ PIN ਸੈੱਟ ਕਰੋ"}), 400
    if hashlib.sha256(pin.encode()).hexdigest() != pin_hash:
        return jsonify({"ok": False, "error": "PIN ਗਲਤ ਹੈ"}), 401

    if "pdf_file" not in request.files:
        return jsonify({"ok": False, "error": "ਫਾਈਲ ਨਹੀਂ ਮਿਲੀ"}), 400
    f = request.files["pdf_file"]
    data = f.read()
    if not data:
        return jsonify({"ok": False, "error": "ਖਾਲੀ ਫਾਈਲ"}), 400

    applicant_name = str(request.form.get("applicant_name", "")).strip()
    applicant_mobile = str(request.form.get("applicant_mobile", "")).strip()
    if not applicant_name:
        return jsonify({"ok": False, "error": "ਬਿਨੈਕਾਰ ਦਾ ਨਾਮ ਭਰੋ"}), 400
    if not validate_mobile(applicant_mobile):
        return jsonify({"ok": False, "error": "ਸਹੀ ਮੋਬਾਈਲ ਨੰਬਰ ਭਰੋ"}), 400

    try:
        pages = count_pages(data)
        total_cost = pages * PRICE_PER_PAGE
        wallet_before = float(rec.get("wallet", 0) or 0)
        if wallet_before < total_cost:
            return jsonify(
                {"ok": False, "error": f"ਬਾਲੰਸ ਘੱਟ ਹੈ। ਲੋੜ: ₹{total_cost}"}), 400

        fard_bytes, tx_no = process_pdf(data)
        if not tx_no:
            tx_no = "LRF26-" + str(random.randint(10000000, 99999999))

        wallet_after = round(wallet_before - total_cost, 2)
        update_wallet(rec["_row"], wallet_after)

        # --- Receipt uses IST time ---
        now = now_ist()
        dt_str = now.strftime("%m/%d/%Y %I:%M:%S %p")
        dt_str = re.sub(r"(\d{2}/\d{2}/\d{4}) 0(\d):", r"\1 \2:", dt_str)
        receipt_fees = f"{pages * RECEIPT_PRICE_PER_PAGE:.2f}"

        receipt_bytes = generate_receipt_pdf(
            tx_no=tx_no,
            applicant_name=applicant_name,
            mobile=applicant_mobile,
            dt_str=dt_str,
            fees=receipt_fees
        )

        log_transaction(
            user=rec,
            filename=f.filename,
            pages=pages,
            price_per_page=PRICE_PER_PAGE,
            total_cost=total_cost,
            wallet_before=wallet_before,
            wallet_after=wallet_after,
            status="success",
            pin=pin
        )

        return jsonify({
            "ok": True,
            "tx_no": tx_no,
            "pages": pages,
            "total": total_cost,
            "fard_b64": base64.b64encode(fard_bytes).decode("ascii"),
            "fard_filename": f"Fard_{tx_no}.pdf",
            "receipt_b64": base64.b64encode(receipt_bytes).decode("ascii"),
            "receipt_filename": f"Receipt_{tx_no}.pdf"
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
