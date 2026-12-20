"""อ่านอย่างเดียว: เงินเดือนคงเหลือ (หักยอด Pop) สำหรับวิดเจ็ตบน iPhone

- ปิดไว้ก่อนเสมอ: ต้องตั้ง env WIDGET_PUBLIC=1 บน Vercel ถึงจะตอบตัวเลข (ไม่งั้นตอบ 404)
- ตอบเฉพาะตัวเลขล้วน ไม่มีชื่อบัตร/ร้าน/รายการใด ๆ
- ไม่มี token ใด ๆ ในโค้ด ใช้ DATABASE_URL และ DEFAULT_PERSON จาก env เหมือนบอท
"""
import json
import os
import re
from http.server import BaseHTTPRequestHandler

import psycopg2
import psycopg2.extras


def compute(cur, owner):
    cur.execute("SELECT value FROM settings WHERE key=%s", ("current_period",))
    r = cur.fetchone()
    period = r["value"] if r and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", r["value"]) else None
    if not period:
        cur.execute("SELECT period FROM expenses ORDER BY id DESC LIMIT 1")
        r = cur.fetchone()
        period = r["period"] if r else None
    if not period:
        return None
    cur.execute("SELECT COALESCE(SUM(amount),0)::float AS pop FROM expenses WHERE period=%s AND name=%s",
                (period, owner))
    pop = cur.fetchone()["pop"]
    cur.execute("SELECT salary::float AS s FROM period_salary WHERE period<=%s ORDER BY period DESC LIMIT 1",
                (period,))
    sal = cur.fetchone()
    if not sal:
        return None
    return {"period": period, "remaining": round(sal["s"] - pop, 2),
            "salary": round(sal["s"], 2), "pop": round(pop, 2)}


class handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if os.environ.get("WIDGET_PUBLIC") != "1":
            return self._send(404, {"error": "not found"})
        try:
            conn = psycopg2.connect(os.environ["DATABASE_URL"])
            try:
                with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    data = compute(cur, os.environ.get("DEFAULT_PERSON", "Pop"))
            finally:
                conn.close()
        except Exception:
            return self._send(500, {"error": "failed"})
        if not data:
            return self._send(404, {"error": "no data"})
        self._send(200, data)
