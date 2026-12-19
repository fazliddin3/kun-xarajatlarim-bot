import os
import re
import sqlite3
import ast
import operator
import json
import urllib.parse
import urllib.request
import threading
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
        "/balance — umumiy balans\n/debt — qarzlar\n/profit — sof foyda\n"
        "/jars — 5 hamyon bo‘yicha taqsimot"
    )


async def add_expenses(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Xarajatni botga shaxsiy chatda yuboring.")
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

    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany(
            """INSERT INTO transactions (user_id, spent_at, amount, tx_type, category, note)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                (update.effective_user.id, spent_at, amount, tx_type, category, note)
                for spent_at, amount, tx_type, category, note in entries
            ],
        )
    details = "\n".join(
        f"• {tx_type}: {money(amount)} — {category}"
        for _, amount, tx_type, category, _ in entries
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


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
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
    app.add_handler(CommandHandler("month", month_report))
    app.add_handler(CommandHandler("year", year_report))
    app.add_handler(CommandHandler("balance", balance_report))
    app.add_handler(CommandHandler("debt", debt_report))
    app.add_handler(CommandHandler("profit", profit_report))
    app.add_handler(CommandHandler("jars", jars_report))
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
