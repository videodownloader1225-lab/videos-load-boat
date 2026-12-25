import os
import re
import sqlite3
import tempfile
import asyncio
import time
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    LabeledPrice
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, PreCheckoutQueryHandler,
    ContextTypes, filters
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = os.getenv("DB_PATH", "/data/bot_data.sqlite3")
MAX_FILE_SIZE = 45 * 1024 * 1024

# Example premium prices in Telegram Stars.
PLANS = {
    "7": (7, 50),
    "30": (30, 150),
    "90": (90, 400),
    "365": (365, 1200),
}

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)

def db():
    return sqlite3.connect(DB_PATH)

def setup_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                free_videos INTEGER DEFAULT 0,
                premium_until INTEGER DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS pending (
                user_id INTEGER PRIMARY KEY,
                url TEXT NOT NULL
            )
        """)

def get_user(user_id):
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO users(user_id) VALUES(?)",
            (user_id,)
        )
        return con.execute(
            "SELECT free_videos, premium_until FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()

def save_url(user_id, url):
    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO pending(user_id,url) VALUES(?,?)",
            (user_id, url)
        )

def get_url(user_id):
    with db() as con:
        row = con.execute(
            "SELECT url FROM pending WHERE user_id=?",
            (user_id,)
        ).fetchone()
        return row[0] if row else None

def clear_url(user_id):
    with db() as con:
        con.execute("DELETE FROM pending WHERE user_id=?", (user_id,))

def is_valid_url(url):
    try:
        parsed = urlparse(url)
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.netloc)
            and " " not in url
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
        "max_filesize": MAX_FILE_SIZE,
        "socket_timeout": 30,
    }

    if audio:
        options.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
    else:
        options.update({
            "format": "best[filesize<45M]/best[height<=720][filesize<45M]/best[height<=720]/best",
            "merge_output_format": "mp4",
        })

    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([url])

    files = list(Path(folder).glob("*"))
    files = [f for f in files if f.is_file()]

    if not files:
        raise RuntimeError("No downloadable file was created.")

    file_path = max(files, key=lambda f: f.stat().st_size)

    if file_path.stat().st_size > MAX_FILE_SIZE:
        raise RuntimeError("File is too large for this bot.")

    return folder, str(file_path)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Welcome to Videos Load Bot! 🎬\n\n"
        "Send me a supported public video link.\n"
        "Then choose Audio or Video.\n\n"
        "🎵 Audio: Free and unlimited\n"
        "🎬 Video: First 2 successful downloads free for life\n"
        "⭐ After that: 7 Stars per video\n"
        "💎 Premium: Unlimited video downloads while active\n\n"
        "Use /plans to see premium plans."
    )

async def plans(update: Update, context: ContextTypes.DEFAULT_TYPE):
    buttons = []
    for key, (days, stars) in PLANS.items():
        buttons.append([
            InlineKeyboardButton(
                f"{days} days — {stars} ⭐",
                callback_data=f"plan_{key}"
            )
        ])
    await update.message.reply_text(
        "Choose a premium plan:",
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def myplan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    free, expiry = get_user(update.effective_user.id)
    now = int(time.time())

    if expiry > now:
        message = (
            "💎 Premium is active!\n"
            f"Expires: {time.strftime('%Y-%m-%d', time.localtime(expiry))}"
        )
    else:
        message = (
            "Your plan: Free\n"
            f"Lifetime free videos used: {free}/2"
        )

    await update.message.reply_text(message)

async def receive_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()

    if not is_valid_url(url):
        await update.message.reply_text("Please send a valid public http or https link.")
        return

    user_id = update.effective_user.id
    save_url(user_id, url)

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎵 Audio — Free", callback_data="audio"),
            InlineKeyboardButton("🎬 Video", callback_data="video")
        ]
    ])

    await update.message.reply_text(
        "Link received! What would you like to download?",
        reply_markup=keyboard
    )

async def download_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    url = get_url(user_id)

    if not url:
        await query.message.reply_text("Please send your link again.")
        return

    choice = query.data
    free, expiry = get_user(user_id)
    premium = expiry > int(time.time())

    if choice == "video" and not premium and free >= 2:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Pay 7 ⭐ for one video", callback_data="single_video")],
            [InlineKeyboardButton("💎 Premium plans", callback_data="show_plans")]
        ])
        await query.message.reply_text(
            "Your 2 lifetime free video downloads have been used.\n\n"
            "Choose one video for 7 Stars or subscribe for unlimited video downloads.",
            reply_markup=keyboard
        )
        return

    if choice == "single_video":
        await query.message.reply_text("Please select the video link again and choose Video.")
        return

    if choice not in ("audio", "video"):
        return

    if choice == "video" and not premium and free >= 2:
        return

    await query.message.reply_text("⏳ Processing your download...")

    folder = None
    try:
        folder, file_path = await asyncio.to_thread(
            download_media, url, choice == "audio"
        )

        with open(file_path, "rb") as media:
            if choice == "audio":
                await query.message.reply_audio(
                    audio=media,
                    caption="🎵 Your audio is ready!"
                )
            else:
                await query.message.reply_video(
                    video=media,
                    caption="🎬 Your video is ready!"
                )

        # Count only successful free video deliveries.
        if choice == "video" and not premium:
            with db() as con:
                con.execute(
                    "UPDATE users SET free_videos=free_videos+1 WHERE user_id=?",
                    (user_id,)
                )

        clear_url(user_id)

    except Exception as error:
        await query.message.reply_text(
            "Sorry, this download failed.\n"
            "The link may be unsupported, private, restricted, or too large.\n"
            "Please try another authorized public link."
        )
        print("Download error:", error)

    finally:
        if folder:
            import shutil
            shutil.rmtree(folder, ignore_errors=True)

async def payment_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data == "show_plans":
        buttons = [
            [InlineKeyboardButton(
                f"{days} days — {stars} ⭐",
                callback_data=f"plan_{key}"
            )]
            for key, (days, stars) in PLANS.items()
        ]
        await query.message.reply_text(
            "Choose a premium subscription:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    if query.data == "single_video":
        await query.message.reply_text(
            "To pay for one video, send your video link again and choose Video."
        )
        return

    if query.data.startswith("plan_"):
        key = query.data.split("_", 1)[1]
        days, stars = PLANS[key]
        await query.message.reply_invoice(
            title=f"{days}-day Premium",
            description=f"Unlimited video downloads for {days} days.",
            payload=f"premium:{days}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(f"{days}-day Premium", stars)]
        )

async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.pre_checkout_query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment
    payload = payment.invoice_payload
    user_id = update.effective_user.id

    if payload.startswith("premium:"):
        days = int(payload.split(":")[1])
        now = int(time.time())

        with db() as con:
            row = con.execute(
                "SELECT premium_until FROM users WHERE user_id=?",
                (user_id,)
            ).fetchone()
            old_expiry = row[0] if row else 0
            new_expiry = max(now, old_expiry) + days * 86400

            con.execute(
                "UPDATE users SET premium_until=? WHERE user_id=?",
                (new_expiry, user_id)
            )

        await update.message.reply_text(
            f"🎉 Premium activated for {days} days!\n"
            "You now have unlimited video downloads while your subscription is active."
        )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start — Start the bot\n"
        "/plans — Premium subscriptions\n"
        "/myplan — Check your plan\n"
        "/help — Help"
    )

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing.")

    setup_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("plans", plans))
    app.add_handler(CommandHandler("myplan", myplan))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    app.add_handler(CallbackQueryHandler(download_choice, pattern="^(audio|video)$"))
    app.add_handler(CallbackQueryHandler(payment_menu, pattern="^(plan_|show_plans|single_video)"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_link))

    print("Videos Load Bot is running...")
    app.run_polling()

if __name__ == "__main__":
    main()
