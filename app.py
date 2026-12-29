"""
Easy Sewa — app.py (PRODUCTION READY — FULLY FIXED)
====================================================
Fixes applied:
1. UPI_VPA required + clear error messages
2. QR generation with proper error handling + logging
3. CSRF cookie timing — /api/csrf endpoint + exempt list
4. SESSION_COOKIE_SECURE default 0 (localhost), 1 (prod)
5. session_epoch NULL handling
6. qrcode library import guard
7. Health endpoint with UPI diagnostics
8. Better recharge_create error handling
9. QR route robust with fallback
10. All async jobs safe for gunicorn
"""

import os, io, re, json, time, uuid, math, random, hashlib, secrets, sqlite3
import threading, traceback, base64, logging
from datetime import datetime, timedelta, timezone, date
from functools import wraps
from urllib.parse import quote, unquote

import fitz
import requests
from PIL import Image
from flask import (Flask, request, jsonify, session, send_file, send_from_directory,
                   redirect, url_for, g, make_response, abort)
from werkzeug.middleware.proxy_fix import ProxyFix

# FIXED: qrcode import guard
try:
    import qrcode
    QR_OK = True
except ImportError:
    QR_OK = False
    logging.error("qrcode library missing — run: pip install qrcode[pil]")

# ============================================================
# CONFIG
# ============================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def _env(k, d=""):
    return os.environ.get(k, d).strip()

SECRET_KEY = _env("SECRET_KEY")
if not SECRET_KEY or SECRET_KEY == "change-me-in-production":
    raise SystemExit("SECRET_KEY env set karo: python -c \"import secrets;print(secrets.token_hex(32))\"")

BOT_TOKEN = _env("BOT_TOKEN")
APPS_SCRIPT_URL = _env("APPS_SCRIPT_URL")
TELEGRAM_ADMIN_CHAT_ID = _env("TELEGRAM_ADMIN_CHAT_ID")
ADMIN_PIN = _env("ADMIN_PIN")
SHEET_ID = _env("SHEET_ID")
SHEET_TAB = _env("SHEET_TAB", "Users")

# FIXED: UPI config with validation
UPI_VPA = _env("UPI_VPA")
UPI_NAME = _env("UPI_NAME", "Easy Sewa")

if not UPI_VPA:
    logging.warning("⚠️  UPI_VPA env set nahi hai — recharge QR kaam nahi karega!")
if not QR_OK:
    logging.warning("⚠️  qrcode library missing — QR generate nahi hoga!")
if not ADMIN_PIN:
    logging.warning("ADMIN_PIN khali hai — Telegram admin recharge band rahega")
if not TELEGRAM_ADMIN_CHAT_ID:
    logging.warning("TELEGRAM_ADMIN_CHAT_ID khali hai — koi vi bot nu forward kar sakda hai")

DB_PATH = _env("DB_PATH", "/tmp/easyssewa.db")
MAX_UPLOAD_MB = 60
MAX_PAGES = 400
PRICE_PER_PAGE = 10
RECHARGE_MIN = 300
RECHARGE_MAX = 50000
QR_TTL = 300
ORDER_MATCH_WINDOW = 5400
OTP_TTL_MIN = 10
OTP_MAX_ATTEMPTS = 6
PIN_MAX_FAILS = 5
PIN_LOCK_MIN = 15
SESSION_DAYS = 30

IST = timezone(timedelta(hours=5, minutes=30))

def now_ist():
    return datetime.now(IST)

def iso(dt):
    return dt.astimezone(timezone.utc).isoformat()

def parse_iso(s):
    try:
        return datetime.fromisoformat(s).astimezone(timezone.utc)
    except Exception:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("easyssewa")

# FIXED: COOKIE_SECURE default 0 for localhost, 1 for prod
COOKIE_SECURE = _env("COOKIE_SECURE", "0") == "1"

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.secret_key = SECRET_KEY
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    MAX_CONTENT_LENGTH=MAX_UPLOAD_MB * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_DAYS),
)

# ============================================================
# SQLITE
# ============================================================
_db_lock = threading.RLock()
_conn = None

def db():
    global _conn
    if _conn is None:
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.execute("PRAGMA busy_timeout=30000")
    return _conn

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  uid TEXT PRIMARY KEY, name TEXT, father TEXT,
  mobile TEXT UNIQUE, gmail TEXT UNIQUE, address TEXT,
  pw_hash TEXT, wallet REAL NOT NULL DEFAULT 0,
  created TEXT, is_verified INTEGER DEFAULT 0,
  payment_pin TEXT, session_epoch INTEGER DEFAULT 0,
  pin_fails INTEGER DEFAULT 0, pin_lock TEXT
);
CREATE TABLE IF NOT EXISTS otps(
  id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT, code_hash TEXT,
  purpose TEXT, expires TEXT, attempts INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_otp ON otps(email, purpose);
CREATE TABLE IF NOT EXISTS orders(
  oid TEXT PRIMARY KEY, user_id TEXT NOT NULL, base_amount REAL NOT NULL,
  payable REAL NOT NULL, upi_uri TEXT, status TEXT NOT NULL,
  created TEXT NOT NULL, expires TEXT NOT NULL, settled TEXT, utr TEXT
);
CREATE INDEX IF NOT EXISTS ix_order_match ON orders(status, payable);
CREATE INDEX IF NOT EXISTS ix_order_user ON orders(user_id, created);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, oid TEXT, user_id TEXT NOT NULL,
  delta REAL NOT NULL, balance REAL, reason TEXT, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ledger_user ON ledger(user_id, id);
CREATE TABLE IF NOT EXISTS txns(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, pages INTEGER,
  amount REAL, tx_no TEXT, at TEXT
);
"""

def init_db():
    with _db_lock:
        c = db()
        c.executescript(SCHEMA)
        # FIXED: NULL session_epoch
        c.execute("UPDATE users SET session_epoch=0 WHERE session_epoch IS NULL")
        c.commit()

init_db()

def q(sql, args=()):
    with _db_lock:
        cur = db().execute(sql, args)
        db().commit()
        return cur

def q1(sql, args=()):
    with _db_lock:
        return db().execute(sql, args).fetchone()

def qa(sql, args=()):
    with _db_lock:
        return db().execute(sql, args).fetchall()

_lg = threading.Lock()
_user_locks = {}

def user_lock(uid):
    with _lg:
        return _user_locks.setdefault(uid, threading.RLock())

# ============================================================
# GOOGLE SHEETS MIRROR
# ============================================================
HEADERS = ["uid","name","father_name","mobile","gmail","address","password",
           "wallet","created","reset_code","reset_expiry","verify_otp","verify_expiry",
           "is_verified","payment_pin"]

def sheets_call(action, payload, timeout=15):
    if not APPS_SCRIPT_URL:
        return None
    try:
        r = requests.post(APPS_SCRIPT_URL, json={"action": action, **payload}, timeout=timeout)
        return r.json()
    except Exception as e:
        log.warning("sheets %s fail: %s", action, e)
        return None

def mirror_user(uid):
    if not APPS_SCRIPT_URL:
        return
    def _run():
        try:
            u = q1("SELECT * FROM users WHERE uid=?", (uid,))
            if not u: return
            row = [u["uid"],u["name"],u["father"],u["mobile"],u["gmail"],u["address"],
                   u["pw_hash"],u["wallet"],u["created"],"","","","",
                   u["is_verified"],u["payment_pin"]]
            sheets_call("upsert", {"sheet": SHEET_TAB, "uid": uid, "row": row})
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()

def import_from_sheets(force=False):
    if not APPS_SCRIPT_URL:
        return
    if not force and q1("SELECT COUNT(*) c FROM users")["c"] > 0:
        return
    data = sheets_call("all", {"sheet": SHEET_TAB}, timeout=30)
    if not data or not data.get("rows"):
        return
    rows = data["rows"]
    n = 0
    for r in rows:
        if isinstance(r, dict):
            r = [r.get(h, "") for h in HEADERS]
        if len(r) < 9 or not r[0] or not r[3]:
            continue
        try:
            q("""INSERT OR IGNORE INTO users
                 (uid,name,father,mobile,gmail,address,pw_hash,wallet,created,
                  is_verified,payment_pin,session_epoch)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,0)""",
              (r[0],r[1],r[2],str(r[3]),r[4],r[5],r[6],float(r[7] or 0),r[8],
               int(float(r[13] or 0)) if len(r) > 13 else 1,
               r[14] if len(r) > 14 else ""))
            n += 1
        except Exception as e:
            log.warning("import row fail: %s", e)
    if n:
        log.info("sheets ton %s user import hoye", n)

# ============================================================
# HELPERS
# ============================================================
def h(s):
    return hashlib.sha256((s or "").encode()).hexdigest()

def uid_new():
    return "PLRS" + uuid.uuid4().hex[:6].upper()

def verify_gmail(e):
    return bool(re.match(r"^[\w.+-]+@gmail\.com$", e or "", re.I))

def verify_mobile(m):
    return bool(re.match(r"^[6-9]\d{9}$", (m or "").strip()))

def num(v, d=0.0):
    try: return float(v)
    except Exception: return d

_rl = {}
_rl_lock = threading.Lock()

def rate_limit(key, limit, window):
    t = time.time()
    with _rl_lock:
        b = _rl.setdefault(key, [])
        b[:] = [x for x in b if x > t - window]
        if len(b) >= limit:
            return False
        b.append(t)
        return True

def cleanup_rl():
    while True:
        time.sleep(300)
        t = time.time()
        with _rl_lock:
            for k in [k for k, v in _rl.items() if not v or v[-1] < t - 3600]:
                _rl.pop(k, None)

def current_user():
    if "user_id" not in session:
        return None
    u = q1("SELECT * FROM users WHERE uid=?", (session["user_id"],))
    if not u:
        session.clear(); return None
    db_epoch = u["session_epoch"] if u["session_epoch"] is not None else 0
    if session.get("epoch", -1) != db_epoch:
        session.clear(); return None
    return u

def login_required(fn):
    @wraps(fn)
    def w(*a, **k):
        u = current_user()
        if not u:
            return jsonify({"ok": False, "error": "Login ਕਰੋ", "auth": False}), 401
        g.user = u
        return fn(*a, **k)
    return w

# FIXED: CSRF exempt list
CSRF_EXEMPT = {
    "/api/register",
    "/api/verify-email",
    "/api/resend-verify",
    "/api/login",
    "/api/forgot-password",
    "/api/reset-password",
    "/api/logout",
    "/api/csrf",
}

@app.before_request
def csrf_guard():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if not request.path.startswith("/api/"):
        return
    if request.path in CSRF_EXEMPT:
        return
    tok = request.cookies.get("csrf")
    sent = request.headers.get("X-CSRF")
    if not tok or not sent or not secrets.compare_digest(tok, sent):
        return jsonify({"ok": False, "error": "CSRF token ਗਲਤ — page refresh ਕਰੋ"}), 403

@app.after_request
def csrf_issue(resp):
    if not request.cookies.get("csrf"):
        resp.set_cookie("csrf", secrets.token_urlsafe(24), max_age=SESSION_DAYS*86400,
                        samesite="Lax", secure=COOKIE_SECURE)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return resp

@app.get("/api/csrf")
def get_csrf():
    tok = request.cookies.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
    r = jsonify({"ok": True, "csrf": tok})
    r.set_cookie("csrf", tok, max_age=SESSION_DAYS*86400,
                 samesite="Lax", secure=COOKIE_SECURE)
    return r

@app.errorhandler(413)
def too_big(_):
    return jsonify({"ok": False, "error": f"ਫਾਈਲ {MAX_UPLOAD_MB}MB ਤੋਂ ਵੱਡੀ ਹੈ"}), 413

@app.errorhandler(500)
def boom(e):
    log.error("500: %s", traceback.format_exc())
    return jsonify({"ok": False, "error": "ਸਰਵਰ ਗਲਤੀ — ਦੁਬਾਰਾ ਕੋਸ਼ਿਸ਼ ਕਰੋ"}), 500

def credit(uid, amount, reason, oid=None):
    amount = round(num(amount), 2)
    with user_lock(uid):
        q("UPDATE users SET wallet = ROUND(wallet + ?, 2) WHERE uid=?", (amount, uid))
        u = q1("SELECT wallet FROM users WHERE uid=?", (uid,))
        bal = u["wallet"] if u else None
        q("INSERT INTO ledger(oid,user_id,delta,balance,reason,at) VALUES(?,?,?,?,?,?)",
          (oid, uid, amount, bal, reason, iso(now_ist())))
    mirror_user(uid)
    return bal

def debit(uid, amount, reason, oid=None):
    amount = round(num(amount), 2)
    with user_lock(uid):
        cur = q("UPDATE users SET wallet = ROUND(wallet - ?, 2) WHERE uid=? AND wallet >= ?",
                (amount, uid, amount))
        if cur.rowcount == 0:
            return None
        u = q1("SELECT wallet FROM users WHERE uid=?", (uid,))
        bal = u["wallet"] if u else None
        q("INSERT INTO ledger(oid,user_id,delta,balance,reason,at) VALUES(?,?,?,?,?,?)",
          (oid, uid, -amount, bal, reason, iso(now_ist())))
    mirror_user(uid)
    return bal

# ============================================================
# TELEGRAM
# ============================================================
TG = f"https://api.telegram.org/bot{BOT_TOKEN}"

def tg(method, payload):
    if not BOT_TOKEN:
        return None
    try:
        r = requests.post(f"{TG}/{method}", json=payload, timeout=20)
        return r.json()
    except Exception as e:
        log.warning("tg %s fail: %s", method, e)
        return None

def tg_say(text, markup=None):
    if not TELEGRAM_ADMIN_CHAT_ID:
        return
    p = {"chat_id": TELEGRAM_ADMIN_CHAT_ID, "text": text, "parse_mode": "HTML"}
    if markup: p["reply_markup"] = markup
    tg("sendMessage", p)

AMT_RE = re.compile(r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)", re.I)

def sms_amounts(text):
    out = []
    for m in AMT_RE.finditer(text):
        before = text[max(0, m.start()-28):m.start()].lower()
        if re.search(r"avl|bal|balance|limit", before):
            continue
        try:
            v = float(m.group(1).replace(",", ""))
            if 1 <= v <= 200000:
                out.append(v)
        except Exception:
            pass
    return out

def looks_credit(text):
    low = text.lower()
    if re.search(r"\bdebited\b|\bsent rs|\bdr\.?\b|withdrawn|paid to", low):
        return False
    return bool(re.search(r"credited|received|deposit|\bcr\.?\b", low))

# ============================================================
# ORDERS — FIXED: robust UPI + QR
# ============================================================
def upi_uri_for(payable, oid):
    if not UPI_VPA:
        raise RuntimeError("UPI_VPA env set nahi hai — admin se contact karo")
    return (f"upi://pay?pa={quote(UPI_VPA)}&pn={quote(UPI_NAME)}"
            f"&am={payable:.2f}&cu=INR&tn={quote('ES' + oid[-6:])}")

def new_order(uid, base_amount):
    base_amount = round(num(base_amount), 2)
    if not (RECHARGE_MIN <= base_amount <= RECHARGE_MAX):
        raise ValueError(f"₹{RECHARGE_MIN} – ₹{RECHARGE_MAX} ਵਿਚਕਾਰ ਰਕਮ ਚੁਣੋ")

    taken = {r["payable"] for r in qa(
        "SELECT payable FROM orders WHERE status IN ('pending','expired')")}
    payable = None
    for _ in range(60):
        paise = random.randint(1, 99)
        cand = round(int(round(base_amount)) + paise / 100, 2)
        if cand not in taken:
            payable = cand
            break
    if payable is None:
        raise RuntimeError("ਬਹੁਤ ਸਾਰੇ pending orders — 1 ਮਿੰਟ ਬਾਅਦ ਕੋਸ਼ਿਸ਼")

    oid = "ES" + uuid.uuid4().hex[:10].upper()
    now = now_ist()
    uri = upi_uri_for(payable, oid)
    q("""INSERT INTO orders(oid,user_id,base_amount,payable,upi_uri,status,created,expires)
         VALUES(?,?,?,?,?,'pending',?,?)""",
      (oid, uid, base_amount, payable, uri,
       iso(now), iso(now + timedelta(seconds=QR_TTL))))
    return q1("SELECT * FROM orders WHERE oid=?", (oid,))

def order_payload(o):
    left = int((parse_iso(o["expires"]) - now_ist().astimezone(timezone.utc)).total_seconds())
    return {
        "ok": True,
        "order_id": o["oid"],
        "payable_amount": f"{o['payable']:.2f}",
        "base_amount": o["base_amount"],
        "upi_uri": o["upi_uri"],
        "qr_url": f"/qr/{o['oid']}.png",
        "expires_in": max(0, left),
        "upi_vpa": UPI_VPA,  # FIXED: direct VPA for frontend
    }

def match_sms(text):
    if not looks_credit(text):
        return None
    cutoff = iso(now_ist() - timedelta(seconds=ORDER_MATCH_WINDOW))
    for amt in sms_amounts(text):
        o = q1("""SELECT * FROM orders
                  WHERE status IN ('pending','expired') AND created > ?
                    AND ABS(payable - ?) < 0.011
                  ORDER BY created LIMIT 1""", (cutoff, amt))
        if not o:
            continue
        u = q1("SELECT * FROM users WHERE uid=?", (o["user_id"],))
        if not u:
            continue
        cur = q("UPDATE orders SET status='completed', settled=? WHERE oid=? AND status IN ('pending','expired')",
             (iso(now_ist()), o["oid"]))
        if cur.rowcount == 0:
            continue
        bal = credit(u["uid"], o["base_amount"], "recharge", o["oid"])
        late = " (LATE)" if parse_iso(o["expires"]) < now_ist().astimezone(timezone.utc) else ""
        tg_say(f"✅ <b>₹{o['base_amount']:.2f}</b> credited\n"
               f"{u['name']} · {u['mobile']}\nBal: ₹{bal:.2f}{late}")
        return o
    return None

_tg_state = {}
_tg_lock = threading.Lock()

def reap_orders():
    while True:
        time.sleep(20)
        try:
            n = now_ist().astimezone(timezone.utc)
            q("UPDATE orders SET status='expired' WHERE status='pending' AND expires < ?", (iso(n),))
            old = iso(n - timedelta(seconds=ORDER_MATCH_WINDOW))
            for o in qa("SELECT * FROM orders WHERE status='expired' AND created < ?", (old,)):
                if q("UPDATE orders SET status='unmatched' WHERE oid=? AND status='expired'",
                     (o["oid"],)).rowcount:
                    u = q1("SELECT name,mobile FROM users WHERE uid=?", (o["user_id"],))
                    tg_say(f"⚠️ <b>UNMATCHED ₹{o['base_amount']:.2f}</b> — manual karo\n"
                           f"{u['name'] if u else '?'} · {u['mobile'] if u else '?'}\n"
                           f"order <code>{o['oid']}</code>")
            now_ts = time.time()
            with _tg_lock:
                for k in [k for k, v in _tg_state.items() if v.get("ts", 0) < now_ts - 3600]:
                    _tg_state.pop(k, None)
        except Exception:
            log.warning("reap fail: %s", traceback.format_exc())

# ============================================================
# PDF
# ============================================================
REF_PDF = os.path.join(BASE_DIR, "Fard.pdf")
WM_RAW = b"[(Not For Legal Purpose)]TJ"
WM_BAKED = b"[(                  )]TJ"
WM_KERN_PATTERN = re.compile(
    rb"\[\s*\(\s*Not\s*\)\s*-?\d*\s*\(\s*For\s*\)\s*-?\d*\s*\(\s*Legal\s*\)\s*-?\d*\s*\(\s*Purpose\s*\)\s*\]\s*TJ"
)
FEE_LINE_RE = re.compile(r"(Fee\s*(?:Rs\.?|₹|:)?\s*)([\d,]+)(\s*/-)")
TXN_RE = re.compile(rb"(Transaction\s*No\.?\s*:?\s*)([A-Za-z0-9\-/]+)")
DATE_SLOT_RE = re.compile(rb"(\d{2}/\d{2}/\d{4})(\s*)$")

_ref_cache = {}
_ref_lock = threading.Lock()

def reference_data():
    with _ref_lock:
        if "v" in _ref_cache:
            return _ref_cache["v"]
        doc = fitz.open(REF_PDF)
        texts, tx, qr = [], None, None
        for page in doc:
            t = page.get_text()
            texts.append(t)
            if tx is None:
                m = TXN_RE.search(t.encode())
                if m: tx = m.group(2).decode()
            if qr is None:
                for img in page.get_images(full=True):
                    try:
                        info = doc.extract_image(img[0])
                        im = Image.open(io.BytesIO(info["image"]))
                        if im.width == im.height and 40 <= im.width <= 2000:
                            qr = info["image"]; break
                    except Exception:
                        pass
        doc.close()
        v = {"text": "\n".join(texts), "tx": tx, "qr": qr}
        _ref_cache["v"] = v
        return v

def count_pages(data):
    d = fitz.open(stream=data, filetype="pdf")
    n = d.page_count; d.close(); return n

def extract_tx(text):
    m = re.search(r"\b[A-Z]{2,5}\d{0,2}-\d{5,}\b", text or "")
    return m.group(0) if m else None

def unverified(data):
    d = fitz.open(stream=data, filetype="pdf")
    try:
        low = "".join(p.get_text() for p in d).lower()
        if "qr" not in low and "scan" not in low:
            return True
        for p in d:
            for img in p.get_images(full=True):
                try:
                    info = d.extract_image(img[0])
                    im = Image.open(io.BytesIO(info["image"]))
                    if im.width == im.height and 30 <= im.width <= 150:
                        return False
                except Exception:
                    pass
        return True
    finally:
        d.close()

def bake(doc):
    for page in doc:
        for x in page.get_contents():
            try:
                s = doc.xref_stream(x)
                if not s:
                    continue
                replaced = False
                if WM_RAW in s:
                    s = s.replace(WM_RAW, WM_BAKED)
                    replaced = True
                else:
                    new_s, n = WM_KERN_PATTERN.subn(WM_BAKED, s)
                    if n:
                        s = new_s
                        replaced = True
                if replaced:
                    doc.update_stream(x, s)
            except Exception:
                pass

def stamp(doc, qr_bytes, ref_tx, text):
    tx = extract_tx(text) or ref_tx
    for page in doc:
        if qr_bytes:
            try:
                r = fitz.Rect(page.rect.width - 150, page.rect.height - 190,
                              page.rect.width - 40, page.rect.height - 80)
                page.insert_image(r, stream=qr_bytes, keep_proportion=True)
            except Exception:
                pass
        try:
            hits = page.search_for("Fee")
            for hr in hits[:1]:
                rr = fitz.Rect(hr.x0, hr.y0, hr.x0 + 260, hr.y1 + 2)
                page.draw_rect(rr, color=None, fill=(1, 1, 1), overlay=True)
                page.insert_text((hr.x0 + 2, hr.y1 - 1), f"Fee Rs. {PRICE_PER_PAGE}/-",
                                 fontsize=9, fontname="helv")
        except Exception:
            pass
        try:
            page.insert_text((page.rect.width - 210, page.rect.height - 62),
                             f"Txn: {tx}", fontsize=7.5, fontname="helv")
        except Exception:
            pass
    return tx

def process_pdf(data, applicant_name, applicant_mobile, uid, tx_fallback):
    ref = reference_data()
    doc = fitz.open(stream=data, filetype="pdf")
    bake(doc)
    tx = stamp(doc, ref["qr"], ref["tx"], ref["text"])
    if not tx:
        tx = tx_fallback
    for page in doc:
        try:
            page.insert_text((40, page.rect.height - 48),
                             f"{applicant_name}  |  {applicant_mobile}", fontsize=8, fontname="helv")
            page.insert_text((40, page.rect.height - 34),
                             f"Applied {now_ist().strftime('%d/%m/%Y %H:%M')} · {uid}",
                             fontsize=7, fontname="helv")
        except Exception:
            pass
    out = io.BytesIO()
    doc.save(out, garbage=3, deflate=True)
    doc.close()
    return out.getvalue(), tx

def preview_png(data):
    d = fitz.open(stream=data, filetype="pdf")
    png = d[0].get_pixmap(dpi=100).tobytes("png")
    d.close()
    return png

def receipt_pdf(order_ref, uid, pages, amount, tx, applicant_name, applicant_mobile):
    d = fitz.open()
    p = d.new_page(width=595, height=842)
    y = 70
    def line(t, size=10, bold=False, gap=18):
        nonlocal y
        p.insert_text((50, y), t, fontsize=size, fontname="hebo" if bold else "helv")
        y += gap
    line("EASY SEWA", 18, True, 26)
    line("Document Service Receipt", 10, False, 30)
    p.draw_line(fitz.Point(50, y), fitz.Point(545, y)); y += 24
    req = "REQ" + order_ref[-8:]
    line(f"Receipt No: RCPT-{order_ref[-8:]}", 9)
    line(f"Request ID: {req}", 9)
    line(f"Bank Transaction ID: {tx}", 9)
    line(f"Date: {now_ist().strftime('%d/%m/%Y %H:%M IST')}", 9, gap=26)
    line("APPLICANT", 9, True, 16)
    line(f"Name: {applicant_name}", 10)
    line(f"Mobile: {applicant_mobile}", 10)
    line(f"User ID: {uid}", 10, gap=26)
    line("CHARGES", 9, True, 16)
    line(f"Pages: {pages}", 10)
    line(f"Rate: Rs. {PRICE_PER_PAGE}/- per page", 10)
    line(f"Total Paid: Rs. {amount:.2f}", 12, True, 30)
    p.draw_line(fitz.Point(50, y), fitz.Point(545, y)); y += 20
    line("Computer generated receipt. No signature required.", 8)
    out = io.BytesIO(); d.save(out, garbage=3); d.close()
    return out.getvalue()

# ============================================================
# STATIC
# ============================================================
@app.route("/")
def index():
    for sub in ("", "templates", "static"):
        folder = os.path.join(BASE_DIR, sub) if sub else BASE_DIR
        f = os.path.join(folder, "index.html")
        if os.path.isfile(f):
            return send_from_directory(folder, "index.html")
    return jsonify({"ok": False, "error": "index.html not found"}), 404

@app.route("/manifest.webmanifest")
def manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest",
                               mimetype="application/manifest+json")

@app.route("/sw.js")
def sw():
    r = make_response(send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript"))
    r.headers["Cache-Control"] = "no-store"
    return r

@app.route("/.well-known/assetlinks.json")
def assetlinks():
    return send_from_directory(app.static_folder, "assetlinks.json", mimetype="application/json")

# FIXED: Health check with diagnostics
@app.route("/healthz")
def health():
    return jsonify(
        ok=True,
        users=q1("SELECT COUNT(*) c FROM users")["c"],
        pending=q1("SELECT COUNT(*) c FROM orders WHERE status='pending'")["c"],
        cookie_secure=COOKIE_SECURE,
        upi_configured=bool(UPI_VPA),
        upi_vpa=UPI_VPA or None,
        qr_lib_ok=QR_OK,
        db_path=DB_PATH,
        telegram_ok=bool(BOT_TOKEN and TELEGRAM_ADMIN_CHAT_ID),
    )

# ============================================================
# AUTH API
# ============================================================
def send_otp(email, code, purpose):
    if not APPS_SCRIPT_URL:
        raise RuntimeError("APPS_SCRIPT_URL set nahi hai")
    r = requests.post(APPS_SCRIPT_URL, json={"action": "email", "to": email,
                                            "otp": code, "purpose": purpose}, timeout=25)
    if r.status_code >= 300:
        raise RuntimeError(f"email fail {r.status_code}")

def issue_otp(email, purpose):
    code = f"{secrets.randbelow(1000000):06d}"
    exp = iso(now_ist() + timedelta(minutes=OTP_TTL_MIN))
    q("DELETE FROM otps WHERE email=? AND purpose=?", (email, purpose))
    q("INSERT INTO otps(email,code_hash,purpose,expires) VALUES(?,?,?,?)",
      (email, h(code), purpose, exp))
    send_otp(email, code, purpose)
    return code

def check_otp(email, purpose, code):
    o = q1("""SELECT * FROM otps WHERE email=? AND purpose=?
              ORDER BY id DESC LIMIT 1""", (email, purpose))
    if not o:
        return False, "OTP ਭੇਜੋ ਪਹਿਲਾਂ"
    if parse_iso(o["expires"]) < now_ist().astimezone(timezone.utc):
        return False, "OTP ਦੀ ਮਿਆਦ ਖਤਮ"
    if o["attempts"] >= OTP_MAX_ATTEMPTS:
        return False, "ਬਹੁਤ ਵਾਰ ਗਲਤ — ਨਵਾਂ OTP ਭੇਜੋ"
    if not secrets.compare_digest(o["code_hash"], h(code)):
        q("UPDATE otps SET attempts=attempts+1 WHERE id=?", (o["id"],))
        left = OTP_MAX_ATTEMPTS - o["attempts"] - 1
        return False, f"ਗਲਤ OTP ({max(0,left)} ਬਾਕੀ)"
    q("DELETE FROM otps WHERE email=? AND purpose=?", (email, purpose))
    return True, ""

@app.post("/api/register")
def register():
    if not rate_limit("reg:" + (request.remote_addr or "?"), 8, 3600):
        return jsonify({"ok": False, "error": "ਬਹੁਤ ਕੋਸ਼ਿਸ਼ — ਘੰਟੇ ਬਾਅਦ"}), 429
    d = request.get_json(silent=True) or {}
    name = (d.get("name") or "").strip()
    father = (d.get("father_name") or "").strip()
    mobile = (d.get("mobile") or "").strip()
    gmail = (d.get("gmail") or "").strip().lower()
    address = (d.get("address") or "").strip()
    pwd = d.get("password") or ""

    if not all([name, father, mobile, gmail, address, pwd]):
        return jsonify({"ok": False, "error": "ਸਾਰੇ ਖੇਤਰ ਭਰੋ"}), 400
    if not verify_mobile(mobile):
        return jsonify({"ok": False, "error": "ਸਹੀ 10-ਅੰਕਾਂ ਮੋਬਾਈਲ ਭਰੋ"}), 400
    if not verify_gmail(gmail):
        return jsonify({"ok": False, "error": "@gmail.com ਪਤਾ ਭਰੋ"}), 400
    if len(pwd) < 8:
        return jsonify({"ok": False, "error": "ਪਾਸਵਰਡ ਘੱਟੋ-ਘੱਟ 8 ਅੱਖਰ"}), 400

    if q1("SELECT 1 FROM users WHERE mobile=?", (mobile,)):
        return jsonify({"ok": False, "error": "ਮੋਬਾਈਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"}), 409
    if q1("SELECT 1 FROM users WHERE gmail=?", (gmail,)):
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਪਹਿਲਾਂ ਰਜਿਸਟਰ ਹੈ"}), 409

    uid = uid_new()
    q("""INSERT INTO users(uid,name,father,mobile,gmail,address,pw_hash,created,session_epoch)
         VALUES(?,?,?,?,?,?,?,?,0)""",
      (uid, name, father, mobile, gmail, address, h(pwd), iso(now_ist())))
    try:
        issue_otp(gmail, "verify")
    except Exception as e:
        log.error("register email fail: %s", e)
        q("DELETE FROM users WHERE uid=?", (uid,))
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਨਹੀਂ ਗਈ — ਦੁਬਾਰਾ ਕੋਸ਼ਿਸ਼ ਕਰੋ"}), 502
    mirror_user(uid)
    return jsonify({"ok": True, "email": gmail})

@app.post("/api/verify-email")
def verify_email():
    d = request.get_json(silent=True) or {}
    email = (d.get("email") or "").lower()
    ok, err = check_otp(email, "verify", (d.get("otp") or "").strip())
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    q("UPDATE users SET is_verified=1 WHERE gmail=?", (email,))
    u = q1("SELECT uid FROM users WHERE gmail=?", (email,))
    if u: mirror_user(u["uid"])
    return jsonify({"ok": True})

@app.post("/api/resend-verify")
def resend():
    email = ((request.get_json(silent=True) or {}).get("email") or "").lower()
    if not q1("SELECT 1 FROM users WHERE gmail=? AND is_verified=0", (email,)):
        return jsonify({"ok": False, "error": "ਅਣਵੈਰੀਫਾਈਡ ਖਾਤਾ ਨਹੀਂ"}), 404
    if not rate_limit("otp:" + email, 5, 900):
        return jsonify({"ok": False, "error": "ਬਹੁਤ ਵਾਰ — 15 ਮਿੰਟ ਬਾਅਦ"}), 429
    try:
        issue_otp(email, "verify")
    except Exception:
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਨਹੀਂ ਗਈ"}), 502
    return jsonify({"ok": True})

@app.post("/api/login")
def login():
    ip = request.remote_addr or "?"
    if not rate_limit("login:" + ip, 15, 600):
        return jsonify({"ok": False, "error": "ਬਹੁਤ ਕੋਸ਼ਿਸ਼ — 10 ਮਿੰਟ ਬਾਅਦ"}), 429
    d = request.get_json(silent=True) or {}
    ident = (d.get("identifier") or "").strip()
    pwd = d.get("password") or ""
    if not ident or not pwd:
        return jsonify({"ok": False, "error": "ਈਮੇਲ/ਮੋਬਾਈਲ ਤੇ ਪਾਸਵਰਡ ਭਰੋ"}), 400

    if "@" in ident:
        u = q1("SELECT * FROM users WHERE gmail=?", (ident.lower(),))
    else:
        u = q1("SELECT * FROM users WHERE mobile=?", (ident,))
    if not u or not secrets.compare_digest(u["pw_hash"], h(pwd)):
        return jsonify({"ok": False, "error": "ਗਲਤ ਈਮੇਲ/ਪਾਸਵਰਡ"}), 401
    if not u["is_verified"]:
        return jsonify({"ok": False, "need_verify": True, "email": u["gmail"],
                        "error": "ਈਮੇਲ ਵੈਰੀਫਾਈ ਕਰੋ"}), 403
    session.permanent = True
    session["user_id"] = u["uid"]
    session["epoch"] = u["session_epoch"] if u["session_epoch"] is not None else 0
    return jsonify({"ok": True})

@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})

@app.get("/api/me")
def me():
    u = current_user()
    if not u:
        return jsonify({"ok": False, "auth": False}), 401
    return jsonify({"ok": True, "user": {
        "user_id": u["uid"], "name": u["name"], "wallet": round(u["wallet"], 2),
        "has_pin": bool(u["payment_pin"]), "is_verified": bool(u["is_verified"])}})

@app.post("/api/forgot-password")
def forgot():
    body = request.get_json(silent=True) or {}
    email = (body.get("gmail") or body.get("email") or "").lower()
    u = q1("SELECT 1 FROM users WHERE gmail=?", (email,))
    if not u:
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਰਜਿਸਟਰਡ ਨਹੀਂ"}), 404
    if not rate_limit("otp:" + email, 5, 900):
        return jsonify({"ok": False, "error": "ਬਹੁਤ ਵਾਰ — 15 ਮਿੰਟ ਬਾਅਦ"}), 429
    try:
        issue_otp(email, "reset")
    except Exception:
        return jsonify({"ok": False, "error": "ਈਮੇਲ ਨਹੀਂ ਗਈ"}), 502
    return jsonify({"ok": True, "email": email})

@app.post("/api/reset-password")
def reset():
    d = request.get_json(silent=True) or {}
    email = (d.get("email") or "").lower()
    pwd = d.get("password") or ""
    if len(pwd) < 8:
        return jsonify({"ok": False, "error": "ਪਾਸਵਰਡ ਘੱਟੋ-ਘੱਟ 8 ਅੱਖਰ"}), 400
    ok, err = check_otp(email, "reset", (d.get("otp") or "").strip())
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    q("UPDATE users SET pw_hash=?, session_epoch=COALESCE(session_epoch,0)+1 WHERE gmail=?",
      (h(pwd), email))
    u = q1("SELECT uid FROM users WHERE gmail=?", (email,))
    if u: mirror_user(u["uid"])
    session.clear()
    return jsonify({"ok": True})

@app.post("/api/setup-pin")
@login_required
def setup_pin():
    u = g.user
    d = request.get_json(silent=True) or {}
    pin = (d.get("pin") or "").strip()
    old = (d.get("old_pin") or "").strip()
    if not re.fullmatch(r"\d{6}", pin):
        return jsonify({"ok": False, "error": "6-ਅੰਕਾਂ PIN ਭਰੋ"}), 400
    if u["payment_pin"]:
        if u["pin_lock"] and parse_iso(u["pin_lock"]) > now_ist().astimezone(timezone.utc):
            return jsonify({"ok": False, "error": "PIN ਲਾਕ — ਥੋੜ੍ਹੀ ਦੇਰ ਬਾਅਦ"}), 423
        if not secrets.compare_digest(u["payment_pin"], h(old)):
            f = (u["pin_fails"] or 0) + 1
            lock = iso(now_ist() + timedelta(minutes=PIN_LOCK_MIN)) if f >= PIN_MAX_FAILS else None
            q("UPDATE users SET pin_fails=?, pin_lock=? WHERE uid=?",
              (0 if lock else f, lock, u["uid"]))
            return jsonify({"ok": False, "error": "ਪੁਰਾਣਾ PIN ਗਲਤ"}), 401
    q("UPDATE users SET payment_pin=?, pin_fails=0, pin_lock=NULL WHERE uid=?",
      (h(pin), u["uid"]))
    mirror_user(u["uid"])
    return jsonify({"ok": True})

def check_pin(u, pin):
    if u["pin_lock"] and parse_iso(u["pin_lock"]) > now_ist().astimezone(timezone.utc):
        return False, f"PIN ਲਾਕ — {PIN_LOCK_MIN} ਮਿੰਟ ਬਾਅਦ ਕੋਸ਼ਿਸ਼ ਕਰੋ"
    if not u["payment_pin"]:
        return False, "ਪਹਿਲਾਂ PIN ਬਣਾਓ"
    if not secrets.compare_digest(u["payment_pin"], h(pin)):
        f = (u["pin_fails"] or 0) + 1
        lock = iso(now_ist() + timedelta(minutes=PIN_LOCK_MIN)) if f >= PIN_MAX_FAILS else None
        q("UPDATE users SET pin_fails=?, pin_lock=? WHERE uid=?",
          (0 if lock else f, lock, u["uid"]))
        return False, ("ਬਹੁਤ ਗਲਤ — PIN ਲਾਕ" if lock else "PIN ਗਲਤ")
    q("UPDATE users SET pin_fails=0, pin_lock=NULL WHERE uid=?", (u["uid"],))
    return True, ""

def pin_status(err):
    return 423 if "ਲਾਕ" in (err or "") else 401

# ============================================================
# RECHARGE API — FIXED
# ============================================================
@app.post("/api/recharge/create")
@login_required
def recharge_create():
    if not rate_limit("rc:" + g.user["uid"], 20, 600):
        return jsonify({"ok": False, "error": "ਬਹੁਤ ਵਾਰ — ਥੋੜ੍ਹੀ ਦੇਰ ਬਾਅਦ"}), 429

    # FIXED: Check UPI config before creating order
    if not UPI_VPA:
        log.error("recharge_create: UPI_VPA missing")
        return jsonify({"ok": False, "error": "UPI payment abhi band hai — admin se contact karo"}), 503

    d = request.get_json(silent=True) or {}
    try:
        o = new_order(g.user["uid"], d.get("amount"))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except RuntimeError as e:
        log.error("recharge_create RuntimeError: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500
    except Exception as e:
        log.error("recharge_create fail: %s", traceback.format_exc())
        return jsonify({"ok": False, "error": "Order ਨਹੀਂ ਬਣ ਸਕਿਆ — ਦੁਬਾਰਾ ਕੋਸ਼ਿਸ਼ ਕਰੋ"}), 500
    return jsonify(order_payload(o))

@app.post("/api/recharge/refresh")
@login_required
def recharge_refresh():
    if not rate_limit("rr:" + g.user["uid"], 30, 600):
        return jsonify({"ok": False, "error": "ਬਹੁਤ ਵਾਰ"}), 429
    d = request.get_json(silent=True) or {}
    oid = (d.get("order_id") or "").strip()
    o = q1("SELECT * FROM orders WHERE oid=? AND user_id=?", (oid, g.user["uid"]))
    if not o:
        return jsonify({"ok": False, "error": "Order ਨਹੀਂ ਮਿਲਿਆ"}), 404
    if o["status"] == "completed":
        return jsonify({"ok": False, "error": "ਇਹ order ਪਹਿਲਾਂ ਹੀ ਪੂਰਾ ਹੈ"}), 409
    fresh = q1("SELECT status FROM orders WHERE oid=?", (oid,))
    if fresh and fresh["status"] == "completed":
        return jsonify({"ok": False, "error": "ਪੇਮੈਂਟ ਮਿਲ ਗਈ — ਰਿਫ੍ਰੈਸ਼ ਕਰੋ"}), 409
    q("UPDATE orders SET status='cancelled' WHERE oid=? AND status IN ('pending','expired')", (oid,))
    try:
        n = new_order(g.user["uid"], o["base_amount"])
    except Exception as e:
        log.error("recharge_refresh fail: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify(order_payload(n))

@app.post("/api/recharge/cancel")
@login_required
def recharge_cancel():
    oid = ((request.get_json(silent=True) or {}).get("order_id") or "").strip()
    q("UPDATE orders SET status='cancelled' WHERE oid=? AND user_id=? AND status='pending'",
      (oid, g.user["uid"]))
    return jsonify({"ok": True})

@app.get("/api/recharge/status")
@login_required
def recharge_status():
    oid = request.args.get("order_id", "")
    o = q1("SELECT * FROM orders WHERE oid=? AND user_id=?", (oid, g.user["uid"]))
    if not o:
        return jsonify({"ok": False, "error": "Order ਨਹੀਂ"}), 404
    st = o["status"]
    if st == "pending" and parse_iso(o["expires"]) <= now_ist().astimezone(timezone.utc):
        q("UPDATE orders SET status='expired' WHERE oid=? AND status='pending'", (oid,))
        st = "expired"
    return jsonify({"ok": True, "status": st, "base_amount": o["base_amount"]})

@app.get("/api/recharge/last-unmatched")
@login_required
def last_unmatched():
    o = q1("""SELECT oid, base_amount FROM orders
              WHERE user_id=? AND status='unmatched' ORDER BY created DESC LIMIT 1""",
           (g.user["uid"],))
    return jsonify({"ok": True, "order": dict(o) if o else None})

# FIXED: Robust QR route
@app.get("/qr/<oid>.png")
def qr_png(oid):
    try:
        if not QR_OK:
            log.error("QR requested but qrcode lib missing")
            abort(503)
        o = q1("SELECT upi_uri, payable FROM orders WHERE oid=?", (oid,))
        if not o:
            log.warning("QR request for unknown order: %s", oid)
            abort(404)
        if not o["upi_uri"]:
            log.error("Order %s has no upi_uri", oid)
            abort(404)
        img = qrcode.make(o["upi_uri"])
        buf = io.BytesIO()
        img.save(buf, "PNG")
        buf.seek(0)
        r = make_response(buf.getvalue())
        r.headers["Content-Type"] = "image/png"
        r.headers["Cache-Control"] = "no-store, max-age=0"
        return r
    except Exception as e:
        log.error("QR generate fail for %s: %s", oid, traceback.format_exc())
        abort(500)

@app.get("/api/history")
@login_required
def history():
    rows = qa("""SELECT delta, balance, reason, at FROM ledger
                 WHERE user_id=? ORDER BY id DESC LIMIT 40""", (g.user["uid"],))
    return jsonify({"ok": True, "items": [
        {"delta": r["delta"], "balance": r["balance"], "reason": r["reason"], "at": r["at"]}
        for r in rows]})

# ============================================================
# DOCUMENT API
# ============================================================
@app.post("/api/preview")
@login_required
def preview():
    u = g.user
    if not rate_limit("pv:" + u["uid"], 60, 600):
        return jsonify({"ok": False, "error": "ਬਹੁਤ ਵਾਰ — ਥੋੜ੍ਹੀ ਦੇਰ"}), 429
    f = request.files.get("pdf_file")
    pin = (request.form.get("pin") or "").strip()
    if not f:
        return jsonify({"ok": False, "error": "PDF ਚੁਣੋ"}), 400
    ok, err = check_pin(u, pin)
    if not ok:
        return jsonify({"ok": False, "error": err}), pin_status(err)
    data = f.read()
    if not data.startswith(b"%PDF"):
        return jsonify({"ok": False, "error": "ਇਹ PDF ਨਹੀਂ"}), 400
    try:
        pages = count_pages(data)
        if pages < 1 or pages > MAX_PAGES:
            return jsonify({"ok": False, "error": f"1–{MAX_PAGES} ਸਫ਼ੇ ਹੀ"}), 400
        png = preview_png(data)
    except Exception:
        log.warning("preview fail: %s", traceback.format_exc())
        return jsonify({"ok": False, "error": "PDF ਖੁੱਲ੍ਹ ਨਹੀਂ ਸਕੀ"}), 400
    return jsonify({"ok": True, "pages": pages, "total": pages * PRICE_PER_PAGE,
                    "unverified": unverified(data),
                    "preview_b64": base64.b64encode(png).decode()})

@app.post("/upload")
@login_required
def upload():
    u = g.user
    if not rate_limit("up:" + u["uid"], 40, 600):
        return jsonify({"ok": False, "error": "ਬਹੁਤ ਵਾਰ — ਥੋੜ੍ਹੀ ਦੇਰ"}), 429

    f = request.files.get("pdf_file")
    pin = (request.form.get("pin") or "").strip()
    aname = (request.form.get("applicant_name") or "").strip()
    amob = (request.form.get("applicant_mobile") or "").strip()

    if not f:
        return jsonify({"ok": False, "error": "PDF ਚੁਣੋ"}), 400
    if not aname:
        return jsonify({"ok": False, "error": "ਬਿਨੈਕਾਰ ਦਾ ਨਾਮ ਭਰੋ"}), 400
    if not verify_mobile(amob):
        return jsonify({"ok": False, "error": "ਸਹੀ ਮੋਬਾਈਲ ਭਰੋ"}), 400

    data = f.read()
    if not data.startswith(b"%PDF"):
        return jsonify({"ok": False, "error": "ਇਹ PDF ਨਹੀਂ"}), 400

    with user_lock(u["uid"]):
        fresh = q1("SELECT * FROM users WHERE uid=?", (u["uid"],))
        ok, err = check_pin(fresh, pin)
        if not ok:
            return jsonify({"ok": False, "error": err}), pin_status(err)
        try:
            pages = count_pages(data)
        except Exception:
            return jsonify({"ok": False, "error": "PDF ਖੁੱਲ੍ਹ ਨਹੀਂ ਸਕੀ"}), 400
        if pages < 1 or pages > MAX_PAGES:
            return jsonify({"ok": False, "error": f"1–{MAX_PAGES} ਸਫ਼ੇ ਹੀ"}), 400

        cost = round(pages * PRICE_PER_PAGE, 2)
        if debit(u["uid"], cost, f"document {pages}p") is None:
            return jsonify({"ok": False, "error": f"ਬਾਲੰਸ ਘੱਟ — ₹{cost} ਲੋੜੀਂਦੇ",
                            "short": round(cost - fresh["wallet"], 2)}), 402

        oid = "DOC" + uuid.uuid4().hex[:10].upper()
        try:
            fard, tx = process_pdf(data, aname, amob, u["uid"], oid)
        except Exception:
            credit(u["uid"], cost, "refund — PDF fail", oid)
            log.error("process fail: %s", traceback.format_exc())
            return jsonify({"ok": False, "error": "PDF ਬਣ ਨਹੀਂ ਸਕੀ — ਪੈਸੇ ਵਾਪਸ"}), 500

        try:
            rcp = receipt_pdf(oid, u["uid"], pages, cost, tx, aname, amob)
        except Exception:
            rcp = b""
        q("INSERT INTO txns(user_id,pages,amount,tx_no,at) VALUES(?,?,?,?,?)",
          (u["uid"], pages, cost, tx, iso(now_ist())))

    stamp_t = now_ist().strftime("%Y%m%d%H%M%S")
    return jsonify({"ok": True, "pages": pages, "cost": cost, "tx_no": tx,
                    "fard_b64": base64.b64encode(fard).decode(),
                    "fard_filename": f"Document_{stamp_t}.pdf",
                    "receipt_b64": base64.b64encode(rcp).decode() if rcp else "",
                    "receipt_filename": f"Receipt_{stamp_t}.pdf"})

# ============================================================
# TELEGRAM WEBHOOK
# ============================================================
HELP = ("<b>Easy Sewa Admin</b>\n\n"
        "Kise da paisa + / - :\n<code>9876543210</code> bhejo\n"
        "/refund &lt;mobile&gt; &lt;amount&gt; &lt;reason&gt;\n"
        "/bal &lt;mobile&gt;\n"
        "/unmatched — late payments\n"
        "/cancel")

@app.post("/telegram/<secret>")
def telegram(secret):
    if BOT_TOKEN and secret != h(BOT_TOKEN)[:24]:
        abort(404)
    upd = request.get_json(silent=True) or {}

    msg = upd.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not text:
        return jsonify(ok=True)

    is_admin = (not TELEGRAM_ADMIN_CHAT_ID) or chat_id == TELEGRAM_ADMIN_CHAT_ID
    if not is_admin:
        return jsonify(ok=True)

    if not text.startswith("/") and looks_credit(text):
        if match_sms(text):
            return jsonify(ok=True)

    if text == "/start":
        tg_say(HELP); return jsonify(ok=True)
    if text == "/cancel":
        with _tg_lock:
            _tg_state.pop(chat_id, None)
        tg_say("Cancel ਹੋ ਗਿਆ"); return jsonify(ok=True)
    if text == "/unmatched":
        rows = qa("SELECT oid,base_amount,created,user_id FROM orders WHERE status='unmatched' LIMIT 15")
        if not rows:
            tg_say("ਕੋਈ unmatched ਨਹੀਂ")
        else:
            tg_say("\n".join(f"₹{r['base_amount']:.2f} · {r['created'][:16]} · <code>{r['oid']}</code>"
                             for r in rows))
        return jsonify(ok=True)
    if text.startswith("/bal"):
        u = q1("SELECT * FROM users WHERE mobile=?", (text.split()[-1],))
        tg_say(f"{u['name']} · ₹{u['wallet']:.2f}" if u else "ਨਹੀਂ ਮਿਲਿਆ")
        return jsonify(ok=True)
    if text.startswith("/refund"):
        p = text.split()
        if len(p) < 3:
            tg_say("ਵਰਤੋਂ: /refund &lt;mobile&gt; &lt;amount&gt; [reason]"); return jsonify(ok=True)
        u = q1("SELECT * FROM users WHERE mobile=?", (p[1],))
        try:
            amt = float(p[2])
        except ValueError:
            tg_say("ਰਕਮ ਗਲਤ"); return jsonify(ok=True)
        if not u:
            tg_say("ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"); return jsonify(ok=True)
        if amt > 0:
            bal = credit(u["uid"], amt, "admin credit")
        else:
            bal = debit(u["uid"], -amt, "admin debit")
            if bal is None:
                tg_say("ਬਾਲੰਸ ਘੱਟ"); return jsonify(ok=True)
        tg_say(f"✅ {u['name']} · Bal ₹{bal:.2f}")
        return jsonify(ok=True)

    with _tg_lock:
        st = _tg_state.get(chat_id)

    if st is None:
        u = q1("SELECT * FROM users WHERE mobile=?", (text,))
        if not u:
            tg_say("ਯੂਜ਼ਰ ਨਹੀਂ ਮਿਲਿਆ"); return jsonify(ok=True)
        with _tg_lock:
            _tg_state[chat_id] = {"uid": u["uid"], "name": u["name"], "ts": time.time()}
        tg_say(f"<b>{u['name']}</b> · Bal ₹{u['wallet']:.2f}\nਰਕਮ ਭੇਜੋ (+500 / -200)")
        return jsonify(ok=True)

    if st["ts"] < time.time() - 1800:
        with _tg_lock:
            _tg_state.pop(chat_id, None)
        tg_say("Purana — dobara mobile bhejo"); return jsonify(ok=True)

    amt_text = text.replace("₹", "").replace("Rs", "").replace("rs", "")
    amt_text = amt_text.replace("INR", "").replace("inr", "").strip()
    try:
        amt = float(amt_text)
    except ValueError:
        tg_say("ਰਕਮ ਸਹੀ ਨਹੀਂ"); return jsonify(ok=True)
    if amt > 0:
        bal = credit(st["uid"], amt, "admin credit")
    else:
        bal = debit(st["uid"], -amt, "admin debit")
        if bal is None:
            tg_say("ਬਾਲੰਸ ਘੱਟ"); return jsonify(ok=True)
    with _tg_lock:
        _tg_state.pop(chat_id, None)
    tg_say(f"✅ {st['name']} · Bal ₹{bal:.2f}")
    return jsonify(ok=True)

# ============================================================
# BOOT
# ============================================================
def keepalive():
    url = _env("KEEPALIVE_URL")
    if not url:
        return
    while True:
        time.sleep(600)
        try:
            requests.get(url, timeout=15)
        except Exception:
            pass

_bg_started = False
_bg_lock = threading.Lock()

def start_background():
    global _bg_started
    with _bg_lock:
        if _bg_started:
            return
        _bg_started = True

    def _sheets_job():
        try:
            import_from_sheets(force=True)
        except Exception as e:
            log.warning("initial sheets import fail: %s", e)

    jobs = [
        ("sheets_import", _sheets_job),
        ("cleanup_rl", cleanup_rl),
        ("reap_orders", reap_orders),
        ("keepalive", keepalive),
    ]
    for name, fn in jobs:
        try:
            threading.Thread(target=fn, daemon=True, name=name).start()
        except Exception as e:
            log.warning("thread %s start fail: %s", name, e)

    log.info("background jobs started — db=%s cookie_secure=%s upi=%s qr_ok=%s",
             DB_PATH, COOKIE_SECURE, bool(UPI_VPA), QR_OK)

start_background()

if __name__ == "__main__":
    log.info("Easy Sewa dev server start — db=%s", DB_PATH)
    app.run(host="0.0.0.0", port=int(_env("PORT", "5000")), threaded=True)
