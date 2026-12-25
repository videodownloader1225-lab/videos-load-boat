import os
import re
import time
import uuid
import sqlite3
import asyncio
import tempfile
import shutil
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    LabeledPrice,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    PreCheckoutQueryHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.environ["BOT_TOKEN"]
DB_PATH = os.getenv("DB_PATH", "/data/bot_data.sqlite3")

MAX_FILE_SIZE = 45 * 1024 * 1024
SINGLE_VIDEO_PRICE = 7

# Example prices. You can change these later.
PLANS = {
    "7": (7, 50),
    "30": (30, 150),
    "90": (90, 400),
    "365": (365, 1200),
}

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)


def connect():
    return sqlite3.connect(DB_PATH)


def setup_db():
    with connect() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                free_videos INTEGER NOT NULL DEFAULT 0,
                premium_until INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS pending (
                user_id INTEGER PRIMARY KEY,
                url TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                url TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                charge_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL
            )
        """)


def get_user(user_id):
    with connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO users(user_id) VALUES(?)",
            (user_id,),
        )
        return con.execute(
            "SELECT free_videos, premium_until FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()


def save_url(user_id, url):
    with connect() as con:
        con.execute(
            "INSERT OR REPLACE INTO pending(user_id,url) VALUES(?,?)",
            (user_id, url),
        )


def get_url(user_id):
    with connect() as con:
        row = con.execute(
            "SELECT url FROM pending WHERE user_id=?",
            (user_id,),
        ).fetchone()
        return row[0] if row else None


def clear_url(user_id):
    with connect() as con:
        con.execute("DELETE FROM pending WHERE user_id=?", (user_id,))


def valid_url(url):
    try:
        p = urlparse(url)
        return (
            p.scheme in ("http", "https")
            and bool(p.hostname)
            and not any(c.isspace() for c in url)
        )
    except Exception:
        return False


def download_media(url, audio=False):
    folder = tempfile.mkdtemp(prefix="videos_load_")
    output = os.path.join(folder, "media.%(ext)s")

    options = {
        "outtmpl": output,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
    }

    if audio:
        options.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }],
        })
    else:
        options.update({
            "max_filesize": MAX_FILE_SIZE,
            "format": "best[height<=720]/best",
            "merge_output_format": "mp4",
        })

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])

        files = [
            f for f in Path(folder).iterdir()
            if f.is_file() and f.stat().st_size > 0
        ]

        if not files:
            raise RuntimeError("No file was downloaded.")

        path = max(files, key=lambda f: f.stat().st_size)

        if path.stat().st_size > MAX_FILE_SIZE:
            raise RuntimeError("File exceeds the size limit.")

        return folder, str(path)

    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


async def deliver(context, chat_id, url, audio=False):
    folder = None
    try:
        folder, path = await asyncio.to_thread(
            download_media, url, audio
        )

        with open(path, "rb") as media:
            if audio:
                await context.bot.send_audio(
                    chat_id=chat_id,
                    audio=media,
                    caption="🎵 Your audio is ready!",
                )
            else:
                await context.bot.send_video(
                    chat_id=chat_id,
                    video=media,
                    caption="🎬 Your video is ready!",
                )
        return True

    except Exception as error:
        print("Download error:", error)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "Sorry, this download failed. "
                "The link may be unsupported, restricted, "
                "or the file may be too large."
            ),
        )
        return False

    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        ["🎵 Audio Download", "🎬 Video Download"],
        ["💎 Premium Plans", "👤 My Account"],
    ]

    await update.message.reply_text(
        "🎬 VIDEOS LOAD BOT\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Welcome! 👋\n"
        "Download your favourite videos and audio easily.\n\n"
        "🎵 Audio Download\n"
        "✅ Free and unlimited\n\n"
        "🎬 Video Download\n"
        "🎁 First 2 videos free for lifetime\n"
        "⭐ After that: 7 Stars per video\n\n"
        "💎 Premium Membership\n"
        "Unlimited videos while your plan is active.\n\n"
        "Choose an option below to get started!",
        reply_markup=ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True
        )
    )
async def menu_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text

    if text in ["🎵 Audio Download", "🎬 Video Download"]:
        await update.message.reply_text(
            "🔗 Please send your video link first.\n\n"
            "After receiving the link, I'll show you Audio and Video options."
        )

    elif text == "💎 Premium Plans":
        await plans_command(update, context)

    elif text == "👤 My Account":
        await myplan(update, context)
        
async def receive_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()

    if not valid_url(url):
        await update.message.reply_text("Please send a valid public http or https link.")
        return

    save_url(update.effective_user.id, url)

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🎵 Audio — Free", callback_data="audio"),
        InlineKeyboardButton("🎬 Video", callback_data="video"),
    ]])

    await update.message.reply_text(
        "Link received! What would you like to download?",
        reply_markup=keyboard,
    )


async def download_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    choice = query.data
    url = get_url(user_id)

    if not url:
        await query.message.reply_text("Please send your link again.")
        return

    free, expiry = get_user(user_id)
    premium = expiry > int(time.time())

    if choice == "video" and not premium and free >= 2:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "Pay 7 ⭐ for one video",
                callback_data="buy_single",
            )],
            [InlineKeyboardButton(
                "💎 Premium plans",
                callback_data="show_plans",
            )],
        ])
        await query.message.reply_text(
            "Your 2 lifetime free video downloads are finished.\n\n"
            "Pay 7 Stars for this video, or choose a premium plan.",
            reply_markup=keyboard,
        )
        return

    if choice not in ("audio", "video"):
        return

    await query.message.reply_text("⏳ Processing your download...")

    success = await deliver(
        context,
        query.message.chat_id,
        url,
        audio=(choice == "audio"),
    )

    if success:
        if choice == "video" and not premium:
            with connect() as con:
                con.execute(
                    "UPDATE users SET free_videos=free_videos+1 WHERE user_id=?",
                    (user_id,),
                )
        clear_url(user_id)


async def buy_single(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    url = get_url(user_id)

    if not url:
        await query.message.reply_text("Please send your video link again.")
        return

    token = uuid.uuid4().hex

    with connect() as con:
        con.execute(
            "INSERT INTO purchases(token,user_id,url) VALUES(?,?,?)",
            (token, user_id, url),
        )

    await query.message.reply_invoice(
        title="One video download",
        description="Payment for one video download.",
        payload=f"single:{token}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice("One video", SINGLE_VIDEO_PRICE)],
    )


async def show_plans(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    buttons = [
        [InlineKeyboardButton(
            f"{days} days — {stars} ⭐",
            callback_data=f"plan_{key}",
        )]
        for key, (days, stars) in PLANS.items()
    ]

    await query.message.reply_text(
        "Choose your premium plan:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def plan_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    key = query.data.replace("plan_", "", 1)
    if key not in PLANS:
        return

    days, stars = PLANS[key]

    await query.message.reply_invoice(
        title=f"{days}-day Premium",
        description=f"Unlimited video downloads for {days} days.",
        payload=f"premium:{days}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(f"{days}-day Premium", stars)],
    )


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    payload = q.invoice_payload
    valid = False

    if payload.startswith("single:"):
        token = payload.split(":", 1)[1]
        with connect() as con:
            row = con.execute(
                "SELECT user_id FROM purchases WHERE token=?",
                (token,),
            ).fetchone()
        valid = (
            row is not None
            and row[0] == q.from_user.id
            and q.currency == "XTR"
            and q.total_amount == SINGLE_VIDEO_PRICE
        )

    elif payload.startswith("premium:"):
        try:
            days = int(payload.split(":", 1)[1])
            valid = (
                days in [p[0] for p in PLANS.values()]
                and q.currency == "XTR"
                and q.total_amount == PLANS[str(days)][1]
            )
        except (ValueError, KeyError):
            valid = False

    await q.answer(
        ok=valid,
        error_message=None if valid else "Payment details could not be verified.",
    )


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment
    user_id = update.effective_user.id
    payload = payment.invoice_payload
    charge_id = payment.telegram_payment_charge_id

    with connect() as con:
        existing = con.execute(
            "SELECT 1 FROM payments WHERE charge_id=?",
            (charge_id,),
        ).fetchone()

        if existing:
            return

        con.execute(
            "INSERT INTO payments(charge_id,user_id) VALUES(?,?)",
            (charge_id, user_id),
        )

    if payload.startswith("single:"):
        token = payload.split(":", 1)[1]

        with connect() as con:
            row = con.execute(
                "SELECT user_id,url FROM purchases WHERE token=?",
                (token,),
            ).fetchone()
            con.execute("DELETE FROM purchases WHERE token=?", (token,))

        if not row or row[0] != user_id or payment.total_amount != SINGLE_VIDEO_PRICE:
            await update.message.reply_text("Payment received, but purchase verification failed. Contact support.")
            return

        await update.message.reply_text("⭐ Payment successful! Preparing your video...")
        await deliver(context, update.effective_chat.id, row[1], audio=False)
        clear_url(user_id)
        return

    if payload.startswith("premium:"):
        try:
            days = int(payload.split(":", 1)[1])
            if days not in [p[0] for p in PLANS.values()]:
                raise ValueError()
        except ValueError:
            await update.message.reply_text("Payment received, but the plan could not be verified. Contact support.")
            return

        now = int(time.time())

        with connect() as con:
            con.execute(
                "INSERT OR IGNORE INTO users(user_id) VALUES(?)",
                (user_id,),
            )
            old = con.execute(
                "SELECT premium_until FROM users WHERE user_id=?",
                (user_id,),
            ).fetchone()[0]

            new_expiry = max(now, old) + days * 86400

            con.execute(
                "UPDATE users SET premium_until=? WHERE user_id=?",
                (new_expiry, user_id),
            )

        await update.message.reply_text(
            f"🎉 Premium activated for {days} days!\n"
            "You now have unlimited video downloads while active."
        )


async def plans_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    buttons = [
        [InlineKeyboardButton(
            f"{days} days — {stars} ⭐",
            callback_data=f"plan_{key}",
        )]
        for key, (days, stars) in PLANS.items()
    ]

    await update.message.reply_text(
        "Choose your premium plan:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def myplan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    free, expiry = get_user(update.effective_user.id)

    if expiry > int(time.time()):
        date = time.strftime("%d-%m-%Y", time.localtime(expiry))
        message = f"💎 Premium active!\nExpiry date: {date}"
    else:
        message = (
            "Your plan: Free\n"
            f"Lifetime free videos used: {free}/2"
        )

    await update.message.reply_text(message)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start — Start bot\n"
        "/plans — Premium plans\n"
        "/myplan — Check your plan\n"
        "/help — Help"
    )


def main():
    setup_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("plans", plans_command))
    app.add_handler(CommandHandler("myplan", myplan))
    app.add_handler(CommandHandler("help", help_command))

    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(
        filters.SUCCESSFUL_PAYMENT,
        successful_payment,
    ))

    app.add_handler(CallbackQueryHandler(
        download_choice,
        pattern="^(audio|video)$",
    ))
    app.add_handler(CallbackQueryHandler(
        buy_single,
        pattern="^buy_single$",
    ))
    app.add_handler(CallbackQueryHandler(
        show_plans,
        pattern="^show_plans$",
    ))
    app.add_handler(CallbackQueryHandler(
        plan_payment,
        pattern="^plan_",
    ))
    app.add_handler(MessageHandler(
    filters.Regex(r"^(🎵 Audio Download|🎬 Video Download|💎 Premium Plans|👤 My Account)$"),
    menu_buttons,
))

    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        receive_link,
    ))

    print("Videos Load Bot is running!")
    app.run_polling()


if __name__ == "__main__":
    main()
