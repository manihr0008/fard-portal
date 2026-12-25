# -*- coding: utf-8 -*-
import io, os, re, json, uuid, hashlib, traceback
from pathlib import Path
from datetime import datetime
import gspread
from google.oauth2.service_account import Credentials
from flask import Flask, render_template, request, jsonify, session, send_file

try:
    import pymupdf as fitz
except ImportError:
    import fitz

BASE_DIR = Path(__file__).resolve().parent
FARD_PATH = BASE_DIR / "Fard.pdf"
QR_XREF, TICK_XREF = 50, 45
WM_RAW, WM_EMPTY = b"(Not For Legal Purpose)Tj", b"()Tj"
ERASE_PAD = 1.5
PRICE_PER_PAGE = 10
MAX_UPLOAD = 60 * 1024 * 1024

SHEET_ID = os.environ.get("SHEET_ID", "")
CRED_JSON = os.environ.get("GOOGLE_CREDENTIALS", "")
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD

def get_gsheet():
    if CRED_JSON:
        creds = Credentials.from_service_account_info(json.loads(CRED_JSON), scopes=SCOPES)
    else:
        creds = Credentials.from_service_account_file(str(BASE_DIR / "credentials.json"), scopes=SCOPES)
    return gspread.authorize(creds).open_by_key(SHEET_ID).sheet1

def hash_password(pw): return hashlib.sha256(pw.encode()).hexdigest()

def find_user_by_mobile(sheet, mobile):
    for i, rec in enumerate(sheet.get_all_records(), start=2):
        if str(rec.get("mobile", "")).strip() == str(mobile).strip():
            rec["_row"] = i; return rec
    return None

def find_user_by_id(sheet, uid):
    for i, rec in enumerate(sheet.get_all_records(), start=2):
        if str(rec.get("user_id", "")) == str(uid):
            rec["_row"] = i; return rec
    return None

def update_wallet(sheet, row, bal): sheet.update_cell(row, 8, bal)

def create_user(sheet, d):
    uid = str(uuid.uuid4())[:8]
    sheet.append_row([uid, d["name"], d["father_name"], d["mobile"], d["gmail"],
                      d["address"], hash_password(d["password"]), 0,
                      datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    return uid

def remove_watermark(doc):
    for pno in range(doc.page_count):
        page = doc[pno]
        for xref in page.get_contents():
            try: data = doc.xref_stream(xref)
            except Exception: continue
            if data and WM_RAW in data:
                doc.update_stream(xref, data.replace(WM_RAW, WM_EMPTY))
        try: doc.reload_page(page)
        except Exception: pass

def extract_reference():
    ref_doc = fitz.open(str(FARD_PATH))
    try:
        page = ref_doc[0]; ref_w, ref_h = page.rect.width, page.rect.height
        qr_bytes = tick_bytes = qr_bbox = tick_bbox = None
        for info in page.get_image_info(xrefs=True):
            xr = info.get("xref", 0)
            if xr == QR_XREF and qr_bytes is None:
                qr_bytes = ref_doc.extract_image(xr)["image"]; qr_bbox = fitz.Rect(info["bbox"])
            elif xr == TICK_XREF and tick_bytes is None:
                tick_bytes = ref_doc.extract_image(xr)["image"]; tick_bbox = fitz.Rect(info["bbox"])
    finally: ref_doc.close()
    if not qr_bytes or not tick_bytes: raise RuntimeError("Reference images missing")
    return qr_bytes, tick_bytes, qr_bbox, tick_bbox, ref_w, ref_h

def find_existing_qr(page):
    ph = page.rect.height; best = None
    for info in page.get_image_info(xrefs=True):
        r = fitz.Rect(info["bbox"])
        if r.width <= 10 or r.height <= 10: continue
        if 40 <= r.width <= 110 and 40 <= r.height <= 110:
            if 0.8 <= r.width/max(r.height,1e-6) <= 1.25 and r.y0 > ph*0.65:
                if best is None or r.width*r.height > best.width*best.height: best = r
    return best

def compute_placement(page, qr_ref, tk_ref, ref_w, ref_h):
    pw, ph = page.rect.width, page.rect.height
    sx, sy = pw/ref_w, ph/ref_h
    ex = find_existing_qr(page)
    if ex:
        qr_rect = ex
        erase_rect = fitz.Rect(ex.x0-ERASE_PAD, ex.y0-ERASE_PAD, ex.x1+ERASE_PAD, ex.y1+ERASE_PAD)
    else:
        qr_rect = fitz.Rect(qr_ref.x0*sx, qr_ref.y0*sy, qr_ref.x1*sx, qr_ref.y1*sy); erase_rect = None
    tick_rect = fitz.Rect(tk_ref.x0*sx, tk_ref.y0*sy, tk_ref.x1*sx, tk_ref.y1*sy)
    tick_rect = fitz.Rect(max(3,tick_rect.x0), max(3,tick_rect.y0), min(pw-3,tick_rect.x1), min(ph-3,tick_rect.y1))
    return qr_rect, tick_rect, erase_rect

def count_pages(data):
    d = fitz.open(stream=data, filetype="pdf")
    try: return d.page_count
    finally: d.close()

def process_pdf(data):
    qr_b, tk_b, qr_ref, tk_ref, rw, rh = extract_reference()
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass: raise RuntimeError("Password protected PDF")
        remove_watermark(doc)
        for pno in range(doc.page_count):
            p = doc[pno]
            qr_rect, tk_rect, er = compute_placement(p, qr_ref, tk_ref, rw, rh)
            if er: p.draw_rect(er, color=None, fill=(1,1,1), overlay=True)
            p.insert_image(qr_rect, stream=qr_b, overlay=True, keep_proportion=True)
            if pno == 0: p.insert_image(tk_rect, stream=tk_b, overlay=True, keep_proportion=True)
        out = io.BytesIO(); doc.save(out, garbage=3, deflate=True); return out.getvalue()
    finally: doc.close()

@app.route("/")
def home(): return render_template("index.html")

@app.route("/api/register", methods=["POST"])
def register():
    d = request.json
    try:
        sh = get_gsheet()
        if find_user_by_mobile(sh, d.get("mobile","")):
            return jsonify({"ok":False,"error":"ਇਹ ਮੋਬਾਈਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"}), 400
        uid = create_user(sh, d); session["user_id"] = uid
        return jsonify({"ok":True,"user_id":uid})
    except Exception as e:
        traceback.print_exc(); return jsonify({"ok":False,"error":str(e)}), 500

@app.route("/api/login", methods=["POST"])
def login():
    d = request.json
    try:
        sh = get_gsheet(); rec = find_user_by_mobile(sh, d.get("mobile",""))
        if not rec: return jsonify({"ok":False,"error":"ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 401
        if rec.get("password_hash") != hash_password(d.get("password","")):
            return jsonify({"ok":False,"error":"ਪਾਸਵਰਡ ਗਲਤ"}), 401
        session["user_id"] = rec["user_id"]
        return jsonify({"ok":True,"user":{"user_id":rec["user_id"],"name":rec["name"],"wallet":float(rec.get("wallet",0) or 0)}})
    except Exception as e:
        traceback.print_exc(); return jsonify({"ok":False,"error":str(e)}), 500

@app.route("/api/me")
def me():
    uid = session.get("user_id")
    if not uid: return jsonify({"ok":False,"error":"login required"}), 401
    try:
        sh = get_gsheet(); rec = find_user_by_id(sh, uid)
        if not rec: return jsonify({"ok":False,"error":"user not found"}), 404
        return jsonify({"ok":True,"user":{"user_id":rec["user_id"],"name":rec["name"],"wallet":float(rec.get("wallet",0) or 0)}})
    except Exception as e:
        traceback.print_exc(); return jsonify({"ok":False,"error":str(e)}), 500

@app.route("/api/logout", methods=["POST"])
def logout(): session.pop("user_id", None); return jsonify({"ok":True})

@app.route("/api/count-pages", methods=["POST"])
def api_count_pages():
    if not session.get("user_id"): return jsonify({"ok":False,"error":"login required"}), 401
    f = request.files.get("pdf_file")
    if not f: return jsonify({"ok":False,"error":"no file"}), 400
    data = f.read()
    if not data.startswith(b"%PDF"): return jsonify({"ok":False,"error":"invalid pdf"}), 400
    try:
        pages = count_pages(data)
        return jsonify({"ok":True,"pages":pages,"price_per_page":PRICE_PER_PAGE,"total":pages*PRICE_PER_PAGE})
    except Exception as e: return jsonify({"ok":False,"error":str(e)}), 500

@app.route("/upload", methods=["POST"])
def upload():
    uid = session.get("user_id")
    if not uid: return "login required", 401
    f = request.files.get("pdf_file")
    if not f: return "No file", 400
    data = f.read()
    if not data.startswith(b"%PDF"): return "Invalid PDF", 400
    if len(data) > MAX_UPLOAD: return "Too large", 413
    try:
        sh = get_gsheet(); rec = find_user_by_id(sh, uid)
        if not rec: return "User not found", 404
        pages = count_pages(data); total = pages*PRICE_PER_PAGE
        wallet = float(rec.get("wallet",0) or 0)
        if wallet < total: return f"Insufficient balance. Need ₹{total}, have ₹{wallet}", 402
        new_bal = round(wallet - total, 2)
        update_wallet(sh, rec["_row"], new_bal)
        result = process_pdf(data)
        base = re.sub(r"\.pdf$","",f.filename or "document",flags=re.I)
        resp = send_file(io.BytesIO(result), mimetype="application/pdf", as_attachment=True, download_name=f"{base}_ready.pdf")
        resp.headers["X-Pages"] = str(pages); resp.headers["X-Cost"] = str(total); resp.headers["X-New-Balance"] = str(new_bal)
        return resp
    except Exception as e:
        traceback.print_exc(); return f"Processing failed: {e}", 500

@app.route("/healthz")
def healthz(): return {"ok":True,"fard_ready":FARD_PATH.is_file()}

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT","5000")), debug=True)