#!/usr/bin/env python3
"""Telegram <-> GSM2SIP SMS bridge.

The process owns the Telegram long-poll connection and a local Unix socket.
The Asterisk AGI sends received SIP MESSAGE metadata to that socket.  Outbound
Telegram replies are sent through Asterisk AMI as SIP MESSAGE requests.
"""

from __future__ import print_function

import base64
import calendar
import hashlib
import json
import os
import re
import secrets
import socket
import socketserver
import sqlite3
import threading
import time
import traceback
try:
    from urllib.parse import urlencode
    from urllib.request import Request, urlopen
except ImportError:  # pragma: no cover - Python 2 is not supported, kept harmless
    from urllib import urlencode
    from urllib2 import Request, urlopen


CONFIG = os.environ.get("SMS_BRIDGE_CONFIG", "/etc/sms-telegram/bridge.conf")
SOCKET = "/run/sms-telegram.sock"
DB_PATH = "/var/lib/sms-telegram/state.sqlite3"
AMI_HOST = "127.0.0.1"
AMI_PORT = 5038
AMI_USER = os.environ.get("SMS_AMI_USER", "sms_telegram")
PJSIP_ENDPOINT = os.environ.get("SMS_PJSIP_ENDPOINT", "gsm2sip")
if not re.fullmatch(r"[A-Za-z0-9_.-]+", PJSIP_ENDPOINT):
    raise ValueError("SMS_PJSIP_ENDPOINT must be a plain Asterisk endpoint name")
TELEGRAM_TIMEOUT = 35
OUTBOUND_EVENTS = {"submitted": 1, "failed": 2, "delivered": 2, "undelivered": 2}
OUTBOUND_FAILURES = {"failed", "undelivered"}
STATUS_RETENTION_SECONDS = 7 * 86400

# The phone sends inbound timestamps as UTC (normally an ISO-8601 value ending
# in Z). Display timestamps in the deployment's configured zone.
os.environ["TZ"] = os.environ.get("SMS_TIMEZONE", "UTC")
if hasattr(time, "tzset"):
    time.tzset()


def load_config():
    values = {}
    with open(CONFIG, "r") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    token = values.get("TELEGRAM_BOT_TOKEN", "")
    chat = values.get("TELEGRAM_CHAT_ID", "")
    ami_secret = values.get("ASTERISK_AMI_SECRET", "")
    if not token or not re.fullmatch(r"[0-9]+", chat) or not ami_secret:
        raise RuntimeError("Bridge configuration must contain Telegram token, numeric private chat ID, and AMI secret")
    return token, str(chat), ami_secret


TOKEN, ALLOWED_CHAT, AMI_SECRET = load_config()
API = "https://api.telegram.org/bot" + TOKEN + "/"


def now_text():
    return time.strftime("%Y-%m-%d %I:%M:%S %p %Z")


def central_text(value):
    """Convert a GSM2SIP timestamp to the configured display zone."""
    value = (value or "").strip()
    if not value:
        return now_text()
    try:
        if re.match(r"^\d+(?:\.\d+)?$", value):
            timestamp = float(value)
        else:
            match = re.match(
                r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
                r"(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$",
                value,
            )
            if not match:
                return value
            year, month, day, hour, minute, second, fraction, offset = match.groups()
            micros = int(((fraction or "") + "000000")[:6])
            timestamp = calendar.timegm(
                (int(year), int(month), int(day), int(hour), int(minute), int(second), 0, 0, 0)
            ) + micros / 1000000.0
            if offset and offset != "Z":
                sign = 1 if offset[0] == "+" else -1
                digits = offset[1:].replace(":", "")
                timestamp -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
        return time.strftime("%Y-%m-%d %I:%M:%S %p %Z", time.localtime(timestamp))
    except (TypeError, ValueError, OverflowError):
        return value


def clean_number(value):
    value = (value or "").strip()
    value = re.sub(r"^sip:", "", value, flags=re.I)
    value = value.split("@", 1)[0]
    value = re.sub(r"[^0-9+*#]", "", value)
    return value


def telegram(method, values, timeout=40):
    data = urlencode(values).encode("utf-8")
    request = Request(API + method, data=data)
    with urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError("Telegram %s failed: %s" % (method, payload))
    return payload.get("result")


def send_telegram(text, reply_to=None):
    values = {"chat_id": ALLOWED_CHAT, "text": text}
    if reply_to is not None:
        values["reply_to_message_id"] = str(reply_to)
    result = telegram("sendMessage", values)
    return result.get("message_id")


def inbound_display_text(sender, receiver, slot, received_at, body):
    """The exact Telegram text used for an inbound SMS and quoted replies."""
    text = "%s\n\nFrom: %s\nTo: %s\nSIM: %s\nTime: %s" % (
        body or "", sender or "unknown", receiver or "unknown",
        slot or "unknown", central_text(received_at)
    )
    if len(text) > 3900:
        text = text[:3890] + "\n[…truncated]"
    return text


def react_to_message(message_id, emoji):
    reaction = json.dumps(
        [{"type": "emoji", "emoji": emoji}], ensure_ascii=False
    )
    telegram(
        "setMessageReaction",
        {
            "chat_id": ALLOWED_CHAT,
            "message_id": str(message_id),
            "reaction": reaction,
        },
    )


class Store(object):
    def __init__(self):
        directory = os.path.dirname(DB_PATH)
        if not os.path.isdir(directory):
            os.makedirs(directory)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(DB_PATH, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS inbound (
                telegram_message_id INTEGER PRIMARY KEY,
                chat_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                receiver TEXT NOT NULL,
                sim_slot TEXT NOT NULL,
                received_at TEXT NOT NULL,
                body TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS last_inbound (
                chat_id TEXT PRIMARY KEY,
                telegram_message_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbound (
                sms_id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL,
                telegram_message_id INTEGER,
                recipient TEXT NOT NULL,
                sim_slot TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbound_receipt (
                sms_id TEXT PRIMARY KEY,
                event TEXT NOT NULL,
                phase INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                applied INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS inbound_delivery (
                sms_id TEXT PRIMARY KEY,
                sender TEXT NOT NULL,
                receiver TEXT NOT NULL,
                sim_slot TEXT NOT NULL,
                received_at TEXT NOT NULL,
                body TEXT NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0,
                telegram_message_id INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS inbound_delivery_due
                ON inbound_delivery(delivered, next_attempt, created_at);
            """
        )
        self.db.commit()

    def inbound(self, message_id, sender, receiver, slot, received_at, body):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO inbound VALUES (?, ?, ?, ?, ?, ?, ?)",
                (message_id, ALLOWED_CHAT, sender, receiver, slot, received_at, body),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO last_inbound VALUES (?, ?)",
                (ALLOWED_CHAT, message_id),
            )
            self.db.commit()

    def enqueue_inbound(self, item):
        sender = clean_number(item.get("sender"))
        receiver = clean_number(item.get("receiver"))
        slot = str(item.get("sim_slot") or "unknown")
        received_at = item.get("received_at") or ""
        body = item.get("body") or ""
        sms_id = item.get("sms_id") or "fallback-" + hashlib.sha256(
            json.dumps([sender, receiver, slot, received_at, body], ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        with self.lock:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO inbound_delivery "
                "(sms_id,sender,receiver,sim_slot,received_at,body,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (sms_id, sender, receiver, slot, received_at, body, time.time()),
            )
            self.db.commit()
        return sms_id, cursor.rowcount == 1

    def next_inbound(self):
        with self.lock:
            return self.db.execute(
                "SELECT sms_id,sender,receiver,sim_slot,received_at,body,attempts "
                "FROM inbound_delivery WHERE delivered=0 AND next_attempt<=? "
                "ORDER BY created_at LIMIT 1", (time.time(),)
            ).fetchone()

    def inbound_failed(self, sms_id, attempts, exc):
        delay = min(900, max(5, 5 * (2 ** min(attempts, 8))))
        with self.lock:
            self.db.execute(
                "UPDATE inbound_delivery SET attempts=attempts+1,next_attempt=?,last_error=? "
                "WHERE sms_id=? AND delivered=0",
                (time.time() + delay, str(exc)[:500], sms_id),
            )
            self.db.commit()
        return delay

    def inbound_delivered(self, sms_id, message_id, sender, receiver, slot, received_at, body):
        # The reply mapping and durable delivery result must be saved together.
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO inbound VALUES (?,?,?,?,?,?,?)",
                (message_id, ALLOWED_CHAT, sender, receiver, slot, central_text(received_at), body),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO last_inbound VALUES (?, ?)",
                (ALLOWED_CHAT, message_id),
            )
            self.db.execute(
                "UPDATE inbound_delivery SET delivered=1,telegram_message_id=?,last_error='' "
                "WHERE sms_id=?", (message_id, sms_id)
            )
            self.db.commit()

    def by_message(self, message_id):
        with self.lock:
            row = self.db.execute(
                "SELECT sender, receiver, sim_slot, received_at, body FROM inbound "
                "WHERE telegram_message_id=? AND chat_id=?", (message_id, ALLOWED_CHAT)
            ).fetchone()
        return row

    def by_display_text(self, text):
        """Exact-match fallback for clients omitting reply_to_message_id."""
        if not text:
            return None
        with self.lock:
            rows = self.db.execute(
                "SELECT sender, receiver, sim_slot, received_at, body "
                "FROM inbound WHERE chat_id=? ORDER BY telegram_message_id DESC",
                (ALLOWED_CHAT,),
            ).fetchall()
        for row in rows:
            if inbound_display_text(*row) == text:
                return row
        return None

    def last(self):
        with self.lock:
            row = self.db.execute(
                "SELECT i.sender, i.receiver, i.sim_slot, i.received_at, i.body "
                "FROM inbound i JOIN last_inbound l ON l.telegram_message_id=i.telegram_message_id "
                "WHERE l.chat_id=?", (ALLOWED_CHAT,)
            ).fetchone()
        return row

    def outbound(self, sms_id, telegram_message_id, recipient, slot, body):
        with self.lock:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO outbound VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sms_id, ALLOWED_CHAT, telegram_message_id, recipient, slot, body, now_text()),
            )
            self.db.commit()
            return cursor.rowcount == 1

    def enqueue_receipt(self, sms_id, event):
        now = time.time()
        with self.lock, self.db:
            self.db.execute("DELETE FROM outbound_receipt WHERE updated_at<?",
                            (now - STATUS_RETENTION_SECONDS,))
            self.db.execute(
                "INSERT INTO outbound_receipt (sms_id,event,phase,updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(sms_id) DO UPDATE SET event=excluded.event,phase=excluded.phase,"
                "updated_at=excluded.updated_at,applied=0,next_attempt=0 "
                "WHERE excluded.phase>outbound_receipt.phase",
                (sms_id, event, OUTBOUND_EVENTS[event], now),
            )

    def next_receipt(self):
        with self.lock:
            return self.db.execute(
                "SELECT r.sms_id,r.event,o.telegram_message_id FROM outbound_receipt r "
                "JOIN outbound o ON o.sms_id=r.sms_id "
                "WHERE r.applied=0 AND r.next_attempt<=? AND r.updated_at>=? "
                "AND o.chat_id=? AND o.telegram_message_id IS NOT NULL "
                "ORDER BY r.updated_at LIMIT 1",
                (time.time(), time.time() - STATUS_RETENTION_SECONDS, ALLOWED_CHAT),
            ).fetchone()

    def finish_receipt(self, sms_id, event, applied):
        with self.lock, self.db:
            self.db.execute(
                "UPDATE outbound_receipt SET applied=?,next_attempt=? WHERE sms_id=? AND event=?",
                (int(applied), 0 if applied else time.time() + 60, sms_id, event),
            )


STORE = Store()


def ami_message(recipient, slot, body, sms_id):
    """Send an SMS request to GSM2SIP through Asterisk AMI."""
    sock = socket.create_connection((AMI_HOST, AMI_PORT), timeout=8)
    sock.settimeout(8)
    action_id = "sms-" + secrets.token_hex(8)
    body64 = base64.b64encode(body.encode("utf-8")).decode("ascii")
    lines = [
        "Action: Login",
        "ActionID: " + action_id,
        "Username: " + AMI_USER,
        "Secret: " + AMI_SECRET,
        "Events: off",
        "",
        "Action: MessageSend",
        "ActionID: " + action_id,
        "To: pjsip:" + PJSIP_ENDPOINT,
        "From: pjsip:sms-telegram",
        "Base64Body: " + body64,
        "Variable: X-SMS-To=" + clean_number(recipient),
        "Variable: X-SMS-Sim-Slot=" + str(slot),
        "Variable: X-SMS-Id=" + sms_id,
        "",
        "Action: Logoff",
        "ActionID: " + action_id,
        "",
    ]
    sock.sendall(("\r\n".join(lines)).encode("utf-8"))
    response = b""
    deadline = time.time() + 8
    while time.time() < deadline:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        if not chunk:
            break
        response += chunk
        if b"MessageSend" in response and (b"Success" in response or b"Error" in response):
            break
    sock.close()
    text = response.decode("utf-8", "replace")
    if "Authentication accepted" not in text:
        raise RuntimeError("Asterisk AMI authentication failed")
    if "MessageSend" in text and "Success" not in text:
        raise RuntimeError("Asterisk rejected MessageSend")


def receipt_event(item):
    """Derive status from the gateway's SIP receipt, not ordinary SMS text."""
    sms_id = item.get("sms_id") or ""
    event = item.get("event") or ""
    if not re.fullmatch(r"tg--?[0-9]+-[0-9]+", sms_id):
        return ""
    body = item.get("body") or ""
    if not body:
        return event if event in OUTBOUND_EVENTS else ""
    try:
        report = json.loads(body)
    except (TypeError, ValueError):
        return ""
    if not isinstance(report, dict):
        return ""
    reported_event = report.get("event")
    if report.get("id") != sms_id or not isinstance(reported_event, str):
        return ""
    if event and event != reported_event:
        return ""
    return reported_event if reported_event in OUTBOUND_EVENTS else ""


class IncomingHandler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            item = json.loads(self.rfile.readline().decode("utf-8"))
            event = receipt_event(item)
            if event:
                STORE.enqueue_receipt(item["sms_id"], event)
            elif item.get("type") == "status" or re.fullmatch(
                r"tg--?[0-9]+-[0-9]+", item.get("sms_id") or ""
            ):
                print("Ignoring unrecognized SMS receipt metadata", flush=True)
            else:
                stored_id, new = STORE.enqueue_inbound(item)
                if new:
                    print("SMS durably queued id=%s" % stored_id, flush=True)
            self.wfile.write(b"200\n")
        except Exception as exc:
            print("AGI event failed: %s" % exc, flush=True)
            self.wfile.write(b"500\n")

class UnixServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True


def handle_inbound(item):
    # Kept as a small unit for the delivery worker. Never called from AGI.
    sms_id, sender, receiver, slot, received_at, body, attempts = item
    text = inbound_display_text(sender, receiver, slot, received_at, body)
    try:
        message_id = send_telegram(text)
        STORE.inbound_delivered(sms_id, message_id, sender, receiver, slot, received_at, body)
        print("SMS delivered to Telegram id=%s" % sms_id, flush=True)
    except Exception as exc:
        delay = STORE.inbound_failed(sms_id, attempts, exc)
        print("SMS Telegram delivery failed id=%s retry_in=%ss: %s" % (sms_id, delay, exc), flush=True)


def deliver_inbound_loop():
    while True:
        try:
            receipt = STORE.next_receipt()
            if receipt:
                handle_status(receipt)
            item = STORE.next_inbound()
            if item:
                handle_inbound(item)
            if receipt or item:
                continue
        except Exception as exc:
            print("SMS delivery worker failed: %s" % exc, flush=True)
        time.sleep(3)


def handle_status(item):
    sms_id, event, message_id = item
    try:
        react_to_message(message_id, "👎" if event in OUTBOUND_FAILURES else "👍")
    except Exception:
        print("Telegram reaction update failed; will retry", flush=True)
        STORE.finish_receipt(sms_id, event, False)
    else:
        STORE.finish_receipt(sms_id, event, True)

def reply_target(update):
    message = update or {}
    reply = message.get("reply_to_message") or {}
    if reply.get("message_id"):
        row = STORE.by_message(reply["message_id"])
        if row:
            return row[0], row[2]
        row = STORE.by_display_text(reply.get("text") or reply.get("caption") or "")
        if row:
            print("Telegram reply matched by quoted text", flush=True)
            return row[0], row[2]
        print("Telegram reply target not found for message_id=%s; refusing fallback to latest SIM" % reply.get("message_id"), flush=True)
        return "", ""
    print("Telegram message has no reply target; refusing to send an SMS", flush=True)
    return "", ""


def handle_telegram_message(message):
    chat = str((message.get("chat") or {}).get("id", ""))
    sender_id = str((message.get("from") or {}).get("id", ""))
    if chat != ALLOWED_CHAT or sender_id != ALLOWED_CHAT:
        return
    body = (message.get("text") or "").strip()
    if not body:
        return
    if body in ("/start", "/help"):
        send_telegram(
            "SMS bridge ready. Use Telegram's Reply action on the exact SMS "
            "you want to answer; messages without a reply target are not sent."
        )
        return
    recipient, slot = reply_target(message)
    if not recipient:
        send_telegram(
            "No SMS sent. Use Telegram's Reply action on the exact incoming "
            "SMS so its SIM can be identified safely.",
            message.get("message_id"),
        )
        return
    sms_id = "tg-%s-%s" % (chat, message.get("message_id"))
    try:
        # Persist the reply mapping before AMI: Pixel may report while AMI is
        # still returning. Never repeat the send for the same Telegram update.
        if STORE.outbound(sms_id, message.get("message_id"), recipient, slot, body):
            ami_message(recipient, slot, body, sms_id)
    except Exception as exc:
        print("SMS send failed: %s" % exc, flush=True)
        send_telegram("❌ SMS failed: %s" % exc, message.get("message_id"))


def poll_telegram():
    offset = 0
    while True:
        try:
            updates = telegram("getUpdates", {"timeout": TELEGRAM_TIMEOUT, "offset": offset}, timeout=TELEGRAM_TIMEOUT + 10)
            for update in updates:
                offset = max(offset, update.get("update_id", 0) + 1)
                message = update.get("message")
                if message:
                    handle_telegram_message(message)
        except Exception as exc:
            print("Telegram poll failed: %s" % exc, flush=True)
            time.sleep(5)


def main():
    if os.path.exists(SOCKET):
        os.unlink(SOCKET)
    server = UnixServer(SOCKET, IncomingHandler)
    os.chmod(SOCKET, 0o660)
    try:
        import grp
        os.chown(SOCKET, 0, grp.getgrnam("asterisk").gr_gid)
    except Exception:
        pass
    threading.Thread(target=server.serve_forever, name="agi-socket", daemon=True).start()
    threading.Thread(target=deliver_inbound_loop, name="sms-delivery", daemon=True).start()
    print("sms-telegram bridge ready", flush=True)
    poll_telegram()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise
