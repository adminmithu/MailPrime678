import asyncio
import html
import json
import logging
import random
import re
import sys
from datetime import datetime, timedelta, timezone

# Enable UTF-8 for console output on Windows
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
import httpx
import inspect
from telegram import (
    BotCommand,
    KeyboardButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)

try:
    from telegram import CopyTextButton
    HAS_COPY_TEXT = True
except ImportError:
    class CopyTextButton:
        def __init__(self, text: str = ""):
            self.text = text
    HAS_COPY_TEXT = False

# Ensure cross-version compatibility for python-telegram-bot
if "style" not in inspect.signature(KeyboardButton.__init__).parameters:
    _orig_kb_init = KeyboardButton.__init__
    def _safe_kb_init(self, *args, **kwargs):
        kwargs.pop("style", None)
        return _orig_kb_init(self, *args, **kwargs)
    KeyboardButton.__init__ = _safe_kb_init

if "style" not in inspect.signature(InlineKeyboardButton.__init__).parameters:
    _orig_ikb_init = InlineKeyboardButton.__init__
    def _safe_ikb_init(self, *args, **kwargs):
        kwargs.pop("style", None)
        if not HAS_COPY_TEXT:
            kwargs.pop("copy_text", None)
        return _orig_ikb_init(self, *args, **kwargs)
    InlineKeyboardButton.__init__ = _safe_ikb_init
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ApplicationHandlerStop,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from config import (
    ADMIN_ID,
    BOT_TOKEN,
    DOMAIN,
    MUELLFACH_BASE_URL,
)
from database import (
    claim_message,
    close_pool,
    get_banned_count,
    get_gate_flags,
    get_maintenance,
    set_banned,
    set_maintenance,
    clear_all_saved_emails,
    export_backup_json,
    load_conv_states,
    save_conv_state,
    unclaim_message,
    delete_saved_email,
    get_active_users_to_poll,
    get_all_user_ids,
    get_all_users_stats,
    get_email_by_message_id,
    get_last_seen_id,
    fetchval as db_fetchval,
    execute as db_execute,
    get_live_analytics,
    get_or_create_user,
    get_saved_email_by_id,
    get_saved_emails,
    get_saved_otp,
    get_top_users,
    init_db,
    is_username_taken,
    log_user_message,
    mark_message_seen,
    save_email,
    set_active_email,
    toggle_auto_forward,
)
from muellfach import (
    LAST_API_STATUS,
    detect_service_info,
    extract_otp_code,
    extract_verification_link,
    get_mailbox_messages,
    get_single_mail,
    mark_hot,
    claim_auto_check,
    hot_emails,
    get_notified,
    set_notified,
    get_limit_reason,
    load_api_status,
    budget_summary,
    inbox_wait_seconds,
    is_rate_limited,
    limit_details,
    seconds_until_auto_ok,
    strip_html_tags,
)

# Logging configuration
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("MailFuetch")

BD_TZ = timezone(timedelta(hours=6))  # Asia/Dhaka

# Track bot launch time for uptime calculation
BOT_START_TIME = datetime.now()

def get_uptime_str() -> str:
    delta = datetime.now() - BOT_START_TIME
    days = delta.days
    hours, remainder = divmod(delta.seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if days > 0:
        parts.append(f"{days} দিন")
    if hours > 0:
        parts.append(f"{hours} ঘণ্টা")
    if minutes > 0:
        parts.append(f"{minutes} মিনিট")
    parts.append(f"{seconds} সেকেন্ড")
    return " ".join(parts)

# States for Conversations
WAITING_BROADCAST = 1
WAITING_DIRECT_MSG = 2
WAITING_LOGIN_INPUT = 3
WAITING_BAN_ID = 4
WAITING_UNBAN_ID = 5

# Main Reply Keyboard with Native Button Background Colors
MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [
            KeyboardButton("📧 Create Mail", style="success"),
        ],
        [
            KeyboardButton("🔑 Login Acc", style="primary"),
        ],
        [
            KeyboardButton("📥 Current Inbox", style="primary"),
            KeyboardButton("📁 Saved Mails", style="primary"),
        ],
        [
            KeyboardButton("⚙️ Setting Fuetch", style="primary"),
            KeyboardButton("🗑️ Delete Mailbox", style="danger"),
        ],
    ],
    resize_keyboard=True,
)

# Admin Panel Reply Keyboard
ADMIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [
            KeyboardButton("📊 Live Analytics", style="primary"),
            KeyboardButton("👥 Users List", style="primary"),
        ],
        [
            KeyboardButton("🏆 Top Users", style="success"),
            KeyboardButton("💾 Database Backup", style="primary"),
        ],
        [
            KeyboardButton("📢 Broadcast", style="primary"),
            KeyboardButton("💬 Send to User", style="primary"),
        ],
        [
            KeyboardButton("🚫 Ban User", style="danger"),
            KeyboardButton("✅ Unban User", style="success"),
        ],
        [
            KeyboardButton("🛠 Maintenance", style="primary"),
            KeyboardButton("📈 Müllfach Limit Today", style="primary"),
        ],
        [
            KeyboardButton("🔄 Restart Bot", style="danger"),
            KeyboardButton("🔙 Back to User Menu", style="primary"),
        ],
    ],
    resize_keyboard=True,
)

def get_main_keyboard(user_id: int):
    """Returns main menu with Create Mail at top, Login Acc, Current Inbox, and Admin Panel for Admin"""
    rows = [
        [
            KeyboardButton("📧 Create Mail", style="success"),
        ],
        [
            KeyboardButton("🔑 Login Acc", style="primary"),
        ],
        [
            KeyboardButton("📥 Current Inbox", style="primary"),
            KeyboardButton("📁 Saved Mails", style="primary"),
        ],
        [
            KeyboardButton("⚙️ Setting Fuetch", style="primary"),
            KeyboardButton("🗑️ Delete Mailbox", style="danger"),
        ],
    ]
    if user_id == ADMIN_ID:
        rows.append([KeyboardButton("👑 Admin Panel", style="primary")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)

def safe_button_url(url) -> str | None:
    """Telegram URL buttons: only http/https, no spaces, not absurdly long."""
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    if not re.match(r"^https?://[^\s]+$", url, re.I) or len(url) > 2000:
        return None
    return url


def format_wait(seconds: float) -> str:
    """'প্রায় 3 মিনিট' / 'প্রায় 40 সেকেন্ড'"""
    seconds = max(1, int(seconds))
    if seconds < 60:
        return f"প্রায় {seconds} সেকেন্ড"
    return f"প্রায় {(seconds + 59) // 60} মিনিট"


async def limit_notice(email: str) -> str | None:
    """Short user text when the last check of this inbox was skipped by Müllfach limits."""
    reason = await get_limit_reason(email)
    if reason == "inbox_quota":
        return ("⚠️ <b>আজকের ইনবক্স লিমিট শেষ</b>\n"
                "Müllfach একদিনে সর্বোচ্চ ১০টি আলাদা ইনবক্স চেক করতে দেয়। "
                "এই ইনবক্সটি আপাতত 🌐 ওয়েব লিংকে রিফ্রেশ করে দেখুন।")
    if reason in ("limit", "hour_budget", "day_budget", "inbox_budget"):
        wait = await is_rate_limited()
        if wait <= 0:
            wait = await inbox_wait_seconds(email) if reason == "inbox_budget" else await seconds_until_auto_ok()
        return ("⏳ <b>Müllfach লিমিট পূর্ণ</b>\n"
                f"{format_wait(wait)} পর আবার চেষ্টা করুন। বট নিজে থেকেও আবার চেক করবে।")
    return None


def make_web_url(username: str) -> str:
    return f"{MUELLFACH_BASE_URL}/postfach/{DOMAIN}/{username}"

# ────────────────────────────────────────────────────────────────
# Realistic Username Generator (e.g. sobujdadaroy6575687)
# ────────────────────────────────────────────────────────────────

FIRST_NAMES = [
    "sobuj", "tanvir", "rakib", "shakil", "fahim", "arif", "sohel", "hasan",
    "sabbir", "siam", "mehedi", "shuvo", "nahid", "rabbi", "alvi", "emon",
    "riad", "badhon", "asif", "monir", "sourav", "tuhin", "sumon", "noyon",
    "bappa", "robin", "hridoy", "sagar", "akash", "biplob", "milon", "mithu",
    "joy", "nabil", "ashik", "priya", "ritu", "sadia", "tania", "nusrat"
]

MIDDLE_NAMES = [
    "dada", "babu", "kumar", "chandra", "ahmed", "hossain", "khan", "chowdhury",
    "rahman", "islam", "sheikh", "uddin", "ali"
]

LAST_NAMES = [
    "roy", "das", "mondal", "biswas", "sarkar", "paul", "bhowmik", "datta",
    "sen", "barman", "majumder", "talukder", "debnath", "ghosh", "dhar", "kar",
    "ali", "miah", "haque", "kazi", "khan", "ahmed", "hossain", "islam"
]

async def generate_unique_realistic_username() -> str:
    """Generates realistic human username like 'sobujdadaroy6575687'"""
    for _ in range(50):
        first = random.choice(FIRST_NAMES)
        mid = random.choice(MIDDLE_NAMES) if random.random() < 0.6 else ""
        last = random.choice(LAST_NAMES)
        num_digits = random.randint(4, 7)
        digits = "".join([str(random.randint(0, 9)) for _ in range(num_digits)])
        username = f"{first}{mid}{last}{digits}".lower()
        if not await is_username_taken(username):
            return username
    return f"mailuser{random.randint(1000000, 9999999)}"

# ────────────────────────────────────────────────────────────────
# Command Handlers
# ────────────────────────────────────────────────────────────────

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /start command with a modern, premium greeting and notifies admin of new users"""
    user = update.effective_user
    db_user = await get_or_create_user(user.id, user.first_name, user.username or "")
    
    # 🔔 Send instant Live Alert to Admin if it's a brand new user
    if db_user.get("is_new") and user.id != ADMIN_ID:
        tg_uname = f"@{user.username}" if user.username else "No Username"
        now_str = datetime.now().strftime("%Y-%m-%d %I:%M:%S %p")
        alert_msg = (
            f"🔔 <b>নতুন ইউজার জয়েন করেছে!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>নাম:</b> <b>{html.escape(user.first_name)}</b>\n"
            f"🔗 <b>ইউজারনেম:</b> {tg_uname}\n"
            f"🆔 <b>User ID:</b> <code>{user.id}</code>\n"
            f"⏰ <b>সময়:</b> {now_str}\n"
            f"━━━━━━━━━━━━━━━━━━━━━"
        )
        try:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=alert_msg,
                parse_mode=ParseMode.HTML,
            )
        except Exception as alert_err:
            logger.warning(f"Failed to send new user alert to admin: {alert_err}")
    
    admin_note = (
        "👑 <b>অ্যাডমিন এক্সেস সক্রিয়:</b> ড্যাশবোর্ড পরিচালনা করতে নিচের <b>👑 Admin Panel</b> বাটনে চাপ দিন বা /admin লিখুন।\n━━━━━━━━━━━━━━━━━━━━━\n"
        if user.id == ADMIN_ID
        else ""
    )
    
    welcome_text = (
        f"✨ <b>স্বাগতম {html.escape(user.first_name)}! MailFuetch Pro-তে আপনাকে স্বাগতম।</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🚀 <b>হাই-স্পিড ইনস্ট্যান্ট ডিসপোজেবল ইমেইল প্ল্যাটফর্ম</b>\n"
        f"কোনো রেজিস্ট্রেশন ছাড়াই <b>@muellfach.de</b> টেম্পোরারি ইমেইল তৈরি করুন এবং ওটিপি ও মেসেজ অটোমেটিক গ্রহণ করুন!\n\n"
        f"💎 <b>বটের এক্সক্লুসিভ ফিচারসমূহ:</b>\n"
        f"• ⚡ <b>১-ক্লিক ইনস্ট্যান্ট মেইল:</b> কোনো ঝামেলা ছাড়াই মানুষের মতো বাস্তবধর্মী সুন্দর নামে মেইল তৈরি।\n"
        f"• 🔑 <b>Login Acc:</b> যেকোনো পূর্বের ইউজারনেম বা মেইল দিয়ে লগইন করে ইনবক্স ব্যবহার।\n"
        f"• 📋 <b>ওয়ান-ট্যাপ কপি:</b> ইমেইল এড্রেস ও ওটিপি এক ক্লিকেই সরাসরি ক্লিপবোর্ডে কপি করুন।\n"
        f"• 📸 <b>ইনস্টাগ্রাম ও অন্যান্য অ্যাপ সাপোর্ট:</b> Instagram, Discord, Facebook, Telegram ও যেকোনো সার্ভিসের ওটিপি নিখুঁতভাবে রিসিভ হবে।\n"
        f"• ⚡ <b>অটো-ফরওয়ার্ড:</b> মেইল তৈরি/ওপেন করার পর ১০ মিনিট বট নিজেই ইনবক্স চেক করে, মেসেজ সাধারণত ~১ মিনিটের মধ্যে চ্যাটে চলে আসে।\n"
        f"• 📁 <b>১০ দিনের লাইভ হিস্ট্রি:</b> তৈরি করা যেকোনো মেইল বিগত ১০ দিন পর্যন্ত সংরক্ষণ থাকে এবং ১ ক্লিকে সক্রিয় করা যায়।\n"
        f"• 🔒 <b>১০০% নিরাপদ ও স্প্যামমুক্ত:</b> আপনার আসল ব্যক্তিগত ইমেইলকে সুরক্ষিত রাখুন।\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"{admin_note}"
        f"👇 <b>শুরু করতে নিচের যেকোনো বাটনে ট্যাপ করুন:</b>"
    )
    await update.message.reply_text(
        welcome_text,
        reply_markup=get_main_keyboard(user.id),
        parse_mode=ParseMode.HTML,
    )

# ────────────────────────────────────────────────────────────────
# 📧 1-Click Create Mail Handler
# ────────────────────────────────────────────────────────────────

async def create_mail_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Creates a new temporary email in 1 click with a realistic username"""
    user = update.effective_user
    user_id = user.id
    await get_or_create_user(user_id, user.first_name, user.username or "")
    
    username = await generate_unique_realistic_username()
    email_address = f"{username}@{DOMAIN}"
    web_url = make_web_url(username)

    # Save to database (replaces active email and adds to 10-day history)
    await save_email(user_id, email_address, username)

    # Auto-check this new inbox for the next 10 minutes (official API, inside Müllfach limits)
    await mark_hot(email_address)

    success_msg = (
        f"🎉 <b>আপনার নতুন ইমেইল তৈরি হয়েছে!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📧 <b>Email:</b> <code>{email_address}</code>\n"
        f"<i>(ট্যাপ করলেই কপি হয়ে যাবে)</i>\n\n"
        f"🌐 <b>Web Link:</b> <a href=\"{web_url}\">Müllfach Web Postfach</a>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"⏳ <b>মেয়াদ:</b> এই মেইলটি আগামী <b>১০ দিন</b> আপনার <code>📁 Saved Mails</code> এ থাকবে।\n"
        f"⚡ <b>অটো ইনবক্স:</b> সক্রিয় আছে! আগামী ১০ মিনিট বট নিজেই চেক করবে, ওটিপি বা মেসেজ সাধারণত ~১ মিনিটের মধ্যে এখানে চলে আসবে।"
    )
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Copy Email", copy_text=CopyTextButton(text=email_address), style="success")],
        [InlineKeyboardButton("🌐 ওপেন করুন ওয়েবে", url=web_url)],
        [InlineKeyboardButton("🔄 ইনবক্স চেক করুন", callback_data="check_active_inbox", style="primary")],
        [InlineKeyboardButton("➕ আরেকটি নতুন মেইল", callback_data="quick_create_mail", style="primary")]
    ])

    if update.callback_query:
        await update.callback_query.answer("নতুন মেইল তৈরি হয়েছে!")
        await update.callback_query.message.reply_text(
            success_msg,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    else:
        await update.message.reply_text(
            success_msg,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

# ────────────────────────────────────────────────────────────────
# 🔑 Login Account Handler (Connect via Username or Email)
# ────────────────────────────────────────────────────────────────

async def login_acc_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Prompts user to enter their email username or full email address"""
    user_id = update.effective_user.id
    text = (
        "🔐 <b>আপনার একাউন্টে লগইন করুন:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"আপনার পূর্বে ব্যবহৃত বা যেকোনো <b>@{DOMAIN}</b> মেইলের <b>ইউজারনেম</b> অথবা <b>পুরো ইমেইল এড্রেস</b> লিখে পাঠান:\n\n"
        f"💡 <i>যেমন:</i>\n"
        f"<code>sobujroy6575687</code>\n"
        f"অথবা\n"
        f"<code>sobujroy6575687@{DOMAIN}</code>\n\n"
        f"❌ বাতিল করতে /cancel লিখুন।"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)
    return WAITING_LOGIN_INPUT

async def login_acc_process(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Processes login and connects user to the specified mailbox"""
    user = update.effective_user
    user_id = user.id
    raw_input = update.message.text.strip()

    # Extract username (support both 'name' and 'name@domain')
    if "@" in raw_input:
        username = raw_input.split("@")[0].strip().lower()
    else:
        username = raw_input.strip().lower()

    # Clean username: remove spaces
    username = re.sub(r"\s+", "", username)

    if len(username) < 3 or not re.match(r"^[a-zA-Z0-9_\-]+$", username):
        await update.message.reply_text(
            "❌ <b>অকার্যকর ইউজারনেম!</b>\n\n"
            "অনুগ্রহ করে শুধুমাত্র ইংরেজি অক্ষর (a-z), সংখ্যা (0-9), ড্যাশ বা আন্ডারস্কোর ব্যবহার করুন (কমপক্ষে ৩ অক্ষর)।\n\n"
            "দয়া করে আবার লিখুন অথবা /cancel লিখুন:",
            parse_mode=ParseMode.HTML,
        )
        return WAITING_LOGIN_INPUT

    email_address = f"{username}@{DOMAIN}"
    web_url = make_web_url(username)

    status_msg = await update.message.reply_text(
        f"⏳ <code>{email_address}</code> এর সাথে কানেক্ট করা হচ্ছে...",
        parse_mode=ParseMode.HTML,
    )

    # Save to user's database and set as active email
    await save_email(user_id, email_address, username)
    await mark_hot(email_address)

    # Fetch existing messages
    async with httpx.AsyncClient() as client:
        mails = await get_mailbox_messages(client, email_address)

    inbox_summary = ""
    if mails:
        inbox_summary = f"\n\n📬 <b>ইনবক্সে {len(mails)} টি মেইল রয়েছে!</b>"
        for i, m in enumerate(mails[:3], 1):
            s_subj = html.escape(m.get("subject") or "(No Subject)")
            s_from = html.escape(m.get("sender_name") or m.get("sender_email") or "Unknown")
            inbox_summary += f"\n{i}. <b>{s_subj}</b> — <i>{s_from}</i>"
    else:
        inbox_summary = "\n\n📭 <i>ইনবক্স বর্তমানে খালি। কোনো নতুন মেসেজ আসলে সাথে সাথে নোটিফিকেশন পাবেন।</i>"

    success_text = (
        f"✅ <b>সফলভাবে একাউন্টে লগইন সম্পন্ন হয়েছে!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📧 <b>Active Email:</b> <code>{email_address}</code>\n"
        f"<i>(ট্যাপ করলেই কপি হয়ে যাবে)</i>\n\n"
        f"🌐 <b>Web Link:</b> <a href=\"{web_url}\">Müllfach Postfach</a>\n"
        f"⚡ <b>রিয়েল-টাইম অটো ইনবক্স:</b> সক্রিয় আছে ✅\n"
        f"━━━━━━━━━━━━━━━━━━━━━"
        f"{inbox_summary}"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Copy Email", copy_text=CopyTextButton(text=email_address), style="success")],
        [InlineKeyboardButton("📥 ইনবক্স চেক করুন", callback_data="check_active_inbox", style="primary")],
        [InlineKeyboardButton("🌐 ওয়েবে দেখুন", url=web_url)],
    ])

    await status_msg.edit_text(
        success_text,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    await update.message.reply_text(
        "👇 নিচের মেন্যু থেকে কাজ চালিয়ে যেতে পারেন:",
        reply_markup=get_main_keyboard(user_id),
    )
    return ConversationHandler.END

async def cancel_login_acc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancels login process"""
    user_id = update.effective_user.id
    await update.message.reply_text(
        "❌ লগইন বাতিল করা হয়েছে।",
        reply_markup=get_main_keyboard(user_id),
    )
    return ConversationHandler.END

# ────────────────────────────────────────────────────────────────
# 📁 Saved Mails (10-Day History & Switcher)
# ────────────────────────────────────────────────────────────────

async def saved_mails_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays saved emails from the last 10 days"""
    user_id = update.effective_user.id
    saved = await get_saved_emails(user_id)
    
    if not saved:
        await update.message.reply_text(
            "📭 <b>আপনার কোনো সেভ করা মেইল নেই!</b>\n\n"
            "নতুন একটি মেইল তৈরি করতে নিচের <b>📧 Create Mail</b> বাটনে চাপ দিন।",
            parse_mode=ParseMode.HTML,
            reply_markup=get_main_keyboard(user_id),
        )
        return

    db_user = await get_or_create_user(user_id)
    active = db_user.get("active_email")

    keyboard_buttons = []
    for item in saved:
        is_curr = " (Active ✅)" if item["email"] == active else ""
        button_text = f"✉️ {item['email']}{is_curr}"
        keyboard_buttons.append([
            InlineKeyboardButton(button_text, callback_data=f"switch_mail:{item['id']}", style="primary")
        ])
        
    keyboard_buttons.append([
        InlineKeyboardButton("❌ মেন্যু বন্ধ করুন", callback_data="close_menu", style="danger")
    ])

    reply_markup = InlineKeyboardMarkup(keyboard_buttons)
    await update.message.reply_text(
        "📁 <b>আপনার সেভ করা মেইলসমূহ (বিগত ১০ দিন):</b>\n\n"
        "যেকোনো একটি মেইলে ক্লিক করলে সেটি <b>অ্যাক্টিভ</b> হবে এবং তার লাইভ ইনবক্স দেখতে পাবেন:",
        reply_markup=reply_markup,
        parse_mode=ParseMode.HTML,
    )

async def switch_mail_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Switches active email when user clicks a saved mail button"""
    query = update.callback_query
    await query.answer()
    
    user_id = update.effective_user.id
    email_id = int(query.data.split(":")[1])
    
    email_record = await get_saved_email_by_id(email_id, user_id)
    if not email_record:
        await query.edit_message_text("❌ এই ইমেইলটি খুঁজে পাওয়া যায়নি বা মেয়াদ শেষ হয়ে গেছে।")
        return

    new_active_email = email_record["email"]
    username = email_record["username"]
    await set_active_email(user_id, new_active_email)
    await mark_hot(new_active_email)
    
    web_url = make_web_url(username)
    
    # Fetch inbox for this switched email
    async with httpx.AsyncClient() as client:
        mails = await get_mailbox_messages(client, new_active_email)

    inbox_preview = ""
    if mails:
        inbox_preview = f"\n\n📬 <b>ইনবক্সে {len(mails)} টি মেইল রয়েছে:</b>\n"
        for i, m in enumerate(mails[:3], 1):
            s_name = html.escape(m.get("sender_name") or m.get("sender_email") or "Unknown")
            s_subj = html.escape(m.get("subject") or "(No Subject)")
            inbox_preview += f"{i}. <b>{s_subj}</b> — <i>{s_name}</i>\n"
    else:
        inbox_preview = "\n\n📭 <i>ইনবক্স বর্তমানে খালি। নতুন মেইল আসলে অটোমেটিক নোটিফিকেশন পাবেন।</i>"

    text = (
        f"✅ <b>ইমেইল সফলভাবে পরিবর্তন করা হয়েছে!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📧 <b>Active Email:</b> <code>{new_active_email}</code>\n"
        f"🌐 <b>Web Link:</b> <a href=\"{web_url}\">Müllfach Postfach</a>"
        f"{inbox_preview}"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 রিফ্রেশ ইনবক্স", callback_data="check_active_inbox", style="success")],
        [InlineKeyboardButton("🌐 ওয়েব ভিউ", url=web_url)],
    ])

    await query.edit_message_text(
        text,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )

# ────────────────────────────────────────────────────────────────
# 📥 Current Inbox Handler (Current Email + Live Inbox)
# ────────────────────────────────────────────────────────────────

async def current_inbox_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays active email address and immediately checks/refreshes its inbox"""
    user_id = update.effective_user.id
    db_user = await get_or_create_user(user_id)
    active_email = db_user.get("active_email")

    if not active_email:
        await update.message.reply_text(
            "⚠️ <b>আপনার বর্তমানে কোনো অ্যাক্টিভ মেইল নেই!</b>\n\n"
            "নতুন একটি মেইল তৈরি করতে উপরের <b>📧 Create Mail</b> বাটনে চাপুন।",
            parse_mode=ParseMode.HTML,
            reply_markup=get_main_keyboard(user_id),
        )
        return

    username = active_email.split("@")[0]
    web_url = make_web_url(username)
    auto_status = "চালু আছে ✅" if db_user.get("auto_forward") == 1 else "বন্ধ আছে ❌"

    status_msg = await update.message.reply_text(
        f"🔄 <code>{active_email}</code> এর ইনবক্স চেক করা হচ্ছে...",
        parse_mode=ParseMode.HTML,
    )

    async with httpx.AsyncClient() as client:
        await mark_hot(active_email)
        mails = await get_mailbox_messages(client, active_email)
        if mails:
            await forward_mails_to_users(context.bot, client, active_email, [user_id], mails=mails)
    if not mails:
        note = await limit_notice(active_email)
        if note:
            try:
                await context.bot.send_message(chat_id=user_id, text=note, parse_mode=ParseMode.HTML)
            except Exception:
                pass

    if not mails:
        text = (
            f"📥 <b>আপনার বর্তমান ইনবক্স:</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📧 <b>Active Email:</b> <code>{active_email}</code>\n"
            f"<i>(ট্যাপ করলেই কপি হয়ে যাবে)</i>\n\n"
            f"🌐 <b>Web Link:</b> <a href=\"{web_url}\">Müllfach Postfach</a>\n"
            f"⚡ <b>অটো-ফরওয়ার্ড:</b> {auto_status}\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📭 <i>ইনবক্স বর্তমানে খালি। কোনো ইমেইল বা কোড আসলে স্বয়ংক্রিয়ভাবে আপনাকে নোটিফিকেশন দেওয়া হবে।</i>"
        )
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 Copy Email", copy_text=CopyTextButton(text=active_email), style="success")],
            [InlineKeyboardButton("🔄 আবার চেক করুন", callback_data="check_active_inbox", style="primary")],
            [InlineKeyboardButton("🌐 ওয়েবে দেখুন", url=web_url)],
        ])
        await status_msg.edit_text(
            text,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return

    # Mails found
    text = (
        f"📥 <b>আপনার বর্তমান ইনবক্স ({len(mails)} টি মেইল পাওয়া গেছে):</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📧 <b>Mailbox:</b> <code>{active_email}</code>\n"
        f"🌐 <b>Web Link:</b> <a href=\"{web_url}\">Müllfach Postfach</a>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n\n"
    )

    buttons = [
        [InlineKeyboardButton("📋 Copy Email", copy_text=CopyTextButton(text=active_email), style="success")]
    ]
    for m in mails[:10]:
        mid = m["id"]
        sender = m.get("sender_name") or m.get("sender_email") or "Unknown"
        subject = m.get("subject") or "(No Subject)"
        date_str = m.get("received_at", "")
        item_code = (
            await get_saved_otp(active_email, mid)
            or extract_otp_code(subject)
            or extract_otp_code(m.get("preview", ""))
            or extract_otp_code(f"{sender} {subject}")
        )

        svc_name, svc_icon = detect_service_info(sender, subject, m.get("preview", ""), m.get("sender_email", ""))
        icon = svc_icon if svc_name else ("🔑" if item_code else "📖")

        display_subj = f"{icon} {subject[:18]}"

        row = [InlineKeyboardButton(display_subj, callback_data=f"read_mail:{mid}", style="primary")]
        if item_code:
            row.append(InlineKeyboardButton(f"📋 {item_code}", copy_text=CopyTextButton(text=item_code), style="success"))
        buttons.append(row)

        s_name = html.escape(sender)
        s_subj = html.escape(subject)
        s_date = html.escape(date_str)
        text += f"{icon} <b>{s_subj}</b>\n👤 প্রেরক: <code>{s_name}</code>\n⏰ সময়: {s_date}\n"
        if item_code:
            text += f"🔑 <b>কোড:</b> <code>{html.escape(item_code)}</code>\n"
        text += "\n"

    buttons.append([InlineKeyboardButton("🔄 রিফ্রেশ ইনবক্স", callback_data="check_active_inbox", style="primary")])
    buttons.append([InlineKeyboardButton("🌐 ওয়েবে ফুল দেখুন", url=web_url)])

    await status_msg.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )

async def check_active_inbox_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Callback for quick inbox refresh"""
    query = update.callback_query
    await query.answer("ইনবক্স রিফ্রেশ করা হচ্ছে...")
    user_id = update.effective_user.id
    db_user = await get_or_create_user(user_id)
    active_email = db_user.get("active_email")

    if not active_email:
        await query.edit_message_text("⚠️ আপনার কোনো সক্রিয় মেইল নেই।")
        return

    username = active_email.split("@")[0]
    web_url = make_web_url(username)

    async with httpx.AsyncClient() as client:
        await mark_hot(active_email)
        mails = await get_mailbox_messages(client, active_email)
        if mails:
            await forward_mails_to_users(context.bot, client, active_email, [user_id], mails=mails)
    if not mails:
        note = await limit_notice(active_email)
        if note:
            try:
                await context.bot.send_message(chat_id=user_id, text=note, parse_mode=ParseMode.HTML)
            except Exception:
                pass

    if not mails:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 Copy Email", copy_text=CopyTextButton(text=active_email), style="success")],
            [InlineKeyboardButton("🔄 আবার রিফ্রেশ", callback_data="check_active_inbox", style="primary")],
            [InlineKeyboardButton("🌐 ওয়েবে দেখুন", url=web_url)],
        ])
        try:
            await query.edit_message_text(
                f"📭 <b>ইনবক্স এখনো খালি!</b>\n\n"
                f"📧 <b>মেইল:</b> <code>{active_email}</code>\n"
                f"<i>(ট্যাপ করলেই কপি হয়ে যাবে)</i>\n\n"
                f"🌐 <b>ওয়েব:</b> <a href=\"{web_url}\">Postfach Link</a>\n\n"
                f"অপেক্ষা করুন, নতুন ইমেইল আসলে বট সাথে সাথে আপনাকে পাঠিয়ে দেবে।",
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as e:
            if "Message is not modified" not in str(e):
                logger.warning(f"Error editing empty inbox: {e}")
        return

    text = (
        f"📥 <b>আপনার বর্তমান ইনবক্স ({len(mails)} টি মেইল পাওয়া গেছে):</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📧 <b>Mailbox:</b> <code>{active_email}</code>\n"
        f"🌐 <b>Web Link:</b> <a href=\"{web_url}\">Postfach Link</a>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n\n"
    )

    buttons = [
        [InlineKeyboardButton("📋 Copy Email", copy_text=CopyTextButton(text=active_email), style="success")]
    ]
    for m in mails[:10]:
        mid = m["id"]
        sender = m.get("sender_name") or m.get("sender_email") or "Unknown"
        subject = m.get("subject") or "(No Subject)"
        date_str = m.get("received_at", "")
        item_code = (
            await get_saved_otp(active_email, mid)
            or extract_otp_code(subject)
            or extract_otp_code(m.get("preview", ""))
            or extract_otp_code(f"{sender} {subject}")
        )

        svc_name, svc_icon = detect_service_info(sender, subject, m.get("preview", ""), m.get("sender_email", ""))
        icon = svc_icon if svc_name else ("🔑" if item_code else "📖")

        display_subj = f"{icon} {subject[:18]}"

        row = [InlineKeyboardButton(display_subj, callback_data=f"read_mail:{mid}", style="primary")]
        if item_code:
            row.append(InlineKeyboardButton(f"📋 {item_code}", copy_text=CopyTextButton(text=item_code), style="success"))
        buttons.append(row)

        s_name = html.escape(sender)
        s_subj = html.escape(subject)
        s_date = html.escape(date_str)
        text += f"{icon} <b>{s_subj}</b>\n👤 প্রেরক: <code>{s_name}</code>\n⏰ সময়: {s_date}\n"
        if item_code:
            text += f"🔑 <b>কোড:</b> <code>{html.escape(item_code)}</code>\n"
        text += "\n"

    buttons.append([InlineKeyboardButton("🔄 রিফ্রেশ", callback_data="check_active_inbox", style="primary")])
    buttons.append([InlineKeyboardButton("🌐 ওয়েবে দেখুন", url=web_url)])

    try:
        await query.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as e:
        if "Message is not modified" not in str(e):
            logger.warning(f"Error editing inbox message: {e}")

async def read_mail_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays single mail details when user clicks Read button"""
    query = update.callback_query
    await query.answer()
    
    mail_id = int(query.data.split(":")[1])
    user_id = update.effective_user.id
    db_user = await get_or_create_user(user_id)
    active_email = db_user.get("active_email")
    target_email = await get_email_by_message_id(mail_id) or active_email

    if not target_email:
        await query.answer("কোনো অ্যাক্টিভ মেইল নেই!", show_alert=True)
        return

    async with httpx.AsyncClient() as client:
        mail_data = await get_single_mail(client, target_email, mail_id)

    if not mail_data:
        await query.answer("মেইলের বিস্তারিত লোড করা সম্ভব হয়নি।", show_alert=True)
        return

    subject = mail_data.get("subject") or "(No Subject)"
    sender = mail_data.get("sender_name") or mail_data.get("sender_email") or "Unknown"
    date_str = mail_data.get("received_at", "")
    
    body_html = mail_data.get("body_html", "")
    raw_body = mail_data.get("body_text") or strip_html_tags(body_html)
    otp = (
        await get_saved_otp(target_email, mail_id)
        or extract_otp_code(subject)
        or extract_otp_code(raw_body, html_content=body_html)
        or extract_otp_code(f"{sender} {subject} {raw_body}", html_content=body_html)
    )

    verify_link = extract_verification_link(raw_body, html_content=body_html)
    if not verify_link and mail_data.get("api_links"):
        cand = [u for u in mail_data["api_links"] if re.search(r"verif|confirm|activat|token|magic", u, re.I)]
        verify_link = cand[0] if cand else None

    service_name, service_icon = detect_service_info(sender, subject, raw_body, mail_data.get("sender_email", ""))

    header_title = f"{service_icon} <b>{service_name} ইমেইল বিবরণ:</b>" if service_name else "✉️ <b>ইমেইল বিবরণ:</b>"
    code_label = f"{service_name} OTP" if service_name else "OTP / Code"

    otp_section = ""
    if otp:
        otp_section = f"\n━━━━━━━━━━━━━━━━━━━━━\n🔑 <b>{code_label}:</b> <code>{html.escape(str(otp))}</code>\n"

    # Truncate preview if too long
    body_preview = raw_body[:1000] if raw_body else "(No text content)"

    text = (
        f"{header_title}\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 <b>Subject:</b> <b>{html.escape(subject)}</b>\n"
        f"👤 <b>From:</b> <code>{html.escape(sender)}</code>\n"
        f"⏰ <b>Date:</b> {html.escape(date_str)}"
        f"{otp_section}"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📄 <b>Message Content:</b>\n\n"
        f"{html.escape(body_preview)}\n"
        f"━━━━━━━━━━━━━━━━━━━━━"
    )

    username = target_email.split("@")[0]
    web_url = make_web_url(username)

    keyboard_rows = []
    if otp:
        keyboard_rows.append([
            InlineKeyboardButton("📋 Copy Code", copy_text=CopyTextButton(text=str(otp)), style="success")
        ])
    verify_link = safe_button_url(verify_link)
    if verify_link:
        keyboard_rows.append([
            InlineKeyboardButton("🔗 Open Link", url=verify_link, style="success")
        ])
    keyboard_rows.append([
        InlineKeyboardButton("⬅️ ইনবক্স", callback_data="check_active_inbox", style="primary"),
        InlineKeyboardButton("🌐 ওয়েবে ফুল দেখুন", url=web_url),
    ])

    keyboard = InlineKeyboardMarkup(keyboard_rows)

    try:
        await query.edit_message_text(
            text,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        plain_text = (
            f"✉️ ইমেইল বিবরণ:\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📝 Subject: {subject}\n"
            f"👤 From: {sender}\n"
            f"⏰ Date: {date_str}\n"
        )
        if otp:
            plain_text += f"━━━━━━━━━━━━━━━━━━━━━\n🔑 OTP / Code: {otp}\n"
        plain_text += (
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📄 Message Content:\n\n"
            f"{body_preview}\n"
            f"━━━━━━━━━━━━━━━━━━━━━"
        )
        await query.edit_message_text(
            plain_text,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )

# ────────────────────────────────────────────────────────────────
# 🗑️ Delete Mailbox Handler
# ────────────────────────────────────────────────────────────────

async def delete_mailbox_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles deletion of current active mailbox"""
    user_id = update.effective_user.id
    db_user = await get_or_create_user(user_id)
    active_email = db_user.get("active_email")

    if not active_email:
        await update.message.reply_text(
            "⚠️ আপনার বর্তমানে কোনো অ্যাক্টিভ মেইল নেই!",
            reply_markup=get_main_keyboard(user_id),
        )
        return

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🗑️ হ্যাঁ, ডিলিট করুন", callback_data=f"confirm_delete:{active_email}", style="danger"),
            InlineKeyboardButton("❌ না, বাতিল", callback_data="close_menu", style="primary"),
        ]
    ])

    await update.message.reply_text(
        f"🗑️ <b>আপনি কি সত্যিই বর্তমান মেইলটি মুছে ফেলতে চান?</b>\n\n"
        f"📧 <code>{active_email}</code>\n\n"
        f"ডিলিট করলে এই মেইলের নোটিফিকেশন আর আসবে না।",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )

async def confirm_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    email_to_delete = query.data.split(":", 1)[1]
    
    await delete_saved_email(user_id, email_to_delete)
    await query.edit_message_text(
        f"✅ <b>ইমেইলটি ডিলিট করা হয়েছে:</b> <code>{email_to_delete}</code>\n\n"
        f"নতুন মেইল তৈরি করতে <b>📧 Create Mail</b> বাটনে চাপ দিন।",
        parse_mode=ParseMode.HTML,
    )

# ────────────────────────────────────────────────────────────────
# ⚙️ Setting Fuetch Handler
# ────────────────────────────────────────────────────────────────

async def setting_fuetch_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows settings menu"""
    user_id = update.effective_user.id
    db_user = await get_or_create_user(user_id)
    auto_fwd = db_user.get("auto_forward", 1)
    
    auto_btn_text = "🔔 অটো-ফরওয়ার্ড: চালু ✅" if auto_fwd == 1 else "🔕 অটো-ফরওয়ার্ড: বন্ধ ❌"
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(auto_btn_text, callback_data="toggle_autoforward", style="primary")],
        [InlineKeyboardButton("🧹 ক্লিয়ার ১০-দিনের হিস্ট্রি", callback_data="confirm_clear_history", style="danger")],
        [InlineKeyboardButton("ℹ️ About MailFuetch", callback_data="about_mailfuetch", style="primary")],
        [InlineKeyboardButton("❌ মেন্যু বন্ধ করুন", callback_data="close_menu", style="danger")],
    ])

    await update.message.reply_text(
        "⚙️ <b>MailFuetch Settings:</b>\n\n"
        "নিচে থেকে আপনার পছন্দমতো সেটিংস পরিবর্তন করুন:",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )

async def toggle_autoforward_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id
    new_val = await toggle_auto_forward(user_id)
    await query.answer(f"অটো-ফরওয়ার্ড {'চালু' if new_val == 1 else 'বন্ধ'} করা হয়েছে!")
    
    auto_btn_text = "🔔 অটো-ফরওয়ার্ড: চালু ✅" if new_val == 1 else "🔕 অটো-ফরওয়ার্ড: বন্ধ ❌"
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(auto_btn_text, callback_data="toggle_autoforward", style="primary")],
        [InlineKeyboardButton("🧹 ক্লিয়ার ১০-দিনের হিস্ট্রি", callback_data="confirm_clear_history", style="danger")],
        [InlineKeyboardButton("ℹ️ About MailFuetch", callback_data="about_mailfuetch", style="primary")],
        [InlineKeyboardButton("❌ মেন্যু বন্ধ করুন", callback_data="close_menu", style="danger")],
    ])
    await query.edit_message_reply_markup(reply_markup=keyboard)

async def about_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    about_text = (
        f"🌐 <b>Müllfach.de — অফিশিয়াল ওয়েবসাইট প্ল্যাটফর্ম:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Müllfach.de</b> হলো একটি আধুনিক, দ্রুত এবং অত্যন্ত বিশ্বস্ত ডিসপোজেবল টেম্পোরারি ইমেইল প্ল্যাটফর্ম। "
        f"অনাকাঙ্ক্ষিত স্প্যাম, ফিশিং, ডেটা ট্র্যাকিং ও বিজ্ঞাপন থেকে আপনার ব্যক্তিগত ইমেইলকে সুরক্ষিত রাখতে এটি তৈরি করা হয়েছে।\n\n"
        f"✨ <b>ওয়েবসাইটের মূল সুবিধাসমূহ:</b>\n"
        f"• <b>১০০% ফ্রি ও কোনো পাসওয়ার্ড ছাড়াই:</b> কোনো প্রকার রেজিস্ট্রেশন বা ক্রেডিট কার্ড ছাড়াই তাৎক্ষণিক ইনবক্স অ্যাক্সেস।\n"
        f"• <b>৩০ দিনের দীর্ঘস্থায়ী মেয়াদ:</b> অন্যান্য টেম্পোরারি মেইল সাইট যেখানে ১০-১৫ মিনিটে ইনবক্স মুছে দেয়, সেখানে Müllfach-এ মেইল ৩০ দিন পর্যন্ত সংরক্ষিত থাকে!\n"
        f"• <b>অটো মেইল আনা:</b> Müllfach প্রায় প্রতি মিনিটে নতুন মেইল নিয়ে আসে, বট অফিসিয়াল API দিয়ে তা চ্যাটে পৌঁছে দেয়।\n"
        f"• <b>কাস্টম এড্রেস সাপোর্ট:</b> নিজের পছন্দের নাম বা ইউজারনেম দিয়ে যেকোনো সময় পোস্টফাক তৈরি করার স্বাধীনতা।\n"
        f"• <b>অটো স্প্যাম ও ম্যালওয়্যার প্রোটেকশন:</b> নিরাপদ ব্রাউজিং ও ইনবক্স অভিজ্ঞতা।\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔗 <b>অফিশিয়াল ওয়েবসাইট:</b> <a href=\"{MUELLFACH_BASE_URL}\">{MUELLFACH_BASE_URL}</a>"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🌐 ভিজিট ওয়েবসাইট", url=MUELLFACH_BASE_URL)],
        [InlineKeyboardButton("⬅️ ব্যাক টু সেটিংস", callback_data="back_to_settings")],
    ])
    await query.edit_message_text(about_text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

async def clear_history_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⚠️ হ্যাঁ, সব মুছুন", callback_data="do_clear_history", style="danger"),
            InlineKeyboardButton("❌ বাতিল", callback_data="back_to_settings", style="primary"),
        ]
    ])
    await query.edit_message_text(
        "⚠️ <b>সতর্কতা:</b> আপনি কি সত্যিই আপনার সেভ করা সব মেইলের হিস্ট্রি মুছে ফেলতে চান?",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )

async def do_clear_history_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    await clear_all_saved_emails(user_id)
    await query.edit_message_text("✅ আপনার সমস্ত সেভ করা মেইল হিস্ট্রি ক্লিয়ার করা হয়েছে!")

async def back_to_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    db_user = await get_or_create_user(user_id)
    auto_fwd = db_user.get("auto_forward", 1)
    auto_btn_text = "🔔 অটো-ফরওয়ার্ড: চালু ✅" if auto_fwd == 1 else "🔕 অটো-ফরওয়ার্ড: বন্ধ ❌"
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(auto_btn_text, callback_data="toggle_autoforward", style="primary")],
        [InlineKeyboardButton("🧹 ক্লিয়ার ১০-দিনের হিস্ট্রি", callback_data="confirm_clear_history", style="danger")],
        [InlineKeyboardButton("ℹ️ About MailFuetch", callback_data="about_mailfuetch", style="primary")],
        [InlineKeyboardButton("❌ মেন্যু বন্ধ করুন", callback_data="close_menu", style="danger")],
    ])
    await query.edit_message_text(
        "⚙️ <b>MailFuetch Settings:</b>\n\nনিচে থেকে আপনার পছন্দমতো সেটিংস পরিবর্তন করুন:",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )

async def close_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.delete_message()

# ────────────────────────────────────────────────────────────────
# 👑 Admin Panel Handlers (Authorized for ADMIN_ID: 8929349073)
# ────────────────────────────────────────────────────────────────

async def admin_panel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Opens Admin Panel for Authorized Admin with Live Analytics Summary"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        await update.message.reply_text("⛔ আপনি এই প্যানেলটি ব্যবহার করার জন্য অনুমোদিত নন।")
        return

    analytics = await get_live_analytics()
    uptime_text = get_uptime_str()

    admin_text = (
        f"👑 <b>MailFuetch Admin Panel:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"স্বাগতম <b>{html.escape(user.first_name)}</b>! আপনার অ্যাডমিন ড্যাশবোর্ড সক্রিয় আছে।\n\n"
        f"📊 <b>লাইভ সিস্টেম অ্যানালিটিক্স:</b>\n"
        f"• 👥 মোট ইউজার সংখ্যা: <b>{analytics['total_users']}</b> জন\n"
        f"• 🌟 আজকের সক্রিয় ইউজার: <b>{analytics['active_today']}</b> জন\n"
        f"• ✉️ মোট তৈরি হওয়া মেইল: <b>{analytics['total_mails']}</b> টি\n"
        f"• 🔑 আজকের রিসিভ হওয়া OTP কোড: <b>{analytics['today_otps']}</b> টি\n"
        f"• 📬 আজকের মোট রিসিভ মেসেজ: <b>{analytics['today_messages']}</b> টি\n"
        f"• ⚡ বর্তমানে অটো-লিসেনার সক্রিয়: <b>{analytics['listening_now']}</b> টি মেইলে\n"
        f"• ⏳ একটানা লাইভ চলছে (Uptime): <b>{uptime_text}</b>\n"
        f"• 🛠 মেইনটেন্যান্স মোড: <b>{'চালু 🔴' if await get_maintenance() else 'বন্ধ 🟢'}</b> · 🚫 ব্লক ইউজার: <b>{await get_banned_count()}</b> জন\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"নিচের বাটনগুলো দিয়ে যেকোনো সেকশনে প্রবেশ করুন 👇"
    )
    await update.message.reply_text(
        admin_text,
        reply_markup=ADMIN_KEYBOARD,
        parse_mode=ParseMode.HTML,
    )

async def admin_live_analytics_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Refreshes and displays live system analytics"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        return

    analytics = await get_live_analytics()
    uptime_text = get_uptime_str()
    await load_api_status()
    limit_text = await budget_summary()

    text = (
        f"📊 <b>MailFuetch লাইভ সিস্টেম অ্যানালিটিক্স:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>মোট ইউজার:</b> <b>{analytics['total_users']}</b> জন\n"
        f"🌟 <b>আজকের সক্রিয় ইউজার:</b> <b>{analytics['active_today']}</b> জন\n"
        f"✉️ <b>মোট তৈরি হওয়া ইমেইল:</b> <b>{analytics['total_mails']}</b> টি\n"
        f"🔑 <b>আজকের মোট OTP কোড:</b> <b>{analytics['today_otps']}</b> টি\n"
        f"📬 <b>আজকের মোট মেসেজ:</b> <b>{analytics['today_messages']}</b> টি\n"
        f"⚡ <b>বর্তমানে রিয়েল-টাইম লিসেনিং:</b> <b>{analytics['listening_now']}</b> টি মেইলে\n"
        f"⏳ <b>একটানা লাইভ চলছে (Uptime):</b> <b>{uptime_text}</b>\n"
        f"🌐 <b>API Sync:</b> <code>{html.escape(LAST_API_STATUS.get('sync', 'N/A'))}</code>\n"
        f"📥 <b>API List:</b> <code>{html.escape(LAST_API_STATUS.get('list', 'N/A'))}</code>\n"
        f"📊 <b>Müllfach Limit:</b> <code>{html.escape(limit_text)}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━━"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=ADMIN_KEYBOARD)

async def admin_backup_db_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends a JSON export of all database tables to the Admin (Vercel: Postgres, no .db file)"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        return

    status_msg = await update.message.reply_text("⏳ ডাটাবেজ ব্যাকআপ তৈরি হচ্ছে...")
    try:
        payload, counts = await export_backup_json()
        file_size_kb = len(payload) / 1024
        size_str = f"{file_size_kb:.1f} KB" if file_size_kb < 1024 else f"{(file_size_kb/1024):.2f} MB"
        timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        backup_filename = f"mailfuetch_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        caption = (
            f"💾 <b>MailFuetch Database Backup</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📅 তারিখ ও সময়: <code>{timestamp_str}</code>\n"
            f"📦 ফাইল সাইজ: <b>{size_str}</b>\n"
            f"👥 ইউজার: <b>{counts.get('users', 0)}</b> · ✉️ সেভ মেইল: <b>{counts.get('saved_emails', 0)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>এই ফাইলটিতে সমস্ত ইউজার ও সেভ করা মেইলের রেকর্ড সংরক্ষিত আছে।</i>"
        )
        await context.bot.send_document(
            chat_id=user.id,
            document=payload,
            filename=backup_filename,
            caption=caption,
            parse_mode=ParseMode.HTML,
        )
        await status_msg.delete()
    except Exception as e:
        await status_msg.edit_text(f"❌ ব্যাকআপ ফাইল পাঠাতে সমস্যা হয়েছে: {e}")

async def admin_back_to_user_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Switches back to user main menu"""
    user = update.effective_user
    await update.message.reply_text(
        "🔙 <b>ইউজার মেন্যুতে ফিরে যাওয়া হয়েছে।</b>",
        reply_markup=get_main_keyboard(user.id),
        parse_mode=ParseMode.HTML,
    )

async def admin_users_list_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays user list with total emails and daily codes/messages"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        return

    status_msg = await update.message.reply_text("⏳ ইউজার ডেটা প্রস্তুত করা হচ্ছে...")
    users = await get_all_users_stats()
    
    if not users:
        await status_msg.edit_text("📭 ডাটাবেজে এখনো কোনো ইউজার নেই।")
        return

    header = f"👥 <b>সকল ইউজারের তালিকা (মোট: {len(users)} জন):</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
    
    chunks = []
    current_chunk = header
    
    for idx, u in enumerate(users, 1):
        uname = f"@{u['username']}" if u['username'] else "No Username"
        fname = html.escape(u['first_name'])
        entry = (
            f"<b>{idx}. {fname}</b> ({uname})\n"
            f"   🆔 ID: <code>{u['user_id']}</code>\n"
            f"   ✉️ মোট মেইল তৈরি: <b>{u['total_mails']}</b> টি\n"
            f"   🔑 আজকের কোড: <b>{u['daily_codes']}</b> টি | আজকের মেসেজ: <b>{u['daily_messages']}</b> টি\n"
            f"   📦 সর্বমোট মেসেজ: <b>{u['total_messages']}</b> টি\n"
            f"   📧 সক্রিয় মেইল: <code>{html.escape(u['active_email'])}</code>\n"
            f"   ─────────────────────\n"
        )
        if len(current_chunk) + len(entry) > 3800:
            chunks.append(current_chunk)
            current_chunk = entry
        else:
            current_chunk += entry

    if current_chunk:
        chunks.append(current_chunk)

    await status_msg.delete()
    for chunk in chunks:
        await update.message.reply_text(chunk, parse_mode=ParseMode.HTML, reply_markup=ADMIN_KEYBOARD)

async def admin_top_users_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays top 10 users ranked by mail creation and messages received"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        return

    top_users = await get_top_users(10)
    if not top_users:
        await update.message.reply_text("📭 ডাটাবেজে কোনো ইউজার অ্যাক্টিভিটি পাওয়া যায়নি।", reply_markup=ADMIN_KEYBOARD)
        return

    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
    
    text = "🏆 <b>টপ ১০ ইউজার র‍্যাংকিং:</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"
    for idx, u in enumerate(top_users):
        medal = medals[idx] if idx < len(medals) else f"#{idx+1}"
        uname = f"@{u['username']}" if u['username'] else "No Username"
        fname = html.escape(u['first_name'])
        text += (
            f"{medal} <b>{fname}</b> ({uname})\n"
            f"   🆔 ID: <code>{u['user_id']}</code>\n"
            f"   ✉️ তৈরি করা মেইল: <b>{u['total_mails']}</b> টি\n"
            f"   📬 মোট প্রাপ্ত মেসেজ: <b>{u['total_messages']}</b> টি (🔑 কোড: <b>{u['total_codes']}</b> টি)\n\n"
        )
    text += "━━━━━━━━━━━━━━━━━━━━━"
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=ADMIN_KEYBOARD)

async def admin_broadcast_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Prompts admin to enter broadcast message"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        return ConversationHandler.END

    await update.message.reply_text(
        "📢 <b>সকল ইউজারের কাছে ব্রডকাস্ট মেসেজ পাঠান:</b>\n\n"
        "যে মেসেজটি পাঠাতে চান তা নিচে লিখে রিপ্লাই দিন:\n\n"
        "<i>(বাতিল করতে চাইলে /cancel লিখুন)</i>",
        parse_mode=ParseMode.HTML,
    )
    return WAITING_BROADCAST

async def admin_broadcast_process(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends the broadcast message to all users"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        return ConversationHandler.END

    broadcast_text = update.message.text
    user_ids = await get_all_user_ids()

    if not user_ids:
        await update.message.reply_text("📭 কোনো ইউজার পাওয়া যায়নি।", reply_markup=ADMIN_KEYBOARD)
        return ConversationHandler.END

    status_msg = await update.message.reply_text(f"🚀 ব্রডকাস্ট শুরু হচ্ছে... মোট ইউজার: {len(user_ids)} জন")

    success = 0
    failed = 0

    formatted_msg = (
        f"📢 <b>অফিশিয়াল নোটিফিকেশন:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{html.escape(broadcast_text)}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <i>MailFuetch Bot Team</i>"
    )

    for uid in user_ids:
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=formatted_msg,
                parse_mode=ParseMode.HTML,
            )
            success += 1
            await asyncio.sleep(0.04)
        except Exception:
            failed += 1

    await status_msg.edit_text(
        f"✅ <b>ব্রডকাস্ট সম্পন্ন হয়েছে!</b>\n\n"
        f"• মোট ইউজার: {len(user_ids)} জন\n"
        f"• সফলভাবে পৌঁছেছে: <b>{success}</b> জন\n"
        f"• ব্যর্থ/ব্লক করেছে: <b>{failed}</b> জন",
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END

async def admin_direct_msg_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Prompts admin to send direct message to a specific user"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        return ConversationHandler.END

    await update.message.reply_text(
        "💬 <b>নির্দিষ্ট ইউজারকে মেসেজ পাঠান:</b>\n\n"
        "নিচের ফরম্যাটে ইউজার আইডি এবং মেসেজটি লিখুন:\n"
        "<code>USER_ID: আপনার মেসেজ</code>\n\n"
        "💡 <i>যেমন:</i>\n"
        "<code>8929349073: আপনার সমস্যা সমাধান করা হয়েছে।</code>\n\n"
        "❌ বাতিল করতে /cancel লিখুন।",
        parse_mode=ParseMode.HTML,
    )
    return WAITING_DIRECT_MSG

async def admin_direct_msg_process(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends direct message to specified user"""
    user = update.effective_user
    if user.id != ADMIN_ID:
        return ConversationHandler.END

    raw_text = update.message.text.strip()
    if ":" not in raw_text:
        await update.message.reply_text(
            "❌ <b>ভুল ফরম্যাট!</b>\n\n"
            "অনুগ্রহ করে <code>USER_ID: মেসেজ</code> এভাবে লিখুন (মাঝখানে কোলন : দিতে হবে)।\n\n"
            "আবার চেষ্টা করুন অথবা /cancel লিখুন:",
            parse_mode=ParseMode.HTML,
        )
        return WAITING_DIRECT_MSG

    parts = raw_text.split(":", 1)
    target_id_str = parts[0].strip()
    msg_content = parts[1].strip()

    if not target_id_str.isdigit():
        await update.message.reply_text(
            "❌ ইউজার আইডিটি শুধুমাত্র সংখ্যা হতে হবে! আবার লিখুন:",
            parse_mode=ParseMode.HTML,
        )
        return WAITING_DIRECT_MSG

    target_uid = int(target_id_str)
    
    send_text = (
        f"💬 <b>অ্যাডমিন থেকে বার্তা:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{html.escape(msg_content)}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>প্রয়োজনে মেসেজের উত্তর দিতে পারেন।</i>"
    )

    try:
        await context.bot.send_message(
            chat_id=target_uid,
            text=send_text,
            parse_mode=ParseMode.HTML,
        )
        await update.message.reply_text(
            f"✅ <b>মেসেজ সফলভাবে পৌঁছেছে!</b>\n\n"
            f"👤 ইউজার আইডি: <code>{target_uid}</code>\n"
            f"📝 মেসেজ: {html.escape(msg_content)}",
            parse_mode=ParseMode.HTML,
            reply_markup=ADMIN_KEYBOARD,
        )
        return ConversationHandler.END
    except Exception as e:
        await update.message.reply_text(
            f"❌ <b>মেসেজ পাঠানো সম্ভব হয়নি!</b>\n\n"
            f"কারণ: <code>{html.escape(str(e))}</code>\n\n"
            f"<i>(হয়তো ইউজার বটটি কখনো স্টার্ট করেনি বা বট ব্লক করে রেখেছে)</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=ADMIN_KEYBOARD,
        )
        return ConversationHandler.END

async def cancel_admin_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancels ongoing broadcast or direct message action"""
    await update.message.reply_text("❌ অপারেশন বাতিল করা হয়েছে।", reply_markup=ADMIN_KEYBOARD)
    return ConversationHandler.END

async def admin_restart_bot_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Vercel version: there is no long-running process to restart."""
    user = update.effective_user
    if user.id != ADMIN_ID:
        await update.message.reply_text("⛔ আপনি এই অ্যাকশনটি চালানোর জন্য অনুমোদিত নন।")
        return

    await update.message.reply_text(
        "✅ <b>রিস্টার্টের দরকার নেই!</b>\n\n"
        "বট এখন Vercel-এ চলছে। প্রতিটি মেসেজে Vercel নিজে থেকেই নতুন করে বট চালু করে, "
        "তাই বট কখনো আটকে থাকে না। নতুন কোড দিতে চাইলে GitHub-এ ফাইল আপলোড করুন, "
        "Vercel অটোমেটিক নতুন ভার্সন চালু করবে।",
        parse_mode=ParseMode.HTML,
        reply_markup=ADMIN_KEYBOARD,
    )

# ────────────────────────────────────────────────────────────────
# 🚀 Background auto-checker (official Müllfach API, inside its limits)
# ────────────────────────────────────────────────────────────────

async def forward_mails_to_users(
    bot,
    client: httpx.AsyncClient,
    email: str,
    uids: list[int],
    mails: list[dict] | None = None,
    manual: bool = True,
) -> int:
    """Fetches unseen mails for an email address and forwards them immediately to target users."""
    if mails is None:
        last_id = await get_last_seen_id(email)
        mails = await get_mailbox_messages(client, email, since=last_id, manual=manual)
    if not mails:
        return 0

    forwarded_count = 0
    for mail_item in reversed(mails):
        mid = mail_item.get("id")
        if not mid:
            continue

        # Atomic claim: if a parallel invocation already took this mail, skip it
        if not await claim_message(email, mid):
            continue

        # The list preview usually already contains the code -> send at once and save
        # an API request. Only open the full mail when the preview has no code.
        preview_otp = (
            extract_otp_code(mail_item.get("subject") or "")
            or extract_otp_code(mail_item.get("preview") or "")
        )
        full_mail = None
        if not preview_otp:
            try:
                full_mail = await get_single_mail(client, email, mid, manual=manual)
            except Exception:
                full_mail = None

        if full_mail:
            subject = full_mail.get("subject") or "(No Subject)"
            sender = (
                full_mail.get("sender_name")
                or full_mail.get("sender_email")
                or "Unknown"
            )
            date_str = full_mail.get("received_at", "")
            body_raw = full_mail.get("body_text") or strip_html_tags(
                full_mail.get("body_html", "")
            )
            body_html = full_mail.get("body_html", "")
        else:
            subject = mail_item.get("subject") or "(No Subject)"
            sender = (
                mail_item.get("sender_name")
                or mail_item.get("sender_email")
                or "Unknown"
            )
            date_str = mail_item.get("received_at", "")
            body_raw = mail_item.get("preview", "")
            body_html = ""

        otp = (
            preview_otp
            or (full_mail or {}).get("api_code")
            or extract_otp_code(subject)
            or extract_otp_code(body_raw, html_content=body_html)
            or extract_otp_code(mail_item.get("preview", ""))
            or extract_otp_code(f"{sender} {subject} {body_raw}", html_content=body_html)
        )
        verify_link = extract_verification_link(body_raw, html_content=body_html)
        if not verify_link and full_mail and full_mail.get("api_links"):
            cand = [u for u in full_mail["api_links"] if re.search(r"verif|confirm|activat|token|magic", u, re.I)]
            verify_link = cand[0] if cand else None
        verify_link = safe_button_url(verify_link)
        service_name, service_icon = detect_service_info(sender, subject, body_raw, mail_item.get("sender_email", ""))

        if service_name and otp:
            title_header = f"{service_icon} <b>{service_name} ভেরিফিকেশন কোড এসেছে!</b>"
            code_title = f"{service_name} OTP"
        elif otp:
            title_header = "🔑 <b>ভেরিফিকেশন কোড (OTP) এসেছে!</b>"
            code_title = "OTP / Code"
        elif service_name:
            title_header = f"{service_icon} <b>{service_name} থেকে নতুন মেইল এসেছে!</b>"
            code_title = "Code"
        else:
            title_header = "📬 <b>নতুন ইমেইল এসেছে!</b>"
            code_title = "OTP / Code"

        otp_section = ""
        if otp:
            otp_section = (
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"🔑 <b>{code_title}:</b> <code>{html.escape(str(otp))}</code>\n"
                f"<i>(নিচের বাটনে ট্যাপ করলেই কোড কপি হবে)</i>\n"
            )
        elif verify_link:
            otp_section = (
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"🔗 <b>Verification Link:</b> নিচের <b>🔗 Open Link</b> বাটনে চাপুন\n"
            )

        body_snippet = (
            body_raw[:600] if body_raw else ("(No content)" if full_mail else "(Loading preview... click Read Details)")
        )

        username = email.split("@")[0]
        web_url = make_web_url(username)

        msg_text = (
            f"{title_header}\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📧 <b>To:</b> <code>{html.escape(str(email))}</code>\n"
            f"👤 <b>From:</b> <code>{html.escape(str(sender))}</code>\n"
            f"📝 <b>Subject:</b> <b>{html.escape(str(subject))}</b>\n"
            f"⏰ <b>Time:</b> {html.escape(str(date_str))}\n"
            f"{otp_section}"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📄 <b>Message Preview:</b>\n\n"
            f"{html.escape(str(body_snippet))}\n"
            f"━━━━━━━━━━━━━━━━━━━━━"
        )

        keyboard_rows = []
        if otp:
            keyboard_rows.append([
                InlineKeyboardButton(
                    "📋 Copy Code",
                    copy_text=CopyTextButton(text=str(otp)),
                    style="success",
                )
            ])
        if verify_link:
            keyboard_rows.append([
                InlineKeyboardButton(
                    "🔗 Open Link",
                    url=verify_link,
                    style="success",
                )
            ])
        keyboard_rows.append([
            InlineKeyboardButton(
                "📖 বিস্তারিত",
                callback_data=f"read_mail:{mid}",
                style="primary",
            ),
            InlineKeyboardButton("🌐 ওয়েবে দেখুন", url=web_url),
        ])
        keyboard = InlineKeyboardMarkup(keyboard_rows)

        sent_any = False
        for uid in uids:
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=msg_text,
                    reply_markup=keyboard,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                sent_any = True
            except Exception as send_err:
                logger.warning(f"HTML send failed for user {uid}: {send_err}. Falling back to plain text...")
                try:
                    plain_msg = (
                        f"📬 নতুন ইমেইল এসেছে!\n"
                        f"━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📧 To: {email}\n"
                        f"👤 From: {sender}\n"
                        f"📝 Subject: {subject}\n"
                        f"⏰ Time: {date_str}\n"
                    )
                    if otp:
                        plain_msg += f"━━━━━━━━━━━━━━━━━━━━━\n🔑 OTP / Code: {otp}\n"
                    plain_msg += (
                        f"━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📄 Message Preview:\n\n"
                        f"{body_snippet}\n"
                        f"━━━━━━━━━━━━━━━━━━━━━"
                    )
                    await bot.send_message(
                        chat_id=uid,
                        text=plain_msg,
                        reply_markup=keyboard,
                        disable_web_page_preview=True,
                    )
                    sent_any = True
                except Exception as plain_err:
                    logger.error(f"Error sending plain text mail to user {uid}: {plain_err}")

        if not sent_any:
            await unclaim_message(email, mid)   # let a later check try again
        if sent_any:
            forwarded_count += 1
            await mark_message_seen(email, mid, otp=otp)
            for uid in uids:
                await log_user_message(uid, email, mid, has_otp=(1 if otp else 0))

    return forwarded_count

# ────────────────────────────────────────────────────────────────
# 🚫 Ban / ✅ Unban · 🛠 Maintenance · 📈 Müllfach Limit Today (admin)
# ────────────────────────────────────────────────────────────────

BANNED_TEXT = "⛔ আপনাকে এই বট ব্যবহার করা থেকে ব্লক করা হয়েছে।"
MAINTENANCE_TEXT = (
    "🛠 <b>বট এখন মেইনটেন্যান্সে আছে।</b>\n"
    "অনুগ্রহ করে কিছুক্ষণ পর আবার চেষ্টা করুন। ধন্যবাদ! ❤️"
)


async def gatekeeper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Group -2: blocked users and maintenance mode. Admin is never blocked."""
    user = update.effective_user
    if not user or user.id == ADMIN_ID:
        return
    try:
        banned, maintenance = await get_gate_flags(user.id)
    except Exception:
        return
    if not banned and not maintenance:
        return
    text = BANNED_TEXT if banned else MAINTENANCE_TEXT
    try:
        if update.callback_query:
            await update.callback_query.answer(
                re.sub(r"<[^>]+>", "", text)[:190], show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)
    except Exception:
        pass
    raise ApplicationHandlerStop


async def admin_ban_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END
    await update.message.reply_text(
        "🚫 <b>ইউজার ব্লক করুন:</b>\n\n"
        "যে ইউজারকে ব্লক করতে চান তার <b>User ID</b> (শুধু সংখ্যা) লিখে পাঠান।\n"
        "💡 User ID পাবেন <b>👥 Users List</b> থেকে।\n\n"
        "<i>(বাতিল করতে /cancel লিখুন)</i>",
        parse_mode=ParseMode.HTML,
    )
    return WAITING_BAN_ID


async def admin_unban_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END
    await update.message.reply_text(
        "✅ <b>ইউজার আনব্লক করুন:</b>\n\n"
        "যে ইউজারকে আনব্লক করতে চান তার <b>User ID</b> (শুধু সংখ্যা) লিখে পাঠান।\n\n"
        "<i>(বাতিল করতে /cancel লিখুন)</i>",
        parse_mode=ParseMode.HTML,
    )
    return WAITING_UNBAN_ID


async def _ban_process(update: Update, context: ContextTypes.DEFAULT_TYPE, ban: bool):
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END
    raw = (update.message.text or "").strip()
    if not raw.isdigit():
        await update.message.reply_text(
            "❌ User ID শুধুমাত্র সংখ্যা হতে হবে! আবার লিখুন অথবা /cancel লিখুন:")
        return WAITING_BAN_ID if ban else WAITING_UNBAN_ID
    target = int(raw)
    if ban and target == ADMIN_ID:
        await update.message.reply_text("❌ নিজেকে ব্লক করা যাবে না।", reply_markup=ADMIN_KEYBOARD)
        return ConversationHandler.END
    existed = await set_banned(target, ban)
    note = "" if existed else "\n<i>(এই আইডি এখনো বট স্টার্ট করেনি, তবে আগেই সেভ করা হলো)</i>"
    if ban:
        txt = f"🚫 <b>ইউজার ব্লক করা হয়েছে!</b>\n🆔 <code>{target}</code>\nসে এখন বট ব্যবহার করতে পারবে না, অটো-ফরওয়ার্ড ও ব্রডকাস্টও পাবে না।{note}"
    else:
        txt = f"✅ <b>ইউজার আনব্লক করা হয়েছে!</b>\n🆔 <code>{target}</code>\nসে আবার স্বাভাবিকভাবে বট ব্যবহার করতে পারবে।{note}"
    await update.message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=ADMIN_KEYBOARD)
    return ConversationHandler.END


async def admin_ban_process(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await _ban_process(update, context, True)


async def admin_unban_process(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await _ban_process(update, context, False)


async def admin_maintenance_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    new_state = not await get_maintenance()
    await set_maintenance(new_state)
    if new_state:
        txt = ("🛠 <b>মেইনটেন্যান্স মোড চালু 🔴</b>\n\n"
               "সাধারণ ইউজাররা এখন 'বট মেইনটেন্যান্সে আছে' মেসেজ পাবে। আপনি (অ্যাডমিন) সব কিছু ব্যবহার করতে পারবেন।\n"
               "বন্ধ করতে আবার <b>🛠 Maintenance</b> চাপুন।")
    else:
        txt = ("✅ <b>মেইনটেন্যান্স মোড বন্ধ 🟢</b>\n\n"
               "সব ইউজার আবার স্বাভাবিকভাবে বট ব্যবহার করতে পারবে।")
    await update.message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=ADMIN_KEYBOARD)


async def admin_limit_today_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    d = await limit_details()
    if d["paused"] and d["pause_until"]:
        until = datetime.fromtimestamp(d["pause_until"], tz=timezone.utc).astimezone(BD_TZ)
        pause_txt = f"🔴 হ্যাঁ — {until.strftime('%I:%M:%S %p')} (BD সময়) পর্যন্ত ({format_wait(d['wait_seconds'])})"
    elif d["wait_seconds"] > 0:
        pause_txt = f"🟠 লিমিট পূর্ণ — {format_wait(d['wait_seconds'])} পর আবার চালু"
    else:
        pause_txt = "🟢 না, স্বাভাবিক চলছে"
    txt = (
        "📈 <b>Müllfach Limit Today</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        f"⏱ <b>এই ঘণ্টায়:</b> ব্যবহার <b>{d['hour_used']}</b> / 60 · বাকি <b>{d['hour_left']}</b>\n"
        f"📅 <b>গত ২৪ ঘণ্টায়:</b> ব্যবহার <b>{d['day_used']}</b> / 300 · বাকি <b>{d['day_left']}</b>\n"
        f"📬 <b>আলাদা ইনবক্স (২৪ ঘণ্টা):</b> ব্যবহার <b>{d['inboxes_used']}</b> / 10 · বাকি <b>{d['inboxes_left']}</b>\n"
        f"⏸ <b>429 বিরতি:</b> {pause_txt}\n"
        f"⚡ <b>এখন অপেক্ষমাণ ইনবক্স (অটো-চেক):</b> <b>{d['hot']}</b> টি\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<i>বাটন চাপার জন্য ৮টি রিকোয়েস্ট সবসময় রিজার্ভ রাখা হয়।</i>"
    )
    await update.message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=ADMIN_KEYBOARD)


async def _notify_limit_once(bot, email: str, uids: list[int], reason: str):
    """Tells waiting users once (per pause) that Müllfach's limit is reached."""
    key = f"{email}:{reason}"
    if await get_notified(email) == key:
        return
    await set_notified(email, key)
    wait_txt = format_wait(await seconds_until_auto_ok())
    if reason == "inbox_quota":
        txt = ("⚠️ <b>আজকের ইনবক্স লিমিট শেষ</b>\n"
               "Müllfach একদিনে সর্বোচ্চ ১০টি আলাদা ইনবক্স চেক করতে দেয়। "
               f"<code>{html.escape(email)}</code> এর জন্য ওয়েব লিংকে রিফ্রেশ করে দেখুন।")
    else:
        txt = ("⏳ <b>Müllfach লিমিট পূর্ণ</b>\n"
               f"{wait_txt} পর বট আবার নিজে থেকেই <code>{html.escape(email)}</code> চেক করবে। "
               "ততক্ষণ জরুরি হলে ওয়েব লিংকে রিফ্রেশ করে দেখুন।")
    for uid in uids:
        try:
            await bot.send_message(chat_id=uid, text=txt, parse_mode=ParseMode.HTML)
        except Exception:
            pass


async def auto_check_round(bot, client: httpx.AsyncClient) -> dict:
    """One pass over inboxes a user is waiting on (created/opened in the last 10 min,
    auto-forward on). Each inbox is checked at most once per ~30s across ALL instances."""
    stats = {"hot": 0, "checked": 0, "forwarded": 0, "paused": 0}
    hot = set(await hot_emails())
    if not hot:
        return stats
    email_to_users: dict[str, list[int]] = {}
    for uid, email in await get_active_users_to_poll():
        if email and email.lower() in hot:
            email_to_users.setdefault(email.lower(), []).append(uid)
    stats["hot"] = len(email_to_users)

    for email, uids in email_to_users.items():
        pause = await seconds_until_auto_ok()
        if pause > 0:
            # take the slot so the notice/skip happens once per slot, then wait out the pause
            if await claim_auto_check(email, min(max(pause, 30.0), 300.0)):
                await _notify_limit_once(bot, email, uids, "limit")
                stats["paused"] += 1
            continue
        if not await claim_auto_check(email):
            continue   # not due yet, or another invocation is checking it right now
        stats["checked"] += 1
        try:
            stats["forwarded"] += await forward_mails_to_users(bot, client, email, uids, manual=False)
        except Exception as email_err:
            logger.error(f"Error checking {email}: {email_err}")
        reason = await get_limit_reason(email)
        if reason in ("inbox_quota", "limit", "hour_budget", "day_budget"):
            await _notify_limit_once(bot, email, uids, reason)
        elif not reason:
            if await get_notified(email):
                await set_notified(email, None)
    return stats


async def run_auto_check(bot, rounds: int = 2, gap: float = 30.0) -> list[dict]:
    """Called by /api/cron (once a minute): check now, wait ~30s, check again."""
    results = []
    timeout_cfg = httpx.Timeout(8.0, connect=4.0)
    async with httpx.AsyncClient(timeout=timeout_cfg) as client:
        for i in range(rounds):
            started = asyncio.get_running_loop().time()
            try:
                results.append(await auto_check_round(bot, client))
            except Exception as e:
                logger.error(f"auto_check_round failed: {e}", exc_info=True)
                results.append({"error": type(e).__name__})
            if i < rounds - 1:
                spent = asyncio.get_running_loop().time() - started
                await asyncio.sleep(max(0.0, gap - spent))
    return results


# ────────────────────────────────────────────────────────────────
# Persistent conversations (login / broadcast / direct message)
# Vercel keeps nothing in memory between messages, so the "waiting for input"
# step of each conversation is stored in Postgres (table conv_state).
# Behaviour matches PTB ConversationHandler (per chat + per user, no re-entry,
# other commands still work while waiting, /cancel ends it).
# ────────────────────────────────────────────────────────────────

class _Conv:
    def __init__(self, name, entry_filter, entry_command, entry_cb, states, cancel_cb):
        self.name = name
        self.entry_filter = entry_filter
        self.entry_command = entry_command
        self.entry_cb = entry_cb
        self.states = states          # {state_int: callback}
        self.cancel_cb = cancel_cb


CONVERSATIONS = [
    _Conv("broadcast_conv", filters.Regex(r"^📢 Broadcast$"), "broadcast",
          admin_broadcast_prompt, {WAITING_BROADCAST: admin_broadcast_process}, cancel_admin_action),
    _Conv("direct_msg_conv", filters.Regex(r"^💬 Send to User$"), "send",
          admin_direct_msg_prompt, {WAITING_DIRECT_MSG: admin_direct_msg_process}, cancel_admin_action),
    _Conv("ban_conv", filters.Regex(r"^🚫 Ban User$"), "ban",
          admin_ban_prompt, {WAITING_BAN_ID: admin_ban_process}, cancel_admin_action),
    _Conv("unban_conv", filters.Regex(r"^✅ Unban User$"), "unban",
          admin_unban_prompt, {WAITING_UNBAN_ID: admin_unban_process}, cancel_admin_action),
    _Conv("login_acc_conv", filters.Regex(r"^(🔑 Login Acc|Login Acc|/login)$"), "login",
          login_acc_prompt, {WAITING_LOGIN_INPUT: login_acc_process}, cancel_login_acc),
]


def _ids(update: Update):
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user:
        return None
    return chat.id, user.id


async def _store_result(conv: _Conv, ids, result):
    if result is None or result == ConversationHandler.END:
        await save_conv_state(conv.name, ids[0], ids[1], None)
    else:
        await save_conv_state(conv.name, ids[0], ids[1], result)


async def conversation_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs in handler group -1 before everything else."""
    msg = update.message
    if not msg or not msg.text:
        return
    ids = _ids(update)
    if not ids:
        return
    text = msg.text
    is_command = text.startswith("/")
    command = text[1:].split()[0].split("@")[0].lower() if is_command else ""
    active = await load_conv_states(*ids)

    # 1. A conversation is waiting for input → it gets the message (first one wins, like PTB order)
    for conv in CONVERSATIONS:
        state = active.get(conv.name)
        if state is None:
            continue
        if is_command:
            if command == "cancel":
                await conv.cancel_cb(update, context)
                await save_conv_state(conv.name, ids[0], ids[1], None)
                raise ApplicationHandlerStop
            continue  # other commands are handled normally, conversation stays open
        cb = conv.states.get(int(state))
        if cb is None:
            await save_conv_state(conv.name, ids[0], ids[1], None)
            continue
        result = await cb(update, context)
        await _store_result(conv, ids, result)
        raise ApplicationHandlerStop

    # 2. Entry points of conversations that are not active
    for conv in CONVERSATIONS:
        if conv.name in active:
            continue
        hit = (is_command and command == conv.entry_command) or (not is_command and conv.entry_filter.check_update(update))
        if not hit and conv.name == "login_acc_conv" and text.strip() == "/login":
            hit = True
        if hit:
            result = await conv.entry_cb(update, context)
            await _store_result(conv, ids, result)
            raise ApplicationHandlerStop


# ────────────────────────────────────────────────────────────────
# Application factory (built fresh for every Vercel invocation)
# ────────────────────────────────────────────────────────────────

async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err_msg = str(context.error)
    if "Message is not modified" in err_msg:
        return  # Benign Telegram error when refresh button is tapped with identical inbox content
    logger.error("Exception while handling an update:", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ দুঃখিত, কোনো সমস্যা হয়েছে। অনুগ্রহ করে আবার চেষ্টা করুন।"
            )
        except Exception:
            pass


def register_handlers(app: Application):
    # 0. Persistent conversations (login / broadcast / direct message) — before everything
    app.add_handler(TypeHandler(Update, gatekeeper), group=-2)
    app.add_handler(TypeHandler(Update, conversation_router), group=-1)

    # 2. Admin Action Handlers
    app.add_handler(CommandHandler("admin", admin_panel_handler))
    app.add_handler(CommandHandler("backup", admin_backup_db_handler))
    app.add_handler(CommandHandler("restart", admin_restart_bot_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^(👑 Admin Panel|/admin)$"), admin_panel_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^📊 Live Analytics$"), admin_live_analytics_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^👥 Users List$"), admin_users_list_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^🏆 Top (10 )?Users$"), admin_top_users_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^💾 Database Backup$"), admin_backup_db_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^🔄 Restart Bot$"), admin_restart_bot_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^🛠 Maintenance$"), admin_maintenance_toggle))
    app.add_handler(CommandHandler("maintenance", admin_maintenance_toggle))
    app.add_handler(MessageHandler(filters.Regex(r"^📈 Müllfach Limit Today$"), admin_limit_today_handler))
    app.add_handler(CommandHandler("limit", admin_limit_today_handler))
    app.add_handler(MessageHandler(filters.Regex(r"^🔙 Back to User Menu$"), admin_back_to_user_menu))

    # 3. Email Creation Handlers (1-Click)
    app.add_handler(CommandHandler(["create", "new"], create_mail_handler))
    app.add_handler(MessageHandler(filters.Regex(r"(Create Mail|Custom Email)"), create_mail_handler))
    app.add_handler(CallbackQueryHandler(create_mail_handler, pattern=r"^quick_create_mail$"))

    # 4. Main Menu Button Handlers
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.Regex(r"(Current Inbox|Current Email|Refresh Inbox)"), current_inbox_handler))
    app.add_handler(MessageHandler(filters.Regex(r"Saved Mails"), saved_mails_handler))
    app.add_handler(MessageHandler(filters.Regex(r"Delete Mailbox"), delete_mailbox_handler))
    app.add_handler(MessageHandler(filters.Regex(r"Setting Fuetch"), setting_fuetch_handler))

    # 5. Callback Handlers
    app.add_handler(CallbackQueryHandler(switch_mail_callback, pattern=r"^switch_mail:\d+$"))
    app.add_handler(CallbackQueryHandler(check_active_inbox_callback, pattern=r"^check_active_inbox$"))
    app.add_handler(CallbackQueryHandler(read_mail_callback, pattern=r"^read_mail:\d+$"))
    app.add_handler(CallbackQueryHandler(confirm_delete_callback, pattern=r"^confirm_delete:.+$"))
    app.add_handler(CallbackQueryHandler(toggle_autoforward_callback, pattern=r"^toggle_autoforward$"))
    app.add_handler(CallbackQueryHandler(about_callback, pattern=r"^about_mailfuetch$"))
    app.add_handler(CallbackQueryHandler(clear_history_callback, pattern=r"^confirm_clear_history$"))
    app.add_handler(CallbackQueryHandler(do_clear_history_callback, pattern=r"^do_clear_history$"))
    app.add_handler(CallbackQueryHandler(back_to_settings_callback, pattern=r"^back_to_settings$"))
    app.add_handler(CallbackQueryHandler(close_menu_callback, pattern=r"^close_menu$"))

    app.add_error_handler(_error_handler)


async def build_application(bot=None) -> Application:
    """Builds and initializes the PTB Application (no polling, no updater)."""
    if not BOT_TOKEN and bot is None:
        raise RuntimeError("BOT_TOKEN is not set (Vercel → Settings → Environment Variables)")
    builder = Application.builder().updater(None)
    if bot is not None:
        builder = builder.bot(bot)
    else:
        builder = builder.token(BOT_TOKEN)
    app = builder.build()
    register_handlers(app)
    await init_db()
    # Skip one getMe call per invocation: reuse the bot profile cached in the DB
    try:
        from telegram import User as _TgUser
        cached = await db_fetchval("SELECT txt FROM mf_state WHERE k = 'bot_me'")
        if cached and not getattr(app.bot, "_bot_initialized", True):
            app.bot._bot_user = _TgUser.de_json(json.loads(cached), app.bot)
            app.bot._bot_initialized = True
    except Exception:
        pass
    await app.initialize()
    # Uptime = time since the bot first ran on Vercel (each invocation is a new process)
    global BOT_START_TIME
    try:
        first = await db_fetchval(
            "INSERT INTO mf_state (k, num) VALUES ('first_start', EXTRACT(EPOCH FROM now())) "
            "ON CONFLICT (k) DO UPDATE SET k = mf_state.k RETURNING num")
        if first:
            BOT_START_TIME = datetime.fromtimestamp(float(first))
    except Exception:
        pass
    try:
        me = app.bot.bot
        await db_execute(
            "INSERT INTO mf_state (k, txt) VALUES ('bot_me', $1) ON CONFLICT (k) DO UPDATE SET txt = EXCLUDED.txt",
            json.dumps(me.to_dict()),
        )
    except Exception:
        pass
    return app


async def process_update_json(data: dict, bot=None):
    """Entry for /api/telegram: one Telegram update → handlers → done."""
    app = await build_application(bot=bot)
    try:
        update = Update.de_json(data, app.bot)
        await app.process_update(update)
    finally:
        try:
            await app.shutdown()
        except Exception:
            pass
        await close_pool()


async def cron_entry(bot=None, rounds: int = 2, gap: float = 30.0):
    """Entry for /api/cron."""
    app = await build_application(bot=bot)
    try:
        return await run_auto_check(app.bot, rounds=rounds, gap=gap)
    finally:
        try:
            await app.shutdown()
        except Exception:
            pass
        await close_pool()


async def set_bot_commands(app: Application):
    try:
        await app.bot.set_my_commands([BotCommand("start", "Start the bot")])
    except Exception as e:
        logger.warning(f"Could not set bot commands: {e}")
