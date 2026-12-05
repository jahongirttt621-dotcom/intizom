"""Ilmoq — ishxona keldi-ketdi nazorati, darslar va jamoa reytingi.
aiogram 3 (bot) + FastAPI (Mini App API) + SQLite. Bitta jarayonda ishlaydi.
"""
import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

import uvicorn
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo)
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("ilmoq")

# ───────────────────────── Sozlamalar (env) ─────────────────────────
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(v) for v in re.findall(r"\d+", os.getenv("ADMIN_IDS", ""))}
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
if WEBAPP_URL and not WEBAPP_URL.startswith("http"):
    WEBAPP_URL = "https://" + WEBAPP_URL
PORT = int(os.getenv("PORT", "8000"))
DB_PATH = os.getenv("DB_PATH") or ("/data/davomat.db" if Path("/data").is_dir() else "davomat.db")
VIDEO_DIR = Path(os.getenv("VIDEO_DIR") or (Path(DB_PATH).parent / "videos"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Tashkent"))
BASE = Path(__file__).parent

KINDS = ["in", "lunch_out", "lunch_in", "out"]
LABEL = {"in": "Keldi", "lunch_out": "Abedga chiqdi", "lunch_in": "Abeddan qaytdi", "out": "Ketdi"}
ICON = {"in": "🟢", "lunch_out": "🍽", "lunch_in": "↩️", "out": "🔴"}
DEFAULTS = {
    "work_start": "09:00", "work_end": "18:00",
    "lunch_start": "13:00", "lunch_end": "14:00",
    "divisor": "26",          # oylik ÷ 26 = 1 kunlik
    "day_hours": "8",         # 1 kunlik ÷ 8 = 1 soatlik
    "grace": "0",             # kechikishga kechiriladigan daqiqa
    "weekend": "6",           # 0=Dush ... 6=Yakshanba
    "kiosk_ids": "",          # ishxona Telegram akkaunt ID lari
    "notify_each": "1",       # har bosishda adminga xabar
    "remind_before": "2",     # ish tugashidan necha daqiqa oldin eslatma (0 = o'chiq)
    "backup_nightly": "1",    # har kecha bazani adminlarga yuborish
    "remind_start": "1",      # ish boshlanganda ishxona akkauntiga xabar
}

# ───────────────────────── Baza ─────────────────────────
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
VIDEO_DIR.mkdir(parents=True, exist_ok=True)
con = sqlite3.connect(DB_PATH, check_same_thread=False)
con.row_factory = sqlite3.Row
con.execute("PRAGMA journal_mode=WAL")
con.executescript("""
CREATE TABLE IF NOT EXISTS employees(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, login TEXT UNIQUE NOT NULL, pin TEXT NOT NULL,
  salary INTEGER DEFAULT 0, active INTEGER DEFAULT 1, start_date TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS salaries(
  employee_id INTEGER, month TEXT, amount INTEGER, PRIMARY KEY(employee_id, month));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, employee_id INTEGER, day TEXT, kind TEXT, ts TEXT,
  source TEXT DEFAULT 'kiosk', UNIQUE(employee_id, day, kind));
CREATE TABLE IF NOT EXISTS leaves(
  id INTEGER PRIMARY KEY, employee_id INTEGER, date_from TEXT, date_to TEXT, reason TEXT,
  status TEXT DEFAULT 'pending', created_at TEXT, decided_by INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS reports(
  month TEXT, employee_id INTEGER, data TEXT, created_at TEXT, PRIMARY KEY(month, employee_id));
CREATE TABLE IF NOT EXISTS flags(day TEXT, kind TEXT, PRIMARY KEY(day, kind));
CREATE TABLE IF NOT EXISTS lessons(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, category TEXT, description TEXT,
  filename TEXT, size INTEGER DEFAULT 0, duration INTEGER DEFAULT 0,
  active INTEGER DEFAULT 1, created_at TEXT);
CREATE TABLE IF NOT EXISTS points(
  id INTEGER PRIMARY KEY, employee_id INTEGER, day TEXT, points INTEGER DEFAULT 1, reason TEXT,
  admin_id INTEGER, admin_name TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS special_days(
  day TEXT PRIMARY KEY, kind TEXT NOT NULL, work_end TEXT DEFAULT '', title TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS lesson_views(
  employee_id INTEGER, lesson_id INTEGER, coverage TEXT DEFAULT '', duration INTEGER DEFAULT 0,
  percent INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, completed INTEGER DEFAULT 0,
  completed_at TEXT, updated_at TEXT, PRIMARY KEY(employee_id, lesson_id));
""")


def _add_column(table, col, ddl):
    cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    if col not in cols:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


_add_column("employees", "position", "TEXT DEFAULT ''")
_add_column("employees", "exempt", "INTEGER DEFAULT 0")   # 1 = davomatsiz (faqat ro'yxatda, ayirma yo'q)
_add_column("events", "note", "TEXT DEFAULT ''")
_add_column("leaves", "kind", "TEXT DEFAULT 'leave'")
_add_column("leaves", "reply", "TEXT DEFAULT ''")
con.commit()


def q(sql, p=()):
    return con.execute(sql, p).fetchall()


def q1(sql, p=()):
    return con.execute(sql, p).fetchone()


def x(sql, p=()):
    cur = con.execute(sql, p)
    con.commit()
    return cur


# ───────────────────────── Yordamchilar ─────────────────────────
def now():
    return datetime.now(TZ)


def hm(s):
    h, m = str(s).split(":")[:2]
    return int(h) * 60 + int(m)


def fmt(mins):
    return f"{mins // 60:02d}:{mins % 60:02d}"


def cur_month():
    return now().strftime("%Y-%m")


def settings():
    s = dict(DEFAULTS)
    s.update({r["key"]: r["value"] for r in q("SELECT key, value FROM settings")})
    return s


def weekend(S):
    return {int(v) for v in re.findall(r"\d", S["weekend"])}


def kiosk_ids(S):
    return {int(v) for v in re.findall(r"\d+", S["kiosk_ids"])}


def flag_once(day, kind):
    try:
        x("INSERT INTO flags(day, kind) VALUES(?,?)", (day, kind))
        return True
    except sqlite3.IntegrityError:
        return False


SPECIAL = {}


def load_special():
    SPECIAL.clear()
    SPECIAL.update({r["day"]: dict(r) for r in q("SELECT * FROM special_days")})


load_special()


def day_settings(ds, S=None):
    """Kun uchun sozlamalar: qisqa kunda ish tugashi o'zgaradi. (S, special) qaytaradi."""
    S = S or settings()
    sp = SPECIAL.get(ds)
    if sp and sp["kind"] == "short" and sp["work_end"]:
        S = {**S, "work_end": sp["work_end"]}
    return S, sp


def is_holiday(ds):
    sp = SPECIAL.get(ds)
    return bool(sp and sp["kind"] == "holiday")


TR = {'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo', 'ж': 'j', 'з': 'z',
      'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r',
      'с': 's', 'т': 't', 'у': 'u', 'ф': 'f', 'х': 'x', 'ц': 's', 'ч': 'ch', 'ш': 'sh', 'щ': 'sh',
      'ъ': '', 'ы': 'i', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya', 'ў': 'o', 'қ': 'q', 'ғ': 'g', 'ҳ': 'h'}


def make_login(name):
    s = "".join(TR.get(c, c) for c in name.lower())
    s = re.sub(r"[ʻʼ'`’‘]", "", s)
    base = ".".join(re.findall(r"[a-z0-9]+", s)[:2]) or "xodim"
    login, i = base, 1
    while q1("SELECT 1 FROM employees WHERE login=?", (login,)):
        i += 1
        login = f"{base}{i}"
    return login


def make_pin():
    return f"{secrets.randbelow(10000):04d}"


def salary_for(emp, month):
    r = q1("SELECT amount FROM salaries WHERE employee_id=? AND month<=? ORDER BY month DESC LIMIT 1",
           (emp["id"], month))
    return r["amount"] if r else (emp["salary"] or 0)


def month_bounds(month):
    y, m = map(int, month.split("-"))
    first = date(y, m, 1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, nxt - timedelta(days=1)


def leave_days(first, last):
    """{employee_id: set('YYYY-MM-DD')} — tasdiqlangan ta'tillar."""
    out = {}
    for r in q("""SELECT * FROM leaves WHERE status='approved' AND COALESCE(kind,'leave')='leave'
                  AND date_from<=? AND date_to>=?""", (last.isoformat(), first.isoformat())):
        d = max(date.fromisoformat(r["date_from"]), first)
        end = min(date.fromisoformat(r["date_to"]), last)
        while d <= end:
            out.setdefault(r["employee_id"], set()).add(d.isoformat())
            d += timedelta(days=1)
    return out


def day_events(emp_id, day):
    return {r["kind"]: hm(r["ts"]) for r in
            q("SELECT kind, ts FROM events WHERE employee_id=? AND day=?", (emp_id, day))}


def initials(name):
    parts = [p for p in re.split(r"\s+", name.strip()) if p]
    return "".join(p[0] for p in parts[:2]).upper() or "?"


# ───────────────────────── Hisob-kitob ─────────────────────────
def overlap(a, b, c, d):
    return max(0, min(b, d) - max(a, c))


def sched_min(a, b, S):
    """[a, b] oralig'ining ish vaqtiga (abedsiz) to'g'ri keladigan daqiqalari."""
    ws, we, ls, le = (hm(S[k]) for k in ("work_start", "work_end", "lunch_start", "lunch_end"))
    return overlap(a, b, ws, ls) + overlap(a, b, le, we)


def compute_day(d, ev, on_leave, S, now_dt):
    """Bir kunlik natija. ev = {kind: daqiqa}.
    late — kechikish, lunch_late — abeddan kech, other — erta ketish / abedga erta chiqish (daqiqa).
    forgot_out — "Ketdim" bosilmagan (yarim kunlik ayiriladi)."""
    S, sp = day_settings(d.isoformat(), S)
    ws, we, ls, le = (hm(S[k]) for k in ("work_start", "work_end", "lunch_start", "lunch_end"))
    grace = int(S["grace"] or 0)
    today = now_dt.date()
    res = {"date": d.isoformat(), "status": "", "late": 0, "lunch_late": 0, "other": 0,
           "overtime": 0, "forgot_out": False, "no_lunch": False,
           "times": {k: fmt(v) for k, v in ev.items()}}
    if d > today:
        res["status"] = "future"
        return res
    if d.weekday() in weekend(S):
        res["status"] = "dayoff"
        return res
    if sp and sp["kind"] == "holiday":
        res["status"] = "holiday"
        res["title"] = sp["title"]
        return res
    if on_leave:
        res["status"] = "leave"
        return res
    cur = now_dt.hour * 60 + now_dt.minute if d == today else 24 * 60
    if "in" not in ev:
        res["status"] = "waiting" if cur < we else "absent"
        return res

    res["status"] = "present"
    t_in = ev["in"]
    end = ev.get("out")
    if end is None:
        if d == today and cur < we + 60:
            end = min(cur, we)          # kun hali tugamagan
        else:
            end = we                    # bosilmagan: daqiqa emas, yarim kun ayiriladi
            res["forgot_out"] = True

    sched = [(a, b) for a, b in ((ws, min(ls, cur)), (le, min(we, cur))) if b > a]
    if "lunch_out" in ev:
        pres = [(t_in, ev["lunch_out"])]
        if "lunch_in" in ev:
            pres.append((ev["lunch_in"], end))
    else:
        pres = [(t_in, end)]
        if cur >= le:
            res["no_lunch"] = True

    need = sum(b - a for a, b in sched)
    have = sum(overlap(a, b, c, e) for a, b in sched for c, e in pres)
    missing = max(0, need - have)

    late = sum(overlap(a, b, ws, t_in) for a, b in sched)
    if late <= grace:
        missing = max(0, missing - late)
        late = 0
    lunch_late = 0
    if "lunch_out" in ev:
        back = ev.get("lunch_in", min(we, cur))
        lunch_late = sum(overlap(a, b, max(le, ev["lunch_out"]), back) for a, b in sched)
    res["late"] = late
    res["lunch_late"] = lunch_late
    res["other"] = max(0, missing - late - lunch_late)
    if "out" in ev and ev["out"] > we:
        res["overtime"] = ev["out"] - we
    return res


def month_report(month, emp_id=None, details=False):
    S = settings()
    n = now()
    first, last = month_bounds(month)
    emps = q("""SELECT * FROM employees WHERE start_date<=? AND
                (active=1 OR id IN (SELECT employee_id FROM events WHERE day LIKE ?))
                ORDER BY name""", (last.isoformat(), month + "%"))
    if emp_id:
        emps = [e for e in emps if e["id"] == emp_id]
    events = {}
    for r in q("SELECT employee_id, day, kind, ts FROM events WHERE day LIKE ?", (month + "%",)):
        events.setdefault((r["employee_id"], r["day"]), {})[r["kind"]] = hm(r["ts"])
    leaves = leave_days(first, last)
    div, hours = float(S["divisor"]), float(S["day_hours"])
    rows = []
    for e in emps:
        start = date.fromisoformat(e["start_date"])
        sal = salary_for(e, month)
        daily = sal / div
        per_min = daily / (hours * 60)
        t = dict(work_days=0, present=0, absent=0, leave=0, late=0, lunch_late=0, other=0,
                 overtime=0, forgot_out=0, no_lunch=0, on_time=0, late_times=0, lunch_late_times=0)
        days = []
        d = max(first, start)
        if e["exempt"]:
            d = last + timedelta(days=1)      # davomatsiz: kunlar hisoblanmaydi, to'liq oylik
        while d <= last:
            ds = d.isoformat()
            r = compute_day(d, events.get((e["id"], ds), {}), ds in leaves.get(e["id"], set()), S, n)
            st = r["status"]
            if st in ("present", "absent", "leave"):
                t["work_days"] += 1
            if st == "present":
                t["present"] += 1
                for k in ("late", "lunch_late", "other", "overtime"):
                    t[k] += r[k]
                t["forgot_out"] += int(r["forgot_out"])
                t["no_lunch"] += int(r["no_lunch"])
                if r["late"]:
                    t["late_times"] += 1
                else:
                    t["on_time"] += 1
                if r["lunch_late"]:
                    t["lunch_late_times"] += 1
            elif st == "absent":
                t["absent"] += 1
            elif st == "leave":
                t["leave"] += 1
            if details and st != "future":
                days.append(r)
            d += timedelta(days=1)
        mins = t["late"] + t["lunch_late"] + t["other"]
        ded = {"ded_absent": t["absent"] * daily, "ded_forgot": t["forgot_out"] * daily / 2,
               "ded_late": t["late"] * per_min, "ded_lunch": t["lunch_late"] * per_min,
               "ded_early": t["other"] * per_min}
        total = round(sum(ded.values()))
        manual = q1("SELECT COALESCE(SUM(points),0) p FROM points WHERE employee_id=? AND day LIKE ?",
                    (e["id"], month + "%"))["p"]
        auto = 0 if e["exempt"] else t["late_times"] + t["lunch_late_times"]
        row = {"id": e["id"], "name": e["name"], "position": e["position"] or "", "login": e["login"],
               "active": e["active"], "exempt": e["exempt"], "salary": sal, "daily": round(daily), "per_min": round(per_min, 2),
               **t, "minutes": mins, **{k: round(v) for k, v in ded.items()},
               "ded_minutes": round(ded["ded_late"] + ded["ded_lunch"] + ded["ded_early"]),
               "deduction": total, "final": max(0, round(sal - total)),
               "auto_points": auto, "manual_points": manual, "points": auto + manual}
        if details:
            row["days"] = days
        rows.append(row)
    return rows


def archive_month(month):
    ts = now().isoformat(timespec="seconds")
    for r in month_report(month, details=True):
        x("INSERT OR REPLACE INTO reports(month, employee_id, data, created_at) VALUES(?,?,?,?)",
          (month, r["id"], json.dumps(r, ensure_ascii=False), ts))


# ── Darslar va reytinglar ──
def lesson_status(v, duration):
    if not v or (not v["percent"] and not v["skipped"]):
        return "new"
    if v["completed"]:
        return "done"
    if v["skipped"]:
        return "skipped"
    return "progress"


def growth_for(emp_id):
    total = q1("SELECT COUNT(*) c FROM lessons WHERE active=1")["c"]
    done = q1("""SELECT COUNT(*) c FROM lesson_views v JOIN lessons l ON l.id=v.lesson_id
                 WHERE l.active=1 AND v.employee_id=? AND v.completed=1""", (emp_id,))["c"]
    return {"total": total, "done": done, "percent": round(done * 100 / total) if total else 0}


def champions(month):
    rows = month_report(month)
    rows = [r for r in rows if r["active"] and not r["exempt"]]
    punct = sorted(rows, key=lambda r: (-r["on_time"], r["late"] + r["lunch_late"], r["name"]))
    time_champ = punct[0] if punct and punct[0]["on_time"] > 0 else None
    growth = []
    for r in rows:
        done = q1("""SELECT COUNT(*) c FROM lesson_views v JOIN lessons l ON l.id=v.lesson_id
                     WHERE l.active=1 AND v.employee_id=? AND v.completed=1 AND v.completed_at LIKE ?""",
                  (r["id"], month + "%"))["c"]
        g = growth_for(r["id"])
        growth.append({"id": r["id"], "name": r["name"], "month_done": done, **g})
    growth.sort(key=lambda g: (-g["month_done"], -g["done"], g["name"]))
    growth_champ = growth[0] if growth and growth[0]["month_done"] > 0 else None
    return punct, time_champ, growth, growth_champ


STATUS_UZ = {"present": "Keldi", "absent": "Kelmadi", "leave": "Ta'til/ruxsat", "holiday": "Bayram",
             "dayoff": "Dam olish", "waiting": "Kutilmoqda", "future": ""}


def build_excel(month):
    rows = month_report(month, details=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Oylik hisobot"
    head = ["Xodim", "Lavozim", "Oylik", "1 kunlik", "Ish kunlari", "Keldi", "Kelmadi", "Ta'til",
            "Kechikish (daq)", "Abeddan kech (daq)", "Erta ketish (daq)", "Ketdi bosilmagan",
            "Kelmaganlik uchun", "Ketdi bosilmagani uchun", "Daqiqalar uchun", "Jami ayirma", "Qo'lga",
            "Jarima ballari"]
    ws.append([f"Ilmoq — davomat hisoboti, {month}"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([])
    ws.append(head)
    fill = PatternFill("solid", fgColor="DDEFE7")
    for c in ws[3]:
        c.font = Font(bold=True)
        c.fill = fill
        c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
    tot = {"salary": 0, "deduction": 0, "final": 0}
    for r in rows:
        ws.append([r["name"] + (" (davomatsiz)" if r["exempt"] else ""), r["position"], r["salary"], r["daily"], r["work_days"], r["present"],
                   r["absent"], r["leave"], r["late"], r["lunch_late"], r["other"], r["forgot_out"],
                   r["ded_absent"], r["ded_forgot"], r["ded_minutes"], r["deduction"], r["final"], r["points"]])
        for k in tot:
            tot[k] += r[k]
    ws.append(["JAMI", None, tot["salary"]] + [None] * 12 + [tot["deduction"], tot["final"]])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for col in "CDMNOPQ":
        for c in ws[col][3:]:
            c.number_format = "#,##0"
    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 14
    for col in "CDEFGHIJKLMNOPQR":
        ws.column_dimensions[col].width = 13
    ws.row_dimensions[3].height = 45
    ws.freeze_panes = "C4"

    ws2 = wb.create_sheet("Kunlik")
    ws2.append(["Xodim", "Sana", "Holat", "Keldi", "Abedga", "Qaytdi", "Ketdi",
                "Kechikish", "Abed kech", "Erta ketish", "Overtime", "Izoh"])
    for c in ws2[1]:
        c.font = Font(bold=True)
        c.fill = fill
    notes = {(r["employee_id"], r["day"]): r["note"] for r in
             q("SELECT employee_id, day, note FROM events WHERE kind='out' AND note!='' AND day LIKE ?",
               (month + "%",))}
    for r in rows:
        for d in r.get("days", []):
            t = d["times"]
            note = []
            if d["forgot_out"]:
                note.append("Ketdi bosilmagan (yarim kun)")
            if d["no_lunch"]:
                note.append("Abed belgilanmagan")
            if notes.get((r["id"], d["date"])):
                note.append("Sabab: " + notes[(r["id"], d["date"])])
            ws2.append([r["name"], d["date"], STATUS_UZ.get(d["status"], d["status"]),
                        t.get("in", ""), t.get("lunch_out", ""), t.get("lunch_in", ""), t.get("out", ""),
                        d["late"] or None, d["lunch_late"] or None, d["other"] or None,
                        d["overtime"] or None, "; ".join(note)])
    for col, w in zip("ABCDEFGHIJKL", [24, 12, 13, 8, 8, 8, 8, 10, 10, 11, 10, 40]):
        ws2.column_dimensions[col].width = w
    ws2.freeze_panes = "C2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def db_backup_bytes():
    tmp = Path(DB_PATH).parent / "backup_tmp.db"
    dst = sqlite3.connect(tmp)
    con.backup(dst)
    dst.close()
    data = tmp.read_bytes()
    tmp.unlink(missing_ok=True)
    return data


# ───────────────────────── Bot ─────────────────────────
bot = Bot(BOT_TOKEN)
dp = Dispatcher()


def app_kb(text="📋 Ilmoq'ni ochish"):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=text, web_app=WebAppInfo(url=WEBAPP_URL))]])


async def notify_admins(text, kb=None, silent=False):
    for uid in ADMIN_IDS:
        try:
            await bot.send_message(uid, text, reply_markup=kb, parse_mode="HTML", disable_notification=silent)
        except Exception as e:
            log.warning("admin %s ga yuborilmadi: %s", uid, e)


async def send_backup(uid, silent=False):
    data = db_backup_bytes()
    await bot.send_document(uid, BufferedInputFile(data, filename=f"ilmoq_backup_{now():%Y-%m-%d_%H%M}.db"),
                            caption="🗄 Ilmoq bazasi nusxasi", disable_notification=silent)


@dp.message(CommandStart())
async def cmd_start(m: Message):
    uid = m.from_user.id
    if uid in ADMIN_IDS:
        await m.answer("👋 <b>Ilmoq</b> — admin panel.\nPastdagi tugma orqali oching.",
                       reply_markup=app_kb("⚙️ Admin panel"), parse_mode="HTML")
    elif uid in kiosk_ids(settings()):
        await m.answer("🏢 <b>Ilmoq</b> — ishxona akkaunti.\nXodimlar shu yerdan keldi-ketdi qiladi.",
                       reply_markup=app_kb(), parse_mode="HTML")
    else:
        await m.answer(f"⛔️ Bu akkaunt ro'yxatda yo'q.\nID: <code>{uid}</code>\n\n"
                       "Admin shu ID ni Boshqaruv → Ishxona akkaunti bo'limiga qo'shsin.",
                       parse_mode="HTML")


@dp.message(Command("id"))
async def cmd_id(m: Message):
    await m.answer(f"ID: <code>{m.from_user.id}</code>", parse_mode="HTML")


@dp.message(Command("backup"))
async def cmd_backup(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    await send_backup(m.from_user.id)


@dp.callback_query(F.data.startswith("lv:"))
async def cb_leave(c: CallbackQuery):
    if c.from_user.id not in ADMIN_IDS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    _, lid, act = c.data.split(":")
    status = {"a": "approved", "r": "rejected", "s": "seen"}[act]
    msg = decide_leave(int(lid), status, c.from_user.id)
    await c.answer(msg, show_alert=True)
    try:
        await c.message.edit_text(c.message.html_text + f"\n\n<b>{msg}</b> — {c.from_user.first_name}",
                                  parse_mode="HTML")
    except Exception:
        pass


def decide_leave(lid, status, admin_id, reply=""):
    r = q1("SELECT * FROM leaves WHERE id=?", (lid,))
    if not r:
        return "Topilmadi"
    if r["status"] != "pending" and not reply:
        return "Allaqachon ko'rib chiqilgan"
    x("UPDATE leaves SET status=?, decided_by=?, reply=? WHERE id=?",
      (status, admin_id, reply or r["reply"] or "", lid))
    return {"approved": "✅ Tasdiqlandi", "rejected": "❌ Rad etildi", "seen": "👁 Ko'rildi"}[status]


# ───────────────────────── API ─────────────────────────
api = FastAPI(docs_url=None, redoc_url=None)


def verify_init_data(init_data):
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    h = pairs.pop("hash", None)
    if not h:
        raise HTTPException(401, "Ilovani Telegram ichidan oching")
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, h):
        raise HTTPException(401, "Imzo noto'g'ri")
    if time.time() - int(pairs.get("auth_date", 0)) > 7 * 86400:
        raise HTTPException(401, "Sessiya eskirgan, ilovani qayta oching")
    return json.loads(pairs.get("user", "{}"))


async def auth(x_init_data: str = Header(default="")):
    user = verify_init_data(x_init_data)
    uid = int(user.get("id", 0))
    role = "admin" if uid in ADMIN_IDS else ("kiosk" if uid in kiosk_ids(settings()) else "none")
    return {"uid": uid, "name": user.get("first_name", ""), "role": role}


async def need_kiosk(u=Depends(auth)):
    if u["role"] not in ("kiosk", "admin"):
        raise HTTPException(403, "Ruxsat yo'q")
    return u


async def need_admin(u=Depends(auth)):
    if u["role"] != "admin":
        raise HTTPException(403, "Faqat admin uchun")
    return u


TOKENS = {}      # token -> {"emp": id, "exp": ts}  (xodim sessiyasi)
MEDIA = {}       # token -> exp  (admin video ko'rishi uchun)
FAILS = {}       # employee_id -> [count, until]
SESSION_TTL = 600


async def need_emp(u=Depends(need_kiosk), x_emp_token: str = Header(default="")):
    t = TOKENS.get(x_emp_token)
    if not t or t["exp"] < time.time():
        raise HTTPException(440, "Vaqt tugadi, qaytadan kiring")
    emp = q1("SELECT * FROM employees WHERE id=? AND active=1 AND exempt=0", (t["emp"],))
    if not emp:
        raise HTTPException(440, "Xodim topilmadi")
    t["exp"] = time.time() + SESSION_TTL
    return emp


@api.get("/")
async def index():
    return FileResponse(BASE / "webapp" / "index.html", headers={"Cache-Control": "no-store"})


@api.get("/api/me")
async def me(u=Depends(auth)):
    if u["role"] == "admin":
        tok = secrets.token_urlsafe(16)
        MEDIA[tok] = time.time() + 12 * 3600
        u = {**u, "media_token": tok}
    return u


# ── Xodim (umumiy ishxona akkaunti) ──
def allowed_kinds(ev):
    a = []
    if "in" not in ev:
        a.append("in")
    if "in" in ev and "out" not in ev:
        if "lunch_out" not in ev:
            a.append("lunch_out")
        elif "lunch_in" not in ev:
            a.append("lunch_in")
        if "lunch_out" not in ev or "lunch_in" in ev:
            a.append("out")
    return a


def undo_info(emp_id, n):
    """Oxirgi bosishni 60 soniya ichida bekor qilish mumkinmi."""
    ds = n.date().isoformat()
    rows = {r["kind"]: r for r in q("SELECT * FROM events WHERE employee_id=? AND day=?", (emp_id, ds))}
    last = next((k for k in reversed(KINDS) if k in rows), None)
    if not last or rows[last]["source"] != "kiosk":
        return None
    t = datetime.combine(n.date(), datetime.strptime(rows[last]["ts"], "%H:%M:%S").time(), TZ)
    left = 60 - int((n - t).total_seconds())
    return {"kind": last, "label": LABEL[last], "left": left} if 0 < left <= 60 else None


def emp_state(emp):
    n = now()
    S, sp = day_settings(n.date().isoformat())
    ev = day_events(emp["id"], n.date().isoformat())
    return {"id": emp["id"], "name": emp["name"], "initials": initials(emp["name"]),
            "position": emp["position"] or "",
            "times": {k: fmt(v) for k, v in ev.items()}, "allowed": allowed_kinds(ev),
            "now": n.strftime("%H:%M:%S"), "date": n.date().isoformat(),
            "dayoff": n.weekday() in weekend(S), "holiday": sp["title"] or "Bayram" if sp and sp["kind"] == "holiday" else "",
            "short": sp["title"] if sp and sp["kind"] == "short" else "", "undo": undo_info(emp["id"], n),
            "work_start": S["work_start"], "work_end": S["work_end"],
            "lunch_start": S["lunch_start"], "lunch_end": S["lunch_end"], "grace": int(S["grace"] or 0)}


@api.get("/api/kiosk/employees")
async def kiosk_employees(u=Depends(need_kiosk)):
    S = settings()
    n = now()
    return {"employees": [{"id": r["id"], "name": r["name"], "initials": initials(r["name"])}
                          for r in q("SELECT id, name FROM employees WHERE active=1 AND exempt=0 ORDER BY name")],
            "now": n.strftime("%H:%M:%S"), "date": n.date().isoformat(), "work_start": S["work_start"]}


@api.post("/api/kiosk/login")
async def kiosk_login(req: Request, u=Depends(need_kiosk)):
    b = await req.json()
    emp = q1("SELECT * FROM employees WHERE id=? AND active=1 AND exempt=0", (int(b.get("employee_id", 0)),))
    if not emp:
        raise HTTPException(404, "Xodim topilmadi")
    f = FAILS.get(emp["id"], [0, 0])
    if f[1] > time.time():
        raise HTTPException(429, f"Ko'p xato. {int(f[1] - time.time()) // 60 + 1} daqiqadan keyin urining")
    if str(b.get("pin", "")) != emp["pin"]:
        f[0] += 1
        if f[0] >= 5:
            f = [0, time.time() + 300]
        FAILS[emp["id"]] = f
        raise HTTPException(400, "Parol noto'g'ri")
    FAILS.pop(emp["id"], None)
    token = secrets.token_urlsafe(16)
    TOKENS[token] = {"emp": emp["id"], "exp": time.time() + SESSION_TTL}
    return {"token": token, **emp_state(emp)}


@api.post("/api/emp/logout")
async def emp_logout(x_emp_token: str = Header(default="")):
    TOKENS.pop(x_emp_token, None)
    return {"ok": True}


@api.get("/api/emp/state")
async def emp_get_state(emp=Depends(need_emp)):
    return emp_state(emp)


@api.post("/api/emp/mark")
async def emp_mark(req: Request, emp=Depends(need_emp)):
    b = await req.json()
    kind = b.get("kind")
    note = (b.get("note") or "").strip()[:300]
    n = now()
    day = n.date().isoformat()
    ev = day_events(emp["id"], day)
    if kind not in allowed_kinds(ev):
        raise HTTPException(400, "Bu amal hozir mumkin emas")
    S, _ = day_settings(day)
    t = n.hour * 60 + n.minute
    workday = n.date().weekday() not in weekend(S) and not is_holiday(day)
    if kind == "out" and workday and t < hm(S["work_end"]) and len(note) < 3:
        raise HTTPException(400, "Erta ketish sababini yozing")
    x("INSERT INTO events(employee_id, day, kind, ts, source, note) VALUES(?,?,?,?, 'kiosk', ?)",
      (emp["id"], day, kind, n.strftime("%H:%M:%S"), note))

    warn = ""
    if workday:
        ws, we, ls, le = (hm(S[k]) for k in ("work_start", "work_end", "lunch_start", "lunch_end"))
        if kind == "in" and sched_min(ws, t, S) > int(S["grace"] or 0):
            warn = f"{sched_min(ws, t, S)} daqiqa kechikdingiz"
        elif kind == "lunch_in" and t > le:
            warn = f"Abeddan {sched_min(le, t, S)} daqiqa kech qaytdingiz"
        elif kind == "lunch_out" and sched_min(t, ls, S):
            warn = f"Abedga {sched_min(t, ls, S)} daqiqa erta chiqdingiz"
        elif kind == "out" and sched_min(t, we, S):
            warn = f"{sched_min(t, we, S)} daqiqa erta ketdingiz"
    if S["notify_each"] == "1" or warn or note:
        text = f"{ICON[kind]} <b>{emp['name']}</b> — {LABEL[kind]} {n.strftime('%H:%M')}"
        if warn:
            text += "\n⚠️ " + warn.replace("dingiz", "di").replace("tingiz", "ti")
        if note:
            text += f"\n💬 Sabab: {note}"
        await notify_admins(text)
    return {"ok": True, "message": f"{LABEL[kind]}: {n.strftime('%H:%M')}", "warn": warn, "kind": kind}


@api.post("/api/emp/undo")
async def emp_undo(emp=Depends(need_emp)):
    n = now()
    u = undo_info(emp["id"], n)
    if not u:
        raise HTTPException(400, "1 daqiqa o'tib ketdi — endi faqat admin tuzata oladi")
    x("DELETE FROM events WHERE employee_id=? AND day=? AND kind=?", (emp["id"], n.date().isoformat(), u["kind"]))
    await notify_admins(f"↩️ <b>{emp['name']}</b> «{u['label']}» belgisini bekor qildi ({n:%H:%M})", silent=True)
    return {"ok": True, **emp_state(emp)}


@api.get("/api/emp/history")
async def emp_history(month: str = "", emp=Depends(need_emp)):
    month = month if re.fullmatch(r"\d{4}-\d{2}", month or "") else cur_month()
    r = month_report(month, emp_id=emp["id"], details=True)
    days = [d for d in (r[0]["days"] if r else []) if d["status"] != "future"]
    pending = {v["date_from"] for v in q("""SELECT date_from FROM leaves WHERE employee_id=? AND kind='fix'
                                          AND status='pending'""", (emp["id"],))}
    for d in days:
        d["fix_pending"] = d["date"] in pending
    return {"month": month, "days": list(reversed(days)), "per_min": r[0]["per_min"] if r else 0,
            "daily": r[0]["daily"] if r else 0}


@api.post("/api/emp/request")
async def emp_request(req: Request, emp=Depends(need_emp)):
    b = await req.json()
    kind = b.get("kind") if b.get("kind") in ("message", "fix") else "leave"
    reason = (b.get("reason") or "").strip()[:500]
    if len(reason) < 3:
        raise HTTPException(400, "Sababini yozing")
    if kind == "leave":
        try:
            d1 = date.fromisoformat(b["date_from"])
            d2 = date.fromisoformat(b.get("date_to") or b["date_from"])
        except Exception:
            raise HTTPException(400, "Sanani to'g'ri kiriting")
        if d2 < d1:
            raise HTTPException(400, "Tugash sanasi boshlanishdan oldin")
    elif kind == "fix":
        try:
            d1 = d2 = date.fromisoformat(b["day"])
        except Exception:
            raise HTTPException(400, "Sanani tanlang")
    else:
        d1 = d2 = now().date()
    lid = x("""INSERT INTO leaves(employee_id, date_from, date_to, reason, created_at, kind)
               VALUES(?,?,?,?,?,?)""",
            (emp["id"], d1.isoformat(), d2.isoformat(), reason, now().isoformat(timespec="seconds"),
             kind)).lastrowid
    if kind == "leave":
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"lv:{lid}:a"),
            InlineKeyboardButton(text="❌ Rad etish", callback_data=f"lv:{lid}:r")]])
        period = d1.strftime("%d.%m.%Y") + ("" if d1 == d2 else " — " + d2.strftime("%d.%m.%Y"))
        await notify_admins(f"📝 <b>Ruxsat so'rovi</b>\n👤 {emp['name']}\n📅 {period}\n💬 {reason}", kb)
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="👁 Ko'rildi", callback_data=f"lv:{lid}:s")]])
        if kind == "fix":
            await notify_admins(f"🛠 <b>Tuzatish so'rovi</b>\n👤 {emp['name']}\n📅 {d1:%d.%m.%Y}\n💬 {reason}\n\n"
                                "Admin panel → Asosiy dan kunni ochib tuzating.", kb)
        else:
            await notify_admins(f"✉️ <b>Rahbarga xabar</b>\n👤 {emp['name']}\n💬 {reason}", kb)
    return {"ok": True}


@api.get("/api/emp/profile")
async def emp_profile(emp=Depends(need_emp)):
    m = cur_month()
    r = month_report(m, emp_id=emp["id"])
    punct, _, _, _ = champions(m)
    rank = next((i + 1 for i, p in enumerate(punct) if p["id"] == emp["id"]), None)
    reqs = [dict(v) for v in q("""SELECT id, kind, date_from, date_to, reason, status, reply, created_at
                                  FROM leaves WHERE employee_id=? ORDER BY id DESC LIMIT 5""", (emp["id"],))]
    return {"month": m, "report": r[0] if r else None, "rank": rank, "team": len(punct),
            "points": points_detail(emp["id"], m),
            "growth": growth_for(emp["id"]), "requests": reqs,
            "name": emp["name"], "initials": initials(emp["name"]), "position": emp["position"] or "",
            "start_date": emp["start_date"]}


@api.get("/api/emp/team")
async def emp_team(emp=Depends(need_emp)):
    return team_payload(emp["id"])


def team_payload(me_id=None):
    m = cur_month()
    punct, tc, growth, gc = champions(m)
    n = now()
    ds = n.date().isoformat()
    working = [r["employee_id"] for r in q(
        """SELECT DISTINCT employee_id FROM events e WHERE day=? AND kind='in' AND employee_id NOT IN
           (SELECT employee_id FROM events WHERE day=? AND kind='out')""", (ds, ds))]
    names = {r["id"]: r["name"] for r in q("SELECT id, name FROM employees WHERE active=1 AND exempt=0")}
    return {
        "month": m,
        "time_champ": tc and {"name": tc["name"], "initials": initials(tc["name"]),
                              "on_time": tc["on_time"], "present": tc["present"]},
        "growth_champ": gc and {"name": gc["name"], "initials": initials(gc["name"]),
                                "month_done": gc["month_done"], "total": gc["total"]},
        "ranking": [{"id": p["id"], "name": p["name"], "initials": initials(p["name"]),
                     "on_time": p["on_time"], "present": p["present"],
                     "late": p["late"] + p["lunch_late"], "me": p["id"] == me_id} for p in punct],
        "growth": [{**g, "initials": initials(g["name"]), "me": g["id"] == me_id} for g in growth],
        "working": [{"name": names[i], "initials": initials(names[i])} for i in working if i in names],
        "total": len(names),
    }


@api.get("/api/emp/lessons")
async def emp_lessons(emp=Depends(need_emp)):
    views = {v["lesson_id"]: v for v in q("SELECT * FROM lesson_views WHERE employee_id=?", (emp["id"],))}
    out = []
    for l in q("SELECT * FROM lessons WHERE active=1 ORDER BY id DESC"):
        v = views.get(l["id"])
        out.append({"id": l["id"], "title": l["title"], "category": l["category"] or "",
                    "description": l["description"] or "", "duration": l["duration"],
                    "percent": v["percent"] if v else 0, "status": lesson_status(v, l["duration"]),
                    "coverage": v["coverage"] if v else ""})
    total_sec = q1("""SELECT COALESCE(SUM(LENGTH(REPLACE(coverage,'0',''))),0) s FROM lesson_views
                      WHERE employee_id=?""", (emp["id"],))["s"]
    return {"lessons": out, "growth": growth_for(emp["id"]), "watched_seconds": total_sec,
            "month": cur_month()}


@api.post("/api/emp/progress")
async def emp_progress(req: Request, emp=Depends(need_emp)):
    """Video ko'rish: secs — ko'rilgan soniyalar ro'yxati, skipped — oldinga o'tkazildi."""
    b = await req.json()
    l = q1("SELECT * FROM lessons WHERE id=? AND active=1", (int(b.get("lesson_id", 0)),))
    if not l:
        raise HTTPException(404, "Dars topilmadi")
    dur = int(b.get("duration") or l["duration"] or 0)
    if dur <= 0:
        return {"ok": True}
    if not l["duration"]:
        x("UPDATE lessons SET duration=? WHERE id=?", (dur, l["id"]))
    v = q1("SELECT * FROM lesson_views WHERE employee_id=? AND lesson_id=?", (emp["id"], l["id"]))
    cov = list((v["coverage"] if v else "").ljust(dur, "0")[:dur])
    for s in b.get("secs", [])[:600]:
        if isinstance(s, int) and 0 <= s < dur:
            cov[s] = "1"
    cov = "".join(cov)
    percent = round(cov.count("1") * 100 / dur)
    completed = 1 if percent >= 95 else 0
    skipped = 1 if (b.get("skipped") or (v and v["skipped"])) and not completed else 0
    was_done = v and v["completed"]
    ts = now().isoformat(timespec="seconds")
    x("""INSERT INTO lesson_views(employee_id, lesson_id, coverage, duration, percent, skipped, completed,
             completed_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)
         ON CONFLICT(employee_id, lesson_id) DO UPDATE SET coverage=excluded.coverage,
             duration=excluded.duration, percent=excluded.percent, skipped=excluded.skipped,
             completed=MAX(lesson_views.completed, excluded.completed),
             completed_at=COALESCE(lesson_views.completed_at, excluded.completed_at),
             updated_at=excluded.updated_at""",
      (emp["id"], l["id"], cov, dur, percent, skipped, completed, ts if completed else None, ts))
    if completed and not was_done:
        await notify_admins(f"🎓 <b>{emp['name']}</b> «{l['title']}» darsini to'liq ko'rdi", silent=True)
    return {"ok": True, "percent": percent, "completed": bool(completed or was_done)}


@api.get("/media/{lid}")
async def media(lid: int, t: str = ""):
    ok = (t in TOKENS and TOKENS[t]["exp"] > time.time()) or (MEDIA.get(t, 0) > time.time())
    if not ok:
        raise HTTPException(403, "Ruxsat yo'q")
    l = q1("SELECT * FROM lessons WHERE id=?", (lid,))
    if not l or not l["filename"] or not (VIDEO_DIR / l["filename"]).exists():
        raise HTTPException(404, "Video topilmadi")
    return FileResponse(VIDEO_DIR / l["filename"], media_type="video/mp4",
                        headers={"Cache-Control": "private, max-age=3600"})


# ── Admin ──
@api.get("/api/admin/today")
async def admin_today(u=Depends(need_admin)):
    S = settings()
    n = now()
    d = n.date()
    ds = d.isoformat()
    lv = leave_days(d, d)
    rate = {r["id"]: r for r in month_report(cur_month())}
    notes = {r["employee_id"]: r["note"] for r in
             q("SELECT employee_id, note FROM events WHERE day=? AND kind='out' AND note!=''", (ds,))}
    rows = []
    for e in q("SELECT * FROM employees WHERE active=1 AND exempt=0 ORDER BY name"):
        r = compute_day(d, day_events(e["id"], ds), ds in lv.get(e["id"], set()), S, n)
        per_min = rate[e["id"]]["per_min"] if e["id"] in rate else 0
        r["fine"] = round((r["late"] + r["lunch_late"] + r["other"]) * per_min)
        rows.append({"id": e["id"], "name": e["name"], "initials": initials(e["name"]),
                     "note": notes.get(e["id"], ""), **r})
    pending = [dict(r) for r in q("""SELECT l.*, e.name FROM leaves l JOIN employees e ON e.id=l.employee_id
                                     WHERE l.status='pending' ORDER BY l.id DESC""")]
    sp = SPECIAL.get(ds)
    return {"date": ds, "now": n.strftime("%H:%M"), "dayoff": d.weekday() in weekend(S), "rows": rows,
            "special": sp,
            "pending": pending, "kiosk_set": bool(kiosk_ids(S)),
            "emp_count": q1("SELECT COUNT(*) c FROM employees")["c"],
            "any_event": bool(q1("SELECT 1 FROM events LIMIT 1")),
            "lesson_count": q1("SELECT COUNT(*) c FROM lessons")["c"]}


@api.get("/api/admin/employees")
async def admin_employees(u=Depends(need_admin)):
    m = cur_month()
    out = []
    for e in q("SELECT * FROM employees ORDER BY active DESC, name"):
        d = dict(e)
        d["salary_now"] = salary_for(e, m)
        d["initials"] = initials(e["name"])
        out.append(d)
    return {"employees": out, "month": m}


@api.post("/api/admin/employees")
async def admin_add_employee(req: Request, u=Depends(need_admin)):
    b = await req.json()
    name = re.sub(r"\s+", " ", (b.get("name") or "")).strip()
    if len(name) < 2:
        raise HTTPException(400, "Ismni kiriting")
    salary = int(b.get("salary") or 0)
    start = b.get("start_date") or now().date().isoformat()
    position = (b.get("position") or "").strip()[:60]
    exempt = 1 if b.get("exempt") else 0
    login, pin = make_login(name), make_pin()
    eid = x("""INSERT INTO employees(name, login, pin, salary, start_date, created_at, position, exempt)
               VALUES(?,?,?,?,?,?,?,?)""",
            (name, login, pin, salary, start, now().isoformat(timespec="seconds"), position, exempt)).lastrowid
    x("INSERT OR REPLACE INTO salaries(employee_id, month, amount) VALUES(?,?,?)", (eid, start[:7], salary))
    return {"id": eid, "name": name, "login": login, "pin": pin, "exempt": exempt}


@api.post("/api/admin/employees/{eid}")
async def admin_edit_employee(eid: int, req: Request, u=Depends(need_admin)):
    b = await req.json()
    e = q1("SELECT * FROM employees WHERE id=?", (eid,))
    if not e:
        raise HTTPException(404, "Topilmadi")
    res = {"ok": True}
    if b.get("name"):
        x("UPDATE employees SET name=? WHERE id=?", (b["name"].strip(), eid))
    if "position" in b:
        x("UPDATE employees SET position=? WHERE id=?", ((b["position"] or "").strip()[:60], eid))
    if "active" in b:
        x("UPDATE employees SET active=? WHERE id=?", (1 if b["active"] else 0, eid))
    if "exempt" in b:
        x("UPDATE employees SET exempt=? WHERE id=?", (1 if b["exempt"] else 0, eid))
    if b.get("reset_pin"):
        pin = make_pin()
        x("UPDATE employees SET pin=? WHERE id=?", (pin, eid))
        res["pin"] = pin
    if b.get("salary") is not None and b.get("month"):
        if not re.fullmatch(r"\d{4}-\d{2}", b["month"]):
            raise HTTPException(400, "Oy noto'g'ri")
        x("INSERT OR REPLACE INTO salaries(employee_id, month, amount) VALUES(?,?,?)",
          (eid, b["month"], int(b["salary"])))
    return res


@api.get("/api/admin/day")
async def admin_day(emp_id: int, day: str, u=Depends(need_admin)):
    d = date.fromisoformat(day)
    ev = {r["kind"]: {"time": r["ts"][:5], "note": r["note"], "source": r["source"]}
          for r in q("SELECT * FROM events WHERE employee_id=? AND day=?", (emp_id, day))}
    lv = leave_days(d, d)
    r = compute_day(d, day_events(emp_id, day), day in lv.get(emp_id, set()), settings(), now())
    return {"events": ev, "result": r}


@api.get("/api/admin/report")
async def admin_report(month: str = "", emp_id: int = 0, u=Depends(need_admin)):
    month = month or cur_month()
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise HTTPException(400, "Oy noto'g'ri")
    rows = month_report(month, emp_id=emp_id or None, details=bool(emp_id))
    if emp_id and rows:
        notes = {r["day"]: r["note"] for r in q(
            "SELECT day, note FROM events WHERE employee_id=? AND kind='out' AND note!='' AND day LIKE ?",
            (emp_id, month + "%"))}
        for d in rows[0]["days"]:
            d["note"] = notes.get(d["date"], "")
    S = settings()
    return {"month": month, "rows": rows, "divisor": S["divisor"], "day_hours": S["day_hours"],
            "archived": bool(q1("SELECT 1 FROM reports WHERE month=?", (month,)))}


@api.post("/api/admin/excel")
async def admin_excel(req: Request, u=Depends(need_admin)):
    b = await req.json()
    month = b.get("month") or cur_month()
    data = build_excel(month)
    await bot.send_document(u["uid"], BufferedInputFile(data, filename=f"ilmoq_{month}.xlsx"),
                            caption=f"📊 Ilmoq — davomat hisoboti, {month}")
    return {"ok": True}


@api.post("/api/admin/archive")
async def admin_archive(req: Request, u=Depends(need_admin)):
    b = await req.json()
    archive_month(b.get("month") or cur_month())
    return {"ok": True}


@api.post("/api/admin/backup")
async def admin_backup(u=Depends(need_admin)):
    await send_backup(u["uid"])
    return {"ok": True}


@api.post("/api/admin/event")
async def admin_event(req: Request, u=Depends(need_admin)):
    """Admin vaqtni tuzatadi: time bo'sh bo'lsa — o'chiradi."""
    b = await req.json()
    eid, day, kind, tm = int(b["employee_id"]), b["day"], b["kind"], (b.get("time") or "").strip()
    if kind not in KINDS:
        raise HTTPException(400, "Noto'g'ri tur")
    date.fromisoformat(day)
    if tm:
        if not re.fullmatch(r"\d{1,2}:\d{2}", tm):
            raise HTTPException(400, "Vaqt HH:MM bo'lsin")
        x("""INSERT INTO events(employee_id, day, kind, ts, source) VALUES(?,?,?,?, 'admin')
             ON CONFLICT(employee_id, day, kind) DO UPDATE SET ts=excluded.ts, source='admin'""",
          (eid, day, kind, tm + ":00"))
    else:
        x("DELETE FROM events WHERE employee_id=? AND day=? AND kind=?", (eid, day, kind))
    return {"ok": True}


@api.get("/api/admin/leaves")
async def admin_leaves(u=Depends(need_admin)):
    rows = q("""SELECT l.*, e.name FROM leaves l JOIN employees e ON e.id=l.employee_id
                ORDER BY (l.status='pending') DESC, l.id DESC LIMIT 150""")
    return {"leaves": [dict(r) for r in rows]}


@api.post("/api/admin/leaves")
async def admin_add_leave(req: Request, u=Depends(need_admin)):
    """Admin o'zi ta'til/ruxsat qo'shadi (darrov tasdiqlangan)."""
    b = await req.json()
    d1 = date.fromisoformat(b["date_from"])
    d2 = date.fromisoformat(b.get("date_to") or b["date_from"])
    if d2 < d1:
        raise HTTPException(400, "Tugash sanasi boshlanishdan oldin")
    x("""INSERT INTO leaves(employee_id, date_from, date_to, reason, status, created_at, decided_by, kind)
         VALUES(?,?,?,?, 'approved', ?, ?, 'leave')""",
      (int(b["employee_id"]), d1.isoformat(), d2.isoformat(), (b.get("reason") or "Admin").strip(),
       now().isoformat(timespec="seconds"), u["uid"]))
    return {"ok": True}


@api.post("/api/admin/leaves/{lid}")
async def admin_decide_leave(lid: int, req: Request, u=Depends(need_admin)):
    b = await req.json()
    status = b.get("status")
    if status == "delete":
        x("DELETE FROM leaves WHERE id=?", (lid,))
        return {"ok": True, "message": "O'chirildi"}
    if status == "reply":
        x("UPDATE leaves SET reply=? WHERE id=?", ((b.get("reply") or "").strip()[:300], lid))
        return {"ok": True, "message": "✅ Javob saqlandi"}
    if status not in ("approved", "rejected", "seen"):
        raise HTTPException(400, "Noto'g'ri holat")
    return {"ok": True, "message": decide_leave(lid, status, u["uid"], (b.get("reply") or "").strip()[:300])}


def points_detail(emp_id, month):
    """Oy bo'yicha jarima ballari: avtomatik (kechikish, abeddan kech) + admin qo'shganlari."""
    r = month_report(month, emp_id=emp_id, details=True)
    items = []
    if r and not r[0]["exempt"]:
        for d in r[0]["days"]:
            if d["status"] != "present":
                continue
            if d["late"]:
                items.append({"day": d["date"], "points": 1, "reason": f"Kechikish · {d['late']} daq", "auto": True})
            if d["lunch_late"]:
                items.append({"day": d["date"], "points": 1, "reason": f"Abeddan kech · {d['lunch_late']} daq",
                              "auto": True})
    for p in q("SELECT * FROM points WHERE employee_id=? AND day LIKE ? ORDER BY day, id", (emp_id, month + "%")):
        items.append({"id": p["id"], "day": p["day"], "points": p["points"], "reason": p["reason"] or "",
                      "auto": False, "by": p["admin_name"] or ""})
    items.sort(key=lambda i: i["day"], reverse=True)
    return {"month": month, "items": items, "total": sum(i["points"] for i in items),
            "auto": sum(i["points"] for i in items if i["auto"]),
            "manual": sum(i["points"] for i in items if not i["auto"])}


@api.get("/api/admin/points")
async def admin_points(emp_id: int, month: str = "", u=Depends(need_admin)):
    month = month if re.fullmatch(r"\d{4}-\d{2}", month or "") else cur_month()
    return points_detail(emp_id, month)


@api.post("/api/admin/points")
async def admin_add_points(req: Request, u=Depends(need_admin)):
    b = await req.json()
    if b.get("delete"):
        x("DELETE FROM points WHERE id=?", (int(b["delete"]),))
        return {"ok": True}
    emp = q1("SELECT * FROM employees WHERE id=?", (int(b.get("employee_id", 0)),))
    if not emp:
        raise HTTPException(404, "Xodim topilmadi")
    pts = int(b.get("points") or 0)
    if pts == 0 or abs(pts) > 10:
        raise HTTPException(400, "Ball 1 dan 10 gacha bo'lsin")
    reason = (b.get("reason") or "").strip()[:200]
    if len(reason) < 2:
        raise HTTPException(400, "Sababini yozing")
    day = b.get("day") or now().date().isoformat()
    date.fromisoformat(day)
    x("""INSERT INTO points(employee_id, day, points, reason, admin_id, admin_name, created_at)
         VALUES(?,?,?,?,?,?,?)""", (emp["id"], day, pts, reason, u["uid"], u["name"], now().isoformat(timespec="seconds")))
    total = points_detail(emp["id"], day[:7])["total"]
    sign = f"+{pts}" if pts > 0 else str(pts)
    await notify_admins(f"⚠️ <b>{emp['name']}</b>: {sign} jarima bali\n💬 {reason}\n👤 Admin: {u['name']}\n"
                        f"Bu oy jami: <b>{total}</b> ball", silent=True)
    return {"ok": True, "total": total}


@api.get("/api/admin/special")
async def admin_special(u=Depends(need_admin)):
    return {"days": [dict(r) for r in q("SELECT * FROM special_days WHERE day>=? ORDER BY day",
                                         ((now().date() - timedelta(days=62)).isoformat(),))]}


@api.post("/api/admin/special")
async def admin_set_special(req: Request, u=Depends(need_admin)):
    b = await req.json()
    day = b.get("day", "")
    date.fromisoformat(day)
    if b.get("delete"):
        x("DELETE FROM special_days WHERE day=?", (day,))
    else:
        kind = "short" if b.get("kind") == "short" else "holiday"
        we = (b.get("work_end") or "").strip()
        if kind == "short" and not re.fullmatch(r"\d{1,2}:\d{2}", we):
            raise HTTPException(400, "Qisqa kun uchun ish tugash vaqtini kiriting")
        x("INSERT OR REPLACE INTO special_days(day, kind, work_end, title) VALUES(?,?,?,?)",
          (day, kind, we if kind == "short" else "", (b.get("title") or "").strip()[:60]))
    load_special()
    return {"ok": True}


@api.get("/api/admin/settings")
async def admin_get_settings(u=Depends(need_admin)):
    return settings()


@api.post("/api/admin/settings")
async def admin_set_settings(req: Request, u=Depends(need_admin)):
    b = await req.json()
    for k, v in b.items():
        if k not in DEFAULTS:
            continue
        v = str(v).strip()
        if k in ("work_start", "work_end", "lunch_start", "lunch_end") and not re.fullmatch(r"\d{1,2}:\d{2}", v):
            raise HTTPException(400, "Vaqt HH:MM bo'lsin")
        if k in ("divisor", "day_hours") and not (v.replace(".", "", 1).isdigit() and float(v) > 0):
            raise HTTPException(400, "Musbat son kiriting")
        if k in ("grace", "remind_before") and not v.isdigit():
            raise HTTPException(400, "Butun son kiriting")
        x("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (k, v))
    return settings()


@api.get("/api/admin/team")
async def admin_team(u=Depends(need_admin)):
    return team_payload()


# ── Darslar (admin) ──
@api.get("/api/admin/lessons")
async def admin_lessons(u=Depends(need_admin)):
    emps = q("SELECT id, name FROM employees WHERE active=1 AND exempt=0 ORDER BY name")
    out = []
    for l in q("SELECT * FROM lessons ORDER BY id DESC"):
        views = {v["employee_id"]: v for v in q("SELECT * FROM lesson_views WHERE lesson_id=?", (l["id"],))}
        people = []
        cnt = {"done": 0, "skipped": 0, "progress": 0, "new": 0}
        for e in emps:
            st = lesson_status(views.get(e["id"]), l["duration"])
            cnt[st] += 1
            people.append({"name": e["name"], "initials": initials(e["name"]), "status": st,
                           "percent": views[e["id"]]["percent"] if e["id"] in views else 0})
        out.append({**dict(l), "counts": cnt, "people": people})
    du = shutil.disk_usage(VIDEO_DIR)
    used = sum(f.stat().st_size for f in VIDEO_DIR.glob("*") if f.is_file())
    return {"lessons": out, "disk": {"used": used, "free": du.free, "total": du.total}}


@api.post("/api/admin/lessons")
async def admin_upload_lesson(title: str = Form(...), category: str = Form(""), description: str = Form(""),
                              duration: int = Form(0), file: UploadFile = File(...), u=Depends(need_admin)):
    title = title.strip()[:120]
    if not title:
        raise HTTPException(400, "Dars nomini yozing")
    ext = (Path(file.filename or "").suffix or ".mp4").lower()
    if ext not in (".mp4", ".mov", ".m4v", ".webm"):
        raise HTTPException(400, "Faqat video fayl (mp4) yuklang")
    fname = f"{int(time.time())}_{secrets.token_hex(4)}{ext}"
    path = VIDEO_DIR / fname
    size = 0
    try:
        with open(path, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                f.write(chunk)
    except Exception:
        path.unlink(missing_ok=True)
        raise HTTPException(500, "Faylni saqlab bo'lmadi (joy yetmasligi mumkin)")
    lid = x("""INSERT INTO lessons(title, category, description, filename, size, duration, created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (title, category.strip()[:40], description.strip()[:500], fname, size, max(0, duration),
             now().isoformat(timespec="seconds"))).lastrowid
    return {"ok": True, "id": lid}


@api.post("/api/admin/lessons/{lid}")
async def admin_edit_lesson(lid: int, req: Request, u=Depends(need_admin)):
    b = await req.json()
    l = q1("SELECT * FROM lessons WHERE id=?", (lid,))
    if not l:
        raise HTTPException(404, "Topilmadi")
    if b.get("delete"):
        if l["filename"]:
            (VIDEO_DIR / l["filename"]).unlink(missing_ok=True)
        x("DELETE FROM lesson_views WHERE lesson_id=?", (lid,))
        x("DELETE FROM lessons WHERE id=?", (lid,))
        return {"ok": True}
    for k in ("title", "category", "description"):
        if k in b:
            x(f"UPDATE lessons SET {k}=? WHERE id=?", ((b[k] or "").strip()[:500], lid))
    if "active" in b:
        x("UPDATE lessons SET active=? WHERE id=?", (1 if b["active"] else 0, lid))
    return {"ok": True}


# ───────────────────────── Rejalashtiruvchi ─────────────────────────
async def tick():
    n = now()
    d = n.date()
    ds = d.isoformat()
    S, _ = day_settings(ds)
    cur = n.hour * 60 + n.minute
    we = hm(S["work_end"])
    has_emps = bool(q1("SELECT 1 FROM employees WHERE active=1 AND exempt=0"))
    if d.weekday() not in weekend(S) and not is_holiday(ds) and has_emps:
        lv = leave_days(d, d)
        # Ish boshlanishi — ishxona akkauntiga xabar
        ws = hm(S["work_start"])
        if S["remind_start"] == "1" and ws <= cur < ws + 30 and flag_once(ds, "start"):
            sp = SPECIAL.get(ds)
            text = (f"☀️ <b>Xayrli tong! Ish boshlandi ({S['work_start']}).</b>\n"
                    f"Kelgan bo'lsangiz, Ilmoq'da <b>«Keldim»</b> tugmasini bosing.")
            if sp and sp["kind"] == "short":
                text += f"\n\n📅 Bugun qisqa kun: ish {S['work_end']} da tugaydi."
            for kid in kiosk_ids(S):
                try:
                    await bot.send_message(kid, text, parse_mode="HTML", reply_markup=app_kb("🟢 Keldim — ochish"))
                except Exception as e:
                    log.warning("start xabari %s ga yuborilmadi: %s", kid, e)
        # Ish boshlanganidan 1 soat keyin — hali kelmaganlar
        if hm(S["work_start"]) + 60 <= cur < we and flag_once(ds, "morning"):
            names = [e["name"] for e in q("SELECT * FROM employees WHERE active=1 AND exempt=0 ORDER BY name")
                     if "in" not in day_events(e["id"], ds) and ds not in lv.get(e["id"], set())]
            if names:
                await notify_admins("⏰ <b>Hali kelmaganlar:</b>\n" + "\n".join(f"• {v}" for v in names))
        # 17:58 — ishxona akkauntiga eslatma
        rb = int(S["remind_before"] or 0)
        if rb and we - rb <= cur < we + 30 and flag_once(ds, "remind"):
            still = [e["name"] for e in q("SELECT * FROM employees WHERE active=1 AND exempt=0 ORDER BY name")
                     if "in" in (ev := day_events(e["id"], ds)) and "out" not in ev]
            text = (f"⏰ <b>Ish vaqti tugashiga {rb} daqiqa qoldi!</b>\n"
                    f"Ketishdan oldin Ilmoq'da <b>«Ketdim»</b> tugmasini bosing.\n"
                    f"Bosilmasa — yarim kunlik maosh ayiriladi.")
            if still:
                text += "\n\nHali bosmaganlar:\n" + "\n".join(f"• {v}" for v in still)
            for kid in kiosk_ids(S):
                try:
                    await bot.send_message(kid, text, parse_mode="HTML", reply_markup=app_kb("🔴 Ketdim — ochish"))
                except Exception as e:
                    log.warning("eslatma %s ga yuborilmadi: %s", kid, e)
        # Ish tugaganidan 1 soat keyin — kunlik yakun
        if cur >= we + 60 and flag_once(ds, "evening"):
            came, late, absent, no_out, early, leave = 0, [], [], [], [], []
            for e in q("SELECT * FROM employees WHERE active=1 AND exempt=0 ORDER BY name"):
                r = compute_day(d, day_events(e["id"], ds), ds in lv.get(e["id"], set()), S, n)
                if r["status"] == "present":
                    came += 1
                    if r["late"]:
                        late.append(f"{e['name']} ({r['late']} daq)")
                    if r["forgot_out"]:
                        no_out.append(e["name"])
                    if r["other"]:
                        early.append(f"{e['name']} ({r['other']} daq)")
                elif r["status"] == "absent":
                    absent.append(e["name"])
                elif r["status"] == "leave":
                    leave.append(e["name"])
            parts = [f"📊 <b>Kunlik yakun — {d.strftime('%d.%m.%Y')}</b>", f"✅ Keldi: {came}"]
            for title, lst in (("⏱ Kechikdi", late), ("❌ Kelmadi (1 kunlik ayiriladi)", absent),
                               ("🔴 Ketdim bosmagan (yarim kun ayiriladi)", no_out),
                               ("🚪 Erta ketdi", early), ("🏖 Ta'til/ruxsat", leave)):
                if lst:
                    parts.append(f"\n{title}:\n" + "\n".join(f"• {v}" for v in lst))
            await notify_admins("\n".join(parts))
    # Har kecha 23:30 — baza nusxasi
    if S["backup_nightly"] == "1" and cur >= 23 * 60 + 30 and flag_once(ds, "backup"):
        for uid in ADMIN_IDS:
            try:
                await send_backup(uid, silent=True)
            except Exception as e:
                log.warning("backup %s ga yuborilmadi: %s", uid, e)
    # Oyning 1-kuni — o'tgan oy arxivlanadi va Excel adminlarga yuboriladi
    if d.day == 1 and cur >= 5 and flag_once(ds, "monthly"):
        prev = (d - timedelta(days=1)).strftime("%Y-%m")
        archive_month(prev)
        data = build_excel(prev)
        _, tc, _, gc = champions(prev)
        cap = f"📊 {prev} oyi yakuniy hisoboti (arxivlandi)"
        if tc:
            cap += f"\n🏆 Vaqt chempioni: {tc['name']}"
        if gc:
            cap += f"\n📈 O'sish chempioni: {gc['name']}"
        for uid in ADMIN_IDS:
            try:
                await bot.send_document(uid, BufferedInputFile(data, filename=f"ilmoq_{prev}.xlsx"), caption=cap)
            except Exception as e:
                log.warning("Excel %s ga yuborilmadi: %s", uid, e)


async def scheduler():
    while True:
        try:
            await tick()
        except Exception:
            log.exception("scheduler xatosi")
        t = time.time()
        for k in [k for k, v in TOKENS.items() if v["exp"] <= t]:
            TOKENS.pop(k, None)
        for k in [k for k, v in MEDIA.items() if v <= t]:
            MEDIA.pop(k, None)
        await asyncio.sleep(30)


# ───────────────────────── Ishga tushirish ─────────────────────────
async def main():
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS bo'sh! Admin panel ishlamaydi.")
    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Ilmoq", web_app=WebAppInfo(url=WEBAPP_URL)))
        except Exception as e:
            log.warning("Menu tugmasi o'rnatilmadi: %s", e)
    else:
        log.warning("WEBAPP_URL berilmagan!")
    server = uvicorn.Server(uvicorn.Config(api, host="0.0.0.0", port=PORT, log_level="warning"))

    async def run_server():
        await server.serve()
        try:
            await dp.stop_polling()
        except Exception:
            pass

    log.info("Ilmoq ishga tushdi. DB: %s, videolar: %s", DB_PATH, VIDEO_DIR)
    await asyncio.gather(run_server(), dp.start_polling(bot, handle_signals=False), scheduler())


if __name__ == "__main__":
    asyncio.run(main())
