# RCC Telegram bot

บอทจดรายจ่ายลงฐานข้อมูลเดียวกับเว็บแอป RCC Tracker (repo `popcornzer/RCC_System`) ใช้ส่วนตัว รันเป็น Python serverless บน Vercel
**push ขึ้น `main` = ขึ้นใช้งานจริงทันที** ให้ทำงานบน branch แล้วให้เจ้าของตรวจก่อนรวม
คุยกับเจ้าของเป็นภาษาไทย ข้อความที่บอทตอบเป็นภาษาไทย

## ไฟล์
- `api/telegram.py` webhook ของ Telegram (POST) ทั้งหมดอยู่ไฟล์เดียว
- `api/balance.py` GET อ่านอย่างเดียว ส่งงวด เงินเดือนคงเหลือ ฐานเงินเดือน และยอด Pop ให้วิดเจ็ต iPhone
  ตอบ 404 ถ้าไม่ได้ตั้ง `WIDGET_PUBLIC=1` ลิงก์นี้ไม่มีรหัส ห้ามเพิ่มข้อมูลอื่นลงไป

## ลำดับการทำงานใน `handle_update`
กันข้อความซ้ำ (`tg_updates`) → เช็ก `TELEGRAM_ALLOWED_IDS` → คำสั่ง → ข้อความแจ้งเตือน UOB (`looks_like_uob`) → ข้อความปกติ (`parse_message`)

- คำสั่ง: `/help`, `/summary [เดือน]`, `/cards [เดือน]`, `/last` (10 บิลล่าสุด กดเลขแล้วยืนยันเพื่อลบ), `/undo`
- ข้อความปกติ: `รายการ จำนวนเงิน บัตร [ผู้จ่าย]` ต่อท้ายได้ด้วย `แบ่ง`, `ผ่อน 1/4`, `เมื่อวาน`, `25/10`, `งวด dec`
- แจ้งเตือน UOB: วางได้หลายข้อความพร้อมกัน ต่อท้ายได้ด้วย `งวด jan`, `แบ่ง`, ชื่อคน และข้ามรายการที่ซ้ำ

## กติกาที่ห้ามทำพัง
1. **งวด ("YYYY-MM") คือรอบบิล** ลำดับการเลือก: งวดที่พิมพ์ระบุ → วันตัดบัตร (วันที่ > `bill_day` ไปงวดถัดไป)
   → `settings.current_period` ที่ตั้งในเว็บ → เดือนปฏิทิน
2. **บิลแบ่งจ่าย:** แถวยอดบัตร (type มีค่า, name ว่าง) ตามด้วยแถวรายคน (name มีค่า, type ว่าง) ต้อง INSERT ต่อกันตามลำดับนี้
   เว็บใช้ลำดับ id จับคู่เพื่อไม่ให้นับซ้ำ
3. เงินเดือนคงเหลือ = `period_salary` ล่าสุดที่ไม่เกินงวดนั้น − ผลรวม name='Pop' ต้องตรงกันทั้ง `summary_text`, `get_balance`, `balance.py` และเว็บ
   ข้อความบันทึกเตือนเมื่อเหลือน้อยกว่า 20% หรือใช้เกิน เกณฑ์เดียวกับน้องออมในเว็บ
4. ใช้เวลาไทยผ่าน `TZ` เพราะ Vercel เป็น UTC
5. `period_for`, `split_amounts`, `pair_bills`, `NAMES` มีสำเนาอยู่ในเว็บ แก้ต้องแก้ทั้งสองที่
6. ลบผ่าน `undo_ids()` เท่านั้น ย้ายไปตาราง `trash` เดียวกับเว็บ ห้าม `DELETE` ตรง
7. `callback_data` ยาวได้ไม่เกิน 64 ไบต์ สร้างปุ่มผ่าน `button()` ซึ่งย่อ id เป็นช่วง (`u:5-7,9`)

## Environment variables (ตั้งใน Vercel แล้วต้อง Redeploy)
- จำเป็น: `DATABASE_URL`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_ALLOWED_IDS`
- ไม่บังคับ: `DEFAULT_PERSON`, `SPLIT_PEOPLE`, `PARTNER_NAME`, `PARTNER_TITLE`, `CARD_LAST4`, `MERCHANT_ALIAS`, `WIDGET_PUBLIC`

## ความลับ
ห้ามใส่ token, connection string, เลขบัตร (รวมเลขท้าย 4 หลัก) หรือข้อมูลรายจ่ายจริงในโค้ด commit หรือแชต
ตัวอย่างในโค้ดใช้เลขสมมติเท่านั้น การจับคู่เลขท้ายกับบัตรอยู่ใน `CARD_LAST4`

## ทดสอบ
เรียก `parse_message(...)`, `parse_uob_notifications(...)` และ `handle_update(upd, cur, today=...)` ตรงๆ ได้
ใช้ Postgres ในเครื่องหรือ Neon branch **ห้ามทดสอบกับฐานข้อมูลจริง**
