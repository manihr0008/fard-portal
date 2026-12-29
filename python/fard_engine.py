# -*- coding: utf-8 -*-
"""
fard_engine.py — Fard PDF Processing (Web Engine)
=================================================
- ਤੁਹਾਡੇ v13 ਲੋਕਲ ਕੋਡ ਦਾ ਸਾਰਾ logic (Watermark, QR, Tick, Signature block, Date)
- Flask routes:
    POST /api/preview  (PIN check + preview + pages count)
    POST /upload       (PIN check + wallet deduct + Fard process + Receipt)
- Wallet + Transaction logging `sheets_db.py` ਰਾਹੀਂ
- Receipt PDF `receipt_engine.py` ਰਾਹੀਂ (circular import ਤੋਂ ਬਚਣ ਲਈ function ਅੰਦਰ import)
"""

import io
import re
import random
import base64
import traceback

try:
    import pymupdf as fitz
except ImportError:
    import fitz

from flask import request, jsonify, session

from config import (
    app,
    FARD_PATH,
    PRICE_PER_PAGE,
    RECEIPT_PRICE_PER_PAGE,
    QR_XREF,
    TICK_XREF,
    WM_RAW,
    WM_EMPTY,
    ERASE_PAD,
    validate_mobile,
    now_ist,
)
from sheets_db import (
    find_user_by_id,
    update_wallet,
    log_transaction,
    hash_password,
)


# ================= VERIFIED / WATERMARK =================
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
    if any(k in full_text for k in ("ਗੈਰ ਪ੍ਰਮਾਣਿਤ", "ਗੈਰ-ਪ੍ਰਮਾਣਿਤ", "ਪ੍ਰਮਾਣਿਤ ਨਹੀਂ")):
        return True
    return False


def remove_watermark(doc):
    patterns = [
        re.compile(rb"\(\s*Not\s+For\s+Legal\s+Purpose\s*\)\s*Tj", re.I),
        re.compile(rb"\(\s*Not\s+For\s+Legal\s+Purpose\s*\)\s*TJ", re.I),
    ]
    for pno in range(doc.page_count):
        page = doc[pno]
        for xref in page.get_contents():
            try:
                data = doc.xref_stream(xref)
            except Exception:
                continue
            if not data:
                continue
            new_data = data
            if WM_RAW in new_data:
                new_data = new_data.replace(WM_RAW, WM_EMPTY)
            for pat in patterns:
                new_data = pat.sub(b"()Tj", new_data)
            if new_data != data:
                try:
                    doc.update_stream(xref, new_data)
                except Exception:
                    pass
        try:
            doc.reload_page(page)
        except Exception:
            pass


# ================= TEXT EXTRACTION =================
def extract_upper_date_from_text(txt):
    if not txt:
        return None
    pats = [
        r"upto\s+date\s*[:：\-]?\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})",
        r"ਮਿਤੀ\s*[:：\-]?\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})",
        r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\s*ਤੱਕ",
    ]
    for pat in pats:
        m = re.search(pat, txt, re.IGNORECASE)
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
    return None


# ================= REFERENCE EXTRACTION =================
def extract_reference():
    if not FARD_PATH.is_file():
        raise RuntimeError(f"Fard.pdf missing: {FARD_PATH}")

    ref_doc = fitz.open(str(FARD_PATH))
    try:
        page = ref_doc[0]
        ref_w, ref_h = page.rect.width, page.rect.height
        ref_page_rect = fitz.Rect(page.rect)

        qr_bytes = None
        qr_bbox = None
        tick_bbox = None

        img_infos = list(page.get_image_info(xrefs=True))

        # QR
        for info in img_infos:
            if info.get("xref") == QR_XREF:
                try:
                    qr_bytes = ref_doc.extract_image(info["xref"])["image"]
                    qr_bbox = fitz.Rect(info["bbox"])
                    break
                except Exception:
                    pass

        if qr_bytes is None:
            for info in img_infos:
                w_px = info.get("width", 0)
                h_px = info.get("height", 0)
                if abs(w_px - 784) < 150 and abs(h_px - 784) < 150:
                    try:
                        qr_bytes = ref_doc.extract_image(info["xref"])["image"]
                        qr_bbox = fitz.Rect(info["bbox"])
                        break
                    except Exception:
                        pass

        if qr_bytes is None:
            for info in img_infos:
                r = fitz.Rect(info["bbox"])
                if 30 <= r.width <= 130 and 30 <= r.height <= 130:
                    aspect = r.width / max(r.height, 1e-6)
                    if 0.8 <= aspect <= 1.25 and r.y0 > ref_h * 0.60:
                        try:
                            qr_bytes = ref_doc.extract_image(info["xref"])["image"]
                            qr_bbox = r
                            break
                        except Exception:
                            pass

        # Green tick
        for info in img_infos:
            if info.get("xref") == TICK_XREF:
                tick_bbox = fitz.Rect(info["bbox"])
                break
        if tick_bbox is None:
            for info in img_infos:
                r = fitz.Rect(info["bbox"])
                if r.width > 80 and r.width > r.height * 1.3 and r.y0 > ref_h * 0.4:
                    tick_bbox = r
                    break

        # ਸਿਰਫ਼ Signature block
        sig_rect = fitz.Rect(tick_bbox) if tick_bbox is not None else None
        kw = ("signature valid", "digitally signed", "date:", "reason:", "location:",
              "directorate of land records")
        exclude_kw = ("upto date", "halka patwari", "this fard", "record updated",
                      "ਮਿਤੀ", "ਮਾਲ ਰਿਕਾਰਡ", "ਪਟਵਾਰੀ", "ਕੰਪਿਊਟਰ")

        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l.get("spans", []):
                    t = s.get("text", "")
                    if not t.strip():
                        continue
                    low_t = t.lower()
                    if any(ex in low_t for ex in exclude_kw):
                        continue
                    near_tick = tick_bbox is not None and fitz.Rect(s["bbox"]).intersects(
                        tick_bbox + (-80, -15, 80, 15))
                    if any(k in low_t for k in kw) or near_tick:
                        r = fitz.Rect(s["bbox"])
                        if r.y0 > ref_h * 0.45:
                            sig_rect = r if sig_rect is None else (sig_rect | r)

        try:
            for annot in page.annots():
                r = fitz.Rect(annot.rect)
                content = annot.info.get("content", "") or ""
                low_c = content.lower()
                if any(ex in low_c for ex in exclude_kw):
                    continue
                if r.y0 > ref_h * 0.45:
                    near_tick = tick_bbox is not None and r.intersects(
                        tick_bbox + (-80, -15, 80, 15))
                    if near_tick or any(k in low_c for k in kw):
                        sig_rect = r if sig_rect is None else (sig_rect | r)
        except Exception:
            pass

        try:
            for widget in page.widgets() or []:
                r = fitz.Rect(widget.rect)
                val = str(widget.field_value or "").lower()
                if any(ex in val for ex in exclude_kw):
                    continue
                if r.y0 > ref_h * 0.45:
                    sig_rect = r if sig_rect is None else (sig_rect | r)
        except Exception:
            pass

        upper_date = extract_upper_date_from_text(page.get_text())

    finally:
        ref_doc.close()

    if qr_bytes is None:
        raise RuntimeError("QR image not found in Fard.pdf")
    if qr_bbox is None:
        qr_bbox = fitz.Rect(610, 776, 680, 846)
    if sig_rect is None:
        sig_rect = fitz.Rect(600, 760, 960, 860)

    sig_rect = sig_rect + (-6, -1, 6, 4)
    sig_rect &= ref_page_rect

    if qr_bbox is not None and (sig_rect.y0 < qr_bbox.y1 and sig_rect.y1 > qr_bbox.y0):
        if sig_rect.x0 < qr_bbox.x1 + 5.0:
            sig_rect.x0 = qr_bbox.x1 + 5.0

    return (qr_bytes, qr_bbox, ref_w, ref_h, upper_date, sig_rect)


# ================= DATE STREAM REPLACEMENT =================
DATE_DOT_BYTES = re.compile(rb"(?<!\d)\d{4}\.\d{1,2}\.\d{1,2}(?!\d)")
DATE_DOT_STR = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}")


def replace_date_in_stream(stream, new_date_str):
    if not stream:
        return stream, False
    changed = False

    out, n = DATE_DOT_BYTES.subn(new_date_str.encode("ascii"), stream)
    if n:
        changed = True

    def repl_hex(m):
        nonlocal changed
        token = m.group(1)
        try:
            clean = re.sub(rb"\s+", b"", token)
            raw = bytes.fromhex(clean.decode("ascii"))
        except Exception:
            return m.group(0)

        if raw.startswith(b"\xfe\xff"):
            try:
                txt = raw[2:].decode("utf-16-be", errors="ignore")
                ntxt, nn = DATE_DOT_STR.subn(new_date_str, txt)
                if nn:
                    changed = True
                    return b"<" + (b"\xfe\xff" + ntxt.encode("utf-16-be")).hex().encode("ascii") + b">"
            except Exception:
                pass

        if raw.startswith(b"\xff\xfe"):
            try:
                txt = raw[2:].decode("utf-16-le", errors="ignore")
                ntxt, nn = DATE_DOT_STR.subn(new_date_str, txt)
                if nn:
                    changed = True
                    return b"<" + (b"\xff\xfe" + ntxt.encode("utf-16-le")).hex().encode("ascii") + b">"
            except Exception:
                pass

        if len(raw) >= 20 and len(raw) % 2 == 0:
            try:
                txt = raw.decode("utf-16-be", errors="ignore")
                ntxt, nn = DATE_DOT_STR.subn(new_date_str, txt)
                if nn and txt.count(".") >= 2:
                    changed = True
                    return b"<" + ntxt.encode("utf-16-be").hex().encode("ascii") + b">"
            except Exception:
                pass

        try:
            txt = raw.decode("latin-1")
            ntxt, nn = DATE_DOT_STR.subn(new_date_str, txt)
            if nn:
                changed = True
                return b"<" + ntxt.encode("latin-1").hex().encode("ascii") + b">"
        except Exception:
            pass

        return m.group(0)

    out2 = re.sub(rb"<([0-9a-fA-F\s]{16,})>", repl_hex, out)
    if out2 != out:
        changed = True
    return out2, changed


def _replace_xref_key_date(doc, xref, key, new_date_str):
    try:
        t, v = doc.xref_get_key(xref, key)
        if t == "null" or not v:
            return False
        sval = str(v)
        nval, n = DATE_DOT_STR.subn(new_date_str, sval)
        if n:
            doc.xref_set_key(xref, key, nval)
            return True
    except Exception:
        pass
    return False


def patch_reference_date_all_layers(ref_doc, sig_rect, new_date_str, verbose=False):
    if not new_date_str:
        return False

    page = ref_doc[0]
    any_change = False

    try:
        for widget in page.widgets() or []:
            val = widget.field_value
            if isinstance(val, str) and DATE_DOT_STR.search(val):
                widget.field_value = DATE_DOT_STR.sub(new_date_str, val)
                try:
                    widget.border_width = 0
                except Exception:
                    pass
                widget.update()
                any_change = True
    except Exception:
        traceback.print_exc()

    try:
        for annot in page.annots() or []:
            info = annot.info or {}
            new_info = {}
            changed = False
            for k in ("content", "subject", "title"):
                v = info.get(k, "") or ""
                if DATE_DOT_STR.search(v):
                    new_info[k] = DATE_DOT_STR.sub(new_date_str, v)
                    changed = True
            if changed:
                annot.set_info(**new_info)
                any_change = True

            for key in ("RC", "V", "RV", "DV", "TU", "Contents"):
                if _replace_xref_key_date(ref_doc, annot.xref, key, new_date_str):
                    any_change = True

            for ap_key in ("AP/N", "AP/R", "AP/D"):
                try:
                    ap_type, ap_val = ref_doc.xref_get_key(annot.xref, ap_key)
                    ap_xref = None
                    if ap_type == "xref":
                        ap_xref = int(str(ap_val).split()[0])
                    elif ap_type == "dict":
                        m = re.search(r"/N\s+(\d+)\s+0\s+R", str(ap_val))
                        if m:
                            ap_xref = int(m.group(1))
                    if ap_xref:
                        stream = ref_doc.xref_stream(ap_xref)
                        if stream:
                            nstream, ch = replace_date_in_stream(stream, new_date_str)
                            if ch:
                                ref_doc.update_stream(ap_xref, nstream)
                                any_change = True
                except Exception:
                    pass

            try:
                annot.update()
            except Exception:
                pass
    except Exception:
        traceback.print_exc()

    for xref in page.get_contents():
        try:
            stream = ref_doc.xref_stream(xref)
            if not stream:
                continue
            nstream, ch = replace_date_in_stream(stream, new_date_str)
            if ch:
                ref_doc.update_stream(xref, nstream)
                any_change = True
        except Exception:
            pass

    try:
        ref_doc.bake()
    except Exception:
        try:
            ref_doc.bake(annots=True, widgets=True)
        except Exception:
            traceback.print_exc()

    try:
        ref_doc.reload_page(ref_doc[0])
    except Exception:
        pass

    return any_change


# ================= OUTPUT DATE FIX =================
def fix_date_on_output_page(page, target_sig, new_date_str, verbose=False):
    if not new_date_str:
        return False

    clip = target_sig if target_sig else page.rect
    raw = page.get_text("rawdict", clip=clip)

    matches = []
    already_same = 0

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
            for m in DATE_DOT_STR.finditer(line_str):
                matched = line_chars[m.start():m.end()]
                if not matched:
                    continue
                x0 = matched[0][1].x0
                x1 = matched[-1][1].x1
                baseline = matched[0][2][1]
                fs = max(4.0, min(12.0, matched[0][3]))
                old = m.group(0)
                if old == new_date_str:
                    already_same += 1
                    continue
                tight = fitz.Rect(
                    x0 - 0.3,
                    baseline - fs * 0.72,
                    x1 + 0.3,
                    baseline + fs * 0.08,
                )
                matches.append({
                    "tight": tight,
                    "baseline": baseline,
                    "x0": x0,
                    "fs": fs,
                    "old": old,
                })

    if not matches:
        return bool(already_same)

    for item in matches:
        page.draw_rect(item["tight"], color=None, fill=(1, 1, 1), overlay=True)

    for item in matches:
        pt = fitz.Point(item["x0"], item["baseline"])
        try:
            page.insert_text(
                pt, new_date_str,
                fontsize=item["fs"],
                fontname="helv",
                color=(0, 0, 0),
                overlay=True,
            )
        except Exception:
            traceback.print_exc()

    try:
        page.clean_contents()
    except Exception:
        pass

    return True


# ================= QR PLACEMENT =================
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
            existing.x1 + ERASE_PAD, existing.y1 + ERASE_PAD,
        )
    else:
        qr_rect = fitz.Rect(
            qr_bbox_ref.x0 * sx, qr_bbox_ref.y0 * sy,
            qr_bbox_ref.x1 * sx, qr_bbox_ref.y1 * sy,
        )
        erase_rect = None
    return qr_rect, erase_rect


# ================= CORE PDF PROCESS =================
def count_pages(data):
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        return doc.page_count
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


def process_pdf(data):
    """
    data: bytes (input PDF)
    return: (output_pdf_bytes, tx_no)
    """
    (qr_bytes, qr_bbox_ref, ref_w, ref_h, ref_upper_date, sig_rect) = extract_reference()

    doc = fitz.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise RuntimeError("Password protected PDF")
        if is_unverified_fard(doc):
            raise RuntimeError(
                "ਇਹ ਗੈਰ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਹੈ (QR ਕੋਡ ਨਹੀਂ ਮਿਲਿਆ)। ਕਿਰਪਾ ਕਰਕੇ ਪ੍ਰਮਾਣਿਤ ਫਰਦ ਅੱਪਲੋਡ ਕਰੋ।"
            )

        pages_count = doc.page_count
        all_text = "\n".join(doc[p].get_text() for p in range(pages_count))
        tx_no = extract_tx_no_from_text(all_text) or "LRF26-00000000"

        page0_text = doc[0].get_text()
        date_tuple = extract_upper_date_from_text(page0_text)
        if not date_tuple:
            date_tuple = extract_upper_date_from_text(all_text)
        if not date_tuple:
            date_tuple = ref_upper_date or (now_ist().day, now_ist().month, now_ist().year)

        dd, mm, yyyy = date_tuple
        new_date_str = f"{yyyy:04d}.{mm:02d}.{dd:02d}"

        remove_watermark(doc)

        ref_doc = fitz.open(str(FARD_PATH))
        try:
            patch_reference_date_all_layers(ref_doc, sig_rect, new_date_str, verbose=False)
            ref_buf = io.BytesIO()
            ref_doc.save(ref_buf, garbage=3, deflate=True)
        finally:
            ref_doc.close()

        ref_doc2 = fitz.open(stream=ref_buf.getvalue(), filetype="pdf")
        try:
            for pno in range(pages_count):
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
                        sig_rect.x1 * sx, sig_rect.y1 * sy,
                    ) & page.rect
                    if target_sig.width > 1 and target_sig.height > 1:
                        page.draw_rect(target_sig, color=None, fill=(1, 1, 1), overlay=True)
                        page.show_pdf_page(target_sig, ref_doc2, 0,
                                           clip=sig_rect, overlay=True)
                        fix_date_on_output_page(page, target_sig, new_date_str, verbose=False)
        finally:
            ref_doc2.close()

        out = io.BytesIO()
        doc.save(out, garbage=3, deflate=True)
        return out.getvalue(), tx_no
    finally:
        doc.close()


# ================= FLASK ROUTES =================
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
    if hash_password(pin) != pin_hash:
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
            "preview_b64": preview_b64,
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
    if hash_password(pin) != pin_hash:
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
            return jsonify({
                "ok": False,
                "error": f"ਬਾਲੰਸ ਘੱਟ ਹੈ। ਲੋੜ: ₹{total_cost}"
            }), 400

        fard_bytes, tx_no = process_pdf(data)
        if not tx_no:
            tx_no = "LRF26-" + str(random.randint(10000000, 99999999))

        wallet_after = round(wallet_before - total_cost, 2)
        update_wallet(rec["_row"], wallet_after)

        now = now_ist()
        dt_str = now.strftime("%m/%d/%Y %I:%M:%S %p")
        dt_str = re.sub(r"(\d{2}/\d{2}/\d{4}) 0(\d):", r"\1 \2:", dt_str)
        receipt_fees = f"{pages * RECEIPT_PRICE_PER_PAGE:.2f}"

        # Receipt (circular import ਤੋਂ ਬਚਣ ਲਈ function ਅੰਦਰ import)
        from receipt_engine import generate_receipt_pdf
        receipt_bytes = generate_receipt_pdf(
            tx_no=tx_no,
            applicant_name=applicant_name,
            mobile=applicant_mobile,
            dt_str=dt_str,
            fees=receipt_fees,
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
            pin=pin,
        )

        return jsonify({
            "ok": True,
            "tx_no": tx_no,
            "pages": pages,
            "total": total_cost,
            "fard_b64": base64.b64encode(fard_bytes).decode("ascii"),
            "fard_filename": f"Fard_{tx_no}.pdf",
            "receipt_b64": base64.b64encode(receipt_bytes).decode("ascii"),
            "receipt_filename": f"Receipt_{tx_no}.pdf",
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500
