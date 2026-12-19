import os
import re
import sqlite3
import ast
import operator
import json
import urllib.parse
import urllib.request
import threading
import calendar as pycalendar
import hashlib
import hmac
from urllib.parse import parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

DB_PATH = Path(os.environ.get("EXPENSE_DB_PATH", str(Path(__file__).with_name("expenses.db"))))
TASHKENT_TZ = timezone(timedelta(hours=5))


def today():
    return datetime.now(TASHKENT_TZ).date()


CITY_COORDINATES = {
    "toshkent": ("Toshkent", 41.3111, 69.2797),
    "samarqand": ("Samarqand", 39.6542, 66.9597),
    "buxoro": ("Buxoro", 39.7675, 64.4231),
    "fargona": ("Farg'ona", 40.3864, 71.7861),
    "andijon": ("Andijon", 40.7821, 72.3442),
    "namangan": ("Namangan", 40.9983, 71.6726),
    "navoi": ("Navoiy", 40.0844, 65.3792),
    "qashqadaryo": ("Qarshi", 38.8600, 65.7890),
    "qarshi": ("Qarshi", 38.8600, 65.7890),
    "termiz": ("Termiz", 37.2242, 67.2783),
    "jizzax": ("Jizzax", 40.1158, 67.8422),
    "guliston": ("Guliston", 40.4897, 68.7842),
    "urganch": ("Urganch", 41.5500, 60.6333),
    "nukus": ("Nukus", 42.4531, 59.6103),
}


def get_user_location(user_id):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT city, latitude, longitude, prayer_reminder FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if row:
        return row
    return "Toshkent", 41.3111, 69.2797, 10


def save_user_location(user_id, city, latitude=None, longitude=None):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO user_settings (user_id, city, latitude, longitude)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
               city = excluded.city,
               latitude = excluded.latitude,
               longitude = excluded.longitude""",
            (user_id, city, latitude, longitude),
        )


def fetch_prayer_times(latitude, longitude, target_date):
    params = urllib.parse.urlencode({
        "latitude": latitude,
        "longitude": longitude,
        "method": 3,
        "school": 1,
    })
    url = f"https://api.aladhan.com/v1/timings/{target_date.strftime('%d-%m-%Y')}?{params}"
    with urllib.request.urlopen(url, timeout=15) as response:
        data = json.loads(response.read().decode("utf-8"))
    if data.get("code") != 200:
        raise RuntimeError("Namoz vaqtlari maʼlumoti topilmadi.")
    return data["data"]

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                city TEXT NOT NULL DEFAULT 'Toshkent',
                latitude REAL,
                longitude REAL,
                prayer_reminder INTEGER NOT NULL DEFAULT 10
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                spent_at TEXT NOT NULL,
                amount INTEGER NOT NULL,
                category TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                spent_at TEXT NOT NULL,
                amount INTEGER NOT NULL,
                tx_type TEXT NOT NULL,
                category TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute(
            """INSERT INTO transactions (user_id, spent_at, amount, tx_type, category, note)
               SELECT user_id, spent_at, amount, 'chiqim', category, note
               FROM expenses
               WHERE NOT EXISTS (
                   SELECT 1 FROM transactions
                   WHERE transactions.user_id = expenses.user_id
                     AND transactions.spent_at = expenses.spent_at
                     AND transactions.amount = expenses.amount
                     AND transactions.category = expenses.category
                     AND transactions.note = expenses.note
               )"""
        )


def parse_expense(line):
    line = line.strip().rstrip(",")
    spent_at = today()

    if ";" in line:
        fields = [part.strip() for part in line.split(";")]
        if len(fields) >= 3 and re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", fields[0]):
            spent_at = datetime.strptime(fields.pop(0), "%d.%m.%Y").date()
        if len(fields) < 2:
            raise ValueError("Format: summa; kategoriya; izoh")
        amount_text, category, *note = fields
        note = "; ".join(note)
    else:
        parts = line.split()
        if parts and re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", parts[0]):
            spent_at = datetime.strptime(parts.pop(0), "%d.%m.%Y").date()
        if len(parts) < 2:
            raise ValueError("Summa va kategoriya kiriting.")
        amount_text, category, *note = parts
        note = " ".join(note)

    amount_text = amount_text.replace(",", "").replace(" ", "")
    if not amount_text.isdigit() or int(amount_text) <= 0:
        raise ValueError("Summa musbat butun son bo‘lsin.")
    if not category:
        raise ValueError("Kategoriyani kiriting.")
    return spent_at.isoformat(), int(amount_text), category.lower(), note


TX_ALIASES = {
    "kirim": "kirim",
    "chiqim": "chiqim",
    "qarz oldim": "qarz_oldim",
    "qarzoldim": "qarz_oldim",
    "qarz berdim": "qarz_berdim",
    "qarzberdim": "qarz_berdim",
    "kredit": "kredit",
    "daromad": "daromad",
    "foyda": "foyda",
}


def parse_transaction(line):
    line = line.strip().rstrip(",")
    spent_at = today()

    if ";" in line:
        fields = [part.strip() for part in line.split(";")]
        if len(fields) >= 4 and re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", fields[0]):
            spent_at = datetime.strptime(fields.pop(0), "%d.%m.%Y").date()
        if len(fields) >= 3:
            raw_type = fields[0].strip().lower()
            tx_type = TX_ALIASES.get(raw_type)
            if not tx_type:
                raise ValueError("Tur noto'g'ri: kirim, chiqim, qarz oldim, qarz berdim, kredit, daromad yoki foyda")
            amount_text = fields[1].replace(",", "").replace(" ", "")
            category = fields[2].lower()
            note = "; ".join(fields[3:])
        else:
            raise ValueError("Format: tur; summa; kategoriya; izoh")
    else:
        parts = line.split()
        if parts and re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", parts[0]):
            spent_at = datetime.strptime(parts.pop(0), "%d.%m.%Y").date()
        if not parts:
            raise ValueError("Operatsiyani kiriting.")

        lowered = " ".join(parts[:2]).lower()
        if lowered.startswith("qarz oldim"):
            tx_type = "qarz_oldim"
            parts = parts[2:]
        elif lowered.startswith("qarz berdim"):
            tx_type = "qarz_berdim"
            parts = parts[2:]
        else:
            raw_type = parts[0].lower()
            tx_type = TX_ALIASES.get(raw_type)
            if tx_type:
                parts = parts[1:]
            else:
                tx_type = "chiqim"

        if not parts:
            raise ValueError("Summa kiriting.")
        amount_text = parts.pop(0).replace(",", "").replace(" ", "")
        category = parts.pop(0).lower() if parts else tx_type
        note = " ".join(parts).strip()

    if not amount_text.isdigit() or int(amount_text) <= 0:
        raise ValueError("Summa musbat butun son bo‘lsin.")
    return spent_at.isoformat(), int(amount_text), tx_type, category or tx_type, note


def money(amount):
    return f"{amount:,}".replace(",", " ") + " UZS"


UNIT_ALIASES = {
    "mm": ("uzunlik", Decimal("0.001")),
    "sm": ("uzunlik", Decimal("0.01")),
    "cm": ("uzunlik", Decimal("0.01")),
    "m": ("uzunlik", Decimal("1")),
    "metr": ("uzunlik", Decimal("1")),
    "km": ("uzunlik", Decimal("1000")),
    "kilometr": ("uzunlik", Decimal("1000")),
    "mm2": ("maydon", Decimal("0.000001")),
    "sm2": ("maydon", Decimal("0.0001")),
    "cm2": ("maydon", Decimal("0.0001")),
    "m2": ("maydon", Decimal("1")),
    "km2": ("maydon", Decimal("1000000")),
    "mm3": ("hajm", Decimal("0.000000001")),
    "sm3": ("hajm", Decimal("0.000001")),
    "cm3": ("hajm", Decimal("0.000001")),
    "m3": ("hajm", Decimal("1")),
    "l": ("hajm", Decimal("0.001")),
    "litr": ("hajm", Decimal("0.001")),
    "g": ("massa", Decimal("0.001")),
    "gramm": ("massa", Decimal("0.001")),
    "kg": ("massa", Decimal("1")),
    "kilogramm": ("massa", Decimal("1")),
    "t": ("massa", Decimal("1000")),
    "tonna": ("massa", Decimal("1000")),
    "sec": ("vaqt", Decimal("1")),
    "sekund": ("vaqt", Decimal("1")),
    "min": ("vaqt", Decimal("60")),
    "daqiqa": ("vaqt", Decimal("60")),
    "soat": ("vaqt", Decimal("3600")),
    "kun": ("vaqt", Decimal("86400")),
    "hafta": ("vaqt", Decimal("604800")),
    "oy": ("vaqt", Decimal("2592000")),
    "yil": ("vaqt", Decimal("31536000")),
}


def convert_units(text):
    text = text.lower().replace("=", " ").strip()
    text = re.sub(r"^(hisobla|convert)\s+", "", text)
    text = text.replace("m²", "m2").replace("sm²", "sm2").replace("cm²", "cm2")
    text = text.replace("m³", "m3").replace("sm³", "sm3").replace("cm³", "cm3")
    text = re.sub(r"\b(metr|m)\s+kvadrat\b", lambda m: "m2" if m.group(1) == "m" else "m2", text)
    text = re.sub(r"\b(sm|cm)\s+kvadrat\b", "sm2", text)
    text = re.sub(r"\b(mm)\s+kvadrat\b", "mm2", text)
    text = re.sub(r"\b(km)\s+kvadrat\b", "km2", text)
    text = re.sub(r"\b(metr|m)\s+kub\b", "m3", text)
    text = re.sub(r"\b(sm|cm)\s+kub\b", "sm3", text)
    text = re.sub(r"\b(mm)\s+kub\b", "mm3", text)
    single_unit = re.fullmatch(
        r"([+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+))\s*([a-z0-9]+)",
        text,
    )
    if single_unit and single_unit.group(2) in UNIT_ALIASES:
        value_text, unit = single_unit.groups()
        return f"{value_text.replace('.', ',')} {unit}"
    match = re.fullmatch(
        r"([+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+))\s*([a-z0-9]+)\s+([a-z0-9]+)",
        text,
    )
    if not match:
        return None
    value_text, source, target = match.groups()
    if source not in UNIT_ALIASES or target not in UNIT_ALIASES:
        return None
    source_type, source_factor = UNIT_ALIASES[source]
    target_type, target_factor = UNIT_ALIASES[target]
    if source_type != target_type:
        return None
    try:
        value = Decimal(value_text.replace(",", "."))
        if source == "yil" and target == "oy":
            result = value * Decimal("12")
        elif source == "oy" and target == "yil":
            result = value / Decimal("12")
        else:
            result = value * source_factor / target_factor
    except InvalidOperation:
        return None
    normalized = format(result.normalize(), "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    if normalized in ("-0", ""):
        normalized = "0"
    return f"{value_text.replace('.', ',')} {source} = {normalized} {target}"


def calculate_expression(text):
    text = text.strip()
    had_prefix = bool(re.match(r"^(hisobla|calc)\s+", text, re.I))
    text = re.sub(r"^(hisobla|calc)\s+", "", text)
    if not had_prefix and not re.search(r"[+\-*\/%()]", text):
        return None
    if not re.fullmatch(r"[\d\s+\-*/().%^]+", text):
        return None
    try:
        tree = ast.parse(text.replace("^", "**").replace("%", "%"), mode="eval")
    except SyntaxError:
        return None

    allowed = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.Mod: operator.mod,
        ast.Pow: operator.pow,
        ast.USub: operator.neg,
        ast.UAdd: operator.pos,
    }

    def evaluate(node):
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in allowed:
            return allowed[type(node.op)](evaluate(node.left), evaluate(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in allowed:
            return allowed[type(node.op)](evaluate(node.operand))
        raise ValueError

    try:
        result = evaluate(tree)
        if isinstance(result, float) and result.is_integer():
            result = int(result)
        return f"{text} = {result}"
    except (ArithmeticError, ValueError, TypeError, ZeroDivisionError):
        return None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Operatsiyani yuboring:\n"
        "kirim 500000 maosh\nchiqim 10000 ovqat\n"
        "qarz oldim 200000 Ali\nqarz berdim 50000 Akmal\n"
        "kredit 300000 telefon\ndaromad 400000\nfoyda 100000\n"
        "Aylantirish: 100 cm m, 2 m2 sm2, 3 m3 litr\n"
        "/today — kunlik hisobot\n/month — oylik hisobot\n/year — yillik hisobot\n"
        "/transactions — oxirgi operatsiyalar\n"
        "/edit ID tur summa kategoriya — operatsiyani tuzatish\n"
        "/delete ID — operatsiyani o‘chirish\n"
        "/balance — umumiy balans\n/debt — qarzlar\n/profit — sof foyda\n"
        "/jars — 5 hamyon bo‘yicha taqsimot\n"
        "/currency — Markaziy bank kurslari\n"
        "/clock — joriy sana va soat\n"
        "/calendar — oy kalendari"
    )


async def add_expenses(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Xarajatni botga shaxsiy chatda yuboring.")
        return
    currency_match = re.search(
        r"([+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+))\s*([a-z]{3})\s+([a-z]{3})",
        update.message.text,
        re.I,
    )
    if currency_match:
        amount, source, target = currency_match.groups()
        try:
            result = convert_currency(amount, source, target)
        except Exception as error:
            await update.message.reply_text(f"Kurs maʼlumotini olishda xato: {error}")
            return
        if result is not None:
            await update.message.reply_text(
                f"{amount.replace('.', ',')} {source.upper()} = "
                f"{result.replace('.', ',')} {target.upper()}"
            )
            return
    converted = convert_units(update.message.text)
    if converted:
        await update.message.reply_text(converted)
        return
    calculated = calculate_expression(update.message.text)
    if calculated:
        await update.message.reply_text(calculated)
        return
    try:
        entries = [
            parse_transaction(line)
            for line in update.message.text.splitlines()
            if line.strip()
        ]
    except ValueError as error:
        await update.message.reply_text(
            f"Qayd qilinmadi: {error}\n"
            "Masalan: kirim 500000 maosh yoki chiqim 10000 ovqat"
        )
        return
    if not entries:
        await update.message.reply_text("Xarajat topilmadi.")
        return

    inserted_ids = []
    with sqlite3.connect(DB_PATH) as conn:
        for spent_at, amount, tx_type, category, note in entries:
            cursor = conn.execute(
                """INSERT INTO transactions (user_id, spent_at, amount, tx_type, category, note)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (update.effective_user.id, spent_at, amount, tx_type, category, note),
            )
            inserted_ids.append(cursor.lastrowid)
    details = "\n".join(
        f"• #{transaction_id} {tx_type}: {money(amount)} — {category}"
        for transaction_id, (_, amount, tx_type, category, _) in zip(inserted_ids, entries)
    )
    income_entries = [amount for _, amount, tx_type, _, _ in entries if tx_type == "daromad"]
    response = f"{len(entries)} ta moliyaviy operatsiya qayd qilindi.\n{details}"
    if income_entries:
        amount = sum(income_entries)
        jars_data = jars(amount)
        response += (
            f"\n\n5 hamyon — bu daromadga:\n"
            f"1. Hayriya 10%: {money(jars_data['Hayriya'])}\n"
            f"2. Investitsiya 20%: {money(jars_data['Investitsiya'])}\n"
            f"3. Jamg‘arma 10%: {money(jars_data['Jamg‘arma'])}\n"
            f"4. Kelajak 10%: {money(jars_data['Kelajak'])}\n"
            f"5. Oila 50%: {money(jars_data['Oila'])}"
        )
    await update.message.reply_text(response)


async def list_transactions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Bu buyruqni botga shaxsiy chatda yuboring.")
        return
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """SELECT id, spent_at, tx_type, amount, category
               FROM transactions WHERE user_id = ?
               ORDER BY id DESC LIMIT 20""",
            (update.effective_user.id,),
        ).fetchall()
    if not rows:
        await update.message.reply_text("Hozircha operatsiyalar yo‘q.")
        return
    details = "\n".join(
        f"#{transaction_id} {spent_at} — {tx_type}: {money(amount)} — {category}"
        for transaction_id, spent_at, tx_type, amount, category in rows
    )
    await update.message.reply_text(
        f"Oxirgi operatsiyalar:\n{details}\n\n"
        "Tuzatish: /edit ID tur summa kategoriya\n"
        "O‘chirish: /delete ID"
    )


async def edit_transaction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Bu buyruqni botga shaxsiy chatda yuboring.")
        return
    command = " ".join(context.args)
    match = re.fullmatch(
        r"(\d+)\s+(kirim|chiqim|qarz\s+oldim|qarz\s+berdim|kredit|daromad|foyda)\s+(\d+)\s+(.+)",
        command,
        re.I,
    )
    if not match:
        await update.message.reply_text(
            "Format: /edit ID tur summa kategoriya\n"
            "Masalan: /edit 12 chiqim 25000 oziq ovqat"
        )
        return
    transaction_id, tx_type, amount, category = match.groups()
    tx_type = re.sub(r"\s+", "_", tx_type.lower())
    if int(amount) <= 0 or not category.strip():
        await update.message.reply_text("Summa noldan katta va kategoriya bo‘sh bo‘lmasligi kerak.")
        return
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """UPDATE transactions SET tx_type = ?, amount = ?, category = ?
               WHERE id = ? AND user_id = ?""",
            (tx_type, int(amount), category.strip(), int(transaction_id), update.effective_user.id),
        )
    if cursor.rowcount == 0:
        await update.message.reply_text("Bunday ID sizning operatsiyalaringiz orasida topilmadi.")
        return
    await update.message.reply_text(f"#{transaction_id} operatsiya yangilandi.")


async def delete_transaction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Bu buyruqni botga shaxsiy chatda yuboring.")
        return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.message.reply_text("Format: /delete ID\nID ni /transactions buyrug‘idan oling.")
        return
    transaction_id = int(context.args[0])
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "DELETE FROM transactions WHERE id = ? AND user_id = ?",
            (transaction_id, update.effective_user.id),
        )
    if cursor.rowcount == 0:
        await update.message.reply_text("Bunday ID sizning operatsiyalaringiz orasida topilmadi.")
        return
    await update.message.reply_text(f"#{transaction_id} operatsiya o‘chirildi.")


async def report(update: Update, context: ContextTypes.DEFAULT_TYPE, period):
    if period == "day":
        target = today().isoformat()
        condition = "spent_at = ?"
        label = "Bugungi"
    elif period == "month":
        target = today().strftime("%Y-%m")
        condition = "substr(spent_at, 1, 7) = ?"
        label = f"{target} oyi"
    else:
        target = str(today().year)
        condition = "substr(spent_at, 1, 4) = ?"
        label = f"{target}-yil"
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            f"""SELECT tx_type, category, SUM(amount) FROM transactions
                WHERE user_id = ? AND {condition}
                GROUP BY tx_type, category ORDER BY SUM(amount) DESC""",
            (update.effective_user.id, target),
        ).fetchall()
    if not rows:
        await update.message.reply_text("Bu davrda moliyaviy operatsiya qayd qilinmagan.")
        return
    positive = {"kirim", "daromad", "foyda", "qarz_oldim"}
    negative = {"chiqim", "qarz_berdim", "kredit"}
    positive_total = sum(amount for tx_type, _, amount in rows if tx_type in positive)
    negative_total = sum(amount for tx_type, _, amount in rows if tx_type in negative)
    details = "\n".join(
        f"• {tx_type}: {category} — {money(amount)}"
        for tx_type, category, amount in rows
    )
    await update.message.reply_text(
        f"{label} hisobot\n"
        f"Kirim: {money(positive_total)}\n"
        f"Chiqim: {money(negative_total)}\n"
        f"Sof: {money(positive_total - negative_total)}\n\n{details}"
    )


async def today_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await report(update, context, "day")


async def month_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await report(update, context, "month")


async def year_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await report(update, context, "year")


async def balance_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """SELECT tx_type, SUM(amount) FROM transactions
               WHERE user_id = ? GROUP BY tx_type""",
            (update.effective_user.id,),
        ).fetchall()
    totals = {tx_type: amount for tx_type, amount in rows}
    incoming = sum(totals.get(tx_type, 0) for tx_type in ("kirim", "daromad", "foyda", "qarz_oldim"))
    outgoing = sum(totals.get(tx_type, 0) for tx_type in ("chiqim", "qarz_berdim", "kredit"))
    await update.message.reply_text(
        f"Umumiy kirim: {money(incoming)}\n"
        f"Umumiy chiqim: {money(outgoing)}\n"
        f"Balans: {money(incoming - outgoing)}"
    )


async def debt_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DB_PATH) as conn:
        owed_to_me = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE user_id = ? AND tx_type = 'qarz_berdim'",
            (update.effective_user.id,),
        ).fetchone()[0]
        i_owe = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE user_id = ? AND tx_type = 'qarz_oldim'",
            (update.effective_user.id,),
        ).fetchone()[0]
        credit = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE user_id = ? AND tx_type = 'kredit'",
            (update.effective_user.id,),
        ).fetchone()[0]
    await update.message.reply_text(
        f"Menga berilgan qarz: {money(owed_to_me)}\n"
        f"Men qarziman: {money(i_owe)}\n"
        f"Kredit: {money(credit)}"
    )


def jars(amount):
    return {
        "Hayriya": amount * 10 // 100,
        "Investitsiya": amount * 20 // 100,
        "Jamg‘arma": amount * 10 // 100,
        "Kelajak": amount * 10 // 100,
        "Oila": amount - amount * 50 // 100,
    }


async def jars_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DB_PATH) as conn:
        income = conn.execute(
            """SELECT COALESCE(SUM(amount), 0) FROM transactions
               WHERE user_id = ? AND tx_type = 'daromad'""",
            (update.effective_user.id,),
        ).fetchone()[0]
    if income <= 0:
        await update.message.reply_text(
            "Daromad hali qayd qilinmagan.\nMasalan: daromad 1000000 oylik"
        )
        return
    jars_data = jars(income)
    await update.message.reply_text(
        f"5 hamyon — jami daromad: {money(income)}\n"
        f"1. Hayriya 10%: {money(jars_data['Hayriya'])}\n"
        f"2. Investitsiya 20%: {money(jars_data['Investitsiya'])}\n"
        f"3. Jamg‘arma 10%: {money(jars_data['Jamg‘arma'])}\n"
        f"4. Kelajak 10%: {money(jars_data['Kelajak'])}\n"
        f"5. Oila 50%: {money(jars_data['Oila'])}"
    )


CBU_URL = "https://cbu.uz/uz/arkhiv-kursov-valyut/json/"


def fetch_cbu_rates():
    with urllib.request.urlopen(CBU_URL, timeout=15) as response:
        data = json.loads(response.read().decode("utf-8"))
    rates = {"UZS": {"rate": Decimal("1"), "nominal": Decimal("1"), "name": "O‘zbekiston so‘mi"}}
    for item in data:
        code = str(item["Ccy"]).upper()
        rates[code] = {
            "rate": Decimal(str(item["Rate"]).replace(",", ".")),
            "nominal": Decimal(str(item["Nominal"])),
            "name": item.get("CcyNm_UZ", code),
        }
    return rates


def convert_currency(amount, source, target):
    source, target = source.upper(), target.upper()
    try:
        value = Decimal(str(amount).replace(",", "."))
    except InvalidOperation:
        return None
    try:
        rates = fetch_cbu_rates()
        source_data = rates[source]
        target_data = rates[target]
    except (KeyError, urllib.error.URLError):
        return None
    uzs_value = value * (source_data["rate"] / source_data["nominal"])
    result = uzs_value / (target_data["rate"] / target_data["nominal"])
    if result == result.to_integral_value():
        text = str(result.quantize(Decimal("1")))
    else:
        text = format(result, ".4f").rstrip("0").rstrip(".")
    return text


async def currency_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    match = re.search(
        r"([+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+))\s*([a-z]{3})\s+([a-z]{3})",
        text,
        re.I,
    )
    try:
        if match:
            amount, source, target = match.groups()
            result = convert_currency(amount, source, target)
            if result is not None:
                await update.message.reply_text(
                    f"{amount.replace('.', ',')} {source.upper()} = "
                    f"{result.replace('.', ',')} {target.upper()}"
                )
                return

        rates = fetch_cbu_rates()
        lines = []
        for code in ("USD", "EUR", "RUB", "GBP", "JPY", "CNY"):
            item = rates[code]
            nominal = int(item["nominal"])
            lines.append(
                f"{code}: {item['rate'].normalize()} UZS"
                f"{' / ' + str(nominal) + ' birlik' if nominal != 1 else ''}"
            )
        await update.message.reply_text(
            "Markaziy bank kurslari:\n" + "\n".join(lines)
        )
    except Exception as error:
        await update.message.reply_text(f"Kurs maʼlumotini olishda xato: {error}")


async def clock_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TASHKENT_TZ)
    await update.message.reply_text(
        f"Sana: {now.strftime('%d.%m.%Y')}\n"
        f"Vaqt: {now.strftime('%H:%M:%S')} (Toshkent, UTC+5)\n"
        f"Hafta kuni: {now.strftime('%A')}"
    )


async def calendar_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TASHKENT_TZ)
    try:
        args = context.args
        if len(args) >= 2:
            year, month = int(args[0]), int(args[1])
        else:
            year, month = now.year, now.month
    except ValueError:
        await update.message.reply_text("Format: /calendar 2026 12")
        return

    if month < 1 or month > 12:
        await update.message.reply_text("Oy 1 dan 12 gacha bo‘lishi kerak.")
        return

    month_name = [
        "", "Yanvar", "Fevral", "Mart", "Aprel", "May", "Iyun",
        "Iyul", "Avgust", "Sentabr", "Oktabr", "Noyabr", "Dekabr",
    ][month]
    month_days = pycalendar.monthcalendar(year, month)
    lines = [f"{month_name} {year}", "Du Se Ch Pa Ju Sh Ya"]
    for week in month_days:
        line = " ".join(f"{day:2}" if day else "  " for day in week)
        lines.append(line)
    await update.message.reply_text("\n".join(lines))


async def profit_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DB_PATH) as conn:
        income = conn.execute(
            """SELECT COALESCE(SUM(amount), 0) FROM transactions
               WHERE user_id = ? AND tx_type IN ('kirim', 'daromad', 'foyda')""",
            (update.effective_user.id,),
        ).fetchone()[0]
        expense = conn.execute(
            """SELECT COALESCE(SUM(amount), 0) FROM transactions
               WHERE user_id = ? AND tx_type IN ('chiqim', 'kredit')""",
            (update.effective_user.id,),
        ).fetchone()[0]
    await update.message.reply_text(
        f"Daromad: {money(income)}\n"
        f"Xarajatlar: {money(expense)}\n"
        f"Sof foyda: {money(income - expense)}"
    )


def telegram_user_id(init_data):
    if not init_data:
        return None
    params = parse_qs(init_data, keep_blank_values=True)
    received_hash = params.pop("hash", [None])[0]
    if not received_hash:
        return None

    token = os.environ.get("BOT_TOKEN", "")
    if not token:
        return None

    data_check_string = "\n".join(
        f"{key}={value}"
        for key, values in sorted(params.items())
        for value in values
    )
    secret_key = hmac.new(
        b"WebAppData",
        token.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    calculated_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        return None

    try:
        user = json.loads(params["user"][0])
        return str(user["id"])
    except (KeyError, json.JSONDecodeError, TypeError):
        return None

class HealthHandler(BaseHTTPRequestHandler):
    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Telegram-Init-Data")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_json(204, {})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/transactions":
            self.send_error(404)
            return

        init_data = self.headers.get("X-Telegram-Init-Data", "")
        user_id = telegram_user_id(init_data)
        if not user_id:
            self.send_json(401, {"error": "Telegram mini-app tasdig‘i talab qilinadi"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            amount = int(payload["amount"])
            tx_type = str(payload["type"]).lower()
            category = str(payload.get("category", tx_type)).strip() or tx_type
            note = str(payload.get("note", "")).strip()
            spent_at = str(payload.get("spent_at", today().isoformat()))
            if amount <= 0 or tx_type not in {
                "kirim", "chiqim", "qarz_oldim", "qarz_berdim",
                "kredit", "daromad", "foyda",
            }:
                raise ValueError("Noto'g'ri operatsiya")
        except (ValueError, KeyError, json.JSONDecodeError) as error:
            self.send_json(400, {"error": str(error)})
            return

        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                """INSERT INTO transactions
                   (user_id, spent_at, amount, tx_type, category, note)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (int(user_id), spent_at, amount, tx_type, category, note),
            )
            transaction_id = cursor.lastrowid
        self.send_json(201, {"id": transaction_id})

    def transaction_request_user(self):
        user_id = telegram_user_id(self.headers.get("X-Telegram-Init-Data", ""))
        if not user_id:
            self.send_json(401, {"error": "Telegram mini-app tasdig‘i talab qilinadi"})
            return None
        return int(user_id)

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        match = re.fullmatch(r"/api/transactions/(\d+)", parsed.path)
        if not match:
            self.send_json(404, {"error": "Operatsiya topilmadi"})
            return
        user_id = self.transaction_request_user()
        if user_id is None:
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            amount = int(payload["amount"])
            tx_type = str(payload["type"]).lower()
            category = str(payload["category"]).strip()
            allowed_types = {
                "kirim", "chiqim", "qarz_oldim", "qarz_berdim",
                "kredit", "daromad", "foyda",
            }
            if amount <= 0 or tx_type not in allowed_types or not category:
                raise ValueError("Noto‘g‘ri operatsiya")
        except (ValueError, KeyError, json.JSONDecodeError) as error:
            self.send_json(400, {"error": str(error)})
            return

        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                """UPDATE transactions SET amount = ?, tx_type = ?, category = ?
                   WHERE id = ? AND user_id = ?""",
                (amount, tx_type, category, int(match.group(1)), user_id),
            )
        if cursor.rowcount == 0:
            self.send_json(404, {"error": "Operatsiya topilmadi"})
            return
        self.send_json(200, {"updated": True})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        match = re.fullmatch(r"/api/transactions/(\d+)", parsed.path)
        if not match:
            self.send_json(404, {"error": "Operatsiya topilmadi"})
            return
        user_id = self.transaction_request_user()
        if user_id is None:
            return
        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                "DELETE FROM transactions WHERE id = ? AND user_id = ?",
                (int(match.group(1)), user_id),
            )
        if cursor.rowcount == 0:
            self.send_json(404, {"error": "Operatsiya topilmadi"})
            return
        self.send_json(200, {"deleted": True})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/transactions":
            init_data = self.headers.get("X-Telegram-Init-Data", "")
            user_id = telegram_user_id(init_data)
            if not user_id:
                self.send_json(401, {"error": "Telegram mini-app tasdig‘i talab qilinadi"})
                return
            with sqlite3.connect(DB_PATH) as conn:
                rows = conn.execute(
                    """SELECT id, spent_at, amount, tx_type, category, note
                       FROM transactions
                       WHERE user_id = ?
                       ORDER BY id DESC
                       LIMIT 500""",
                    (int(user_id),),
                ).fetchall()
            self.send_json(200, {
                "transactions": [
                    {
                        "id": row[0],
                        "spent_at": row[1],
                        "amount": row[2],
                        "type": row[3],
                        "category": row[4],
                        "note": row[5],
                    }
                    for row in rows
                ]
            })
            return

        static_files = {
            "/": ("text/html; charset=utf-8", "index.html"),
            "/index.html": ("text/html; charset=utf-8", "index.html"),
            "/app.js": ("application/javascript; charset=utf-8", "app.js"),
            "/styles.css": ("text/css; charset=utf-8", "styles.css"),
        }
        if parsed.path in static_files:
            content_type, filename = static_files[parsed.path]
            path = Path(__file__).with_name(filename)
            if path.exists():
                body = path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
                return

        if parsed.path == "/api/time":
            now = datetime.now(TASHKENT_TZ)
            body = json.dumps({
                "date": now.strftime("%Y-%m-%d"),
                "time": now.strftime("%H:%M:%S"),
                "timezone": "UTC+5",
                "weekday": now.strftime("%A"),
            }, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/currency":
            try:
                rates = fetch_cbu_rates()
                body = json.dumps({
                    code: {
                        "name": item["name"],
                        "nominal": int(item["nominal"]),
                        "rate": str(item["rate"]),
                    }
                    for code, item in rates.items()
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)
            except Exception as error:
                self.send_error(502, str(error))
            return

        if parsed.path == "/api/convert":
            query = urllib.parse.parse_qs(parsed.query)
            amount = query.get("amount", [""])[0]
            source = query.get("from", [""])[0].upper()
            target = query.get("to", [""])[0].upper()
            result = convert_currency(amount, source, target)
            if result is None:
                self.send_error(400, "Noto'g'ri valyuta")
                return
            body = json.dumps({
                "amount": amount,
                "from": source,
                "to": target,
                "result": result,
            }, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("Bot is running".encode("utf-8"))

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))

    def serve():
        server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
        server.serve_forever()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()


def main():
    init_db()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN muhit o‘zgaruvchisi kiritilmadi.")
    start_health_server()
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("today", today_report))
    app.add_handler(CommandHandler("transactions", list_transactions))
    app.add_handler(CommandHandler("edit", edit_transaction))
    app.add_handler(CommandHandler("delete", delete_transaction))
    app.add_handler(CommandHandler("month", month_report))
    app.add_handler(CommandHandler("year", year_report))
    app.add_handler(CommandHandler("balance", balance_report))
    app.add_handler(CommandHandler("debt", debt_report))
    app.add_handler(CommandHandler("profit", profit_report))
    app.add_handler(CommandHandler("jars", jars_report))
    app.add_handler(CommandHandler("currency", currency_report))
    app.add_handler(CommandHandler("clock", clock_report))
    app.add_handler(CommandHandler("calendar", calendar_report))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, add_expenses))
    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    if webhook_url:
        port = int(os.environ.get("PORT", "10000"))
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path="telegram",
            webhook_url=f"{webhook_url.rstrip('/')}/telegram",
        )
    else:
        print("Bot polling rejimida ishga tushdi. To‘xtatish uchun Ctrl+C bosing.")
        app.run_polling()


if __name__ == "__main__":
    main()
