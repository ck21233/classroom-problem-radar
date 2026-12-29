"""電腦教室即時問題雷達：後端第一版

功能
- 學生送出求助：依來源 IP 對應座位（seats.csv），同一台電腦同時只會有一則未結案求助
- 老師頁即時更新（SSE）：新求助、狀態變更、群體警示、等待過久
- 群體偵測：短時間內同類問題多個座位求助 → 警示
- 等待過久偵測：背景每 15 秒檢查一次
- LINE 推播：依 .env 的 LINE_NOTIFY_ON 決定哪些事件要推

執行：python3 app.py
"""

from __future__ import annotations

import csv
import json
import logging
import queue
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from flask import Flask, Response, abort, jsonify, render_template, request

import hardware
import line_notify
import stats

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "radar.db"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("radar")


# ---------- 設定 ----------

def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


ENV = load_env(BASE / ".env")
TOKEN = ENV.get("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_TO = ENV.get("LINE_TO_USER_ID", "")
TEACHER_KEY = ENV.get("TEACHER_KEY", "")
NOTIFY_ON = {s.strip() for s in ENV.get("LINE_NOTIFY_ON", "group,overdue").split(",") if s.strip()}
GROUP_WINDOW = float(ENV.get("GROUP_WINDOW_MIN", "5")) * 60
GROUP_MIN = int(ENV.get("GROUP_MIN", "3"))
OVERDUE = float(ENV.get("OVERDUE_MIN", "5")) * 60
OVERDUE_NOTIFY_INTERVAL = float(ENV.get("OVERDUE_NOTIFY_INTERVAL_MIN", "5")) * 60
CATEGORIES = [c.strip() for c in ENV.get("CATEGORIES", "程式錯誤,環境或安裝,登入或帳號,看不懂題目,其他").split(",") if c.strip()]
PORT = int(ENV.get("PORT", "8000"))


def load_seats() -> dict:
    """seats.csv：ip,seat。每次查詢都重讀，改檔不用重啟。"""
    path = BASE / "seats.csv"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        return {row["ip"].strip(): row["seat"].strip() for row in csv.DictReader(f) if row.get("ip")}


def client_ip() -> str:
    ip = request.remote_addr or ""
    return ip[7:] if ip.startswith("::ffff:") else ip


def seat_of(ip: str) -> str:
    return load_seats().get(ip, f"未登記({ip})")


# ---------- 資料庫 ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    seat TEXT NOT NULL,
    category TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'waiting',   -- waiting / helping / resolved / cancelled
    created_at REAL NOT NULL,
    helping_at REAL,
    closed_at REAL,
    overdue_notified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,          -- group
    category TEXT NOT NULL,
    seats TEXT NOT NULL,         -- JSON list
    created_at REAL NOT NULL,
    dismissed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_req_status ON requests(status);
CREATE INDEX IF NOT EXISTS idx_req_created ON requests(created_at);
"""

OPEN = ("waiting", "helping")
db_lock = threading.Lock()  # SQLite 寫入一次一個，避免同時寫入出錯（測試 P1-5）


@contextmanager
def db():
    """開一個連線，結束時自動 commit（出錯則 rollback）並關閉。"""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)


def row_dict(r: sqlite3.Row) -> dict:
    return dict(r) if r else None


# ---------- 即時推送（SSE） ----------

subscribers: set[queue.Queue] = set()
sub_lock = threading.Lock()


def publish(event: str, data: dict) -> None:
    msg = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
    with sub_lock:
        for q in list(subscribers):
            try:
                q.put_nowait(msg)
            except queue.Full:
                subscribers.discard(q)


def notify(kind: str, text: str) -> None:
    if kind in NOTIFY_ON:
        line_notify.push(TOKEN, LINE_TO, text)


# ---------- 偵測 ----------

def detect_group(conn: sqlite3.Connection, category: str, now: float) -> dict | None:
    """GROUP_WINDOW 內同類別的不同座位數 ≥ GROUP_MIN，且這段時間內還沒發過同類警示 → 建立警示。"""
    rows = conn.execute(
        "SELECT DISTINCT seat FROM requests WHERE category=? AND created_at>=? AND status!='cancelled'",
        (category, now - GROUP_WINDOW),
    ).fetchall()
    seats = sorted(r["seat"] for r in rows)
    if len(seats) < GROUP_MIN:
        return None
    recent = conn.execute(
        "SELECT 1 FROM alerts WHERE kind='group' AND category=? AND created_at>=?",
        (category, now - GROUP_WINDOW),
    ).fetchone()
    if recent:
        return None
    cur = conn.execute(
        "INSERT INTO alerts(kind, category, seats, created_at) VALUES('group', ?, ?, ?)",
        (category, json.dumps(seats, ensure_ascii=False), now),
    )
    return {"id": cur.lastrowid, "kind": "group", "category": category, "seats": seats, "created_at": now}


def overdue_loop() -> None:
    """每 15 秒檢查一次等待過久。

    老師頁：每位學生各自標紅並發出提示音。
    LINE：合併成一則，列出「目前所有」等待過久的座位；
    兩則之間至少間隔 OVERDUE_NOTIFY_INTERVAL，期間新增的人會併入下一則。
    """
    last_sent = 0.0
    pending = False  # 有新的等待過久，還沒推 LINE
    while True:
        time.sleep(15)
        try:
            now = time.time()
            with db_lock, db() as conn:
                new_rows = conn.execute(
                    "SELECT * FROM requests WHERE status='waiting' AND overdue_notified=0 AND created_at<=?",
                    (now - OVERDUE,),
                ).fetchall()
                for r in new_rows:
                    conn.execute("UPDATE requests SET overdue_notified=1 WHERE id=?", (r["id"],))
                all_overdue = conn.execute(
                    "SELECT * FROM requests WHERE status='waiting' AND created_at<=? ORDER BY created_at",
                    (now - OVERDUE,),
                ).fetchall()
            for r in new_rows:
                publish("overdue", row_dict(r))
            if new_rows:
                pending = True
            if not all_overdue:
                pending = False  # 都處理掉了，不必再推
            if pending and now - last_sent >= OVERDUE_NOTIFY_INTERVAL:
                items = "、".join(f"{r['seat']}（{int((now - r['created_at']) // 60)} 分）" for r in all_overdue)
                notify("overdue", f"【等待過久】{len(all_overdue)} 人等超過 {int(OVERDUE // 60)} 分鐘：{items}")
                last_sent, pending = now, False
        except Exception:
            log.exception("等待過久檢查失敗")


# ---------- 網頁與 API ----------

app = Flask(__name__)
app.register_blueprint(stats.create_blueprint(db, CATEGORIES))  # F7 統計頁 /stats


def require_teacher() -> None:
    if not TEACHER_KEY:
        return
    key = request.args.get("key") or request.cookies.get("teacher_key") or request.headers.get("X-Teacher-Key")
    if key != TEACHER_KEY:
        abort(403)


@app.get("/")
def student_page():
    ip = client_ip()
    return render_template("student.html", seat=seat_of(ip), categories=CATEGORIES)


@app.get("/teacher")
def teacher_page():
    require_teacher()
    resp = Response(render_template("teacher.html", overdue_min=OVERDUE / 60))
    if request.args.get("key"):
        resp.set_cookie("teacher_key", request.args["key"], httponly=True, samesite="Strict")
    return resp


@app.get("/api/me")
def api_me():
    """學生頁查自己目前的求助狀態。"""
    ip = client_ip()
    with db() as conn:
        r = conn.execute(
            "SELECT * FROM requests WHERE ip=? AND status IN ('waiting','helping') ORDER BY id DESC LIMIT 1", (ip,)
        ).fetchone()
        ahead = 0
        if r and r["status"] == "waiting":
            ahead = conn.execute(
                "SELECT COUNT(*) FROM requests WHERE status='waiting' AND created_at<?", (r["created_at"],)
            ).fetchone()[0]
    return jsonify(seat=seat_of(ip), request=row_dict(r), ahead=ahead)


@app.post("/api/requests")
def api_create():
    data = request.get_json(silent=True) or {}
    category = str(data.get("category", "")).strip()
    note = str(data.get("note", "")).strip()[:200]
    if category not in CATEGORIES:
        return jsonify(error="請選擇問題類別"), 400
    ip = client_ip()
    seat = seat_of(ip)
    now = time.time()
    alert = None
    with db_lock, db() as conn:
        existing = conn.execute(
            "SELECT * FROM requests WHERE ip=? AND status IN ('waiting','helping')", (ip,)
        ).fetchone()
        if existing:
            # 同一台電腦已在排隊：更新內容，不重複排隊
            conn.execute("UPDATE requests SET category=?, note=? WHERE id=?", (category, note, existing["id"]))
            r = conn.execute("SELECT * FROM requests WHERE id=?", (existing["id"],)).fetchone()
            publish("updated", row_dict(r))
            return jsonify(request=row_dict(r), duplicate=True)
        cur = conn.execute(
            "INSERT INTO requests(ip, seat, category, note, created_at) VALUES(?,?,?,?,?)",
            (ip, seat, category, note, now),
        )
        r = conn.execute("SELECT * FROM requests WHERE id=?", (cur.lastrowid,)).fetchone()
        alert = detect_group(conn, category, now)
    publish("created", row_dict(r))
    notify("new", f"【求助】座位 {seat}：{category}" + (f"（{note}）" if note else ""))
    if alert:
        publish("alert", alert)
        notify("group", f"【群體問題】{len(alert['seats'])} 個座位都遇到「{category}」：{'、'.join(alert['seats'])}")
    return jsonify(request=row_dict(r), duplicate=False), 201


@app.post("/api/requests/<int:rid>/cancel")
def api_cancel(rid: int):
    """學生取消自己的求助（只能取消同一台電腦送出的）。"""
    ip = client_ip()
    with db_lock, db() as conn:
        r = conn.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
        if not r or r["ip"] != ip or r["status"] not in OPEN:
            return jsonify(error="找不到可取消的求助"), 404
        conn.execute("UPDATE requests SET status='cancelled', closed_at=? WHERE id=?", (time.time(), rid))
        r = conn.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    publish("updated", row_dict(r))
    return jsonify(request=row_dict(r))


@app.get("/api/requests")
def api_list():
    require_teacher()
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM requests WHERE status IN ('waiting','helping') ORDER BY created_at"
        ).fetchall()
        alerts = conn.execute(
            "SELECT * FROM alerts WHERE dismissed=0 AND created_at>=? ORDER BY id DESC", (time.time() - 3600,)
        ).fetchall()
    return jsonify(
        requests=[row_dict(r) for r in rows],
        alerts=[{**row_dict(a), "seats": json.loads(a["seats"])} for a in alerts],
        server_time=time.time(),
    )


@app.post("/api/requests/<int:rid>/status")
def api_status(rid: int):
    require_teacher()
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in ("waiting", "helping", "resolved"):
        return jsonify(error="狀態只能是 waiting、helping、resolved"), 400
    now = time.time()
    with db_lock, db() as conn:
        r = conn.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
        if not r:
            return jsonify(error="找不到這則求助"), 404
        if status == "helping":
            conn.execute("UPDATE requests SET status='helping', helping_at=? WHERE id=?", (now, rid))
        elif status == "resolved":
            conn.execute("UPDATE requests SET status='resolved', closed_at=? WHERE id=?", (now, rid))
        else:
            conn.execute("UPDATE requests SET status='waiting', helping_at=NULL WHERE id=?", (rid,))
        r = conn.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    publish("updated", row_dict(r))
    return jsonify(request=row_dict(r))


@app.post("/api/alerts/<int:aid>/dismiss")
def api_dismiss(aid: int):
    require_teacher()
    with db_lock, db() as conn:
        conn.execute("UPDATE alerts SET dismissed=1 WHERE id=?", (aid,))
    publish("alert_dismissed", {"id": aid})
    return jsonify(ok=True)


@app.get("/api/stream")
def api_stream():
    require_teacher()
    q: queue.Queue = queue.Queue(maxsize=100)
    with sub_lock:
        subscribers.add(q)

    def gen():
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    yield q.get(timeout=15)
                except queue.Empty:
                    yield ": ping\n\n"  # 保持連線
        finally:
            with sub_lock:
                subscribers.discard(q)

    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def local_ip() -> str:
    """查本機在區網的 IP（不會真的送出封包）。"""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "<Pi的IP>"


init_db()

if __name__ == "__main__":
    threading.Thread(target=overdue_loop, daemon=True).start()
    threading.Thread(target=hardware.loop, args=(db, ENV, OVERDUE), daemon=True).start()  # LCD / LED
    ip = local_ip()
    log.info("問題雷達啟動：學生頁 http://%s:%s/ ，老師頁 http://%s:%s/teacher?key=（.env 的 TEACHER_KEY）", ip, PORT, ip, PORT)
    log.info("LINE 通知事件：%s", ",".join(sorted(NOTIFY_ON)) or "（無）")
    app.run(host="0.0.0.0", port=PORT, threaded=True)
