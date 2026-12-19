import os
import re
import sqlite3
import ast
import operator
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

DB_PATH = Path(os.environ.get("EXPENSE_DB_PATH", str(Path(__file__).with_name("expenses.db"))))
TASHKENT_TZ = timezone(timedelta(hours=5))


def today():
    return datetime.now(TASHKENT_TZ).date()


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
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
        "Xarajatni yuboring: 10000 transport taksi\n"
        "Bir nechtasini alohida qatorlarda yuborishingiz mumkin.\n"
        "Aylantirish: 100 cm m, 2 m2 sm2, 3 m3 litr\n"
        "/today — bugungi hisobot\n/month — oylik hisobot\n/year — yillik hisobot"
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
            parse_expense(line)
            for line in update.message.text.splitlines()
            if line.strip()
        ]
    except ValueError as error:
        await update.message.reply_text(
            f"Qayd qilinmadi: {error}\nMasalan: 10000 transport taksi"
        )
        return
    if not entries:
        await update.message.reply_text("Xarajat topilmadi.")
        return

    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany(
            """INSERT INTO expenses (user_id, spent_at, amount, category, note)
               VALUES (?, ?, ?, ?, ?)""",
            [
                (update.effective_user.id, spent_at, amount, category, note)
                for spent_at, amount, category, note in entries
            ],
        )
    await update.message.reply_text(
        f"{len(entries)} ta xarajat qayd qilindi. Jami: "
        f"{money(sum(entry[1] for entry in entries))}"
    )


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
            f"""SELECT category, SUM(amount) FROM expenses
                WHERE user_id = ? AND {condition}
                GROUP BY category ORDER BY SUM(amount) DESC""",
            (update.effective_user.id, target),
        ).fetchall()
    if not rows:
        await update.message.reply_text("Bu davrda xarajat qayd qilinmagan.")
        return
    total = sum(amount for _, amount in rows)
    details = "\n".join(f"• {category}: {money(amount)}" for category, amount in rows)
    await update.message.reply_text(f"{label} jami: {money(total)}\n{details}")


async def today_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await report(update, context, "day")


async def month_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await report(update, context, "month")


async def year_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await report(update, context, "year")


def main():
    init_db()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN muhit o‘zgaruvchisi kiritilmadi.")
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("today", today_report))
    app.add_handler(CommandHandler("month", month_report))
    app.add_handler(CommandHandler("year", year_report))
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
