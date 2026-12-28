# -*- coding: utf-8 -*-
"""
Fard PDF Portal - Final Backend
- Extract tx no (LRF26-xxxx), name Fard_<TX>.pdf
- Bake Fard.pdf, paste signature block, sync date (whiteout + redraw)
- Generate matching Receipt_<TX>.pdf
- Preview endpoint + applicant form flow
- Watermark removal, QR every page, reject unverified fard
- Render keep-alive, Telegram bot, PIN, OTP, PLRS IDs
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

QR_XREF = 50
TICK_XREF = 45
WM_RAW = b"(Not For Legal Purpose)Tj"
WM_EMPTY = b"()Tj"
ERASE_PAD = 1.5

PRICE_PER_PAGE = 10
RECEIPT_FEES = "25.00"
MAX_UPLOAD = 60 * 1024 * 1024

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
app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "None"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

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
    expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

    get_gsheet().append_row([
        uid, d["name"], d["father_name"], d["mobile"], d["gmail"],
        d["address"], hash_password(d["password"]), 0,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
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

# ================= UNVERIFIED FARD CHECK =================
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

# ================= WATERMARK =================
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

# ================= DATE & TX EXTRACTION =================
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

# ================= QR/SIGNATURE EXTRACTION =================
def extract_reference():
    if not FARD_PATH.is_file():
        raise RuntimeError("Fard.pdf missing on server")
    ref_doc = fitz.open(str(FARD_PATH))
    try:
        try:
            ref_doc.bake()
        except Exception:
            pass
        try:
            ref_doc.reload_page(ref_doc[0])
        except Exception:
            pass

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
                    r = fitz.Rect(s["bbox"])
                    if "Signature valid" in t:
                        sig_valid_rect = r if sig_valid_rect is None else (sig_valid_rect | r)
                    near_tick = tick_bbox is not None and r.intersects(tick_bbox + (-150, -80, 150, 80))
                    if any(k.lower() in t.lower() for k in kw) or near_tick:
                        if r.y0 > ref_h * 0.4:
                            if sig_valid_rect is not None and r.y0 < sig_valid_rect.y0 - 10:
                                continue
                            sig_rect = r if sig_rect is None else (sig_rect | r)

        date_rect = None
        date_baseline = None
        date_fs = None
        raw = page.get_text("rawdict")
        for b in raw.get("blocks", []):
            for l in b.get("lines", []):
                chars = []
                for s in l.get("spans", []):
                    fs0 = s.get("size", 7)
                    for ch in s.get("chars", []):
                        chars.append((ch["c"], fitz.Rect(ch["bbox"]), ch["origin"], fs0))
                if not chars:
                    continue
                ls = "".join(c[0] for c in chars)
                m = re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", ls)
                if m and chars[m.start()][1].y0 > ref_h * 0.45:
                    matched = chars[m.start():m.end()]
                    rect = fitz.Rect(matched[0][1])
                    for c in matched[1:]:
                        rect |= c[1]
                    date_rect = rect
                    date_baseline = matched[0][2][1]
                    date_fs = max(4.0, matched[0][3])
                    sig_rect = rect if sig_rect is None else (sig_rect | rect)
                    break
            if date_rect:
                break

        if date_rect is None:
            try:
                for annot in page.annots():
                    content = annot.info.get("content", "") or ""
                    r = fitz.Rect(annot.rect)
                    if r.y0 > ref_h * 0.45:
                        near_tick = tick_bbox is not None and r.intersects(tick_bbox + (-150, -80, 150, 80))
                        if near_tick or any(k.lower() in content.lower() for k in kw):
                            sig_rect = r if sig_rect is None else (sig_rect | r)
                            if content:
                                lines = content.splitlines()
                                N = max(len(lines), 1)
                                has_sv = any("Signature valid" in ln for ln in lines)
                                first_h = r.height * 0.28 if (has_sv and N > 1) else r.height / N
                                rest_h = (r.height - first_h) / max(N - 1, 1)
                                for i, ln in enumerate(lines):
                                    mm = re.search(r"\d{4}\.\d{1,2}\.\d{1,2}", ln)
                                    if not mm:
                                        continue
                                    if i == 0:
                                        ly0 = r.y0
                                        lh = first_h
                                    else:
                                        ly0 = r.y0 + first_h + (i - 1) * rest_h
                                        lh = rest_h
                                    ly1 = ly0 + lh
                                    fs = max(4.0, lh * 0.65)
                                    prefix = ln[:mm.start()]
                                    pw = fitz.get_text_length(prefix, fontname="helv", fontsize=fs)
                                    dw = fitz.get_text_length(mm.group(0), fontname="helv", fontsize=fs)
                                    x0 = r.x0 + 2 + pw
                                    date_rect = fitz.Rect(x0, ly0 + lh * 0.12, x0 + dw, ly1 - lh * 0.12)
                                    date_baseline = ly1 - lh * 0.22
                                    date_fs = fs
                                    break
            except Exception:
                pass

        upper_date = extract_upper_date_from_text(page.get_text())

        limit_y = sig_valid_rect.y0 if sig_valid_rect is not None else (sig_rect.y0 if sig_rect else None)
        this_fard_bottom = find_this_fard_bottom(page, ref_h, limit_y=limit_y)
    finally:
        ref_doc.close()

    if not qr_bytes:
        raise RuntimeError("QR image not found")
    if qr_bbox is None:
        qr_bbox = fitz.Rect(610, 776, 680, 846)
    if sig_rect is None:
        sig_rect = fitz.Rect(600, 760, 960, 860)

    x0 = max(0.0, sig_rect.x0 - 15.0)
    x1 = min(ref_w, sig_rect.x1 + 25.0)
    y1 = min(ref_h, sig_rect.y1 + 15.0)

    desired_y0 = sig_rect.y0 - 8.0
    if sig_valid_rect is not None:
        desired_y0 = min(desired_y0, sig_valid_rect.y0 - 8.0)
    min_y0 = (this_fard_bottom + 2.5) if this_fard_bottom is not None else 0.0
    y0 = max(0.0, desired_y0, min_y0)
    if y0 >= y1 - 2.0:
        y0 = max(0.0, sig_rect.y0 - 2.0)

    sig_rect = fitz.Rect(x0, y0, x1, y1)

    return (qr_bytes, qr_bbox, ref_w, ref_h, upper_date, sig_rect,
            date_rect, date_baseline, date_fs)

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

# ================= FALLBACK DATE REDRAW =================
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

    erase = d_out + (-0.8, -0.8, 0.8, 0.8)
    page.draw_rect(erase, color=None, fill=(1, 1, 1), overlay=True)

    page.insert_text(
        fitz.Point(d_out.x0 + 0.3, out_base_y),
        new_date_str,
        fontsize=out_fs,
        fontname="helv",
        color=(0, 0, 0),
        overlay=True
    )

# ================= RECEIPT GENERATOR =================
def generate_receipt_pdf(tx_no, applicant_name, mobile, dt_str, fees=RECEIPT_FEES):
    req_id = str(random.randint(1000000, 9999999))
    bank_txn = str(random.randint(100000000000, 999999999999))
    rcpt_no = str(random.randint(1000000, 9999999))
    mobile_display = f"91{mobile}" if len(str(mobile)) == 10 else str(mobile)

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    # Logo / Emblem placeholder (blue circle)
    cx, cy, r = 68, 68, 34
    page.draw_circle(fitz.Point(cx, cy), r, color=(0.05, 0.25, 0.55), width=2.5)
    page.draw_circle(fitz.Point(cx, cy), r - 6, color=(0.05, 0.25, 0.55), width=1.0)
    page.insert_textbox(
        fitz.Rect(cx - 28, cy - 10, cx + 28, cy + 14),
        "GOVT OF\nPUNJAB",
        fontsize=6.5, fontname="helv", color=(0.05, 0.25, 0.55), align=1
    )

    # Header text
    page.insert_textbox(
        fitz.Rect(170, 40, 560, 75),
        "Department of Revenue, Rehabilitation & Disaster Management\nGovt. Of Punjab",
        fontsize=11, fontname="tiro", color=(0, 0, 0), align=1
    )
    page.insert_textbox(
        fitz.Rect(40, 98, 555, 118),
        "Receipt",
        fontsize=12, fontname="tibo", color=(0, 0, 0), align=1
    )

    x0, x1 = 40, 555
    label_fs = 9.5
    val_fs = 9.5

    def draw_row(y, h, grey, c1_lbl, c1_val, c2_lbl, c2_val):
        rect = fitz.Rect(x0, y, x1, y + h)
        if grey:
            page.draw_rect(rect, color=None, fill=(0.94, 0.94, 0.94))
        page.draw_rect(rect, color=(0.82, 0.82, 0.82), width=0.5)
        baseline = y + h - 7
        if c1_lbl:
            page.insert_text(fitz.Point(48, baseline), c1_lbl, fontsize=label_fs, fontname="tiro")
        if c1_val:
            page.insert_text(fitz.Point(145, baseline), str(c1_val), fontsize=val_fs, fontname="tiro")
        if c2_lbl:
            page.insert_text(fitz.Point(295, baseline), c2_lbl, fontsize=label_fs, fontname="tiro")
        if c2_val:
            page.insert_text(fitz.Point(415, baseline), str(c2_val), fontsize=val_fs, fontname="tiro")

    y = 130
    rh = 24
    draw_row(y, rh, True, "Request ID:", req_id, "Bank Transaction ID:", bank_txn)
    y += rh
    draw_row(y, rh, False, "Receipt Number:", rcpt_no, "Receipt Date:", dt_str)
    y += rh
    draw_row(y, rh, True, "", "", "Fard Transaction No:", tx_no)
    y += rh

    # Applicant Detail header
    rect = fitz.Rect(x0, y, x1, y + rh)
    page.draw_rect(rect, color=(0.82, 0.82, 0.82), width=0.5)
    page.insert_textbox(
        fitz.Rect(x0 + 5, y + 5, x1 - 5, y + rh),
        "Applicant Detail",
        fontsize=10, fontname="tibo", align=1
    )
    y += rh

    draw_row(y, rh, True, "Applicant Name:", applicant_name, "", "")
    y += rh
    draw_row(y, rh, False, "Mobile Number:", mobile_display, "", "")
    y += rh

    # Total Fees row
    rect = fitz.Rect(x0, y, x1, y + rh)
    page.draw_rect(rect, color=None, fill=(0.94, 0.94, 0.94))
    page.draw_rect(rect, color=(0.82, 0.82, 0.82), width=0.5)
    page.insert_text(fitz.Point(48, y + rh - 7), "Total Fees", fontsize=label_fs, fontname="tibo")
    page.insert_text(fitz.Point(495, y + rh - 7), str(fees), fontsize=val_fs, fontname="tibo")
    y += rh

    # Footer note
    page.insert_textbox(
        fitz.Rect(x0, y + 14, x1, y + 34),
        "Please note: This is an electronically generated receipt and does not require any signatures.",
        fontsize=9, fontname="tibo", color=(0, 0, 0)
    )
    page.insert_textbox(
        fitz.Rect(x0, y + 40, x1, y + 70),
        "You can verify the authenticity of Fard and latest version at\nhttps://jamabandi.punjab.gov.in/VerifyFard.aspx",
        fontsize=9, fontname="tiro", color=(0.0, 0.0, 0.75)
    )

    out = io.BytesIO()
    doc.save(out, garbage=3, deflate=True)
    doc.close()
    return out.getvalue()

# ================= MAIN PROCESS =================
def process_pdf(data):
    (qr_bytes, qr_bbox_ref, ref_w, ref_h, upper_date_ref, sig_rect,
     date_rect, date_baseline, date_fs) = extract_reference()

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

        ref_doc = fitz.open(str(FARD_PATH))
        try:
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

                qr_rect, erase_rect = compute_qr_placement(page, qr_bbox_ref, ref_w, ref_h)
                if erase_rect:
                    page.draw_rect(erase_rect, color=None, fill=(1, 1, 1), overlay=True)
                page.insert_image(qr_rect, stream=qr_bytes, overlay=True, keep_proportion=True)

                if pno == 0:
                    target_sig = fitz.Rect(
                        sig_rect.x0 * sx, sig_rect.y0 * sy,
                        sig_rect.x1 * sx, sig_rect.y1 * sy
                    ) & page.rect

                    if target_sig.width > 1 and target_sig.height > 1:
                        page.draw_rect(target_sig, color=None, fill=(1, 1, 1), overlay=True)
                        page.show_pdf_page(
                            target_sig, ref_doc2, 0,
                            clip=sig_rect,
                            overlay=True
                        )
                        if date_tuple:
                            write_date_fallback_on_output(
                                page, target_sig, sig_rect,
                                date_rect, date_baseline, date_fs,
                                date_tuple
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

# ================= TELEGRAM =================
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

@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    data = request.json or {}
    msg = data.get("message") or data.get("edited_message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return "ok", 200

    if TELEGRAM_ADMIN_CHAT_ID and str(chat_id) != str(TELEGRAM_ADMIN_CHAT_ID):
        return "ok", 200

    if text == "/id":
        tg_send(chat_id, f"Chat ID: <code>{chat_id}</code>")
        return "ok", 200

    if text == "/start":
        tg_send(chat_id,
            "Fard Portal Admin Bot\n\n"
            "Tareeqa:\n"
            "1) Mobile number bhejo (10 digits)\n"
            "2) Bot user details dikhayega\n"
            "3) Amount bhejo (jaise 1000)\n"
            "4) Admin PIN bhejo\n\n"
            "History:\n"
            "/history &lt;mobile&gt; — aaj di history\n"
            "/history &lt;mobile&gt; &lt;dd-mm-yyyy&gt; — kisi din di history\n\n"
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
                "Example: /history 9876543210\n"
                "Example: /history 9876543210 25-12-2026"
            )
            return "ok", 200

        mobile = parts[1]
        target_date = datetime.now().date()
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
            status_icon = "✅" if status == "success" else "❌"
            status_pa = "ਸਫਲ" if status == "success" else status
            total_spent += cost if status == "success" else 0

            lines.append(
                f"\n📄 <b>{fname}</b>\n"
                f"   🕐 {dt.strftime('%H:%M')}\n"
                f"   📑 {pages} ਪੇਜ | ₹{cost} ਕੱਟੇ\n"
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

@app.route("/healthz")
def healthz():
    return {
        "ok": True,
        "fard_ready": FARD_PATH.is_file(),
        "apps_script": bool(APPS_SCRIPT_URL),
        "telegram": bool(TELEGRAM_BOT_TOKEN)
    }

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

        if not name: return jsonify({"ok": False, "error": "ਨਾਮ ਭਰੋ"}), 400
        if not father: return jsonify({"ok": False, "error": "ਪਿਤਾ ਦਾ ਨਾਮ ਭਰੋ"}), 400
        if not mobile: return jsonify({"ok": False, "error": "ਮੋਬਾਈਲ ਨੰਬਰ ਭਰੋ"}), 400
        if not gmail: return jsonify({"ok": False, "error": "Gmail ਭਰੋ"}), 400
        if not address: return jsonify({"ok": False, "error": "ਪਤਾ ਭਰੋ"}), 400
        if not password: return jsonify({"ok": False, "error": "ਪਾਸਵਰਡ ਭਰੋ"}), 400
        if not validate_mobile(mobile):
            return jsonify({"ok": False, "error": "ਮੋਬਾਈਲ ਨੰਬਰ 10 ਅੰਕਾਂ ਦਾ ਹੋਵੇ (6-9 ਨਾਲ ਸ਼ੁਰੂ)"}), 400
        if not validate_gmail(gmail):
            return jsonify({"ok": False, "error": "ਸਹੀ Gmail ਪਤਾ ਭਰੋ (ਜਿਵੇਂ name@gmail.com)"}), 400
        ok, msg = validate_password(password)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 400
        if find_user_by_mobile(mobile):
            return jsonify({"ok": False, "error": "ਇਹ ਮੋਬਾਈਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"}), 400
        if find_user_by_email(gmail):
            return jsonify({"ok": False, "error": "ਇਹ ਈਮੇਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"}), 400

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
        if datetime.now() > expiry:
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
        expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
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
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "login required"}), 401
    d = request.json or {}
    pin = str(d.get("pin", "")).strip()
    old_pin = str(d.get("old_pin", "")).strip()

    if not re.fullmatch(r"\d{6}", pin):
        return jsonify({"ok": False, "error": "PIN 6 ਅੰਕਾਂ ਦਾ ਹੋਵੇ"}), 400

    try:
        rec = find_user_by_id(uid)
        if not rec:
            return jsonify({"ok": False, "error": "user not found"}), 404

        stored_pin = rec.get("payment_pin", "")
        if stored_pin:
            if not re.fullmatch(r"\d{6}", old_pin):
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
        expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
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
        if datetime.now() > expiry:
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
    new_pw = (d.get("password") or "").strip()
    if not email or not otp or not new_pw:
        return jsonify({"ok": False, "error": "ਸਭ ਖਾਨੇ ਭਰੋ"}), 400
    ok, msg = validate_password(new_pw)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    try:
        rec = find_user_by_email(email)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404
        stored_hash = rec.get("reset_code", "")
        expiry_str = rec.get("reset_expiry", "")
        if hashlib.sha256(otp.encode()).hexdigest() != stored_hash:
            return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"}), 400
        expiry = datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
        if datetime.now() > expiry:
            return jsonify({"ok": False, "error": "OTP ਦੀ ਮਿਆਦ ਖਤਮ"}), 400
        sh = get_gsheet()
        sh.update_cell(rec["_row"], 7, hash_password(new_pw))
        sh.update_cell(rec["_row"], 10, "")
        sh.update_cell(rec["_row"], 11, "")
        invalidate_cache()
        return jsonify({"ok": True, "message": "ਪਾਸਵਰਡ ਬਦਲ ਗਿਆ ਹੈ"})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/count-pages", methods=["POST"])
def api_count_pages():
    if not session.get("user_id"):
        return jsonify({"ok": False, "error": "login required"}), 401
    f = request.files.get("pdf_file")
    if not f:
        return jsonify({"ok": False, "error": "no file"}), 400
    data = f.read()
    if not data.startswith(b"%PDF"):
        return jsonify({"ok": False, "error": "invalid pdf"}), 400
    try:
        pages = count_pages(data)
        return jsonify({
            "ok": True, "pages": pages,
            "price_per_page": PRICE_PER_PAGE,
            "total": pages * PRICE_PER_PAGE
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/preview", methods=["POST"])
def api_preview():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "login required"}), 401

    f = request.files.get("pdf_file")
    if not f:
        return jsonify({"ok": False, "error": "No file"}), 400

    data = f.read()
    if not data.startswith(b"%PDF"):
        return jsonify({"ok": False, "error": "Invalid PDF"}), 400
    if len(data) > MAX_UPLOAD:
        return jsonify({"ok": False, "error": "Too large"}), 413

    entered_pin = request.form.get("pin", "").strip()

    try:
        rec = find_user_by_id(uid)
        if not rec:
            return jsonify({"ok": False, "error": "User not found"}), 404

        stored_pin = rec.get("payment_pin", "")
        if not stored_pin:
            return jsonify({"ok": False, "error": "ਪਹਿਲਾਂ ਆਪਣਾ 6-ਅੰਕਾਂ ਦਾ PIN ਸੈੱਟ ਕਰੋ", "need_setup": True}), 400
        if not entered_pin:
            return jsonify({"ok": False, "error": "PIN ਭਰੋ", "need_pin": True}), 400
        if stored_pin != hash_password(entered_pin):
            return jsonify({"ok": False, "error": "PIN ਗਲਤ ਹੈ"}), 400

        pages = count_pages(data)
        total = pages * PRICE_PER_PAGE
        wallet = float(rec.get("wallet", 0) or 0)

        if wallet < total:
            return jsonify({
                "ok": False,
                "error": f"ਵਾਲਿਟ ਵਿੱਚ ਕਾਫ਼ੀ ਪੈਸੇ ਨਹੀਂ ਹਨ। ਲੋੜ: ₹{total}, ਮੌਜੂਦ: ₹{wallet}। ਕਿਰਪਾ ਕਰਕੇ ਰੀਚਾਰਜ ਕਰੋ।",
                "need_recharge": True, "wallet": wallet, "required": total
            }), 402

        # Check unverified fard early
        tmp_doc = fitz.open(stream=data, filetype="pdf")
        try:
            if is_unverified_fard(tmp_doc):
                return jsonify({
                    "ok": False,
                    "error": "ਇਹ ਗੈਰ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਹੈ (QR ਕੋਡ ਨਹੀਂ ਮਿਲਿਆ)। ਕਿਰਪਾ ਕਰਕੇ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਅੱਪਲੋਡ ਕਰੋ।"
                }), 400
        finally:
            tmp_doc.close()

        preview_b64 = generate_preview_b64(data)
        return jsonify({
            "ok": True,
            "pages": pages,
            "total": total,
            "wallet": wallet,
            "preview_b64": preview_b64
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/upload", methods=["POST"])
def upload():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "login required"}), 401

    f = request.files.get("pdf_file")
    if not f:
        return jsonify({"ok": False, "error": "No file"}), 400

    data = f.read()
    if not data.startswith(b"%PDF"):
        return jsonify({"ok": False, "error": "Invalid PDF"}), 400
    if len(data) > MAX_UPLOAD:
        return jsonify({"ok": False, "error": "Too large"}), 413

    filename = f.filename or "document.pdf"
    entered_pin = request.form.get("pin", "").strip()
    applicant_name = request.form.get("applicant_name", "").strip()
    applicant_mobile = request.form.get("applicant_mobile", "").strip()

    if not applicant_name:
        return jsonify({"ok": False, "error": "ਬਿਨੈਕਾਰ ਦਾ ਨਾਮ ਭਰੋ"}), 400
    if not validate_mobile(applicant_mobile):
        return jsonify({"ok": False, "error": "ਬਿਨੈਕਾਰ ਦਾ 10 ਅੰਕਾਂ ਦਾ ਮੋਬਾਈਲ ਨੰਬਰ ਭਰੋ"}), 400

    try:
        rec = find_user_by_id(uid)
        if not rec:
            return jsonify({"ok": False, "error": "User not found"}), 404

        stored_pin = rec.get("payment_pin", "")
        if not stored_pin:
            return jsonify({"ok": False, "error": "ਪਹਿਲਾਂ ਆਪਣਾ 6-ਅੰਕਾਂ ਦਾ PIN ਸੈੱਟ ਕਰੋ", "need_setup": True}), 400
        if not entered_pin:
            return jsonify({"ok": False, "error": "PIN ਭਰੋ", "need_pin": True}), 400
        if stored_pin != hash_password(entered_pin):
            return jsonify({"ok": False, "error": "PIN ਗਲਤ ਹੈ"}), 400

        pages = count_pages(data)
        total = pages * PRICE_PER_PAGE
        wallet = float(rec.get("wallet", 0) or 0)

        if wallet < total:
            log_transaction(rec, filename, pages, PRICE_PER_PAGE, total,
                            wallet, wallet, status="insufficient_balance")
            return jsonify({
                "ok": False,
                "error": f"ਵਾਲਿਟ ਵਿੱਚ ਕਾਫ਼ੀ ਪੈਸੇ ਨਹੀਂ ਹਨ। ਲੋੜ: ₹{total}, ਮੌਜੂਦ: ₹{wallet}। ਕਿਰਪਾ ਕਰਕੇ ਰੀਚਾਰਜ ਕਰੋ।",
                "need_recharge": True, "wallet": wallet, "required": total
            }), 402

        new_bal = round(wallet - total, 2)
        update_wallet(rec["_row"], new_bal)

        try:
            result, tx_no = process_pdf(data)
        except Exception as proc_err:
            update_wallet(rec["_row"], wallet)
            log_transaction(rec, filename, pages, PRICE_PER_PAGE, total,
                            wallet, wallet, status="processing_failed")
            raise proc_err

        if not tx_no:
            tx_no = f"LRF26-{random.randint(10000000, 99999999)}"

        pin = str(random.randint(100000, 999999))
        tx_id = log_transaction(rec, filename, pages, PRICE_PER_PAGE, total,
                                wallet, new_bal, status="success", pin=pin)

        safe_tx = re.sub(r"[^A-Za-z0-9\-_]", "", tx_no)
        fard_filename = f"Fard_{safe_tx}.pdf"
        receipt_filename = f"Receipt_{safe_tx}.pdf"

        dt_str = datetime.now().strftime("%m/%d/%Y %I:%M:%S %p")
        receipt_bytes = generate_receipt_pdf(
            tx_no, applicant_name, applicant_mobile, dt_str, fees=RECEIPT_FEES
        )

        return jsonify({
            "ok": True,
            "tx_no": tx_no,
            "pages": pages,
            "cost": total,
            "new_balance": new_bal,
            "pin": pin,
            "fard_filename": fard_filename,
            "receipt_filename": receipt_filename,
            "fard_b64": base64.b64encode(result).decode("ascii"),
            "receipt_b64": base64.b64encode(receipt_bytes).decode("ascii")
        })

    except Exception as e:
        traceback.print_exc()
        err_msg = str(e)
        if "ਗੈਰ ਪ੍ਰਮਾਣਿਤ" in err_msg:
            return jsonify({"ok": False, "error": err_msg}), 400
        return jsonify({"ok": False, "error": f"Processing failed: {e}"}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=True)
