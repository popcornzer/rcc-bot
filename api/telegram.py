"""RCC Telegram bot — พิมพ์ข้อความแล้วบันทึกลง Neon (Vercel serverless webhook)

Environment variables:
  DATABASE_URL, TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_SECRET, TELEGRAM_ALLOWED_IDS
  (ไม่บังคับ) DEFAULT_PERSON=Pop  SPLIT_PEOPLE=Pop,Tim  PARTNER_NAME=Tim  PARTNER_TITLE=คุณไชยพร
  (วางข้อความแจ้งเตือนบัตร UOB) CARD_LAST4="1234=UOB World,5678=UOB ONE"  (เลขท้าย 4 หลัก=ชื่อบัตรในแอป)
  (ไม่บังคับ) MERCHANT_ALIAS="WWW.GRAB.COM=Grab,7-ELEVEN=เซเว่น"  (ชื่อร้านจากแจ้งเตือน=ชื่อรายการที่อยากให้ขึ้น)
"""
import hmac
import json
import os
import re
import urllib.request
from html import escape as h
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

import psycopg2
import psycopg2.extras

TZ = timezone(timedelta(hours=7))                      # เวลาไทย (Vercel รันเป็น UTC)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
TH_M = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]
NAMES = ["Pop", "Tim", "Mom", "k-bank", "EXAT"]
NUM = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$|^\d+(?:\.\d+)?$")
MONTH_ALIAS = {m.lower(): i + 1 for i, m in enumerate(MONTHS)}
MONTH_ALIAS.update({"มค": 1, "กพ": 2, "มีค": 3, "เมย": 4, "พค": 5, "มิย": 6,
                    "กค": 7, "สค": 8, "กย": 9, "ตค": 10, "พย": 11, "ธค": 12})

HELP = """🧾 พิมพ์ข้อความเพื่อบันทึกรายจ่าย
รูปแบบ: รายการ จำนวนเงิน บัตร [ผู้จ่าย]

ตัวอย่าง
• tops 450 kfc
• ข้าว 120 uob world pop
• sushiro 880 kfc pop tim  → แบ่งจ่ายเท่ากัน
• grab 150 uob one แบ่ง  → แบ่ง Pop/Tim
• birken 1792 scb tim ผ่อน 1/4
• กาแฟ 54 uob one เมื่อวาน  (หรือ 25/10)
• ค่าห้อง 1500 pa งวด dec

🔔 วางข้อความแจ้งเตือนบัตร UOB (ที่ขึ้นต้น "มีการใช้บัตร UOB-xxxx ...") ได้เลย บอทบันทึกให้อัตโนมัติ
(วางได้หลายข้อความในครั้งเดียว · ต่อท้ายว่า "งวด jan" บังคับงวด · "แบ่ง" แบ่งจ่าย · "tim" เปลี่ยนผู้จ่าย)

✏️ จดผิด? กดปุ่มใต้ข้อความที่บันทึก เปลี่ยนผู้จ่าย บัตร หรืองวดได้เลย

/summary สรุปงวดล่าสุด (หรือ /summary dec ระบุเดือน) พร้อมข้อความแจ้งยอด Tim
/cards ยอดรวมแยกตามบัตร (หรือ /cards dec ระบุเดือน)
/last ดู 10 รายการล่าสุด เลือกแก้หรือลบได้
/undo ยกเลิกรายการที่เพิ่งบันทึก (กู้คืนได้ในเว็บ ตั้งค่า → ถังขยะ)"""


# ---------------- ตัวช่วยคำนวณ ----------------
def norm(s):
    return re.sub(r"[\s\-_.]+", "", s.lower())


def money(x):
    return f"฿{x:,.2f}"


def plabel(p):
    y, m = p.split("-")
    return f"{MONTHS[int(m) - 1]} {y}"


def period_for(d, bill_day, fallback):
    """หลังวันตัดบัตร -> งวดเดือนถัดไป"""
    if not bill_day:
        return fallback
    y, m = d.year, d.month
    if d.day > bill_day:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return f"{y}-{m:02d}"


def split_amounts(amount, n):
    base = round(amount / n, 2)
    return [base] * (n - 1) + [round(amount - base * (n - 1), 2)]


def _fits(rows, i, room):
    """แถวรายคนที่ id ต่อกันตั้งแต่ rows[i] รวมกันได้เท่ายอดบัตรที่เหลือพอดีไหม (เผื่อปัดเศษ 1 บาท)"""
    blank = lambda v: (v or "").strip() in ("", "-")
    total = 0.0
    for j in range(i, len(rows)):
        r = rows[j]
        if not blank(r["type"]) or blank(r["name"]) or (j > i and r["id"] != rows[j - 1]["id"] + 1):
            return False
        total += float(r["amount"])
        if abs(total - room) <= 1:
            return True
        if total > room:
            return False
    return False


def pair_bills(rows):
    """จับคู่แถวแบ่งรายคนกับแถวยอดบัตรของบิลเดียวกัน -> {id แถวแบ่ง: id แถวยอดบัตร} (สำเนาจาก carry.py ของเว็บ)"""
    blank = lambda v: (v or "").strip() in ("", "-")
    pairs, room, prev, heads, taken = {}, 0.0, None, [], False      # heads = [(key, id)]
    rows = sorted(rows, key=lambda x: x["id"])
    for i, r in enumerate(rows):
        amt = float(r["amount"])
        card, person = not blank(r["type"]), not blank(r["name"])
        key = (r["item"], str(r["date"]))
        known, follows = key in [k for k, _ in heads], prev is not None and r["id"] == prev + 1
        near = known or follows
        if card and not person:
            if not (near and heads and not taken):
                room, heads = 0.0, []
            room, taken, prev = room + amt, False, r["id"]
            heads.append((key, r["id"]))
        elif person and not card and amt <= room + 1 and (known or (follows and _fits(rows, i, room))):
            same = [hid for k, hid in heads if k == key]
            pairs[r["id"]] = (same or [heads[-1][1]])[-1]
            room, taken, prev = room - amt, True, r["id"]
        else:
            room, prev, heads = 0.0, None, []
    return pairs


def pack_ids(ids):
    """[5,6,7,9] -> '5-7,9' ย่อ id ที่ติดกัน เพราะ callback_data ของ Telegram ยาวได้ไม่เกิน 64 ไบต์"""
    runs = []
    for i in sorted(set(ids)):
        if runs and i == runs[-1][1] + 1:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    return ",".join(str(x) if x == y else f"{x}-{y}" for x, y in runs)


def unpack_ids(s):
    """'5-7,9' -> [5,6,7,9] (อ่านปุ่มรุ่นเก่าที่เป็น '5,6,7' ได้ด้วย)"""
    out = []
    for m in re.finditer(r"(\d+)(?:-(\d+))?", s):
        x, y = int(m[1]), int(m[2] or m[1])
        out += range(x, min(y, x + 500) + 1)
    return out


def button(text, action, ids):
    """ปุ่มที่พก id ไปด้วย หรือ None ถ้ายาวเกินที่ Telegram รับ"""
    data = f"{action}:{pack_ids(ids)}"
    return {"text": text, "callback_data": data} if len(data) <= 64 else None


def month_of(tok):
    key = norm(tok)
    if key.isdigit() and 1 <= int(key) <= 12:
        return int(key)
    return MONTH_ALIAS.get(key)


def pick_period(month, today):
    """เลือกปีที่ทำให้งวดใกล้วันนี้ที่สุด"""
    now = today.year * 12 + today.month
    y = min((today.year - 1, today.year, today.year + 1), key=lambda yy: abs(yy * 12 + month - now))
    return f"{y}-{month:02d}"


# ---------------- แปลงข้อความ -> รายการ ----------------
def parse_message(text, cards, bill_days, today, default_person="Pop", split_people=("Pop", "Tim"),
                  current_period=None):
    """คืน (dict, None) หรือ (None, ข้อความ error)"""
    toks = text.replace("฿", " ").replace("บาท", " ").split()
    used = [False] * len(toks)
    card_map = {norm(c): c for c in cards}
    person_map = {norm(p): p for p in NAMES}
    d, period_month, inst_no, inst_total, split = today, None, None, None, False
    card, persons = "", []

    for i, t in enumerate(toks):                       # ผ่อน n/m  (หรือ ผ่อน3/10)
        if used[i]:
            continue
        m = re.fullmatch(r"ผ่อน(\d+)(?:/(\d+))?", t)
        if m:
            inst_no, inst_total = int(m[1]), (int(m[2]) if m[2] else None)
            used[i] = True
        elif t == "ผ่อน" and i + 1 < len(toks):
            m = re.fullmatch(r"(\d+)(?:/(\d+))?", toks[i + 1])
            if m:
                inst_no, inst_total = int(m[1]), (int(m[2]) if m[2] else None)
                used[i] = used[i + 1] = True
    if inst_no and inst_total and inst_no > inst_total:
        return None, "งวดผ่อนต้องไม่มากกว่าจำนวนงวดทั้งหมด"

    for i, t in enumerate(toks):                       # งวด <เดือน>
        if not used[i] and t == "งวด" and i + 1 < len(toks) and month_of(toks[i + 1]):
            period_month = month_of(toks[i + 1])
            used[i] = used[i + 1] = True

    for i, t in enumerate(toks):                       # วันที่ / แบ่งจ่าย
        if used[i]:
            continue
        low = t.lower()
        if low in ("เมื่อวาน", "วานนี้", "yesterday"):
            d, used[i] = today - timedelta(days=1), True
        elif low in ("วันนี้", "today"):
            used[i] = True
        elif low in ("แบ่ง", "หาร", "split"):
            split, used[i] = True, True
        else:
            m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", t)
            if m:
                yy = int(m[3]) if m[3] else today.year
                yy = yy + 2000 if yy < 100 else yy
                if yy > 2400:
                    yy -= 543                              # พ.ศ. -> ค.ศ.
                try:
                    d = date(yy, int(m[2]), int(m[1]))
                except ValueError:
                    return None, f"วันที่ไม่ถูกต้อง: {t}"
                if not m[3] and d > today + timedelta(days=31):
                    d = date(yy - 1, d.month, d.day)
                used[i] = True

    for n in (3, 2, 1):                                # ชื่อบัตร (ยาวสุดก่อน เช่น "uob world")
        if card:
            break
        for i in range(len(toks) - n + 1):
            if any(used[i:i + n]):
                continue
            key = norm("".join(toks[i:i + n]))
            if key in card_map:
                card = card_map[key]
                for j in range(i, i + n):
                    used[j] = True
                break

    for i, t in enumerate(toks):                       # ผู้จ่าย (pop, pop+tim, pop/tim)
        if used[i]:
            continue
        parts = re.split(r"[+/,&]", t)
        if all(p and norm(p) in person_map for p in parts):
            for p in parts:
                name = person_map[norm(p)]
                if name not in persons:
                    persons.append(name)
            used[i] = True

    idx = [i for i, t in enumerate(toks) if not used[i] and NUM.match(t)]
    if not idx:
        return None, "ไม่พบจำนวนเงิน"
    amount = float(toks[idx[-1]].replace(",", ""))     # ตัวเลขท้ายสุดคือยอดเงิน
    used[idx[-1]] = True
    if amount <= 0:
        return None, "จำนวนเงินต้องมากกว่า 0"
    item = " ".join(t for i, t in enumerate(toks) if not used[i]).strip()
    if not item:
        return None, "ไม่พบชื่อรายการ"

    if split and len(persons) < 2:
        persons = list(split_people)
    if not persons:
        persons = [default_person]
    fallback = current_period or f"{today.year}-{today.month:02d}"   # ไม่รู้งวด -> ใช้งวดปัจจุบันที่ตั้งไว้ในแอป
    period = pick_period(period_month, today) if period_month else period_for(d, bill_days.get(card), fallback)
    if period_month:
        reason = "ตามที่ระบุ"
    elif bill_days.get(card):
        reason = f"ตัดบัตรวันที่ {bill_days[card]}"
    elif current_period:
        reason = "ตามงวดปัจจุบัน"
    else:
        reason = "ตามเดือนปฏิทิน"
    return dict(amount=amount, item=item, card=card, persons=persons, date=d, period=period,
                inst_no=inst_no, inst_total=inst_total, period_forced=bool(period_month),
                bill_known=bool(card and bill_days.get(card)), period_reason=reason), None


# ---------------- ฐานข้อมูล ----------------
_ready = False


def init_db(cur):
    global _ready
    if _ready:
        return
    cur.execute("CREATE TABLE IF NOT EXISTS tg_updates (update_id BIGINT PRIMARY KEY, "
                "created_at TIMESTAMPTZ DEFAULT now())")
    cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    cur.execute("CREATE TABLE IF NOT EXISTS period_salary (period TEXT PRIMARY KEY, salary NUMERIC NOT NULL)")
    cur.execute("CREATE TABLE IF NOT EXISTS trash (id SERIAL PRIMARY KEY, src TEXT NOT NULL, data JSONB NOT NULL, "
                "deleted_at TIMESTAMPTZ NOT NULL DEFAULT now())")          # ตารางเดียวกับเว็บ
    cur.execute("ALTER TABLE expense_types ADD COLUMN IF NOT EXISTS bill_day INT")
    _ready = True


def save_expense(cur, chat_id, p):
    amt = p["amount"]

    def row(t, n, a):
        return (p["period"], p["date"], p["item"], t, n, a, "", p["inst_no"], p["inst_total"], False)

    rows = []
    if len(p["persons"]) >= 2:                          # แถวยอดรวมบัตร + แถวแบ่งตามคน (เหมือนในแอป)
        if p["card"]:
            rows.append(row(p["card"], "", amt))
        rows += [row("", n, a) for n, a in zip(p["persons"], split_amounts(amt, len(p["persons"])))]
    else:
        rows.append(row(p["card"], p["persons"][0], amt))
    ids = []
    for r in rows:
        cur.execute("INSERT INTO expenses (period,date,item,type,name,amount,description,inst_no,inst_total,"
                    "recurring) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id", r)
        ids.append(cur.fetchone()["id"])
    cur.execute("INSERT INTO settings (key,value) VALUES (%s,%s) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (f"tg_last_{chat_id}", json.dumps(ids)))
    return ids


def saved_text(p):
    lines = [f"✅ บันทึกแล้ว → งวด {plabel(p['period'])} ({p['period_reason']})", f"{p['item']}  {money(p['amount'])}"]
    meta = [f"บัตร {p['card']}" if p["card"] else "ไม่ระบุบัตร"]
    if len(p["persons"]) >= 2:
        shares = split_amounts(p["amount"], len(p["persons"]))
        meta.append("แบ่ง " + " · ".join(f"{n} {money(a)}" for n, a in zip(p["persons"], shares)))
    else:
        meta.append(p["persons"][0])
    meta.append(f"{p['date'].day} {TH_M[p['date'].month - 1]}")
    if p["inst_no"]:
        meta.append(f"ผ่อน {p['inst_no']}/{p['inst_total']}" if p["inst_total"] else f"ผ่อน #{p['inst_no']}")
    lines.append(" · ".join(meta))
    if not p["period_forced"]:
        if not p["card"]:
            lines.append("⚠️ ไม่ได้ระบุบัตร (ถ้าผิดงวด ให้ /undo แล้วพิมพ์ใหม่ใส่ งวด dec)")
        elif not p["bill_known"]:
            lines.append(f"⚠️ บัตร {p['card']} ยังไม่ได้ตั้งวันตัด (ตั้งได้ในแอป แท็บ ⚙️ ตั้งค่า)")
    return "\n".join(lines)


def get_balance(cur, owner, period):
    """(เงินเดือนคงเหลือ, ฐาน) ของงวด หรือ None ถ้ายังไม่เคยตั้งฐาน (สูตรเดียวกับเว็บและ balance.py)"""
    cur.execute("SELECT salary::float AS s FROM period_salary WHERE period<=%s ORDER BY period DESC LIMIT 1", (period,))
    sal = cur.fetchone()
    if not sal:
        return None
    cur.execute("SELECT COALESCE(SUM(amount),0)::float AS pop FROM expenses WHERE period=%s AND name=%s", (period, owner))
    return round(sal["s"] - cur.fetchone()["pop"], 2), sal["s"]


def balance_text(cur, owner, periods):
    """บรรทัดเงินคงเหลือท้ายข้อความบันทึก: เตือนเมื่อเหลือน้อยกว่า 20% หรือใช้เกิน (เกณฑ์เดียวกับน้องออมในเว็บ)"""
    out = []
    for p in sorted(set(periods)):
        b = get_balance(cur, owner, p)
        if not b:
            continue
        left, base = b
        if left < 0:
            pct = f" ({-left / base * 100:,.0f}%)" if base > 0 else ""
            out.append(f"🚨 งวด {plabel(p)} ใช้เกินเงินเดือน {money(-left)}{pct}")
        elif base > 0:
            low = left / base < 0.2
            out.append(f"{'⚠️ ใกล้หมดแล้ว' if low else '🌱'} งวด {plabel(p)} เหลือ {money(left)} ({left / base * 100:.0f}%)")
    return "\n".join(out)


def get_current_period(cur):
    cur.execute("SELECT value FROM settings WHERE key=%s", ("current_period",))
    r = cur.fetchone()
    return r["value"] if r and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", r["value"]) else None


def resolve_period(cur, month, today, current_period):
    """งวดที่ใช้สรุป: ระบุเดือน → งวดนั้น, ไม่ระบุ → งวดปัจจุบันที่ตั้งในแอป, ไม่มี → งวดของรายการล่าสุด"""
    if month:
        return pick_period(month, today)
    if current_period:
        return current_period
    cur.execute("SELECT period FROM expenses ORDER BY id DESC LIMIT 1")
    r = cur.fetchone()
    return r["period"] if r else None


def cards_text(cur, month=None, today=None, current_period=None):
    """ยอดรวมแยกตามบัตรของงวด (นับเฉพาะแถวที่ระบุบัตร = ยอดที่ธนาคารเรียกเก็บ)"""
    period = resolve_period(cur, month, today, current_period)
    if not period:
        return "ยังไม่มีข้อมูล"
    cur.execute("SELECT e.type AS card, SUM(e.amount)::float AS total, COUNT(*) AS n, MAX(t.bill_day) AS bill_day "
                "FROM expenses e LEFT JOIN expense_types t ON t.name = e.type "
                "WHERE e.period=%s AND e.type NOT IN ('','-') GROUP BY e.type ORDER BY total DESC", (period,))
    rows = cur.fetchall()
    if not rows:
        return f"งวด {plabel(period)} ยังไม่มีรายการบัตร"
    out = [f"💳 ยอดตามบัตร · งวด {plabel(period)}"]
    for r in rows:
        cut = f" · ตัด {r['bill_day']}" if r.get("bill_day") else ""
        out.append(f"{h(r['card'])}{cut}: {money(r['total'])} ({r['n']} รายการ)")
    out.append(f"\nรวมทุกบัตร {money(sum(r['total'] for r in rows))}")
    return "\n".join(out)


def summary_text(cur, owner, partner, title, month=None, today=None, current_period=None):
    """สรุปงวด + ข้อความแจ้งยอดค้างของ partner (HTML: แตะ <code> เพื่อคัดลอกใน Telegram)"""
    period = resolve_period(cur, month, today, current_period)
    if not period:
        return "ยังไม่มีข้อมูล"
    cur.execute("SELECT COALESCE(SUM(amount) FILTER (WHERE name=%s),0)::float AS pop, "
                "COALESCE(SUM(amount) FILTER (WHERE name=%s),0)::float AS partner, "
                "COALESCE(SUM(amount) FILTER (WHERE type NOT IN ('','-')),0)::float AS card, "
                "COALESCE(SUM(amount) FILTER (WHERE name NOT IN ('','-')),0)::float AS person "
                "FROM expenses WHERE period=%s", (owner, partner, period))
    s = cur.fetchone()
    if not s["card"] and not s["person"]:
        return f"งวด {plabel(period)} ยังไม่มีรายการ"
    cur.execute("SELECT salary::float AS s FROM period_salary WHERE period<=%s ORDER BY period DESC LIMIT 1", (period,))
    sal = cur.fetchone()
    out = [f"📊 งวด {plabel(period)}"]
    if sal:
        out.append(f"💰 เงินเดือนคงเหลือ {money(sal['s'] - s['pop'])} (ฐาน ฿{sal['s']:,.0f})")
    out += [f"{h(owner)} {money(s['pop'])}", f"{h(partner)} {money(s['partner'])}",
            f"รวมทุกบัตร {money(s['card'])} · รวมทุกคน {money(s['person'])}"]
    if s["partner"] > 0:
        msg = f"เรียน{title} ยอดค้างชำระ จำนวน {s['partner']:,.2f} บาท กำหนดจ่ายภายในสิ้นเดือนครับ"
        out += ["", "📩 ข้อความแจ้งยอด (แตะเพื่อคัดลอก)", f"<code>{h(msg)}</code>"]
    else:
        out.append(f"{h(partner)} ไม่มียอดค้างในงวดนี้")
    return "\n".join(out)


def undo_ids(cur, ids):
    """ย้ายไปตาราง trash ในคำสั่งเดียว (กู้คืนได้ในเว็บ) คืนจำนวนแถวที่ลบจริง"""
    cur.execute("WITH d AS (DELETE FROM expenses WHERE id = ANY(%s) RETURNING *) "
                "INSERT INTO trash (src, data) SELECT 'expenses', to_jsonb(d) FROM d ORDER BY d.id RETURNING id", (list(ids),))
    return len(cur.fetchall())


# ---------------- /last: ดูและลบรายการล่าสุด ----------------
LAST_N = 10


def recent_bills(cur):
    """บิลที่บันทึกล่าสุด ใหม่สุดก่อน แต่ละบิลคือ list ของแถว (แถวยอดบัตรก่อน ตามด้วยแถวรายคน)"""
    cur.execute("SELECT id, period, date, item, type, name, amount::float AS amount, inst_no, inst_total "
                "FROM expenses ORDER BY id DESC LIMIT %s", (LAST_N * 12,))
    rows = cur.fetchall()
    pairs = {}
    for p in {r["period"] for r in rows}:                # จับคู่ภายในงวดเดียวกันเหมือนเว็บ
        pairs.update(pair_bills([r for r in rows if r["period"] == p]))
    bills = {r["id"]: [r] for r in rows if r["id"] not in pairs}
    for r in sorted(rows, key=lambda x: x["id"]):
        if r["id"] in pairs:
            bills[pairs[r["id"]]].append(r)
    return [bills[i] for i in sorted(bills, reverse=True)][:LAST_N]


def bill_text(rows):
    r = rows[0]
    names = [x["name"] for x in rows if (x["name"] or "").strip() not in ("", "-")]
    meta = [r["type"] if (r["type"] or "").strip() not in ("", "-") else "",
            ("แบ่ง " if len(rows) > 1 else "") + ", ".join(dict.fromkeys(names)) if names else "",
            f"ผ่อน {r['inst_no']}" + (f"/{r['inst_total']}" if r["inst_total"] else "") if r["inst_no"] else "",
            f"{r['date'].day} {TH_M[r['date'].month - 1]}" if r["date"] else "", f"งวด {plabel(r['period'])}"]
    item = r["item"] if len(r["item"]) <= 60 else r["item"][:59] + "…"
    return f"{item}  {money(r['amount'])}\n    " + " · ".join(m for m in meta if m)


def last_view(cur, note=""):
    """(ข้อความ, ปุ่ม) ของ /last"""
    bills = recent_bills(cur)
    head = f"{note}\n\n" if note else ""
    if not bills:
        return head + "ยังไม่มีรายการ", {"inline_keyboard": []}
    text = head + f"🕘 {len(bills)} รายการที่บันทึกล่าสุด\n\n" + "\n".join(
        f"{n}. {bill_text(b)}" for n, b in enumerate(bills, 1)) + "\n\nกดเลขเพื่อแก้หรือลบ"
    btns = [b for b in (button(f"✏️ {n}", "d", [r["id"] for r in b]) for n, b in enumerate(bills, 1)) if b]
    return text, {"inline_keyboard": [btns[i:i + 5] for i in range(0, len(btns), 5)]}


def last_callback(cur, action, ids):
    """d = เลือกแก้หรือลบ, x = ลบ, l = กลับไปรายการ"""
    if action == "d":
        rows = load_rows(cur, ids)
        if not rows:
            return last_view(cur, "รายการนั้นถูกลบไปแล้ว")
        ids = [r["id"] for r in rows]
        edit = [edit_row(ids)] if is_bill(rows) else []
        return (f"แก้หรือลบรายการนี้?\n\n{bill_text(rows)}\n\nลบแล้วกู้คืนได้ในเว็บ ตั้งค่า → ถังขยะ",
                {"inline_keyboard": edit + [[button("🗑 ลบ", "x", ids), {"text": "กลับ", "callback_data": "l:"}]]})
    if action == "x":
        n = undo_ids(cur, ids)
        return last_view(cur, f"ย้ายไปถังขยะแล้ว ({n} แถว)" if n else "รายการนั้นถูกลบไปแล้ว")
    return last_view(cur)


# ---------------- ปุ่มแก้: ผู้จ่าย / บัตร / งวด ----------------
# callback_data: ep|ec|em:<ids> เปิดเมนู · sp:<คน หรือ +>:<ids> · sc:<id บัตร>:<ids> · sm:<งวด>:<ids> · b:<ids> กลับ
EDIT_ACTIONS = ("ep", "ec", "em", "sp", "sc", "sm", "b")


def blank(v):
    return (v or "").strip() in ("", "-")


def load_rows(cur, ids, lock=False):
    cur.execute("SELECT id, period, date, item, type, name, amount::float AS amount, description, inst_no, inst_total, "
                "recurring FROM expenses WHERE id = ANY(%s) ORDER BY id" + (" FOR UPDATE" if lock else ""), (list(ids),))
    return cur.fetchall()


def is_bill(rows):
    """แถวเหล่านี้เป็นบิลเดียวที่ครบทั้งบิลไหม: แถวเดียว หรือ (แถวยอดบัตร +) แถวรายคนที่รวมกันได้เท่ายอดบัตร"""
    if len(rows) <= 1:
        return len(rows) == 1
    head = not blank(rows[0]["type"]) and blank(rows[0]["name"])
    shares = rows[1:] if head else rows
    return (len({(r["item"], r["date"], r["period"]) for r in rows}) == 1
            and len({r["name"] for r in shares}) == len(shares)
            and all(blank(r["type"]) and not blank(r["name"]) for r in shares)
            and (not head or abs(sum(r["amount"] for r in shares) - rows[0]["amount"]) < 0.01))


def edit_row(ids):
    return [b for b in (button("👤 ผู้จ่าย", "ep", ids), button("💳 บัตร", "ec", ids), button("🗓 งวด", "em", ids)) if b]


def edit_markup(ids):
    """ปุ่มแก้ + ปุ่มยกเลิก สำหรับข้อความที่มีบิลเดียว"""
    return {"inline_keyboard": [r for r in (edit_row(ids), [b for b in (button("↩️ ยกเลิกรายการนี้", "u", ids),) if b]) if r]}


def shift_period(p, k):
    n = int(p[:4]) * 12 + int(p[5:]) - 1 + k
    return f"{n // 12}-{n % 12 + 1:02d}"


def replace_bill(cur, chat_id, rows, card, persons):
    """สร้างบิลใหม่แทนของเดิมเมื่อจำนวนแถวเปลี่ยน (แถวของบิลต้องมี id ต่อกัน) ของเดิมไปถังขยะ คืน id ใหม่"""
    r = rows[0]
    amt = r["amount"] if len(rows) == 1 or not blank(r["type"]) else round(sum(x["amount"] for x in rows), 2)
    old = [x["id"] for x in rows]
    undo_ids(cur, old)
    if len(persons) >= 2:
        new = ([(card, "", amt)] if card else []) + [("", n, v) for n, v in zip(persons, split_amounts(amt, len(persons)))]
    else:
        new = [(card, persons[0], amt)]
    ids = []
    for t, n, v in new:
        cur.execute("INSERT INTO expenses (period,date,item,type,name,amount,description,inst_no,inst_total,recurring) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (r["period"], r["date"], r["item"], t, n, v, r["description"], r["inst_no"], r["inst_total"], r["recurring"]))
        ids.append(cur.fetchone()["id"])
    key = f"tg_last_{chat_id}"                           # ให้ /undo ยังชี้ไปที่บิลนี้
    cur.execute("SELECT value FROM settings WHERE key=%s", (key,))
    s = cur.fetchone()
    last = json.loads(s["value"]) if s else []
    if set(last) & set(old):
        cur.execute("UPDATE settings SET value=%s WHERE key=%s",
                    (json.dumps(sorted((set(last) - set(old)) | set(ids))), key))
    return ids


def edit_callback(cur, chat_id, action, arg, today, owner, split_people):
    """คืน (ข้อความ, ปุ่ม, None) หรือ (None, None, ข้อความเตือน) เมื่อแก้ไม่ได้"""
    val, ids = "", arg
    if action in ("sp", "sc", "sm"):
        val, _, ids = arg.rpartition(":")
    ids = unpack_ids(ids)
    rows = load_rows(cur, ids, lock=True)                # ล็อกแถวไว้ กันกดซ้ำสองครั้งพร้อมกัน
    if len(rows) != len(ids) or not is_bill(rows):
        return None, None, "รายการนี้ถูกแก้หรือลบไปแล้ว ดูล่าสุดได้ที่ /last"
    r = rows[0]
    card = "" if blank(r["type"]) else r["type"]
    persons = [x["name"] for x in rows if not blank(x["name"])]
    cur.execute("SELECT id, name, bill_day FROM expense_types ORDER BY id")
    types = [t for t in cur.fetchall() if t["name"]]

    if action in ("ep", "ec", "em"):
        if action == "ep":
            q = "ใครจ่าย?"
            opts = [button(n, f"sp:{n}", ids) for n in NAMES if persons != [n]]
            if len(split_people) >= 2 and set(persons) != set(split_people):
                opts.append(button("แบ่ง " + "/".join(split_people), "sp:+", ids))
        elif action == "ec":
            q = "ใช้บัตรไหน?"
            opts = [button(t["name"], f"sc:{t['id']}", ids) for t in types if t["name"] != card]
        else:
            q = "ลงงวดไหน?"
            opts = [button(plabel(p), f"sm:{p}", ids) for p in (shift_period(r["period"], k) for k in (-2, -1, 1, 2))]
        opts = [b for b in opts if b]
        grid = [opts[i:i + 2] for i in range(0, len(opts), 2)]
        return f"{bill_text(rows)}\n\n{q}", {"inline_keyboard": grid + [[button("กลับ", "b", ids)]]}, None

    note = ""
    if action == "sp":
        new = list(split_people) if val == "+" else [val]
        if len(new) < 1 or (val != "+" and val not in NAMES):
            return None, None, "ไม่รู้จักผู้จ่ายนี้"
        if new != persons:
            if len(rows) == 1 and len(new) == 1:
                cur.execute("UPDATE expenses SET name=%s WHERE id=%s", (new[0], r["id"]))
            else:
                ids = replace_bill(cur, chat_id, rows, card, new)
        note = "✅ เปลี่ยนผู้จ่ายแล้ว"
    elif action == "sc":
        t = next((t for t in types if str(t["id"]) == val), None)
        if not t:
            return None, None, "ไม่มีบัตรนี้ในแอปแล้ว"
        note = "✅ เปลี่ยนบัตรแล้ว"
        if t["name"] != card:
            if len(rows) > 1 and not card:               # บิลแบ่งที่ไม่มีแถวยอดบัตร ต้องเพิ่มแถวไว้หน้าสุด
                ids = replace_bill(cur, chat_id, rows, t["name"], persons)
            else:
                cur.execute("UPDATE expenses SET type=%s WHERE id=%s", (t["name"], r["id"]))
            if r["date"]:                                # งวดที่ได้จากวันตัดบัตรเดิม -> คิดใหม่ตามบัตรใหม่ งวดที่เลือกเองคงไว้
                fallback = get_current_period(cur) or f"{today.year}-{today.month:02d}"
                old_day = next((x["bill_day"] for x in types if x["name"] == card), None)
                p = period_for(r["date"], t["bill_day"], fallback)
                if r["period"] == period_for(r["date"], old_day, fallback) and p != r["period"]:
                    cur.execute("UPDATE expenses SET period=%s WHERE id = ANY(%s)", (p, ids))
                    note += f" และย้ายไปงวด {plabel(p)} {'ตามวันตัดบัตร' if t['bill_day'] else 'ตามงวดปัจจุบัน'}"
    elif action == "sm":
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", val):
            return None, None, "งวดไม่ถูกต้อง"
        cur.execute("UPDATE expenses SET period=%s WHERE id = ANY(%s)", (val, ids))
        note = "✅ เปลี่ยนงวดแล้ว"

    rows = load_rows(cur, ids)
    bal = balance_text(cur, owner, [rows[0]["period"]])
    return "\n".join(x for x in (note, bill_text(rows), bal) if x), edit_markup(ids), None


# ---------------- แจ้งเตือนบัตร UOB (คัดลอกมาวาง) ----------------
NOTE_RE = re.compile(r"มีการใช้บัตร\s*UOB\s*[-–]?\s*(\d{4})\s*@?\s*(.+?)\s+(\d[\d,]*(?:\.\d+)?)\s*THB\s*"
                     r"วันที่\s*(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", re.S)


def looks_like_uob(text):
    return bool(re.search(r"มีการใช้บัตร|You have spent", text) and re.search(r"UOB\s*[-–]?\s*\d{4}", text, re.I))


def _env_map(name, key_digits=False):
    out = {}
    for part in re.split(r"[,\n;]", os.environ.get(name, "")):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v and (not key_digits or re.fullmatch(r"\d{4}", k)):
                out[k] = v
    return out


def merchant_item(raw):
    """ชื่อร้านจากแจ้งเตือน -> ชื่อรายการ (ตาราง MERCHANT_ALIAS ก่อน ไม่งั้นตัด www./.com แล้วจัดตัวพิมพ์)"""
    raw = re.sub(r"\s+", " ", raw).strip(" @")
    for k, v in _env_map("MERCHANT_ALIAS").items():
        if norm(k) == norm(raw):
            return v
    name = re.sub(r"^www\.", "", raw, flags=re.I)
    name = re.sub(r"\.(com|co\.th|net|th)$", "", name, flags=re.I)
    return name.title() if re.fullmatch(r"[A-Z0-9 .&'\-]+", name) else name


def parse_uob_notifications(text, cards, bill_days, today, default_person="Pop", current_period=None,
                            split_people=("Pop", "Tim")):
    """คืน list ของ (dict, None) หรือ (None, ข้อความ error) หนึ่งรายการต่อหนึ่งแจ้งเตือนที่พบ"""
    last4 = _env_map("CARD_LAST4", key_digits=True)
    card_map = {norm(c): c for c in cards}
    results = []
    fm = re.search(r"งวด\s*(\S+)", text)                 # ต่อท้ายข้อความว่า "งวด jan" เพื่อบังคับงวด
    forced = month_of(fm[1]) if fm else None
    split, persons = False, []                           # ต่อท้ายว่า "แบ่ง" หรือชื่อคน เช่น "pop tim" / "tim"
    person_map = {norm(x): x for x in NAMES}
    for t in NOTE_RE.sub(" ", text).split():
        if t.lower() in ("แบ่ง", "หาร", "split"):
            split = True
            continue
        parts = re.split(r"[+/,&]", t)
        if all(q and norm(q) in person_map for q in parts):
            for q in parts:
                if person_map[norm(q)] not in persons:
                    persons.append(person_map[norm(q)])
    if split and len(persons) < 2:
        persons = list(split_people)
    if not persons:
        persons = [default_person]
    for m in NOTE_RE.finditer(text):
        l4, raw, amt = m[1], m[2], float(m[3].replace(",", ""))
        name = last4.get(l4)
        if not name:
            results.append((None, f"ไม่รู้จักบัตรเลขท้าย {l4} (ตั้งใน Vercel → CARD_LAST4 เช่น {l4}=UOB World)"))
            continue
        card = card_map.get(norm(name))
        if not card:
            results.append((None, f"บัตร “{name}” (เลขท้าย {l4}) ไม่มีในรายการบัตรของแอป"))
            continue
        yy = int(m[6]) if m[6] else today.year
        yy = yy + 2000 if yy < 100 else (yy - 543 if yy > 2400 else yy)
        try:
            d = date(yy, int(m[5]), int(m[4]))
        except ValueError:
            results.append((None, f"วันที่ไม่ถูกต้อง: {m[4]}/{m[5]}"))
            continue
        if not m[6] and d > today + timedelta(days=31):
            d = date(yy - 1, d.month, d.day)
        if amt <= 0:
            results.append((None, "จำนวนเงินต้องมากกว่า 0"))
            continue
        item = merchant_item(raw)
        bd = bill_days.get(card)
        fallback = current_period or f"{today.year}-{today.month:02d}"
        reason = f"ตัดบัตรวันที่ {bd}" if bd else ("ตามงวดปัจจุบัน" if current_period else "ตามเดือนปฏิทิน")
        if forced:
            period, reason = pick_period(forced, today), "ตามที่ระบุ"
        else:
            period = period_for(d, bd, fallback)
        results.append((dict(amount=amt, item=item, card=card, persons=list(persons), date=d,
                             period=period, inst_no=None, inst_total=None,
                             period_forced=bool(forced), bill_known=bool(bd), period_reason=reason), None))
    if not results:
        results.append((None, "อ่านข้อความแจ้งเตือนไม่ออก (รองรับรูปแบบ “มีการใช้บัตร UOB-xxxx @ร้าน 0.00 THB วันที่ dd/mm”)"))
    return results


def handle_notifications(cur, chat_id, text, cards, bill_days, today, owner, current_period):
    split_people = split_names()
    results = parse_uob_notifications(text, cards, bill_days, today, owner, current_period, split_people)
    lines, all_ids = [], []
    for p, err in results:
        if err:
            lines.append(f"❓ {err}")
            continue
        cur.execute("SELECT 1 FROM expenses WHERE date=%s AND type=%s AND amount=%s AND item=%s LIMIT 1",
                    (p["date"], p["card"], p["amount"], p["item"]))
        if cur.fetchone():
            lines.append(f"⚠️ ข้าม: มี {p['item']} {money(p['amount'])} ({p['card']}, {p['date'].day} "
                         f"{TH_M[p['date'].month - 1]}) อยู่แล้ว — ถ้าเป็นรายการซ้ำจริง พิมพ์บันทึกเองได้")
            continue
        ids = save_expense(cur, chat_id, p)
        all_ids += ids
        lines.append(saved_text(p))
    if all_ids:                                          # ให้ /undo ย้อนทุกรายการจากข้อความนี้
        cur.execute("INSERT INTO settings (key,value) VALUES (%s,%s) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (f"tg_last_{chat_id}", json.dumps(all_ids)))
    bal = balance_text(cur, owner, [p["period"] for p, err in results if p]) if all_ids else ""
    return "\n\n".join(lines + ([bal] if bal else [])), all_ids


# ---------------- ประมวลผล update ----------------
def allowed_ids():
    return {int(x) for x in re.findall(r"\d+", os.environ.get("TELEGRAM_ALLOWED_IDS", ""))}


def split_names():
    return [x.strip() for x in os.environ.get("SPLIT_PEOPLE", "Pop,Tim").split(",") if x.strip()]


def undo_markup(ids):
    b = button("↩️ ยกเลิกรายการนี้", "u", ids) if ids else None      # ยาวเกิน -> ไม่มีปุ่ม ใช้ /undo แทน
    return {"inline_keyboard": [[b]]} if b else None


def chunks(text, limit=4000):
    """แบ่งข้อความยาวตามย่อหน้า (Telegram รับได้ 4096 ตัวอักษรต่อข้อความ)"""
    out = [""]
    for part in text.split("\n\n"):
        if out[-1] and len(out[-1]) + len(part) + 2 > limit:
            out.append("")
        out[-1] += ("\n\n" if out[-1] else "") + part[:limit]
    return out


def handle_update(upd, cur, today=None):
    """คืนรายการคำสั่งที่ต้องส่งไป Telegram หลัง commit: [(method, payload), ...]"""
    cur.execute("INSERT INTO tg_updates (update_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING update_id",
                (upd.get("update_id"),))
    if not cur.fetchone():
        return []                                       # update ซ้ำ (Telegram ส่งซ้ำ) ข้าม
    cur.execute("DELETE FROM tg_updates WHERE created_at < now() - interval '7 days'")
    allowed = allowed_ids()
    owner = os.environ.get("DEFAULT_PERSON", "Pop")

    cb = upd.get("callback_query")
    if cb:
        if cb["from"]["id"] not in allowed:
            return [("answerCallbackQuery", {"callback_query_id": cb["id"], "text": "ไม่มีสิทธิ์"})]
        action, _, arg = str(cb.get("data", "")).partition(":")
        if action in ("u", "d", "x", "l"):
            ids, markup = unpack_ids(arg), None
            if action == "u":
                n = undo_ids(cur, ids)
                text = f"↩️ ยกเลิกแล้ว ({n} แถว) กู้คืนได้ในเว็บ ตั้งค่า → ถังขยะ" if n else "รายการนี้ถูกลบไปแล้ว"
            else:
                text, markup = last_callback(cur, action, ids)
            msg = cb.get("message") or {}
            acts = [("answerCallbackQuery", {"callback_query_id": cb["id"]})]
            if msg:
                payload = {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"], "text": text}
                if markup:
                    payload["reply_markup"] = markup
                acts.append(("editMessageText", payload))
            return acts
        if action in EDIT_ACTIONS and cb.get("message"):
            chat, mid = cb["message"]["chat"]["id"], cb["message"]["message_id"]
            text, markup, alert = edit_callback(cur, chat, action, arg, today or datetime.now(TZ).date(), owner, split_names())
            if alert:                                   # ไม่แตะข้อความเดิม เผื่อเป็นการกดซ้ำหลังแก้สำเร็จ
                return [("answerCallbackQuery", {"callback_query_id": cb["id"], "text": alert, "show_alert": True})]
            return [("answerCallbackQuery", {"callback_query_id": cb["id"]}),
                    ("editMessageText", {"chat_id": chat, "message_id": mid, "text": text, "reply_markup": markup})]
        return [("answerCallbackQuery", {"callback_query_id": cb["id"]})]

    msg = upd.get("message")
    if not msg or "text" not in msg:
        return []
    chat_id, uid = msg["chat"]["id"], (msg.get("from") or {}).get("id")

    def say(text, markup=None, parse_mode=None):
        payload = {"chat_id": chat_id, "text": text}
        if markup:
            payload["reply_markup"] = markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return [("sendMessage", payload)]

    if uid not in allowed:
        return say(f"⛔ ไม่มีสิทธิ์ใช้งานบอทนี้\nID ของคุณ: {uid}\n(เจ้าของนำเลขนี้ไปใส่ใน TELEGRAM_ALLOWED_IDS)")

    text = msg["text"].strip()
    today = today or datetime.now(TZ).date()
    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            return say(HELP)
        if cmd == "/summary":
            parts = text.split()
            month = month_of(parts[1]) if len(parts) > 1 else None
            if len(parts) > 1 and not month:
                return say("ใช้แบบ /summary หรือ /summary dec (ระบุเดือน)")
            partner = os.environ.get("PARTNER_NAME", "Tim")
            title = os.environ.get("PARTNER_TITLE", "คุณไชยพร")
            return say(summary_text(cur, owner, partner, title, month, today, get_current_period(cur)), parse_mode="HTML")
        if cmd == "/cards":
            parts = text.split()
            month = month_of(parts[1]) if len(parts) > 1 else None
            if len(parts) > 1 and not month:
                return say("ใช้แบบ /cards หรือ /cards dec (ระบุเดือน)")
            return say(cards_text(cur, month, today, get_current_period(cur)), parse_mode="HTML")
        if cmd == "/last":
            return say(*last_view(cur))
        if cmd == "/undo":
            key = f"tg_last_{chat_id}"
            cur.execute("SELECT value FROM settings WHERE key=%s", (key,))
            r = cur.fetchone()
            if not r:
                return say("ไม่มีรายการให้ยกเลิก")
            n = undo_ids(cur, json.loads(r["value"]))
            cur.execute("DELETE FROM settings WHERE key=%s", (key,))
            return say(f"↩️ ยกเลิกรายการล่าสุดแล้ว ({n} แถว) กู้คืนได้ในเว็บ ตั้งค่า → ถังขยะ" if n
                       else "รายการล่าสุดถูกลบไปแล้ว ดูรายการอื่นได้ที่ /last")
        return say("ไม่รู้จักคำสั่งนี้ ลอง /help")

    cur.execute("SELECT name, bill_day FROM expense_types ORDER BY id")
    ref = cur.fetchall()
    cards = [r["name"] for r in ref if r["name"]]
    bill_days = {r["name"]: r["bill_day"] for r in ref if r["bill_day"]}
    if looks_like_uob(text):
        out, ids = handle_notifications(cur, chat_id, text, cards, bill_days, today, owner, get_current_period(cur))
        parts = chunks("🔔 จากแจ้งเตือน UOB\n" + out)
        one = ids and is_bill(load_rows(cur, ids))       # บันทึกบิลเดียว -> มีปุ่มแก้ หลายบิลแก้ทีละบิลที่ /last
        return [a for t in parts[:-1] for a in say(t)] + say(parts[-1], edit_markup(ids) if one else undo_markup(ids))
    split_people = split_names()
    p, err = parse_message(text, cards, bill_days, today, owner, split_people, get_current_period(cur))
    if err:
        return say(f"❓ {err}\n\nตัวอย่าง: tops 450 kfc pop\nพิมพ์ /help ดูวิธีใช้ทั้งหมด")
    ids = save_expense(cur, chat_id, p)
    bal = balance_text(cur, owner, [p["period"]])
    return say(saved_text(p) + (f"\n{bal}" if bal else ""), edit_markup(ids))


# ---------------- Vercel handler ----------------
def tg(method, **payload):
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}",
        data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read())


class handler(BaseHTTPRequestHandler):
    def _send(self, code, body=b"ok"):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200)

    def do_POST(self):
        secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
        got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not secret or not hmac.compare_digest(got.encode(), secret.encode()):
            return self._send(401, b"unauthorized")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            upd = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, b"bad request")

        actions = []
        try:
            conn = psycopg2.connect(os.environ["DATABASE_URL"])
            try:
                with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    init_db(cur)
                    actions = handle_update(upd, cur)
            finally:
                conn.close()
        except Exception as e:                            # ตอบ 200 เสมอ กัน Telegram ส่งซ้ำ
            print("ERROR", repr(e))
            m = upd.get("message") or {}
            if (m.get("from") or {}).get("id") in allowed_ids():
                actions = [("sendMessage", {"chat_id": m["chat"]["id"],
                                            "text": "⚠️ บันทึกไม่สำเร็จ (ระบบขัดข้อง) ลองส่งใหม่อีกครั้ง"})]
        for method, payload in actions:
            try:
                tg(method, **payload)
            except Exception as e:
                print("TG ERROR", repr(e))
        self._send(200)
