# -*- coding: utf-8 -*-
"""
telegram_bot.py — Telegram Auto-Recharge + Admin Manual Recharge
================================================================
- Webhook: POST /telegram/webhook
- Auto-recharge: Bank/UPI SMS forward ਹੋਣ 'ਤੇ amount match → wallet credit
- Admin Manual Recharge:
    1) 10-digit mobile ਭੇਜੋ → user details
    2) Amount ਭੇਜੋ
    3) Admin PIN ਭੇਜੋ → wallet credit
- /history <mobile> [dd-mm-yyyy]
- /id, /start, /cancel
"""

import re
import time
import traceback
from datetime import datetime

import requests
from flask import request

from config import (
    app,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_ADMIN_CHAT_ID,
    ADMIN_PIN,
    now_ist,
)
from sheets_db import (
    find_user_by_mobile,
    find_user_by_id,
    update_wallet,
    log_transaction,
    get_transactions_sheet,
)
from receipt_engine import (
    _cleanup_expired_orders,
    pending_recharges,
    _recharge_lock,
)


# ================= SEND =================
def tg_send(chat_id, text):
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
            },
            timeout=10,
        )
    except Exception:
        traceback.print_exc()


# ================= SMS AMOUNT PARSE =================
def parse_sms_amounts(text):
    """
    SMS/text ਵਿੱਚੋਂ amounts ਕੱਢੋ (Rs/INR/₹)
    'Avl Balance' ਵਾਲੇ amounts ਨੂੰ skip ਕਰੋ.
    """
    amounts = set()
    patterns = [
        r"(?:Rs\.?|INR|₹)\s*([0-9]{1,6}(?:\.[0-9]{1,2})?)",
        r"([0-9]{1,6}(?:\.[0-9]{1,2})?)\s*(?:Rs\.?|INR|₹)",
    ]
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            before = text[:m.start()][-25:]
            if re.search(
                r"(?:Avl|Avail|Balance|Bal)\s*[:.\-]?\s*$",
                before,
                re.IGNORECASE,
            ):
                continue
            try:
                amounts.add(round(float(m.group(1)), 2))
            except Exception:
                pass
    return sorted(amounts)


# ================= AUTO MATCH PENDING ORDER =================
def try_auto_match_recharge_sms(text, msg_ts):
    _cleanup_expired_orders()
    low = text.lower()
    if any(bad in low for bad in ("debited", "sent rs", "withdrawn", "spent")):
        return None

    amounts = parse_sms_amounts(text)
    if not amounts:
        for m in re.finditer(r"\b(\d{3,5}\.\d{2})\b", text):
            try:
                amounts.append(round(float(m.group(1)), 2))
            except Exception:
                pass
    if not amounts:
        return None

    now = time.time()
    matched = None
    with _recharge_lock:
        for oid, order in list(pending_recharges.items()):
            if order["status"] != "pending":
                continue
            if msg_ts > order["expires_ts"] + 5 or now > order["expires_ts"] + 30:
                order["status"] = "expired"
                continue
            if msg_ts < order["created_ts"] - 30:
                continue
            pay_amt = round(float(order["payable_amount"]), 2)
            for amt in amounts:
                if abs(amt - pay_amt) < 0.005:
                    order["status"] = "completed"
                    order["matched_ts"] = now
                    matched = dict(order)
                    break
            if matched:
                break
    return matched


# ================= CREDIT MATCHED RECHARGE =================
def credit_matched_recharge(order):
    rec = find_user_by_id(order["user_id"]) or find_user_by_mobile(order["mobile"])
    if not rec:
        return False, "User not found"

    old_wallet = float(rec.get("wallet", 0) or 0)
    base_amount = float(order["base_amount"])
    new_wallet = round(old_wallet + base_amount, 2)
    update_wallet(rec["_row"], new_wallet)

    log_transaction(
        user=rec,
        filename=f"UPI Recharge ({order['order_id']})",
        pages=0,
        price_per_page=0,
        total_cost=base_amount,
        wallet_before=old_wallet,
        wallet_after=new_wallet,
        status="recharge_success",
        pin="",
    )
    return True, new_wallet


# ================= ADMIN MANUAL RECHARGE STATE =================
tg_pending = {}


# ================= WEBHOOK =================
@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    data = request.json or {}
    msg = data.get("message") or data.get("edited_message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    msg_ts = msg.get("date") or int(time.time())

    if not chat_id or not text:
        return "ok", 200

    is_admin_chat = (
        (not TELEGRAM_ADMIN_CHAT_ID)
        or (str(chat_id) == str(TELEGRAM_ADMIN_CHAT_ID))
    )

    # ---------- 1. AUTO-MATCH SMS (non-command text) ----------
    if not text.startswith("/"):
        matched_order = try_auto_match_recharge_sms(text, float(msg_ts))
        if matched_order:
            ok, result = credit_matched_recharge(matched_order)
            if ok:
                tg_send(
                    chat_id,
                    f"✅ <b>Auto Wallet Recharge Successful!</b>\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"Order ID: <code>{matched_order['order_id']}</code>\n"
                    f"User: {matched_order['name']} ({matched_order['user_id']})\n"
                    f"Mobile: {matched_order['mobile']}\n"
                    f"Received UPI: <b>₹{matched_order['payable_amount']:.2f}</b>\n"
                    f"Wallet Added: <b>+₹{matched_order['base_amount']:.2f}</b>\n"
                    f"New Balance: <b>₹{result:.2f}</b>\n"
                    f"━━━━━━━━━━━━━━━",
                )
            else:
                tg_send(
                    chat_id,
                    f"⚠️ Payment matched for {matched_order['order_id']} but credit failed: {result}",
                )
            return "ok", 200

    if not is_admin_chat:
        return "ok", 200

    # ---------- 2. COMMANDS ----------
    if text == "/id":
        tg_send(chat_id, f"Chat ID: <code>{chat_id}</code>")
        return "ok", 200

    if text == "/start":
        tg_send(
            chat_id,
            "Fard Portal Admin Bot\n\n"
            "Auto-Recharge: Bank/UPI SMS forward hone par exact amount match karke wallet auto-recharge ho jayega.\n\n"
            "Manual Recharge:\n"
            "1) Mobile number bhejo (10 digits)\n"
            "2) Bot user details dikhayega\n"
            "3) Amount bhejo (jaise 500)\n"
            "4) Admin PIN bhejo\n\n"
            "History:\n"
            "/history &lt;mobile&gt; [dd-mm-yyyy]\n\n"
            "Commands: /id, /cancel",
        )
        return "ok", 200

    if text == "/cancel":
        tg_pending.pop(chat_id, None)
        tg_send(chat_id, "❌ Cancel ho gaya")
        return "ok", 200

    # ---------- 3. HISTORY ----------
    if text.startswith("/history"):
        parts = text.split()
        if len(parts) < 2 or not re.fullmatch(r"[6-9]\d{9}", parts[1]):
            tg_send(
                chat_id,
                "Format: /history &lt;mobile&gt; [dd-mm-yyyy]\n"
                "Example: /history 9876543210",
            )
            return "ok", 200

        mobile = parts[1]
        target_date = now_ist().date()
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
            status_icon = "✅" if status in ("success", "recharge_success") else "❌"
            status_pa = "ਸਫਲ" if status in ("success", "recharge_success") else status
            if status == "success":
                total_spent += cost
            lines.append(
                f"\n📄 <b>{fname}</b>\n"
                f"   🕐 {dt.strftime('%H:%M')}\n"
                f"   📑 {pages} ਪੇਜ | ₹{cost}\n"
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

    # ---------- 4. MANUAL RECHARGE FLOW ----------
    state = tg_pending.get(chat_id)

    # Step 1: mobile number
    if not state:
        if re.fullmatch(r"[6-9]\d{9}", text):
            rec = find_user_by_mobile(text)
            if not rec:
                tg_send(chat_id, f"❌ Mobile {text} koi user nahi mila")
                return "ok", 200
            wallet = float(rec.get("wallet", 0) or 0)
            tg_send(
                chat_id,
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
                f"Ab amount bhejo (jaise 1000)",
            )
            tg_pending[chat_id] = {"step": "awaiting_amount", "mobile": text}
            return "ok", 200
        else:
            tg_send(
                chat_id,
                "10-digit mobile number bhejo (6-9 se shuru)\n\nYa /cancel likho",
            )
            return "ok", 200

    # Step 2: amount
    if state.get("step") == "awaiting_amount":
        try:
            amount = float(text)
            if amount <= 0:
                raise ValueError()
        except Exception:
            tg_send(chat_id, "❌ Amount sahi nahi hai. Number bhejo (jaise 1000)")
            return "ok", 200

        rec = find_user_by_mobile(state["mobile"])
        if not rec:
            tg_send(chat_id, "❌ User ab nahi mila")
            tg_pending.pop(chat_id, None)
            return "ok", 200

        tg_send(
            chat_id,
            f"Amount: <b>₹{amount}</b>\n"
            f"User: {rec.get('name','')} ({rec.get('user_id','')})\n\n"
            f"Ab apna <b>Admin PIN</b> bhejo:",
        )
        state["step"] = "awaiting_pin"
        state["amount"] = amount
        tg_pending[chat_id] = state
        return "ok", 200

    # Step 3: Admin PIN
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

            log_transaction(
                user=rec,
                filename=f"Manual Recharge (Admin)",
                pages=0,
                price_per_page=0,
                total_cost=info["amount"],
                wallet_before=old,
                wallet_after=new,
                status="recharge_success",
                pin="",
            )

            tg_send(
                chat_id,
                f"✅ <b>Wallet Recharge Successful</b>\n"
                f"━━━━━━━━━━━━━━━\n"
                f"User: {rec.get('name','')} ({rec.get('user_id','')})\n"
                f"Added: <b>₹{info['amount']}</b>\n"
                f"Old Balance: ₹{old}\n"
                f"New Balance: <b>₹{new}</b>\n"
                f"━━━━━━━━━━━━━━━",
            )
        except Exception as e:
            tg_send(chat_id, f"❌ Error: {e}")
        return "ok", 200

    return "ok", 200
