import os
import re
import sqlite3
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


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Xarajatni yuboring: 10000 transport taksi\n"
        "Bir nechtasini alohida qatorlarda yuborishingiz mumkin.\n"
        "/today — bugungi hisobot\n/month — oylik hisobot"
    )


async def add_expenses(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Xarajatni botga shaxsiy chatda yuboring.")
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
    target = today().isoformat() if period == "day" else today().strftime("%Y-%m")
    condition = "spent_at = ?" if period == "day" else "substr(spent_at, 1, 7) = ?"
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
    label = "Bugungi" if period == "day" else f"{target} oyi"
    await update.message.reply_text(f"{label} jami: {money(total)}\n{details}")


async def today_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await report(update, context, "day")


async def month_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await report(update, context, "month")


def main():
    init_db()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN muhit o‘zgaruvchisi kiritilmadi.")
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("today", today_report))
    app.add_handler(CommandHandler("month", month_report))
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
