# -*- coding: utf-8 -*-
"""
sheets_db.py — Google Sheets Database Layer
===========================================
- Google Sheets auth & client
- Users sheet + Transactions sheet access
- 10-second cache
- User find/create/update (wallet, verified, PIN)
- Transaction logging
- Password hashing
"""

import re
import json
import time
import uuid
import random
import hashlib
import traceback
from datetime import timedelta

import gspread
from google.oauth2.service_account import Credentials

from config import (
    BASE_DIR,
    SHEET_ID,
    CRED_JSON,
    SCOPES,
    now_ist,
)


# ================= AUTH & CLIENT =================
def _auth_creds():
    if CRED_JSON:
        return Credentials.from_service_account_info(
            json.loads(CRED_JSON), scopes=SCOPES
        )
    return Credentials.from_service_account_file(
        str(BASE_DIR / "credentials.json"), scopes=SCOPES
    )


_client_obj = None


def _client():
    global _client_obj
    if _client_obj is None:
        _client_obj = gspread.authorize(_auth_creds())
    return _client_obj


def get_gsheet():
    """Users sheet (first sheet)"""
    return _client().open_by_key(SHEET_ID).sheet1


def get_transactions_sheet():
    """Transactions sheet"""
    return _client().open_by_key(SHEET_ID).worksheet("Transactions")


# ================= CACHE =================
_sheet_cache = {"data": None, "ts": 0}
CACHE_TTL = 10


def get_all_users(force=False):
    """ਸਾਰੇ users (10 sec cache)"""
    now = time.time()
    if (
        not force
        and _sheet_cache["data"] is not None
        and (now - _sheet_cache["ts"]) < CACHE_TTL
    ):
        return _sheet_cache["data"]
    data = get_gsheet().get_all_records()
    _sheet_cache["data"] = data
    _sheet_cache["ts"] = now
    return data


def invalidate_cache():
    """Cache ਸਾਫ਼ ਕਰੋ (ਜਦੋਂ ਵੀ ਡਾਟਾ ਬਦਲੇ)"""
    _sheet_cache["data"] = None
    _sheet_cache["ts"] = 0


# ================= PASSWORD =================
def hash_password(pw):
    return hashlib.sha256(str(pw).encode("utf-8")).hexdigest()


# ================= FINDERS =================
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
        if (
            str(rec.get("gmail", "")).strip().lower()
            == str(email).strip().lower()
        ):
            rec["_row"] = i
            return rec
    return None


# ================= UPDATE =================
def update_wallet(row, bal):
    """Column 8 = wallet"""
    get_gsheet().update_cell(row, 8, bal)
    invalidate_cache()


def generate_user_id():
    """PLRS00001, PLRS00002, ..."""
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
    """
    ਨਵਾਂ user ਬਣਾਓ।
    Columns order:
      1 user_id | 2 name | 3 father_name | 4 mobile | 5 gmail | 6 address
      7 password_hash | 8 wallet | 9 created_at
      10 reset_code | 11 reset_expiry | 12 verify_code | 13 verify_expiry
      14 is_verified | 15 payment_pin
    """
    uid = generate_user_id()
    otp = str(random.randint(100000, 999999))
    otp_hash = hashlib.sha256(otp.encode()).hexdigest()
    expiry = (now_ist() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

    get_gsheet().append_row([
        uid,
        d["name"],
        d["father_name"],
        d["mobile"],
        d["gmail"],
        d["address"],
        hash_password(d["password"]),
        0,                                  # wallet
        now_ist().strftime("%Y-%m-%d %H:%M:%S"),
        "",                                 # reset_code
        "",                                 # reset_expiry
        otp_hash,                           # verify_code
        expiry,                             # verify_expiry
        0,                                  # is_verified
        "",                                 # payment_pin
    ])
    invalidate_cache()
    return uid, otp


def mark_verified(row):
    """Column 14 = is_verified, 12 = verify_code, 13 = verify_expiry"""
    sh = get_gsheet()
    sh.update_cell(row, 14, 1)
    sh.update_cell(row, 12, "")
    sh.update_cell(row, 13, "")
    invalidate_cache()


# ================= TRANSACTIONS =================
def log_transaction(
    user,
    filename,
    pages,
    price_per_page,
    total_cost,
    wallet_before,
    wallet_after,
    status="success",
    pin=None,
):
    """
    Transactions sheet ਵਿੱਚ ਇੱਕ entry ਲਿਖੋ।
    Columns:
      1 tx_id | 2 user_id | 3 name | 4 mobile | 5 gmail | 6 datetime
      7 filename | 8 pages | 9 price_per_page | 10 total_cost
      11 wallet_before | 12 wallet_after | 13 status | 14 pin
    """
    try:
        tx_sheet = get_transactions_sheet()
        tx_id = str(uuid.uuid4())[:10]
        tx_sheet.append_row([
            tx_id,
            user.get("user_id", ""),
            user.get("name", ""),
            user.get("mobile", ""),
            user.get("gmail", ""),
            now_ist().strftime("%Y-%m-%d %H:%M:%S"),
            filename,
            pages,
            price_per_page,
            total_cost,
            wallet_before,
            wallet_after,
            status,
            pin or "",
        ])
        return tx_id
    except Exception:
        traceback.print_exc()
        return None
