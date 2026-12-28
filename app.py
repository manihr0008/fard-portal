# -*- coding: utf-8 -*-
"""
Fard PDF Portal - Final Backend (Updated)
- Dynamic QR only (no qr.png), exact unique paise amount locked
- Auto-creates "Recharge" sheet in Google Sheets with Order ID & user details
- Telegram webhook auto-matches SMS amount & credits wallet + updates Recharge sheet
- OTP + PIN + PLRS IDs + Fard & Receipt PDF generation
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

PRICE_PER_PAGE = 10           # Wallet deduction per page
RECEIPT_PRICE_PER_PAGE = 25   # Receipt display fees per page (1 page = 25.00)
MAX_UPLOAD = 60 * 1024 * 1024

RECHARGE_EXPIRY_SECONDS = 300  # 5 minutes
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

def log_recharge_to_sheet(order, user_rec):
    try:
        ws = _get_recharge_sheet()
        created_str = datetime.fromtimestamp(order["created_ts"]).strftime("%Y-%m-%d %H:%M:%S")
        expires_str = datetime.fromtimestamp(order["expires_ts"]).strftime("%Y-%m-%d %H:%M:%S")
        ws.append_row([
            created_str,
            order["order_id"],
            str(user_rec.get("user_id", "")),
            str(user_rec.get("name", "")),
            str(user_rec.get("father_name", "")),
            str(user_rec.get("mobile", "")),
            str(user_rec.get("gmail", "")),
            str(user_rec.get("address", "")),
            float(order["base_amount"]),
            float(order["payable_amount"]),
            "pending",
            expires_str,
            "",
            ""
        ])
    except Exception:
        traceback.print_exc()

def _update_recharge_sheet_status(order_id, status, sms_text=""):
    try:
        ws = _get_recharge_sheet()
        records = ws.get_all_records()
        for idx, rec in enumerate(records, start=2):
            if str(rec.get("Order ID", "")).strip() == str(order_id).strip():
                ws.update_cell(idx, 11, status)
                ws.update_cell(idx, 13, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                ws.update_cell(idx, 14, (sms_text or "")[:500])
                break
    except Exception:
        traceback.print_exc()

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
            "matched_ts": None
        }
        pending_recharges[order_id] = order

    log_recharge_to_sheet(order, user_rec)

    upi_uri = (
        f"upi://pay?pa={quote(UPI_ID, safe='@')}"
        f"&pn={quote(UPI_NAME)}"
        f"&am={payable_amount:.2f}&cu=INR&tn={quote(order_id)}"
    )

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
    get_gsheet().update_cell(row, 8, float(bal))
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
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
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
        kw = ("Signature valid", "Digitally signed", "Date:", "Reason:", "Location:", "Directorate of Land Records", "Punjab")

        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l.get("spans", []):
                    t = s.get("text", "")
                    if not t.strip():
                        continue
                    if "Signature valid" in t:
                        sig_valid_rect = fitz.Rect(s["bbox"])
                    near_tick = tick_bbox is not None and fitz.Rect(s["bbox"]).intersects(tick_bbox + (-150, -80, 150, 80))
                    if any(k.lower() in t.lower() for k in kw) or near_tick:
                        r = fitz.Rect(s["bbox"])
                        if r.y0 > ref_h * 0.4:
                            sig_rect = r if sig_rect is None else (sig_rect | r)

        fallback_date_rect = None
        fallback_baseline_y = None
        fallback_fs = None
        try:
            for annot in page.annots():
                r = fitz.Rect(annot.rect)
                content = annot.info.get("content", "") or ""
                if r.y0 > ref_h * 0.45:
                    near_tick = tick_bbox is not None and r.intersects(tick_bbox + (-150, -80, 150, 80))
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
                                fallback_date_rect = fitz.Rect(x0, ly0 + lh * 0.12, x0 + dw, ly1 - lh * 0.12)
                                fallback_baseline_y = ly1 - lh * 0.22
                                fallback_fs = fs
                                break
        except Exception:
            pass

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
        limit_y = (sig_valid_rect.y0 if sig_valid_rect is not None else (sig_rect.y0 if sig_rect else None))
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
            try:
                ap_type, ap_val = ref_doc.xref_get_key(annot.xref, "AP/N")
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

def write_date_fallback_on_output(page, target_sig, sig_rect,
                                  date_rect, baseline_y, fs, date_tuple):
    if not date_tuple:
        return
    dd, mm, yyyy = date_tuple
    new_date_str = f"{int(yyyy):04d}.{int(mm):02d}.{int(dd):02d}"
    kx = target_sig.width / max(sig_rect.width, 1e-6)
    ky = target_sig.height / max(sig_rect.height, 1e-6)

    def map_rect(r):
        return fitz.Rect(
            target_sig.x0 + (r.x0 - sig_rect.x0) * kx,
            target_sig.y0 + (r.y0 - sig_rect.y0) * ky,
            target_sig.x0 + (r.x1 - sig_rect.x0) * kx,
            target_sig.y0 + (r.y1 - sig_rect.y0) * ky
        )

    if date_rect is not None:
        d_out = map_rect(date_rect)
        out_fs = max(4.0, min(8.0, (fs or 7.0) * ky))
        if baseline_y is not None:
            out_base_y = target_sig.y0 + (baseline_y - sig_rect.y0) * ky
        else:
            out_base_y = d_out.y1 - out_fs * 0.18
    else:
        d_out = fitz.Rect(
            target_sig.x0 + target_sig.width * 0.20,
            target_sig.y0 + target_sig.height * 0.45,
            target_sig.x0 + target_sig.width * 0.48,
            target_sig.y0 + target_sig.height * 0.56
        )
        out_fs = max(4.5, min(7.5, target_sig.height * 0.09))
        out_base_y = d_out.y1 - out_fs * 0.2

    erase = d_out + (-0.5, -0.5, 0.5, 0.5)
    page.draw_rect(erase, color=None, fill=(1, 1, 1), overlay=True)
    page.insert_text(
        fitz.Point(d_out.x0 + 0.3, out_base_y),
        new_date_str,
        fontsize=out_fs,
        fontname="helv",
        color=(0, 0, 0),
        overlay=True
    )

def process_pdf(data):
    (qr_bytes, qr_bbox_ref, ref_w, ref_h, upper_date_ref, sig_rect,
     fallback_date_rect, fallback_baseline_y, fallback_fs) = extract_reference()
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise RuntimeError("Password protected PDF")
        if is_unverified_fard(doc):
            raise RuntimeError("ਇਹ ਗੈਰ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਹੈ (QR ਕੋਡ ਨਹੀਂ ਮਿਲਿਆ)। ਕਿਰਪਾ ਕਰਕੇ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਅੱਪਲੋਡ ਕਰੋ।")

        all_text = "\n".join(doc[p].get_text() for p in range(doc.page_count))
        date_tuple = extract_upper_date_from_text(all_text) or upper_date_ref
        tx_no = extract_tx_no_from_text(all_text)
        remove_watermark(doc)

        new_date_str = None
        if date_tuple:
            dd, mm, yyyy = date_tuple
            new_date_str = f"{int(yyyy):04d}.{int(mm):02d}.{int(dd):02d}"

        ref_doc = fitz.open(str(FARD_PATH))
        replaced_in_ref = False
        try:
            if new_date_str:
                replaced_in_ref = replace_dates_in_pdf_objects(ref_doc, new_date_str)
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
            ref_page = ref_doc2[0]
            qr_bbox2 = qr_bbox_ref

            for pno in range(doc.page_count):
                page = doc[pno]
                qr_rect, erase_rect = compute_qr_placement(page, qr_bbox2, ref_w, ref_h)
                if erase_rect:
                    page.draw_rect(erase_rect, color=None, fill=(1, 1, 1), overlay=True)
                page.insert_image(qr_rect, stream=qr_bytes, overlay=True)

                pw, ph = page.rect.width, page.rect.height
                sx, sy = pw / ref_w, ph / ref_h
                target_sig = fitz.Rect(
                    sig_rect.x0 * sx, sig_rect.y0 * sy,
                    sig_rect.x1 * sx, sig_rect.y1 * sy
                )
                # Stamp updated signature box from reference
                try:
                    page.show_pdf_page(target_sig, ref_doc2, 0, clip=sig_rect, overlay=True)
                except Exception:
                    pass
                if not replaced_in_ref and date_tuple:
                    write_date_fallback_on_output(
                        page, target_sig, sig_rect,
                        fallback_date_rect, fallback_baseline_y, fallback_fs, date_tuple
                    )

            out_buf = io.BytesIO()
            doc.save(out_buf, garbage=3, deflate=True)
            return out_buf.getvalue(), doc.page_count, tx_no, date_tuple
        finally:
            ref_doc2.close()
    finally:
        doc.close()

def generate_receipt_pdf(tx_no, user_name, mobile, filename, pages, total_cost, date_tuple=None):
    if RECEIPT_TEMPLATE_PATH.is_file():
        doc = fitz.open(str(RECEIPT_TEMPLATE_PATH))
        page = doc[0]
        now_str = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        vals = {
            "tx_no": tx_no or "LRF26-000000",
            "name": user_name or "",
            "mobile": mobile or "",
            "file": filename or "Fard.pdf",
            "pages": str(pages),
            "total": f"{total_cost:.2f}",
            "date": now_str
        }
        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l.get("spans", []):
                    t = s.get("text", "").strip()
                    r = fitz.Rect(s["bbox"])
                    for k, v in vals.items():
                        if "{" + k + "}" in t:
                            page.draw_rect(r, color=None, fill=(1, 1, 1), overlay=True)
                            page.insert_text(fitz.Point(r.x0, r.y1 - 1), v, fontsize=max(7, s.get("size", 9)), fontname="helv")
        out = io.BytesIO()
        doc.save(out, garbage=3, deflate=True)
        doc.close()
        return out.getvalue()

    # Fallback receipt if Receipt.pdf not present
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 70
    page.insert_text((50, y), "ONLINE SERVICE PORTAL - PAYMENT RECEIPT", fontsize=16, fontname="helv")
    y += 40
    lines = [
        f"Transaction No : {tx_no or 'LRF26-000000'}",
        f"Applicant Name : {user_name or ''}",
        f"Mobile         : {mobile or ''}",
        f"File Name      : {filename or 'Fard.pdf'}",
        f"Pages          : {pages}",
        f"Rate / Page    : Rs. {RECEIPT_PRICE_PER_PAGE:.2f}",
        f"Total Paid     : Rs. {total_cost:.2f}",
        f"Date & Time    : {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
    ]
    for ln in lines:
        page.insert_text((50, y), ln, fontsize=11, fontname="helv")
        y += 24
    out = io.BytesIO()
    doc.save(out, garbage=3, deflate=True)
    doc.close()
    return out.getvalue()

# ================= TELEGRAM WEBHOOK & SMS MATCHING =================
def _extract_amounts_from_sms(text):
    amounts = []
    # Match patterns like Rs.300.77, INR 300.77, ₹300.77, 300.77
    for m in re.finditer(r"(?:Rs\.?|INR|₹)?\s*(\d{2,6}\.\d{2})\b", text, re.IGNORECASE):
        try:
            amounts.append(float(m.group(1)))
        except Exception:
            pass
    for m in re.finditer(r"(?:Rs\.?|INR|₹)\s*(\d{2,6})\b", text, re.IGNORECASE):
        try:
            amounts.append(float(m.group(1)))
        except Exception:
            pass
    return amounts

def _match_and_credit_from_sms(sms_text):
    _cleanup_expired_orders()
    amounts = _extract_amounts_from_sms(sms_text)
    if not amounts:
        return None

    matched_order = None
    with _recharge_lock:
        now = time.time()
        # First look for exact decimal match (e.g. 300.77)
        for amt in amounts:
            for oid, o in pending_recharges.items():
                if o["status"] == "pending" and o["expires_ts"] >= now:
                    if abs(float(o["payable_amount"]) - amt) < 0.005:
                        matched_order = o
                        break
            if matched_order:
                break
        # Fallback: match integer amount if SMS has no paise
        if not matched_order:
            for amt in amounts:
                for oid, o in pending_recharges.items():
                    if o["status"] == "pending" and o["expires_ts"] >= now:
                        if abs(float(o["payable_amount"]) - amt) < 0.005:
                            matched_order = o
                            break
                if matched_order:
                    break

        if not matched_order:
            return None

        matched_order["status"] = "completed"
        matched_order["matched_ts"] = now
        user_id = matched_order["user_id"]
        base_amt = float(matched_order["base_amount"])
        order_id = matched_order["order_id"]

    user = find_user_by_id(user_id)
    if not user:
        return None

    old_bal = float(user.get("wallet", 0) or 0)
    new_bal = round(old_bal + base_amt, 2)
    update_wallet(user["_row"], new_bal)
    _update_recharge_sheet_status(order_id, "completed", sms_text)
    log_transaction(user, f"Wallet Recharge {order_id}", 1, base_amt, base_amt, old_bal, new_bal, status="recharge_success")
    return {"order_id": order_id, "user_id": user_id, "base_amount": base_amt, "new_balance": new_bal}

@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    try:
        update = request.get_json(force=True, silent=True) or {}
        msg = update.get("message") or update.get("edited_message") or {}
        chat = msg.get("chat", {})
        chat_id = str(chat.get("id", ""))

        if TELEGRAM_ADMIN_CHAT_ID and chat_id != str(TELEGRAM_ADMIN_CHAT_ID):
            return jsonify({"ok": True})

        text = msg.get("text") or msg.get("caption") or ""
        # Also handle document forward if any
        if not text and msg.get("document"):
            text = msg.get("document", {}).get("file_name", "")

        result = _match_and_credit_from_sms(text)
        if result:
            reply = (
                f"✅ Recharge Matched!\n"
                f"Order ID: {result['order_id']}\n"
                f"User ID: {result['user_id']}\n"
                f"Credited: ₹{result['base_amount']}\n"
                f"New Balance: ₹{result['new_balance']}"
            )
        else:
            reply = f"ℹ️ SMS received, but no pending order matched.\nText: {text[:200]}"

        if TELEGRAM_BOT_TOKEN and chat_id:
            try:
                requests.post(
                    f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                    json={"chat_id": chat_id, "text": reply},
                    timeout=10
                )
            except Exception:
                pass

        return jsonify({"ok": True})
    except Exception:
        traceback.print_exc()
        return jsonify({"ok": True})

# ================= AUTH ROUTES =================
@app.route("/healthz")
def healthz():
    return "ok", 200

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/register", methods=["POST"])
def api_register():
    try:
        d = request.get_json(force=True) or {}
        name = str(d.get("name", "")).strip()
        father_name = str(d.get("father_name", "")).strip()
        mobile = str(d.get("mobile", "")).strip()
        gmail = str(d.get("gmail", "")).strip().lower()
        address = str(d.get("address", "")).strip()
        password = str(d.get("password", ""))

        if not name or not father_name or not address:
            return jsonify({"ok": False, "error": "ਕਿਰਪਾ ਕਰਕੇ ਸਾਰੀ ਜਾਣਕਾਰੀ ਭਰੋ"})
        if not validate_mobile(mobile):
            return jsonify({"ok": False, "error": "ਸਹੀ ਮੋਬਾਈਲ ਨੰਬਰ ਭਰੋ"})
        if not validate_gmail(gmail):
            return jsonify({"ok": False, "error": "ਸਹੀ Gmail ਭਰੋ"})
        ok_pw, pw_err = validate_password(password)
        if not ok_pw:
            return jsonify({"ok": False, "error": pw_err})

        if find_user_by_mobile(mobile):
            return jsonify({"ok": False, "error": "ਇਹ ਮੋਬਾਈਲ ਨੰਬਰ ਪਹਿਲਾਂ ਰਜਿਸਟਰਡ ਹੈ"})
        if find_user_by_email(gmail):
            return jsonify({"ok": False, "error": "ਇਹ Gmail ਪਹਿਲਾਂ ਰਜਿਸਟਰਡ ਹੈ"})

        uid, otp = create_user({
            "name": name, "father_name": father_name, "mobile": mobile,
            "gmail": gmail, "address": address, "password": password
        })
        try:
            send_otp_email(gmail, otp, purpose="verify")
        except Exception as e:
            return jsonify({"ok": False, "error": f"OTP email failed: {e}"})
        return jsonify({"ok": True, "need_verify": True, "email": gmail})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/login", methods=["POST"])
def api_login():
    try:
        d = request.get_json(force=True) or {}
        identifier = str(d.get("identifier", "")).strip()
        password = str(d.get("password", ""))

        user = find_user_by_mobile(identifier) or find_user_by_email(identifier)
        if not user:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})
        if str(user.get("password_hash", "")) != hash_password(password):
            return jsonify({"ok": False, "error": "ਪਾਸਵਰਡ ਗਲਤ ਹੈ"})
        if int(user.get("verified", 0) or 0) != 1:
            return jsonify({"ok": False, "need_verify": True, "email": user.get("gmail", "")})

        session.permanent = True
        session["user_id"] = str(user.get("user_id", ""))
        return jsonify({"ok": True})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})

@app.route("/api/me")
def api_me():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False})
    user = find_user_by_id(uid)
    if not user:
        return jsonify({"ok": False})
    pin_hash = str(user.get("pin_hash", "") or "").strip()
    return jsonify({
        "ok": True,
        "user": {
            "user_id": user.get("user_id", ""),
            "name": user.get("name", ""),
            "mobile": user.get("mobile", ""),
            "gmail": user.get("gmail", ""),
            "wallet": float(user.get("wallet", 0) or 0),
            "has_pin": bool(pin_hash)
        }
    })

@app.route("/api/verify-email", methods=["POST"])
def api_verify_email():
    try:
        d = request.get_json(force=True) or {}
        email = str(d.get("email", "")).strip().lower()
        otp = str(d.get("otp", "")).strip()
        user = find_user_by_email(email)
        if not user:
            return jsonify({"ok": False, "error": "ਈਮੇਲ ਨਹੀਂ ਮਿਲੀ"})
        if str(user.get("otp_hash", "")) != hashlib.sha256(otp.encode()).hexdigest():
            return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"})
        expiry = str(user.get("otp_expiry", ""))
        if expiry:
            try:
                exp_dt = datetime.strptime(expiry, "%Y-%m-%d %H:%M:%S")
                if datetime.now() > exp_dt:
                    return jsonify({"ok": False, "error": "OTP ਦੀ ਮਿਆਦ ਖਤਮ ਹੋ ਗਈ"})
            except Exception:
                pass
        mark_verified(user["_row"])
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/resend-verify", methods=["POST"])
def api_resend_verify():
    try:
        d = request.get_json(force=True) or {}
        email = str(d.get("email", "")).strip().lower()
        user = find_user_by_email(email)
        if not user:
            return jsonify({"ok": False, "error": "ਈਮੇਲ ਨਹੀਂ ਮਿਲੀ"})
        otp = str(random.randint(100000, 999999))
        otp_hash = hashlib.sha256(otp.encode()).hexdigest()
        expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        sh = get_gsheet()
        sh.update_cell(user["_row"], 12, otp_hash)
        sh.update_cell(user["_row"], 13, expiry)
        invalidate_cache()
        send_otp_email(email, otp, purpose="verify")
        return jsonify({"ok": True, "message": "OTP ਦੁਬਾਰਾ ਭੇਜ ਦਿੱਤਾ ਗਿਆ"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/forgot-password", methods=["POST"])
def api_forgot_password():
    try:
        d = request.get_json(force=True) or {}
        email = str(d.get("email", "")).strip().lower()
        user = find_user_by_email(email)
        if not user:
            return jsonify({"ok": False, "error": "ਈਮੇਲ ਨਹੀਂ ਮਿਲੀ"})
        otp = str(random.randint(100000, 999999))
        otp_hash = hashlib.sha256(otp.encode()).hexdigest()
        expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        sh = get_gsheet()
        sh.update_cell(user["_row"], 12, otp_hash)
        sh.update_cell(user["_row"], 13, expiry)
        invalidate_cache()
        send_otp_email(email, otp, purpose="reset")
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/verify-otp", methods=["POST"])
def api_verify_otp():
    try:
        d = request.get_json(force=True) or {}
        email = str(d.get("email", "")).strip().lower()
        otp = str(d.get("otp", "")).strip()
        user = find_user_by_email(email)
        if not user:
            return jsonify({"ok": False, "error": "ਈਮੇਲ ਨਹੀਂ ਮਿਲੀ"})
        if str(user.get("otp_hash", "")) != hashlib.sha256(otp.encode()).hexdigest():
            return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"})
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/reset-password", methods=["POST"])
def api_reset_password():
    try:
        d = request.get_json(force=True) or {}
        email = str(d.get("email", "")).strip().lower()
        otp = str(d.get("otp", "")).strip()
        password = str(d.get("password", ""))
        ok_pw, pw_err = validate_password(password)
        if not ok_pw:
            return jsonify({"ok": False, "error": pw_err})
        user = find_user_by_email(email)
        if not user:
            return jsonify({"ok": False, "error": "ਈਮੇਲ ਨਹੀਂ ਮਿਲੀ"})
        if str(user.get("otp_hash", "")) != hashlib.sha256(otp.encode()).hexdigest():
            return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"})
        sh = get_gsheet()
        sh.update_cell(user["_row"], 7, hash_password(password))
        sh.update_cell(user["_row"], 12, "")
        sh.update_cell(user["_row"], 13, "")
        invalidate_cache()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/setup-pin", methods=["POST"])
def api_setup_pin():
    try:
        uid = session.get("user_id")
        if not uid:
            return jsonify({"ok": False, "error": "ਲੌਗਇਨ ਕਰੋ"})
        d = request.get_json(force=True) or {}
        pin = str(d.get("pin", "")).strip()
        if not re.fullmatch(r"\d{6}", pin):
            return jsonify({"ok": False, "error": "PIN 6 ਅੰਕਾਂ ਦਾ ਹੋਵੇ"})
        user = find_user_by_id(uid)
        if not user:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})
        sh = get_gsheet()
        sh.update_cell(user["_row"], 15, hashlib.sha256(pin.encode()).hexdigest())
        invalidate_cache()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

# ================= RECHARGE ROUTES =================
@app.route("/api/recharge/create", methods=["POST"])
def api_recharge_create():
    try:
        uid = session.get("user_id")
        if not uid:
            return jsonify({"ok": False, "error": "ਲੌਗਇਨ ਕਰੋ"})
        user = find_user_by_id(uid)
        if not user:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})
        d = request.get_json(force=True) or {}
        amount = float(d.get("amount", 0))
        order, upi_uri = create_recharge_order(user, amount)
        return jsonify({
            "ok": True,
            "order_id": order["order_id"],
            "base_amount": order["base_amount"],
            "payable_amount": f"{order['payable_amount']:.2f}",
            "upi_uri": upi_uri,
            "expires_in": RECHARGE_EXPIRY_SECONDS,
            "has_qr_png": False
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/recharge/status", methods=["GET"])
def api_recharge_status():
    try:
        order_id = str(request.args.get("order_id", "")).strip()
        if not order_id:
            return jsonify({"ok": False, "error": "order_id missing"})
        _cleanup_expired_orders()
        with _recharge_lock:
            o = pending_recharges.get(order_id)
        if not o:
            return jsonify({"ok": False, "error": "Order not found"})

        wallet_val = 0
        uid = session.get("user_id") or o.get("user_id")
        if uid:
            u = find_user_by_id(uid)
            if u:
                wallet_val = float(u.get("wallet", 0) or 0)

        return jsonify({
            "ok": True,
            "status": o["status"],
            "base_amount": o["base_amount"],
            "payable_amount": f"{o['payable_amount']:.2f}",
            "wallet": wallet_val
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

# ================= PREVIEW & UPLOAD =================
def _verify_user_pin(user, pin):
    pin_hash = str(user.get("pin_hash", "") or "").strip()
    if not pin_hash:
        return False
    return pin_hash == hashlib.sha256(str(pin).encode()).hexdigest()

@app.route("/api/preview", methods=["POST"])
def api_preview():
    try:
        uid = session.get("user_id")
        if not uid:
            return jsonify({"ok": False, "error": "ਲੌਗਇਨ ਕਰੋ"})
        user = find_user_by_id(uid)
        if not user:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})
        pin = str(request.form.get("pin", "")).strip()
        if not _verify_user_pin(user, pin):
            return jsonify({"ok": False, "error": "PIN ਗਲਤ ਹੈ"})
        f = request.files.get("pdf_file")
        if not f:
            return jsonify({"ok": False, "error": "PDF ਫਾਈਲ ਨਹੀਂ ਮਿਲੀ"})
        data = f.read()
        pages = count_pages(data)
        total = pages * PRICE_PER_PAGE
        wallet = float(user.get("wallet", 0) or 0)
        if wallet < total:
            return jsonify({"ok": False, "error": f"ਵਾਲਿਟ ਵਿੱਚ ਲੋੜੀਂਦੇ ਪੈਸੇ ਨਹੀਂ (ਲੋੜ: ₹{total}, ਬਾਲੰਸ: ₹{wallet})"})

        proc_bytes, page_count, tx_no, date_tuple = process_pdf(data)
        doc = fitz.open(stream=proc_bytes, filetype="pdf")
        try:
            pix = doc[0].get_pixmap(dpi=110)
            png_bytes = pix.tobytes("png")
        finally:
            doc.close()
        preview_b64 = base64.b64encode(png_bytes).decode("ascii")
        return jsonify({
            "ok": True,
            "preview_b64": preview_b64,
            "pages": page_count,
            "total": total
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})

@app.route("/upload", methods=["POST"])
def upload():
    try:
        uid = session.get("user_id")
        if not uid:
            return jsonify({"ok": False, "error": "ਲੌਗਇਨ ਕਰੋ"})
        user = find_user_by_id(uid)
        if not user:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"})
        pin = str(request.form.get("pin", "")).strip()
        if not _verify_user_pin(user, pin):
            return jsonify({"ok": False, "error": "PIN ਗਲਤ ਹੈ"})

        applicant_name = str(request.form.get("applicant_name", "")).strip()
        applicant_mobile = str(request.form.get("applicant_mobile", "")).strip()
        if not applicant_name or not validate_mobile(applicant_mobile):
            return jsonify({"ok": False, "error": "ਬਿਨੈਕਾਰ ਦਾ ਨਾਮ ਅਤੇ ਸਹੀ ਮੋਬਾਈਲ ਭਰੋ"})

        f = request.files.get("pdf_file")
        if not f:
            return jsonify({"ok": False, "error": "PDF ਫਾਈਲ ਨਹੀਂ ਮਿਲੀ"})
        data = f.read()
        pages = count_pages(data)
        total = pages * PRICE_PER_PAGE
        wallet_before = float(user.get("wallet", 0) or 0)
        if wallet_before < total:
            return jsonify({"ok": False, "error": "ਵਾਲਿਟ ਬਾਲੰਸ ਘੱਟ ਹੈ"})

        proc_bytes, page_count, extracted_tx, date_tuple = process_pdf(data)
        tx_no = extracted_tx or f"LRF26-{random.randint(10000000, 99999999)}"
        receipt_cost = page_count * RECEIPT_PRICE_PER_PAGE
        receipt_bytes = generate_receipt_pdf(
            tx_no, applicant_name, applicant_mobile, f.filename or "Fard.pdf",
            page_count, receipt_cost, date_tuple
        )

        wallet_after = round(wallet_before - total, 2)
        update_wallet(user["_row"], wallet_after)
        log_transaction(user, f.filename or "Fard.pdf", page_count, PRICE_PER_PAGE,
                        total, wallet_before, wallet_after, status="success", pin=pin)

        return jsonify({
            "ok": True,
            "tx_no": tx_no,
            "fard_b64": base64.b64encode(proc_bytes).decode("ascii"),
            "fard_filename": f"Fard_{tx_no}.pdf",
            "receipt_b64": base64.b64encode(receipt_bytes).decode("ascii"),
            "receipt_filename": f"Receipt_{tx_no}.pdf"
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
