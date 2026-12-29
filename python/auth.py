# -*- coding: utf-8 -*-
"""
auth.py — User Authentication & Account Routes
==============================================
- OTP email via Google Apps Script
- /api/register, /api/verify-email, /api/resend-verify
- /api/login, /api/logout, /api/me
- /api/setup-pin
- /api/forgot-password, /api/verify-otp, /api/reset-password
"""

import re
import random
import hashlib
import traceback
from datetime import datetime, timedelta

import requests
from flask import request, jsonify, session

from config import (
    app,
    APPS_SCRIPT_URL,
    validate_mobile,
    validate_gmail,
    validate_password,
    now_ist,
)
from sheets_db import (
    get_gsheet,
    find_user_by_mobile,
    find_user_by_email,
    find_user_by_id,
    create_user,
    mark_verified,
    invalidate_cache,
    hash_password,
)


# ================= OTP VIA APPS SCRIPT =================
def send_otp_email(to_email, otp_code, purpose="verify"):
    """
    Google Apps Script web app ਰਾਹੀਂ OTP email ਭੇਜੋ।
    purpose: "verify" (email verify) ਜਾਂ "reset" (password reset)
    """
    if not APPS_SCRIPT_URL:
        raise RuntimeError("APPS_SCRIPT_URL not configured")
    r = requests.post(
        APPS_SCRIPT_URL,
        json={"to": to_email, "otp": otp_code, "purpose": purpose},
        timeout=20,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Apps Script error {r.status_code}: {r.text[:200]}")


# ================= REGISTER =================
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

        # Validation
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
            return jsonify({
                "ok": False,
                "error": "ਮੋਬਾਈਲ ਨੰਬਰ 10 ਅੰਕਾਂ ਦਾ ਹੋਵੇ (6-9 ਨਾਲ ਸ਼ੁਰੂ)"
            }), 400
        if not validate_gmail(gmail):
            return jsonify({
                "ok": False,
                "error": "ਸਹੀ Gmail ਪਤਾ ਭਰੋ (ਜਿਵੇਂ name@gmail.com)"
            }), 400

        ok, msg = validate_password(password)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 400

        # Duplicate check
        if find_user_by_mobile(mobile):
            return jsonify({
                "ok": False,
                "error": "ਇਹ ਮੋਬਾਈਲ ਨੰਬਰ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ। ਦੁਬਾਰਾ ਅਕਾਊਂਟ ਨਹੀਂ ਬਣ ਸਕਦਾ।"
            }), 400
        if find_user_by_email(gmail):
            return jsonify({
                "ok": False,
                "error": "ਇਹ ਈਮੇਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ। ਦੁਬਾਰਾ ਅਕਾਊਂਟ ਨਹੀਂ ਬਣ ਸਕਦਾ।"
            }), 400

        # Create user + send OTP
        uid, otp = create_user({
            "name": name,
            "father_name": father,
            "mobile": mobile,
            "gmail": gmail,
            "address": address,
            "password": password,
        })
        try:
            send_otp_email(gmail, otp, purpose="verify")
        except Exception as mail_err:
            traceback.print_exc()
            return jsonify({
                "ok": False,
                "error": f"ਈਮੇਲ ਭੇਜਣ ਵਿੱਚ ਸਮੱਸਿਆ: {mail_err}"
            }), 500

        return jsonify({
            "ok": True,
            "user_id": uid,
            "message": "OTP ਤੁਹਾਡੀ ਈਮੇਲ 'ਤੇ ਭੇਜ ਦਿੱਤਾ ਗਿਆ ਹੈ",
            "need_verify": True,
            "email": gmail,
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500


# ================= VERIFY EMAIL =================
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
            "ok": True,
            "message": "ਈਮੇਲ ਵੈਰੀਫਾਈ ਹੋ ਗਈ",
            "user": {
                "user_id": rec["user_id"],
                "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0),
                "has_pin": bool(rec.get("payment_pin", "")),
            },
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500


# ================= RESEND VERIFY OTP =================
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


# ================= LOGIN =================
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
                "ok": False,
                "error": "ਈਮੇਲ ਵੈਰੀਫਾਈ ਨਹੀਂ ਹੈ",
                "need_verify": True,
                "email": rec.get("gmail", ""),
            }), 403

        session.permanent = True
        session["user_id"] = rec["user_id"]

        return jsonify({
            "ok": True,
            "user": {
                "user_id": rec["user_id"],
                "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0),
                "has_pin": bool(rec.get("payment_pin", "")),
            },
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500


# ================= ME =================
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
                "user_id": rec["user_id"],
                "name": rec["name"],
                "wallet": float(rec.get("wallet", 0) or 0),
                "has_pin": bool(rec.get("payment_pin", "")),
            },
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500


# ================= LOGOUT =================
@app.route("/api/logout", methods=["POST"])
def logout():
    session.pop("user_id", None)
    return jsonify({"ok": True})


# ================= SETUP / CHANGE PIN =================
@app.route("/api/setup-pin", methods=["POST"])
def setup_pin():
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
                return jsonify({
                    "ok": False,
                    "error": "ਪੁਰਾਣਾ PIN 6 ਅੰਕਾਂ ਦਾ ਭਰੋ"
                }), 400
            if stored_pin != hash_password(old_pin):
                return jsonify({"ok": False, "error": "ਪੁਰਾਣਾ PIN ਗਲਤ ਹੈ"}), 400
            if stored_pin == hash_password(pin):
                return jsonify({
                    "ok": False,
                    "error": "ਨਵਾਂ PIN ਪੁਰਾਣੇ PIN ਤੋਂ ਵੱਖਰਾ ਹੋਵੇ"
                }), 400

        sh = get_gsheet()
        sh.update_cell(rec["_row"], 15, hash_password(pin))  # column 15 = payment_pin
        invalidate_cache()

        return jsonify({
            "ok": True,
            "message": "PIN ਸੈੱਟ ਹੋ ਗਿਆ" if not stored_pin else "PIN ਬਦਲ ਗਿਆ",
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500


# ================= FORGOT PASSWORD =================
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
        sh.update_cell(rec["_row"], 10, otp_hash)   # reset_code
        sh.update_cell(rec["_row"], 11, expiry)     # reset_expiry
        invalidate_cache()

        send_otp_email(email, otp, purpose="reset")
        return jsonify({"ok": True, "message": "OTP ਈਮੇਲ 'ਤੇ ਭੇਜ ਦਿੱਤਾ ਗਿਆ ਹੈ"})

    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500


# ================= VERIFY RESET OTP =================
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


# ================= RESET PASSWORD =================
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
        sh.update_cell(rec["_row"], 7, hash_password(password))  # password_hash
        sh.update_cell(rec["_row"], 10, "")                      # reset_code clear
        sh.update_cell(rec["_row"], 11, "")                      # reset_expiry clear
        invalidate_cache()

        return jsonify({"ok": True, "message": "ਪਾਸਵਰਡ ਬਦਲ ਗਿਆ ਹੈ"})

    except Exception as e:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)}), 500
