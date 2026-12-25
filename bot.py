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

print("YT-DLP VERSION:", yt_dlp.version.__version__)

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


# =========================
# SETTINGS
# =========================

BOT_TOKEN = os.environ["BOT_TOKEN"]
DB_PATH = os.getenv("DB_PATH", "/data/bot_data.sqlite3")

MAX_FILE_SIZE = 45 * 1024 * 1024
SINGLE_VIDEO_PRICE = 7

PLANS = {
    "7": (7, 50),
    "30": (30, 150),
    "90": (90, 400),
    "365": (365, 1200),
}

VIDEO_QUALITIES = (360, 480, 720)

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)


# =========================
# DATABASE
# =========================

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
                url TEXT NOT NULL,
                quality INTEGER NOT NULL DEFAULT 720
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                url TEXT NOT NULL,
                quality INTEGER NOT NULL DEFAULT 720
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                charge_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL
            )
        """)

        pending_columns = {
            row[1] for row in
            con.execute("PRAGMA table_info(pending)").fetchall()
        }

        if "quality" not in pending_columns:
            con.execute(
                "ALTER TABLE pending ADD COLUMN quality INTEGER NOT NULL DEFAULT 720"
            )

        purchase_columns = {
            row[1] for row in
            con.execute("PRAGMA table_info(purchases)").fetchall()
        }

        if "quality" not in purchase_columns:
            con.execute(
                "ALTER TABLE purchases ADD COLUMN quality INTEGER NOT NULL DEFAULT 720"
            )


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
            """
            INSERT OR REPLACE INTO pending(user_id, url, quality)
            VALUES(?, ?, 720)
            """,
            (user_id, url),
        )


def get_url(user_id):

    with connect() as con:

        row = con.execute(
            "SELECT url FROM pending WHERE user_id=?",
            (user_id,),
        ).fetchone()

        return row[0] if row else None


def save_quality(user_id, quality):

    with connect() as con:

        con.execute(
            "UPDATE pending SET quality=? WHERE user_id=?",
            (quality, user_id),
        )


def get_pending(user_id):

    with connect() as con:

        return con.execute(
            "SELECT url, quality FROM pending WHERE user_id=?",
            (user_id,),
        ).fetchone()


def clear_url(user_id):

    with connect() as con:

        con.execute(
            "DELETE FROM pending WHERE user_id=?",
            (user_id,),
        )


# =========================
# URL VALIDATION
# =========================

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


# =========================
# DOWNLOAD ENGINE
# =========================

def download_media(url, audio=False, quality=720):

    folder = tempfile.mkdtemp(prefix="link2download_")
    output = os.path.join(folder, "media.%(ext)s")

    options = {
        "outtmpl": output,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 2,
        "fragment_retries": 2,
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

        if quality not in VIDEO_QUALITIES:
            raise ValueError("Invalid video quality.")

        options.update({
            "format": (
                f"best[height<={quality}][filesize<45M]/"
                f"best[height<={quality}]/"
                "best"
            ),
            "merge_output_format": "mp4",
        })

    try:

        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])

        files = [
            f for f in Path(folder).iterdir()
            if f.is_file() and f.stat().st_size > 0
        ]

        if audio:

            files = [
                f for f in files
                if f.suffix.lower() == ".mp3"
            ]

        if not files:
            raise RuntimeError("No suitable media file was created.")

        path = max(files, key=lambda f: f.stat().st_size)

        if path.stat().st_size > MAX_FILE_SIZE:
            raise RuntimeError(
                "The final file is larger than the 45 MB limit."
            )

        return folder, str(path)

    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


# =========================
# SEND DOWNLOAD
# =========================

async def deliver(
    context,
    chat_id,
    url,
    audio=False,
    quality=720,
):

    folder = None

    try:

        folder, path = await asyncio.to_thread(
            download_media,
            url,
            audio,
            quality,
        )

        with open(path, "rb") as media:

            if audio:

                await context.bot.send_audio(
                    chat_id=chat_id,
                    audio=media,
                    caption="🎵 Your MP3 audio is ready!",
                )

            else:

                await context.bot.send_video(
                    chat_id=chat_id,
                    video=media,
                    caption=f"🎬 Your {quality}p video is ready!",
                )

        return True

    except Exception as error:

        print("Download error:", repr(error))

        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "❌ Download failed.\n\n"
                "Possible reasons:\n"
                "• Website does not support downloading.\n"
                "• Video requires login or restricted access.\n"
                "• File exceeds 45 MB.\n"
                "• Video format is unavailable.\n\n"
                "Please try another link or quality."
            ),
        )

        return False

    finally:

        if folder:
            shutil.rmtree(folder, ignore_errors=True)


# =========================
# START MENU
# =========================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    # Reset selected download mode when returning to Main Menu.
    context.user_data.pop("download_type", None)

    prompt_id = context.user_data.pop(
        "link_prompt_message_id", None
    )

    if prompt_id:

        try:

            await context.bot.delete_message(
                chat_id=update.effective_chat.id,
                message_id=prompt_id,
            )

        except Exception:
            pass

    keyboard = [
        ["🎵 Audio Download", "🎬 Video Download"],
        ["💎 Premium Plans", "👤 My Account"],
    ]

    await update.message.reply_text(
        "🚀 LINK2DOWNLOAD\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Welcome! 👋\n"
        "Download audio and videos from supported websites.\n\n"
        "🎵 AUDIO DOWNLOAD\n"
        "✅ Free and unlimited\n\n"
        "🎬 VIDEO DOWNLOAD\n"
        "🎁 First 2 videos free for lifetime\n"
        "⭐ After that: 7 Stars per video\n"
        "🎞️ Choose 360p, 480p or 720p\n"
        "📦 Maximum file size: 45 MB\n\n"
        "💎 PREMIUM MEMBERSHIP\n"
        "Unlimited video downloads while active.\n\n"
        "Choose an option below!",
        reply_markup=ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True,
        ),
    )


# =========================
# MAIN MENU BUTTONS
# =========================

async def menu_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):

    text = update.message.text

    if text in ("🎵 Audio Download", "🎬 Video Download"):

        # Clear any old prompt reference.
        context.user_data.pop("link_prompt_message_id", None)

        if text == "🎵 Audio Download":

            context.user_data["download_type"] = "audio"
            message = "🎵 Please paste your audio link here."

        else:

            context.user_data["download_type"] = "video"
            message = "🎬 Please paste your video link here."

        keyboard = ReplyKeyboardMarkup(
            [["↩️ Main Menu"]],
            resize_keyboard=True,
        )

        prompt = await update.message.reply_text(
            message,
            reply_markup=keyboard,
        )

        context.user_data["link_prompt_message_id"] = prompt.message_id

    elif text == "↩️ Main Menu":

        await start(update, context)

    elif text == "💎 Premium Plans":

        await plans_command(update, context)

    elif text == "👤 My Account":

        await myplan(update, context)


# =========================
# RECEIVE LINK
# =========================

async def receive_link(update: Update, context: ContextTypes.DEFAULT_TYPE):

    url = update.message.text.strip()

    download_type = context.user_data.get("download_type")

    if download_type not in ("audio", "video"):

        await update.message.reply_text(
            "⚠️ Please select Audio Download or Video Download first."
        )

        return

    if not valid_url(url):

        await update.message.reply_text(
            "❌ Please send a valid public HTTP or HTTPS link."
        )

        return

    user_id = update.effective_user.id

    save_url(user_id, url)

    # Delete the link request message after receiving a valid link.
    prompt_id = context.user_data.pop(
        "link_prompt_message_id", None
    )

    if prompt_id:

        try:

            await context.bot.delete_message(
                chat_id=update.effective_chat.id,
                message_id=prompt_id,
            )

        except Exception as error:

            print("Prompt delete error:", repr(error))

    # Keep download_type active until Main Menu is pressed.

    if download_type == "audio":

        success = await deliver(
            context,
            update.effective_chat.id,
            url,
            audio=True,
        )

        if success:
            clear_url(user_id)

    elif download_type == "video":

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("360p", callback_data="quality_360"),
            InlineKeyboardButton("480p", callback_data="quality_480"),
            InlineKeyboardButton("720p", callback_data="quality_720"),
        ]])

        await update.message.reply_text(
            "✅ Link received!\n\nChoose your video quality:",
            reply_markup=keyboard,
        )


# =========================
# AUDIO / VIDEO CHOICE
# =========================

async def download_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):

    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    choice = query.data

    url = get_url(user_id)

    if not url:

        await query.message.reply_text(
            "Please send your link again."
        )

        return

    if choice == "audio":

        await query.message.reply_text(
            "⏳ Extracting audio from your video..."
        )

        success = await deliver(
            context,
            query.message.chat_id,
            url,
            audio=True,
        )

        if success:
            clear_url(user_id)

        return

    if choice == "video":

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "360p",
                    callback_data="quality_360",
                ),
                InlineKeyboardButton(
                    "480p",
                    callback_data="quality_480",
                ),
            ],
            [
                InlineKeyboardButton(
                    "720p HD",
                    callback_data="quality_720",
                ),
            ],
        ])

        await query.message.reply_text(
            "🎬 Choose your video quality:\n\n"
            "360p — Smaller file\n"
            "480p — Standard quality\n"
            "720p — HD quality\n\n"
            "📦 Maximum final file size: 45 MB",
            reply_markup=keyboard,
        )


# =========================
# VIDEO QUALITY SELECTION
# =========================

async def quality_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):

    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id

    quality = int(query.data.replace("quality_", ""))

    if quality not in VIDEO_QUALITIES:
        return

    pending = get_pending(user_id)

    if not pending:

        await query.message.reply_text(
            "Your link has expired. Please send it again."
        )

        return

    url, old_quality = pending

    save_quality(user_id, quality)

    free, expiry = get_user(user_id)
    premium = expiry > int(time.time())

    # Payment required after 2 free videos.

    if not premium and free >= 2:

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "⭐ Pay 7 Stars",
                    callback_data="buy_single",
                )
            ],
            [
                InlineKeyboardButton(
                    "💎 Premium Plans",
                    callback_data="show_plans",
                )
            ],
        ])

        await query.message.reply_text(
            f"🎬 Selected quality: {quality}p\n\n"
            "Your 2 lifetime free video downloads are finished.\n\n"
            "Pay 7 Stars for this video or choose a premium plan.",
            reply_markup=keyboard,
        )

        return

    await query.message.reply_text(
        f"⏳ Downloading your {quality}p video..."
    )

    success = await deliver(
        context,
        query.message.chat_id,
        url,
        audio=False,
        quality=quality,
    )

    if success:

        if not premium:

            with connect() as con:

                con.execute(
                    """
                    UPDATE users
                    SET free_videos = free_videos + 1
                    WHERE user_id=?
                    """,
                    (user_id,),
                )

        clear_url(user_id)


# =========================
# BUY ONE VIDEO
# =========================

async def buy_single(update: Update, context: ContextTypes.DEFAULT_TYPE):

    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id

    pending = get_pending(user_id)

    if not pending:

        await query.message.reply_text(
            "Please send your video link again."
        )

        return

    url, quality = pending

    token = uuid.uuid4().hex

    with connect() as con:

        con.execute(
            """
            INSERT INTO purchases(token, user_id, url, quality)
            VALUES(?, ?, ?, ?)
            """,
            (token, user_id, url, quality),
        )

    await query.message.reply_invoice(
        title="One video download",
        description=f"One video download at {quality}p.",
        payload=f"single:{token}",
        provider_token="",
        currency="XTR",
        prices=[
            LabeledPrice(
                "One video",
                SINGLE_VIDEO_PRICE,
            )
        ],
    )


# =========================
# PREMIUM PLANS
# =========================

async def show_plans(update: Update, context: ContextTypes.DEFAULT_TYPE):

    query = update.callback_query
    await query.answer()

    buttons = [
        [
            InlineKeyboardButton(
                f"{days} days — {stars} ⭐",
                callback_data=f"plan_{key}",
            )
        ]
        for key, (days, stars) in PLANS.items()
    ]

    await query.message.reply_text(
        "💎 Choose your premium plan:",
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
        prices=[
            LabeledPrice(
                f"{days}-day Premium",
                stars,
            )
        ],
    )


# =========================
# PAYMENT VERIFICATION
# =========================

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
                str(days) in PLANS
                and q.currency == "XTR"
                and q.total_amount == PLANS[str(days)][1]
            )

        except (ValueError, KeyError):

            valid = False

    await q.answer(
        ok=valid,
        error_message=(
            None if valid
            else "Payment details could not be verified."
        ),
    )


# =========================
# SUCCESSFUL PAYMENT
# =========================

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
                """
                SELECT user_id, url, quality
                FROM purchases
                WHERE token=?
                """,
                (token,),
            ).fetchone()

            if row and row[0] == user_id:

                con.execute(
                    "DELETE FROM purchases WHERE token=?",
                    (token,),
                )

        if (
            not row
            or row[0] != user_id
            or payment.currency != "XTR"
            or payment.total_amount != SINGLE_VIDEO_PRICE
        ):

            await update.message.reply_text(
                "Payment received, but purchase verification failed. "
                "Please contact support."
            )

            return

        await update.message.reply_text(
            "⭐ Payment successful! Preparing your video..."
        )

        await deliver(
            context,
            update.effective_chat.id,
            row[1],
            audio=False,
            quality=row[2],
        )

        clear_url(user_id)
        return

    if payload.startswith("premium:"):

        try:

            days = int(payload.split(":", 1)[1])

            if str(days) not in PLANS:
                raise ValueError()

            if (
                payment.currency != "XTR"
                or payment.total_amount != PLANS[str(days)][1]
            ):

                raise ValueError()

        except ValueError:

            await update.message.reply_text(
                "Payment received, but the plan could not be verified. "
                "Please contact support."
            )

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
                """
                UPDATE users
                SET premium_until=?
                WHERE user_id=?
                """,
                (new_expiry, user_id),
            )

        await update.message.reply_text(
            f"🎉 Premium activated for {days} days!\n\n"
            "You now have unlimited video downloads while active."
        )


# =========================
# ACCOUNT AND HELP
# =========================

async def plans_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    buttons = [
        [
            InlineKeyboardButton(
                f"{days} days — {stars} ⭐",
                callback_data=f"plan_{key}",
            )
        ]
        for key, (days, stars) in PLANS.items()
    ]

    await update.message.reply_text(
        "💎 Choose your premium plan:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def myplan(update: Update, context: ContextTypes.DEFAULT_TYPE):

    free, expiry = get_user(update.effective_user.id)

    if expiry > int(time.time()):

        date = time.strftime(
            "%d-%m-%Y",
            time.localtime(expiry),
        )

        message = (
            "💎 Premium active!\n"
            f"Expiry date: {date}"
        )

    else:

        message = (
            "Your plan: Free\n"
            f"Lifetime free videos used: {free}/2"
        )

    await update.message.reply_text(message)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    await update.message.reply_text(
        "📖 LINK2DOWNLOAD HELP\n\n"
        "/start — Start bot\n"
        "/plans — Premium plans\n"
        "/myplan — Check your account\n"
        "/help — Help\n\n"
        "🎵 Audio downloads are free.\n"
        "🎬 Video downloads support 360p, 480p and 720p.\n"
        "📦 Maximum final file size: 45 MB."
    )


# =========================
# MAIN
# =========================

def main():

    setup_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("plans", plans_command))
    app.add_handler(CommandHandler("myplan", myplan))
    app.add_handler(CommandHandler("help", help_command))

    app.add_handler(
        PreCheckoutQueryHandler(precheckout)
    )

    app.add_handler(
        MessageHandler(
            filters.SUCCESSFUL_PAYMENT,
            successful_payment,
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            download_choice,
            pattern="^(audio|video)$",
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            quality_choice,
            pattern="^quality_(360|480|720)$",
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            buy_single,
            pattern="^buy_single$",
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            show_plans,
            pattern="^show_plans$",
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            plan_payment,
            pattern="^plan_",
        )
    )

    # Main menu handler must come before the general text handler.
    app.add_handler(
        MessageHandler(
            filters.Regex(
                r"^(🎵 Audio Download|🎬 Video Download|💎 Premium Plans|👤 My Account|↩️ Main Menu)$"
            ),
            menu_buttons,
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            receive_link,
        )
    )

    print("Link2Download Bot is running!")

    app.run_polling()


if __name__ == "__main__":
    main()
