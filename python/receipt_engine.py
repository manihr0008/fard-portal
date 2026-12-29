# -*- coding: utf-8 -*-
"""
receipt_engine.py — Receipt PDF + UPI QR + Recharge Orders
===========================================================
- Receipt.pdf template ਭਰਨਾ (redact + insert)
- UPI QR image generate ਕਰਨਾ (segno / qrcode)
- Pending recharge orders (in-memory store)
- Routes:
    /api/recharge/create
    /api/recharge/status
    /qr/<order_id>.png
    /qr.png
"""

import io
import re
import time
import base64
import random
import threading
import traceback
from pathlib import Path

try:
    import pymupdf as fitz
except ImportError:
    import fitz

from flask import request, jsonify, session, send_file

from config import (
    app,
    RECEIPT_TEMPLATE_PATH,
    QR_IMAGE_PATH,
    UPI_ID,
    UPI_NAME,
    RECHARGE_EXPIRY_SECONDS,
)
from sheets_db import find_user_by_id, find_user_by_mobile, update_wallet, log_transaction


# ================= QR GENERATION =================
def make_qr_png_bytes(uri):
    """UPI URI ਤੋਂ QR PNG bytes ਬਣਾਓ (segno ਜਾਂ qrcode)"""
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


# ================= RECEIPT PDF HELPERS =================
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
                        "size": size, "font": font, "flags": flags, "y": org[1],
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
            "Mobile Number:", "Total Fees",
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

            pad_rect = fitz.Rect(
                old_rect.x0 - 0.3, old_rect.y0 - 0.3,
                old_rect.x1 + 0.5, old_rect.y1 + 0.3,
            )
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
                    text=fitz.PDF_REDACT_TEXT_REMOVE,
                )
            except TypeError:
                page.apply_redactions()

        for pt, text_val, fs, fontname in insert_jobs:
            page.insert_text(
                pt, text_val, fontsize=fs, fontname=fontname,
                color=(0, 0, 0), overlay=True,
            )

        out = io.BytesIO()
        doc.save(out, garbage=3, deflate=True)
        return out.getvalue()
    finally:
        doc.close()


# ================= ROUTES =================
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
                download_name=f"qr_{order_id}.png",
            )
    if QR_IMAGE_PATH.is_file():
        return send_file(str(QR_IMAGE_PATH), mimetype="image/png")
    return jsonify({"ok": False, "error": "QR not found"}), 404


@app.route("/api/recharge/create", methods=["POST"])
def recharge_create():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "ਲੌਗਇਨ ਕਰੋ"}), 401
    rec = find_user_by_id(uid)
    if not rec:
        return jsonify({"ok": False, "error": "ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"}), 404

    if not UPI_ID:
        return jsonify({
            "ok": False,
            "error": "UPI payment abhi band hai — admin se contact karo"
        }), 503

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
        "wallet": wallet,
    })
