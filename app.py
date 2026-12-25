# -*- coding: utf-8 -*-
"""
Fard PDF Portal - Final Backend
- Unique PLRS IDs (PLRS00001)
- Register validation + email OTP verification
- Login (mobile OR email)
- OTP password reset
- Wallet system via Google Sheets
- Transaction logging in separate "Transactions" sheet
- PDF: watermark removal + QR every page + Tick page 1
"""

import io
import os
import re
import json
import uuid
import random
import hashlib
import smtplib
import traceback
from pathlib import Path
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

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
MAX_UPLOAD = 60 * 1024 * 1024

SHEET_ID = os.environ.get("SHEET_ID", "")
CRED_JSON = os.environ.get("GOOGLE_CREDENTIALS", "")
SMTP_USER = os.environ.get("SMTP_USERNAME", "")
SMTP_PASS = os.environ.get("SMTP_PASSWORD", "")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me-in-production")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD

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

# ================= GOOGLE SHEETS =================
def _auth_creds():
    if CRED_JSON:
        return Credentials.from_service_account_info(json.loads(CRED_JSON), scopes=SCOPES)
    return Credentials.from_service_account_file(str(BASE_DIR / "credentials.json"), scopes=SCOPES)

def get_gsheet():
    return gspread.authorize(_auth_creds()).open_by_key(SHEET_ID).sheet1

def get_transactions_sheet():
    return gspread.authorize(_auth_creds()).open_by_key(SHEET_ID).worksheet("Transactions")

def hash_password(pw):
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()

def find_user_by_mobile(sheet, mobile):
    for i, rec in enumerate(sheet.get_all_records(), start=2):
        if str(rec.get("mobile", "")).strip() == str(mobile).strip():
            rec["_row"] = i
            return rec
    return None

def find_user_by_id(sheet, uid):
    for i, rec in enumerate(sheet.get_all_records(), start=2):
        if str(rec.get("user_id", "")) == str(uid):
            rec["_row"] = i
            return rec
    return None

def find_user_by_email(sheet, email):
    for i, rec in enumerate(sheet.get_all_records(), start=2):
        if str(rec.get("gmail", "")).strip().lower() == str(email).strip().lower():
            rec["_row"] = i
            return rec
    return None

def update_wallet(sheet, row, bal):
    sheet.update_cell(row, 8, bal)

def generate_user_id(sheet):
    try:
        records = sheet.get_all_records()
        max_num = 0
        for rec in records:
            uid = str(rec.get("user_id", ""))
            m = re.match(r"PLRS(\d+)", uid)
            if m:
                num = int(m.group(1))
                if num > max_num:
                    max_num = num
        return f"PLRS{max_num + 1:05d}"
    except Exception:
        return f"PLRS{uuid.uuid4().hex[:5].upper()}"

def create_user(sheet, d):
    uid = generate_user_id(sheet)
    otp = str(random.randint(100000, 999999))
    otp_hash = hashlib.sha256(otp.encode()).hexdigest()
    expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

    sheet.append_row([
        uid, d["name"], d["father_name"], d["mobile"], d["gmail"],
        d["address"], hash_password(d["password"]), 0,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "", "", otp_hash, expiry, 0
    ])
    return uid, otp

def mark_verified(sheet, row):
    sheet.update_cell(row, 14, 1)
    sheet.update_cell(row, 12, "")
    sheet.update_cell(row, 13, "")

def log_transaction(user, filename, pages, price_per_page, total_cost, wallet_before, wallet_after, status="success"):
    try:
        tx_sheet = get_transactions_sheet()
        tx_id = str(uuid.uuid4())[:10]
        tx_sheet.append_row([
            tx_id,
            user.get("user_id", ""),
            user.get("name", ""),
            user.get("mobile", ""),
            user.get("gmail", ""),
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            filename,
            pages,
            price_per_page,
            total_cost,
            wallet_before,
            wallet_after,
            status
        ])
        return tx_id
    except Exception:
        traceback.print_exc()
        return None

# ================= WATERMARK REMOVAL =================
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

# ================= QR/TICK =================
def extract_reference():
    if not FARD_PATH.is_file():
        raise RuntimeError("Fard.pdf missing on server")
    ref_doc = fitz.open(str(FARD_PATH))
    try:
        page = ref_doc[0]
        ref_w, ref_h = page.rect.width, page.rect.height
        qr_bytes = tick_bytes = None
        qr_bbox = tick_bbox = None
        for info in page.get_image_info(xrefs=True):
            xr = info.get("xref", 0)
            if xr == QR_XREF and qr_bytes is None:
                qr_bytes = ref_doc.extract_image(xr)["image"]
                qr_bbox = fitz.Rect(info["bbox"])
            elif xr == TICK_XREF and tick_bytes is None:
                tick_bytes = ref_doc.extract_image(xr)["image"]
                tick_bbox = fitz.Rect(info["bbox"])
    finally:
        ref_doc.close()

    if not qr_bytes or not tick_bytes:
        raise RuntimeError("Reference QR/Tick images not found")
    if qr_bbox is None:
        qr_bbox = fitz.Rect(610, 776, 680, 846)
    if tick_bbox is None:
        tick_bbox = fitz.Rect(809.79, 821.34, 958.80, 856.80)
    return qr_bytes, tick_bytes, qr_bbox, tick_bbox, ref_w, ref_h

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

def compute_placement(page, qr_bbox_ref, tick_bbox_ref, ref_w, ref_h):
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

    tick_rect = fitz.Rect(
        tick_bbox_ref.x0 * sx, tick_bbox_ref.y0 * sy,
        tick_bbox_ref.x1 * sx, tick_bbox_ref.y1 * sy
    )
    tick_rect = fitz.Rect(
        max(3.0, tick_rect.x0), max(3.0, tick_rect.y0),
        min(pw - 3.0, tick_rect.x1), min(ph - 3.0, tick_rect.y1)
    )
    return qr_rect, tick_rect, erase_rect

# ================= PDF PROCESSING =================
def count_pages(data):
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        return doc.page_count
    finally:
        doc.close()

def process_pdf(data):
    qr_bytes, tick_bytes, qr_bbox_ref, tick_bbox_ref, ref_w, ref_h = extract_reference()
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise RuntimeError("Password protected PDF")
        remove_watermark(doc)
        for pno in range(doc.page_count):
            page = doc[pno]
            qr_rect, tick_rect, erase_rect = compute_placement(
                page, qr_bbox_ref, tick_bbox_ref, ref_w, ref_h
            )
            if erase_rect:
                page.draw_rect(erase_rect, color=None, fill=(1, 1, 1), overlay=True)
            page.insert_image(qr_rect, stream=qr_bytes, overlay=True, keep_proportion=True)
            if pno == 0:
                page.insert_image(tick_rect, stream=tick_bytes, overlay=True, keep_proportion=True)
        out = io.BytesIO()
        doc.save(out, garbage=3, deflate=True)
        return out.getvalue()
    finally:
        doc.close()

# ================= OTP EMAIL =================
def send_otp_email(to_email, otp_code, purpose="verify"):
    if not SMTP_USER or not SMTP_PASS:
        raise RuntimeError("SMTP credentials not configured")

    if purpose == "verify":
        subject = "ਈਮੇਲ ਵੈਰੀਫਿਕੇਸ਼ਨ OTP - ਆਨਲਾਈਨ ਸੇਵਾ ਪੋਰਟਲ"
        heading = "ਈਮੇਲ ਵੈਰੀਫਿਕੇਸ਼ਨ ਕੋਡ"
        desc = "ਤੁਹਾਡਾ ਈਮੇਲ ਵੈਰੀਫਿਕੇਸ਼ਨ ਕੋਡ ਹੈ:"
    else:
        subject = "ਪਾਸਵਰਡ ਰੀਸੈਟ OTP - ਆਨਲਾਈਨ ਸੇਵਾ ਪੋਰਟਲ"
        heading = "ਪਾਸਵਰਡ ਰੀਸੈਟ ਕੋਡ"
        desc = "ਤੁਹਾਡਾ ਪਾਸਵਰਡ ਰੀਸੈਟ ਕੋਡ ਹੈ:"

    msg = MIMEMultipart()
    msg["From"] = SMTP_USER
    msg["To"] = to_email
    msg["Subject"] = subject

    body = f"""
    <div style="font-family:Arial,sans-serif;padding:20px;background:#f4f7fb;">
      <div style="max-width:480px;margin:0 auto;background:#fff;border-radius:12px;padding:24px;">
        <h2 style="color:#0b3d91;margin-top:0;">{heading}</h2>
        <p>{desc}</p>
        <div style="font-size:32px;font-weight:bold;color:#1558b0;letter-spacing:8px;
                    background:#eef5fd;padding:18px;border-radius:10px;text-align:center;margin:16px 0;">
          {otp_code}
        </div>
        <p style="color:#555;">ਇਹ ਕੋਡ 10 ਮਿੰਟਾਂ ਲਈ ਵੈਧ ਹੈ। ਕਿਸੇ ਨਾਲ ਸਾਂਝਾ ਨਾ ਕਰੋ।</p>
        <p style="color:#999;font-size:12px;margin-bottom:0;">
          ਜੇ ਤੁਸੀਂ ਇਹ ਬੇਨਤੀ ਨਹੀਂ ਕੀਤੀ, ਤਾਂ ਇਸ ਈਮੇਲ ਨੂੰ ਨਜ਼ਰਅੰਦਾਜ਼ ਕਰੋ।
        </p>
      </div>
    </div>
    """
    msg.attach(MIMEText(body, "html"))

    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASS)
        server.send_message(msg)

# ================= ROUTES =================
@app.route("/")
def home():
    return render_template("index.html")

@app.route("/healthz")
def healthz():
    return {"ok": True, "fard_ready": FARD_PATH.is_file()}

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

        sh = get_gsheet()
        if find_user_by_mobile(sh, mobile):
            return jsonify({"ok": False, "error": "ਇਹ ਮੋਬਾਈਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"}), 400
        if find_user_by_email(sh, gmail):
            return jsonify({"ok": False, "error": "ਇਹ ਈਮੇਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"}), 400

        uid, otp = create_user(sh, {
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
        sh = get_gsheet()
        rec = find_user_by_email(sh, email)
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
        mark_verified(sh, rec["_row"])
        session["user_id"] = rec["user_id"]
        return jsonify({
            "ok": True, "message": "ਈਮੇਲ ਵੈਰੀਫਾਈ ਹੋ ਗਈ",
            "user": {
                "user_id": rec["user_id"], "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0)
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
        sh = get_gsheet()
        rec = find_user_by_email(sh, email)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404
        if int(rec.get("is_verified", 0) or 0) == 1:
            return jsonify({"ok": False, "error": "ਈਮੇਲ ਪਹਿਲਾਂ ਹੀ ਵੈਰੀਫਾਈ ਹੈ"}), 400
        otp = str(random.randint(100000, 999999))
        otp_hash = hashlib.sha256(otp.encode()).hexdigest()
        expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        sh.update_cell(rec["_row"], 12, otp_hash)
        sh.update_cell(rec["_row"], 13, expiry)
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
        sh = get_gsheet()
        rec = find_user_by_mobile(sh, identifier)
        if not rec and "@" in identifier:
            rec = find_user_by_email(sh, identifier)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 401
        if rec.get("password_hash") != hash_password(password):
            return jsonify({"ok": False, "error": "ਪਾਸਵਰਡ ਗਲਤ"}), 401
        if int(rec.get("is_verified", 0) or 0) != 1:
            return jsonify({
                "ok": False, "error": "ਈਮੇਲ ਵੈਰੀਫਾਈ ਨਹੀਂ ਹੈ",
                "need_verify": True, "email": rec.get("gmail", "")
            }), 403
        session["user_id"] = rec["user_id"]
        return jsonify({
            "ok": True,
            "user": {
                "user_id": rec["user_id"], "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0)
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
        sh = get_gsheet()
        rec = find_user_by_id(sh, uid)
        if not rec:
            return jsonify({"ok": False, "error": "user not found"}), 404
        return jsonify({
            "ok": True,
            "user": {
                "user_id": rec["user_id"], "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0)
            }
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/logout", methods=["POST"])
def logout():
    session.pop("user_id", None)
    return jsonify({"ok": True})

@app.route("/api/forgot-password", methods=["POST"])
def forgot_password():
    email = (request.json or {}).get("email", "").strip().lower()
    if not email:
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਭਰੋ"}), 400
    try:
        sh = get_gsheet()
        rec = find_user_by_email(sh, email)
        if not rec:
            return jsonify({"ok": False, "error": "ਇਹ ਈਮੇਲ ਰਜਿਸਟਰ ਨਹੀਂ ਹੈ"}), 404
        otp = str(random.randint(100000, 999999))
        otp_hash = hashlib.sha256(otp.encode()).hexdigest()
        expiry = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        sh.update_cell(rec["_row"], 10, otp_hash)
        sh.update_cell(rec["_row"], 11, expiry)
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
        sh = get_gsheet()
        rec = find_user_by_email(sh, email)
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
        sh = get_gsheet()
        rec = find_user_by_email(sh, email)
        if not rec:
            return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404
        stored_hash = rec.get("reset_code", "")
        expiry_str = rec.get("reset_expiry", "")
        if hashlib.sha256(otp.encode()).hexdigest() != stored_hash:
            return jsonify({"ok": False, "error": "OTP ਗਲਤ ਹੈ"}), 400
        expiry = datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
        if datetime.now() > expiry:
            return jsonify({"ok": False, "error": "OTP ਦੀ ਮਿਆਦ ਖਤਮ"}), 400
        sh.update_cell(rec["_row"], 7, hash_password(new_pw))
        sh.update_cell(rec["_row"], 10, "")
        sh.update_cell(rec["_row"], 11, "")
        return jsonify({"ok": True, "message": "ਪਾਸਵਰਡ ਬਦਲ ਗਿਆ ਹੈ"})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500

# ================= PDF =================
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

    try:
        sh = get_gsheet()
        rec = find_user_by_id(sh, uid)
        if not rec:
            return jsonify({"ok": False, "error": "User not found"}), 404

        pages = count_pages(data)
        total = pages * PRICE_PER_PAGE
        wallet = float(rec.get("wallet", 0) or 0)

        if wallet < total:
            log_transaction(rec, filename, pages, PRICE_PER_PAGE, total, wallet, wallet, status="insufficient_balance")
            return jsonify({
                "ok": False,
                "error": f"ਵਾਲਿਟ ਵਿੱਚ ਕਾਫ਼ੀ ਪੈਸੇ ਨਹੀਂ ਹਨ। ਲੋੜ: ₹{total}, ਮੌਜੂਦ: ₹{wallet}। ਕਿਰਪਾ ਕਰਕੇ ਰੀਚਾਰਜ ਕਰੋ।",
                "need_recharge": True,
                "wallet": wallet,
                "required": total
            }), 402

        new_bal = round(wallet - total, 2)
        update_wallet(sh, rec["_row"], new_bal)

        try:
            result = process_pdf(data)
        except Exception as proc_err:
            update_wallet(sh, rec["_row"], wallet)
            log_transaction(rec, filename, pages, PRICE_PER_PAGE, total, wallet, wallet, status="processing_failed")
            raise proc_err

        tx_id = log_transaction(rec, filename, pages, PRICE_PER_PAGE, total, wallet, new_bal, status="success")

        base = re.sub(r"\.pdf$", "", filename, flags=re.I)
        resp = send_file(
            io.BytesIO(result),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{base}_ready.pdf"
        )
        resp.headers["X-Pages"] = str(pages)
        resp.headers["X-Cost"] = str(total)
        resp.headers["X-New-Balance"] = str(new_bal)
        resp.headers["X-Tx-Id"] = tx_id or ""
        return resp

    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"Processing failed: {e}"}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=True)
