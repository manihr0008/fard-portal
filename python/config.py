# -*- coding: utf-8 -*-
"""
config.py — Fard PDF Portal Configuration
=========================================
ਸਾਰੇ Environment Variables, Paths, Constants, Timezone, Flask App Setup
ਅਤੇ Validation Helpers ਇੱਥੇ ਹਨ।
"""

import os
import re
from pathlib import Path
from datetime import datetime, timedelta, timezone

from flask import Flask

# ================= PATHS =================
# BASE_DIR = project root (python/ folder ਦਾ parent)
BASE_DIR = Path(__file__).resolve().parent.parent

FARD_PATH = BASE_DIR / "Fard.pdf"
RECEIPT_TEMPLATE_PATH = BASE_DIR / "Receipt.pdf"
QR_IMAGE_PATH = BASE_DIR / "qr.png"

# Static / templates folders (PWA ਲਈ)
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

# ================= PDF CONSTANTS =================
QR_XREF = 50
TICK_XREF = 45
WM_RAW = b"(Not For Legal Purpose)Tj"
WM_EMPTY = b"()Tj"
ERASE_PAD = 1.5

PRICE_PER_PAGE = 10
RECEIPT_PRICE_PER_PAGE = 25
MAX_UPLOAD = 60 * 1024 * 1024  # 60 MB

RECHARGE_EXPIRY_SECONDS = 300  # 5 minutes

# ================= ENVIRONMENT VARIABLES =================
UPI_ID = os.environ.get("UPI_ID", "").strip()
UPI_NAME = os.environ.get("UPI_NAME", "Online Service Portal").strip()

SHEET_ID = os.environ.get("SHEET_ID", "").strip()
CRED_JSON = os.environ.get("GOOGLE_CREDENTIALS", "").strip()

APPS_SCRIPT_URL = os.environ.get("APPS_SCRIPT_URL", "").strip()

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_CHAT_ID = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()

ADMIN_PIN = os.environ.get("ADMIN_PIN", "").strip()

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# ================= TIMEZONE =================
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def now_ist():
    """ਭਾਰਤੀ ਸਮਾਂ (UTC+5:30)"""
    return datetime.now(IST_TZ)


# ================= SECRET KEY CHECK =================
SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()
if not SECRET_KEY or SECRET_KEY == "change-me-in-production":
    raise SystemExit(
        "❌ SECRET_KEY env set ਕਰੋ:\n"
        '   python -c "import secrets; print(secrets.token_hex(32))"\n'
        "   ਫਿਰ Render/Host 'ਤੇ SECRET_KEY ਵਜੋਂ ਸੈੱਟ ਕਰੋ।"
    )

# ================= COOKIE CONFIG =================
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"
COOKIE_SAMESITE = os.environ.get(
    "COOKIE_SAMESITE", "None" if COOKIE_SECURE else "Lax"
)

# ================= FLASK APP =================
app = Flask(
    __name__,
    static_folder=str(STATIC_DIR),
    template_folder=str(TEMPLATES_DIR),
)

app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD
app.config["SESSION_COOKIE_SECURE"] = COOKIE_SECURE
app.config["SESSION_COOKIE_SAMESITE"] = COOKIE_SAMESITE
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)


# ================= VALIDATION HELPERS =================
def validate_mobile(m):
    """10-digit mobile (6-9 ਨਾਲ ਸ਼ੁਰੂ)"""
    return bool(re.fullmatch(r"[6-9]\d{9}", str(m).strip()))


def validate_gmail(e):
    """Gmail check"""
    e = str(e).strip().lower()
    return bool(re.fullmatch(r"[a-z0-9._%+-]+@gmail\.com", e))


def validate_password(pw):
    """Password 8+ chars, letter + number"""
    pw = str(pw)
    if len(pw) < 8:
        return False, "ਪਾਸਵਰਡ ਘੱਟੋ-ਘੱਟ 8 ਅੱਖਰਾਂ ਦਾ ਹੋਵੇ"
    if not re.search(r"[A-Za-z]", pw):
        return False, "ਪਾਸਵਰਡ ਵਿੱਚ ਅੱਖਰ ਹੋਣੇ ਚਾਹੀਦੇ ਹਨ"
    if not re.search(r"\d", pw):
        return False, "ਪਾਸਵਰਡ ਵਿੱਚ ਨੰਬਰ ਹੋਣਾ ਚਾਹੀਦਾ ਹੈ"
    return True, ""
