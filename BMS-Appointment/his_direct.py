# -*- coding: utf-8 -*-
"""อ่าน HOSxP จากฐานโดยตรง (แทน BMS Session tunnel) สำหรับหน้า slot-admin.html

    POST /api/his-login   {login, password}  -> {ok, token, me:{login, doctor_code, name}}
    GET  /api/his-me      (Authorization: Bearer <token>) -> {ok, me}
    POST /api/his-logout  (Authorization: Bearer <token>)
    POST /api/his-sql     {sql} + Authorization -> {MessageCode, Message, data, field_name}
                          (รูปเดียวกับ /api/sql ของ tunnel หน้าเว็บจะได้ใช้โค้ดเดิม)

    - ใช้ค่าต่อฐานชุด BMS_HIS_* ใน config.bat (ชุดเดียวกับที่ gateway เขียนลง HOSxP)
    - ตัวตน = ล็อกอิน HOSxP ตรวจกับ opduser.passweb (MD5 ตัวพิมพ์ใหญ่) · account_disable='Y' เข้าไม่ได้
    - อ่านอย่างเดียว: ตรวจคำสั่ง + transaction READ ONLY ที่ฐาน (บัญชีมีสิทธิ์เขียนก็เขียนไม่ได้)
    - token เก็บในหน่วยความจำ — รีสตาร์ตเซิร์ฟเวอร์ = ต้องล็อกอินใหม่
"""
import base64
import datetime
import decimal
import hashlib
import json
import re
import secrets
import threading
import time

try:
    import gateway          # ถอดรหัส *_ENC / อ่าน config.bat แบบเดียวกับ gateway
except Exception:           # pragma: no cover
    gateway = None

PATHS = ("/api/his-login", "/api/his-me", "/api/his-logout", "/api/his-sql")
TOKEN_TTL = 12 * 3600       # ล็อกอินครั้งหนึ่งใช้ได้ทั้งกะ
MAX_ROWS = 50000
FAIL_MAX, FAIL_WINDOW = 8, 300       # ผิดเกิน 8 ครั้งใน 5 นาทีต่อเครื่อง -> พักก่อน

_tokens = {}                # token -> {"me": {...}, "exp": epoch}
_fails = {}                 # ip -> [epoch, ...]
_lock = threading.Lock()


# ---------------------------------------------------------------- ฐาน
def his_cfg():
    """(cfg, เหตุผลถ้าใช้ไม่ได้)"""
    if gateway is None:
        return None, "โหลด gateway.py ไม่ได้ (ต้องมีไฟล์อยู่โฟลเดอร์เดียวกัน)"
    try:
        gateway.load_config_if_needed()
        c = gateway.cfg_from("BMS_HIS_", "pgsql", "")
    except Exception as e:
        return None, "อ่านค่าฐาน HOSxP ไม่ได้: %s" % e
    if not c["host"] or not c["name"]:
        return None, "ยังไม่ได้ตั้งค่าฐาน HOSxP (BMS_HIS_*) ใน config.bat"
    return c, ""


def _connect(c):
    if c["driver"] == "mysql":
        import pymysql
        conn = pymysql.connect(host=c["host"], port=c["port"], user=c["user"], password=c["pass"],
                               database=c["name"], charset="utf8mb4", autocommit=False,
                               connect_timeout=10, read_timeout=90, write_timeout=30)
        cur = conn.cursor()
        for q in ("SET SESSION TRANSACTION READ ONLY",
                  "SET SESSION MAX_EXECUTION_TIME = 60000", "SET SESSION max_statement_time = 60"):
            try:
                cur.execute(q)
            except Exception:
                pass
        cur.close()
        return conn
    import psycopg2
    conn = psycopg2.connect(host=c["host"], port=c["port"], dbname=c["name"], user=c["user"],
                            password=c["pass"], connect_timeout=10)
    conn.set_client_encoding("UTF8")     # ฐาน HOSxP หลายแห่งเป็น WIN874 -> ให้ฐานแปลงเป็น UTF-8
    conn.set_session(readonly=True, autocommit=False)
    return conn


def _jv(v):
    """ค่าจากฐาน -> JSON รูปเดียวกับที่ tunnel ส่ง"""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(v)).decode("ascii")
    return str(v)


def run(c, sql, params=None):
    """คืน (fields, rows) — จบด้วย rollback ทุกครั้ง ไม่มีอะไรค้างในฐาน"""
    conn = _connect(c)
    try:
        cur = conn.cursor()
        if c["driver"] != "mysql":
            cur.execute("SET LOCAL statement_timeout = 60000")
        cur.execute(sql, params) if params is not None else cur.execute(sql)
        fields = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(MAX_ROWS + 1) if cur.description else []
        cur.close()
        conn.rollback()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if len(rows) > MAX_ROWS:
        raise ValueError("ผลลัพธ์เกิน %d แถว — ใส่ LIMIT หรือแบ่งช่วงค้นหา" % MAX_ROWS)
    return fields, [{f: _jv(v) for f, v in zip(fields, r)} for r in rows]


_FIRST_WORD = re.compile(r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*(\w+)", re.S)
_SQL_LITERAL = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")


def read_only_reason(sql):
    """None = คำสั่งอ่านคำสั่งเดียว (ด่านจริงคือ READ ONLY ที่ฐาน ด่านนี้แค่ให้ข้อความอ่านรู้เรื่อง)"""
    body = _SQL_LITERAL.sub("''", (sql or "").strip().rstrip(";").strip())
    if not body:
        return "missing sql"
    if ";" in body:
        return "อนุญาตทีละคำสั่ง (พบ ; คั่นหลายคำสั่ง)"
    m = _FIRST_WORD.match(body)
    word = m.group(1).lower() if m else ""
    if word not in ("select", "with"):
        return "อนุญาตเฉพาะคำสั่งอ่านข้อมูล (SELECT) — ได้ %r" % (word or body[:20])
    if re.search(r"\binto\s+(outfile|dumpfile)\b|\bfor\s+(update|share|no\s+key\s+update|key\s+share)\b",
                 body, re.I):
        return "อนุญาตเฉพาะคำสั่งอ่านข้อมูล (พบ INTO OUTFILE / FOR UPDATE)"
    return None


# ---------------------------------------------------------------- ตัวตน
def _too_many(ip):
    now = time.time()
    with _lock:
        lst = [t for t in _fails.get(ip, []) if t > now - FAIL_WINDOW]
        _fails[ip] = lst
        return len(lst) >= FAIL_MAX


def _fail(ip):
    with _lock:
        _fails.setdefault(ip, []).append(time.time())


def login(c, user, password):
    """(me, ข้อความผิดพลาด) — me = {login, doctor_code, name}"""
    user = (user or "").strip()
    if not user or not password:
        return None, "กรอกชื่อผู้ใช้และรหัสผ่าน HOSxP"
    md5 = hashlib.md5(password.encode("utf-8")).hexdigest().upper()
    md5_874 = None
    try:                                     # รหัสผ่านภาษาไทย — HOSxP (Delphi) แฮชเป็น cp874
        md5_874 = hashlib.md5(password.encode("cp874")).hexdigest().upper()
    except Exception:
        pass
    _, rows = run(c, "SELECT loginname, passweb, doctorcode, name, account_disable "
                     "FROM opduser WHERE LOWER(loginname) = LOWER(%s)", (user,))
    hit = None
    for r in rows:
        pw = str(r.get("passweb") or "").strip().upper()
        if pw and pw in (md5, md5_874):
            hit = r
            break
    if not hit:
        return None, "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง"
    if str(hit.get("account_disable") or "").strip().upper() == "Y":
        return None, "บัญชีนี้ถูกปิดใช้งานใน HOSxP"
    hosp = ""
    try:                                     # ชื่อ รพ. ไว้แสดงบนหัวกระดาษ/แถบบน
        _, h = run(c, "SELECT hospitalname FROM opdconfig")
        hosp = re.sub(r"\s+", " ", str((h[0].get("hospitalname") if h else "") or "")).strip()
    except Exception:
        pass
    return {"login": str(hit.get("loginname") or "").strip(),
            "doctor_code": str(hit.get("doctorcode") or "").strip(),
            "name": re.sub(r"\s+", " ", str(hit.get("name") or "")).strip(),
            "hospital": hosp}, ""


def _new_token(me):
    tok = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        for k in [k for k, v in _tokens.items() if v["exp"] <= now]:
            del _tokens[k]
        _tokens[tok] = {"me": me, "exp": now + TOKEN_TTL}
    return tok


def me_from_headers(headers):
    """ตัวตนจาก Authorization: Bearer <token> · ไม่มี/หมดอายุ = None"""
    auth = str(headers.get("Authorization") or "")
    if not auth.lower().startswith("bearer "):
        return None
    tok = auth[7:].strip()
    with _lock:
        v = _tokens.get(tok)
        if not v:
            return None
        if v["exp"] <= time.time():
            del _tokens[tok]
            return None
        return dict(v["me"])


def _drop_token(headers):
    auth = str(headers.get("Authorization") or "")
    if auth.lower().startswith("bearer "):
        with _lock:
            _tokens.pop(auth[7:].strip(), None)


# ---------------------------------------------------------------- HTTP
def handle(h, body=None):
    """เรียกจาก server.py — คืน True ถ้าเป็น path ของโมดูลนี้ (ตอบไปแล้ว)"""
    p = h.path.split("?")[0]
    if p not in PATHS:
        return False
    send = h._send
    if h.command == "GET" and p != "/api/his-me":
        send(405, {"ok": False, "MessageCode": 405, "Message": "use POST"})
        return True

    if p == "/api/his-me":
        me = me_from_headers(h.headers)
        c, why = his_cfg()
        send(200 if me else 401, {"ok": bool(me), "me": me,
                                  "database": c["name"] if c else None,
                                  "message": "" if me else (why or "ยังไม่ได้ล็อกอิน")})
        return True

    if p == "/api/his-logout":
        _drop_token(h.headers)
        send(200, {"ok": True})
        return True

    c, why = his_cfg()
    if not c:
        send(503, {"ok": False, "MessageCode": 503, "Message": why, "message": why})
        return True
    if body is None or not isinstance(body, dict):
        send(400, {"ok": False, "MessageCode": 400, "Message": "อ่าน JSON จาก body ไม่ได้"})
        return True

    if p == "/api/his-login":
        ip = h.client_address[0] if getattr(h, "client_address", None) else "?"
        if _too_many(ip):
            send(429, {"ok": False, "message": "ใส่รหัสผิดหลายครั้ง — รอ 5 นาทีแล้วลองใหม่"})
            return True
        try:
            me, err = login(c, str(body.get("login") or ""), str(body.get("password") or ""))
        except Exception as e:
            send(502, {"ok": False, "message": "ต่อฐาน HOSxP ไม่ได้: %s" % str(e).strip()[:300]})
            return True
        if not me:
            _fail(ip)
            send(401, {"ok": False, "message": err})
            return True
        send(200, {"ok": True, "token": _new_token(me), "me": me, "database": c["name"],
                   "ttl": TOKEN_TTL})
        return True

    # /api/his-sql
    if not me_from_headers(h.headers):
        send(401, {"MessageCode": 401, "Message": "ยังไม่ได้ล็อกอิน HOSxP หรือหมดอายุ"})
        return True
    sql = str(body.get("sql") or "").strip()
    why = read_only_reason(sql)
    if why:
        send(400, {"MessageCode": 400, "Message": why})
        return True
    try:
        fields, data = run(c, sql.rstrip(";").strip())
    except Exception as e:
        send(400, {"MessageCode": 400, "Message": "%s: %s" % (type(e).__name__, str(e).strip()[:400])})
        return True
    send(200, {"MessageCode": 200, "Message": "OK", "data": data, "field_name": fields,
               "record_count": len(data), "source": "direct"})
    return True
