import os
import sqlite3
import logging
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)

# ================= SETTINGS =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "orders.db")
REWARD_PER_10 = 5000

WAIT_ACCOUNT = "wait_account"
WAIT_CARD_NUMBER = "wait_card_number"
WAIT_CARD_PHOTO = "wait_card_photo"
WAIT_USER_ID = "wait_user_id"
WAIT_MANAGER_ID = "wait_manager_id"
WAIT_COUPON = "wait_coupon"
WAIT_NEW_COUPON = "wait_new_coupon"
WAIT_BROADCAST = "wait_broadcast"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

PERMISSIONS = {
    "stats": "الإحصائيات",
    "pending": "طلبات التعبئة",
    "users": "إدارة المستخدمين",
    "block": "الحظر وفك الحظر",
    "freeze": "تجميد وفك تجميد الرصيد",
    "logs": "سجل العمليات",
    "coupons": "إدارة أكواد الخصم",
    "referrals": "الدعوات والمكافآت",
}


# ================= DATABASE =================
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS topups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                account_id TEXT NOT NULL,
                card_number TEXT,
                photo_file_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            )
        """)

        # Migrations preserve existing records.
        user_cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        user_migrations = {
            "balance": "REAL NOT NULL DEFAULT 0",
            "balance_frozen": "INTEGER NOT NULL DEFAULT 0",
            "role": "TEXT NOT NULL DEFAULT 'user'",
            "approved": "INTEGER NOT NULL DEFAULT 1",
            "referred_by": "INTEGER",
        }
        for col, definition in user_migrations.items():
            if col not in user_cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {definition}")

        topup_cols = {r["name"] for r in conn.execute("PRAGMA table_info(topups)")}
        topup_migrations = {
            "completed_at": "TEXT",
            "coupon_code": "TEXT",
        }
        for col, definition in topup_migrations.items():
            if col not in topup_cols:
                conn.execute(f"ALTER TABLE topups ADD COLUMN {col} {definition}")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS managers (
                user_id INTEGER PRIMARY KEY,
                permissions TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                target_id INTEGER,
                details TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS coupons (
                code TEXT PRIMARY KEY,
                discount_type TEXT NOT NULL,
                discount_value REAL NOT NULL,
                expires_at TEXT NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 0,
                used_count INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS coupon_uses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                topup_id INTEGER,
                used_at TEXT NOT NULL,
                UNIQUE(code, user_id, topup_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS referral_rewards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                milestone INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, milestone)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS referral_qualifications (
                invited_user_id INTEGER PRIMARY KEY,
                referrer_id INTEGER NOT NULL,
                topup_id INTEGER NOT NULL UNIQUE,
                qualified_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_topups_status ON topups(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_topups_user ON topups(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_topups_card ON topups(card_number)")

        if ADMIN_ID:
            stamp = now()
            conn.execute("""
                INSERT OR IGNORE INTO users
                (user_id, username, full_name, first_seen, last_seen, role, approved)
                VALUES (?, 'owner', 'Main Owner', ?, ?, 'owner', 1)
            """, (ADMIN_ID, stamp, stamp))
            conn.execute("""
                UPDATE users SET role='owner', approved=1, blocked=0
                WHERE user_id=?
            """, (ADMIN_ID,))


# ================= USERS / PERMISSIONS =================
def save_user(user, referrer_id=None):
    stamp = now()
    with db() as conn:
        existing = conn.execute(
            "SELECT user_id, referred_by FROM users WHERE user_id=?", (user.id,)
        ).fetchone()
        if existing:
            conn.execute("""
                UPDATE users SET username=?, full_name=?, last_seen=?
                WHERE user_id=?
            """, (user.username or "", user.full_name or "", stamp, user.id))
            return False

        valid_referrer = None
        if referrer_id and referrer_id != user.id:
            ref = conn.execute(
                "SELECT user_id FROM users WHERE user_id=?", (referrer_id,)
            ).fetchone()
            if ref:
                valid_referrer = referrer_id

        # New accounts wait for owner approval.
        conn.execute("""
            INSERT INTO users
            (user_id, username, full_name, first_seen, last_seen, approved, referred_by)
            VALUES (?, ?, ?, ?, ?, 0, ?)
        """, (
            user.id, user.username or "", user.full_name or "",
            stamp, stamp, valid_referrer
        ))
        return True


def get_user(user_id):
    with db() as conn:
        return conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def is_blocked(user_id):
    row = get_user(user_id)
    return bool(row and row["blocked"])


def is_approved(user_id):
    row = get_user(user_id)
    return bool(row and row["approved"])


def is_owner(user_id):
    return user_id == ADMIN_ID and ADMIN_ID != 0


def get_permissions(user_id):
    if is_owner(user_id):
        return set(PERMISSIONS)
    with db() as conn:
        row = conn.execute(
            "SELECT permissions FROM managers WHERE user_id=?", (user_id,)
        ).fetchone()
    if not row or not row["permissions"]:
        return set()
    return set(row["permissions"].split(","))


def can(user_id, permission):
    return is_owner(user_id) or permission in get_permissions(user_id)


def is_admin(user_id):
    return is_owner(user_id) or bool(get_permissions(user_id))


def can_open_user_management(user_id):
    return any(can(user_id, p) for p in ("users", "block", "freeze"))


def log_action(actor_id, action, target_id=None, details=""):
    with db() as conn:
        conn.execute("""
            INSERT INTO admin_logs(actor_id, action, target_id, details, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (actor_id, action, target_id, details, now()))


# ================= KEYBOARDS =================
def user_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💳 تعبئة رصيد", callback_data="topup:start")],
        [InlineKeyboardButton("👥 دعوة الأصدقاء ومكافآتي", callback_data="ref:home")],
        [InlineKeyboardButton("🎟️ أكواد الخصم", callback_data="coupon:list")],
        [InlineKeyboardButton("📋 طلباتي وسجل العمليات", callback_data="my:requests")],
    ])


def admin_keyboard(user_id):
    rows = []
    if can(user_id, "stats"):
        rows.append([InlineKeyboardButton("📊 الإحصائيات", callback_data="admin:stats")])
    if can(user_id, "pending"):
        rows.append([InlineKeyboardButton("📥 طلبات التعبئة", callback_data="admin:pending")])
    if can_open_user_management(user_id):
        rows.append([InlineKeyboardButton("👥 إدارة المستخدمين", callback_data="admin:users")])
    if can(user_id, "logs"):
        rows.append([InlineKeyboardButton("📜 سجل العمليات", callback_data="admin:logs")])
    if can(user_id, "coupons"):
        rows.append([InlineKeyboardButton("🎟️ أكواد الخصم", callback_data="coupon:admin")])
    if can(user_id, "referrals"):
        rows.append([InlineKeyboardButton("👥 الدعوات والمكافآت", callback_data="admin:referrals")])
    if is_owner(user_id):
        rows.append([InlineKeyboardButton("🛡️ إدارة المشرفين والصلاحيات", callback_data="owner:managers")])
        rows.append([InlineKeyboardButton("🆕 المستخدمون بانتظار الموافقة", callback_data="admin:unapproved")])
        rows.append([InlineKeyboardButton("📢 إشعار المستخدمين", callback_data="owner:broadcast")])
    return InlineKeyboardMarkup(rows or [[InlineKeyboardButton("لا توجد صلاحيات", callback_data="noop")]])


def review_keyboard(order_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ قبول الطلب", callback_data=f"topup:approve:{order_id}"),
        InlineKeyboardButton("❌ رفض الطلب", callback_data=f"topup:reject:{order_id}"),
    ]])


def completed_keyboard(order_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📦 تم الشحن فعلياً", callback_data=f"topup:complete:{order_id}")
    ]])


def manage_user_keyboard(target_id, row, actor_id):
    rows = []
    if can(actor_id, "users") and not row["approved"]:
        rows.append([InlineKeyboardButton("✅ الموافقة على المستخدم", callback_data=f"user:approve:{target_id}")])
    if can(actor_id, "block"):
        rows.append([InlineKeyboardButton(
            "🔓 فك الحظر" if row["blocked"] else "🚫 حظر المستخدم",
            callback_data=f"user:block:{target_id}",
        )])
    if can(actor_id, "freeze"):
        rows.append([InlineKeyboardButton(
            "🔓 فك تجميد الرصيد" if row["balance_frozen"] else "❄️ تجميد الرصيد",
            callback_data=f"user:freeze:{target_id}",
        )])
    rows.append([InlineKeyboardButton("⬅️ لوحة التحكم", callback_data="admin:home")])
    return InlineKeyboardMarkup(rows)


# ================= START / COMMANDS =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    user = update.effective_user
    payload = context.args[0] if context.args else ""
    referrer_id = None
    if payload.startswith("ref_"):
        try:
            referrer_id = int(payload[4:])
        except ValueError:
            pass

    is_new = save_user(user, referrer_id)
    if is_new and is_admin(ADMIN_ID):
        try:
            await context.bot.send_message(
                ADMIN_ID,
                f"🆕 مستخدم جديد ينتظر الموافقة\n"
                f"الاسم: {user.full_name}\nالمعرف: @{user.username or '-'}\n"
                f"Telegram ID: {user.id}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ قبول", callback_data=f"user:approve:{user.id}"),
                    InlineKeyboardButton("🚫 حظر", callback_data=f"user:block:{user.id}"),
                ]]),
            )
        except Exception:
            logger.exception("Could not notify owner about new user")

    if is_blocked(user.id):
        await update.effective_message.reply_text("حسابك موقوف. يرجى التواصل مع الإدارة.")
        return

    if is_admin(user.id):
        await update.effective_message.reply_text(
            "لوحة التحكم الإدارية", reply_markup=admin_keyboard(user.id)
        )
        return

    if not is_approved(user.id):
        await update.effective_message.reply_text(
            "أهلاً بك. حسابك بانتظار موافقة الإدارة، وسيصلك إشعار عند الموافقة."
        )
        return

    await update.effective_message.reply_text(
        "أهلاً بك في بوت تعبئة الرصيد 💳\nاختر الخدمة المطلوبة:",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.effective_message.reply_text(
        "الخدمات المتاحة:", reply_markup=user_keyboard()
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not get_user(user.id):
        save_user(user)
    if not is_admin(user.id):
        await update.effective_message.reply_text("هذه اللوحة مخصصة للإدارة فقط.")
        return
    await update.effective_message.reply_text(
        "لوحة التحكم الإدارية", reply_markup=admin_keyboard(user.id)
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    user_id = update.effective_user.id
    markup = admin_keyboard(user_id) if is_admin(user_id) else user_keyboard()
    await update.effective_message.reply_text("تم إلغاء العملية.", reply_markup=markup)


# ================= REFERRALS =================
async def referral_dashboard(message, user_id, context):
    row = get_user(user_id)
    if not row or not row["approved"]:
        await message.reply_text("يجب موافقة الإدارة على حسابك أولاً لاستخدام الدعوات.")
        return
    bot = await context.bot.get_me()
    link = f"https://t.me/{bot.username}?start=ref_{user_id}"
    with db() as conn:
        invited = conn.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by=?", (user_id,)
        ).fetchone()[0]
        qualified = conn.execute(
            "SELECT COUNT(*) FROM referral_qualifications WHERE referrer_id=?",
            (user_id,),
        ).fetchone()[0]
        earned = conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM referral_rewards WHERE user_id=?",
            (user_id,),
        ).fetchone()[0]
    next_milestone = (qualified // 10 + 1) * 10
    progress = qualified % 10
    await message.reply_text(
        "👥 نظام دعوة الأصدقاء\n\n"
        f"🔗 رابط دعوتك:\n{link}\n\n"
        f"👤 عدد المسجلين من رابطك: {invited}\n"
        f"✅ الأصدقاء الذين أكملوا الشحن: {qualified}\n"
        f"🎯 تقدمك للمكافأة التالية: {progress}/10\n"
        f"🏆 إجمالي المكافآت: {earned:,} رصيد\n\n"
        f"تحصل على {REWARD_PER_10:,} رصيد بعد كل 10 أصدقاء "
        "تتم الموافقة على حساباتهم ويؤكد المدير اكتمال شحنهم.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📤 مشاركة رابط الدعوة", url=f"https://t.me/share/url?url={quote(link)}")
        ]]),
    )


def qualify_referral(invited_user_id, topup_id):
    with db() as conn:
        user = conn.execute(
            "SELECT referred_by, approved FROM users WHERE user_id=?",
            (invited_user_id,),
        ).fetchone()
        if not user or not user["referred_by"] or not user["approved"]:
            return None
        cur = conn.execute("""
            INSERT OR IGNORE INTO referral_qualifications
            (invited_user_id, referrer_id, topup_id, qualified_at)
            VALUES (?, ?, ?, ?)
        """, (invited_user_id, user["referred_by"], topup_id, now()))
        if cur.rowcount != 1:
            return None
        referrer_id = user["referred_by"]
        count = conn.execute(
            "SELECT COUNT(*) FROM referral_qualifications WHERE referrer_id=?",
            (referrer_id,),
        ).fetchone()[0]
        if count and count % 10 == 0:
            milestone = count // 10
            reward = conn.execute("""
                INSERT OR IGNORE INTO referral_rewards
                (user_id, milestone, amount, created_at)
                VALUES (?, ?, ?, ?)
            """, (referrer_id, milestone, REWARD_PER_10, now()))
            if reward.rowcount == 1:
                conn.execute(
                    "UPDATE users SET balance=balance+? WHERE user_id=?",
                    (REWARD_PER_10, referrer_id),
                )
                return (referrer_id, REWARD_PER_10, count)
        return (referrer_id, 0, count)


# ================= COUPONS =================
def get_valid_coupon(code):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM coupons WHERE code=? AND active=1", (code.upper(),)
        ).fetchone()
    if not row:
        return None, "الكود غير موجود أو متوقف."
    if row["expires_at"] < now():
        return None, "انتهت صلاحية هذا الكود."
    if row["max_uses"] > 0 and row["used_count"] >= row["max_uses"]:
        return None, "اكتمل العدد المسموح لاستخدام هذا الكود."
    return row, None


async def show_coupons(message):
    with db() as conn:
        rows = conn.execute("""
            SELECT code, discount_type, discount_value, expires_at, max_uses, used_count
            FROM coupons WHERE active=1 AND expires_at>=? ORDER BY created_at DESC
        """, (now(),)).fetchall()
    if not rows:
        await message.reply_text("لا توجد أكواد خصم فعالة حالياً.")
        return
    lines = ["🎟️ أكواد الخصم المتاحة:\n"]
    for r in rows:
        discount = f"{r['discount_value']:g}%" if r["discount_type"] == "percent" else f"{r['discount_value']:g}"
        limit = "غير محدود" if r["max_uses"] == 0 else f"{r['used_count']}/{r['max_uses']}"
        lines.append(
            f"الكود: {r['code']}\nالخصم: {discount}\n"
            f"الصلاحية حتى: {r['expires_at']}\nالاستخدامات: {limit}\n"
        )
    lines.append("لتسجيل كود على طلبك اضغط «استخدام كود خصم».")
    await message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🎟️ استخدام كود خصم", callback_data="coupon:use")
        ]]),
    )


async def create_coupon_from_text(update, context, value):
    if not can(update.effective_user.id, "coupons"):
        await update.message.reply_text("ليس لديك صلاحية إنشاء الأكواد.")
        return
    # Format: CODE|percent or fixed|value|days|maximum_uses
    parts = [p.strip() for p in value.split("|")]
    if len(parts) != 5:
        await update.message.reply_text(
            "الصيغة:\nCODE|percent أو fixed|قيمة الخصم|عدد الأيام|عدد الاستخدامات\n"
            "مثال: WEEK10|percent|10|7|100\n"
            "اجعل عدد الاستخدامات 0 لعدد غير محدود."
        )
        return
    code, kind, amount_text, days_text, uses_text = parts
    code = code.upper()
    try:
        amount = float(amount_text)
        days = int(days_text)
        uses = int(uses_text)
    except ValueError:
        await update.message.reply_text("القيمة أو الأيام أو عدد الاستخدامات غير صحيح.")
        return
    if not code.isalnum() or kind not in ("percent", "fixed") or amount <= 0 or days < 1 or uses < 0:
        await update.message.reply_text("بيانات الكود غير صالحة.")
        return
    if kind == "percent" and amount > 100:
        await update.message.reply_text("نسبة الخصم لا يمكن أن تتجاوز 100%.")
        return
    expires = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")
    try:
        with db() as conn:
            conn.execute("""
                INSERT INTO coupons
                (code, discount_type, discount_value, expires_at, max_uses, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (code, kind, amount, expires, uses, update.effective_user.id, now()))
    except sqlite3.IntegrityError:
        await update.message.reply_text("هذا الكود موجود مسبقاً. استخدم اسماً آخر.")
        return
    log_action(update.effective_user.id, "coupon_created", None, code)
    await update.message.reply_text(f"✅ تم إنشاء الكود {code} بنجاح.")


# ================= TOPUP FLOW =================
async def create_topup(update, context, card_number=None, photo_file_id=None):
    user = update.effective_user
    account_id = context.user_data.get("account_id")
    if not account_id:
        context.user_data.clear()
        await update.effective_message.reply_text("انتهت بيانات الطلب. ابدأ من جديد باستخدام /start.")
        return

    if card_number:
        with db() as conn:
            duplicate = conn.execute("""
                SELECT id FROM topups
                WHERE card_number=? AND status IN ('pending','approved','completed')
                LIMIT 1
            """, (card_number,)).fetchone()
        if duplicate:
            context.user_data.clear()
            await update.effective_message.reply_text("❌ هذا الرقم مستخدم سابقاً أو قيد المراجعة.")
            return

    coupon_code = context.user_data.get("coupon_code")
    if coupon_code:
        coupon, error = get_valid_coupon(coupon_code)
        if error:
            context.user_data.pop("coupon_code", None)
            await update.effective_message.reply_text(f"الكود لم يعد صالحاً: {error}")
            return

    username = user.username or user.full_name
    stamp = now()
    with db() as conn:
        cur = conn.execute("""
            INSERT INTO topups
            (user_id, username, account_id, card_number, photo_file_id, status, created_at, coupon_code)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
        """, (user.id, username, account_id, card_number, photo_file_id, stamp, coupon_code))
        order_id = cur.lastrowid
        if coupon_code:
            conn.execute("""
                INSERT INTO coupon_uses(code, user_id, topup_id, used_at)
                VALUES (?, ?, ?, ?)
            """, (coupon_code, user.id, order_id, stamp))
            conn.execute(
                "UPDATE coupons SET used_count=used_count+1 WHERE code=?",
                (coupon_code,),
            )

    log_action(user.id, "topup_created", user.id, f"order={order_id}; coupon={coupon_code or '-'}")
    caption = (
        f"🆕 طلب تعبئة جديد\n\nرقم الطلب: #{order_id}\n"
        f"اسم المستخدم: {username}\nID الحساب: {account_id}\n"
        f"رقم المستخدم: {user.id}\nرقم الكارت: {card_number or 'تم إرسال صورة'}\n"
        f"التاريخ والوقت: {stamp}\nالكوبون: {coupon_code or 'بدون'}\nالحالة: قيد المراجعة"
    )
    try:
        if photo_file_id:
            await context.bot.send_photo(
                chat_id=ADMIN_ID, photo=photo_file_id, caption=caption,
                reply_markup=review_keyboard(order_id),
            )
        else:
            await context.bot.send_message(
                chat_id=ADMIN_ID, text=caption,
                reply_markup=review_keyboard(order_id),
            )
    except Exception:
        logger.exception("تعذر إرسال الطلب إلى المدير")
        await update.effective_message.reply_text(
            "تم تسجيل الطلب، لكن تعذر إشعار المدير. يرجى التواصل مع الإدارة."
        )
        context.user_data.clear()
        return

    await update.effective_message.reply_text(
        f"✅ تم استلام طلبك رقم #{order_id}.\nسيتم إشعارك بعد مراجعة الإدارة.",
        reply_markup=user_keyboard(),
    )
    context.user_data.clear()


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    value = (update.message.text or "").strip()
    state = context.user_data.get("state")

    if is_blocked(user.id):
        await update.message.reply_text("حسابك موقوف.")
        return
    if not is_admin(user.id) and not is_approved(user.id):
        await update.message.reply_text("حسابك بانتظار موافقة الإدارة.")
        return

    if state == WAIT_ACCOUNT:
        if not 2 <= len(value) <= 100:
            await update.message.reply_text("ID غير صحيح، أعد إرساله.")
            return
        context.user_data["account_id"] = value
        context.user_data["state"] = "choose_card"
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔢 إرسال رقم الكارت", callback_data="topup:number")],
            [InlineKeyboardButton("📸 إرسال صورة الكارت", callback_data="topup:photo")],
        ])
        await update.message.reply_text("اختر طريقة إرسال الكارت:", reply_markup=keyboard)
        return

    if state == WAIT_CARD_NUMBER:
        if not 3 <= len(value) <= 100:
            await update.message.reply_text("رقم الكارت غير واضح. أعد إرساله.")
            return
        await create_topup(update, context, card_number=value)
        return

    if state == WAIT_USER_ID and can_open_user_management(user.id):
        try:
            target_id = int(value)
        except ValueError:
            await update.message.reply_text("أرسل رقم مستخدم تيليجرام صحيحاً.")
            return
        await send_user_management(update.effective_message, target_id, user.id)
        return

    if state == WAIT_MANAGER_ID and is_owner(user.id):
        try:
            target_id = int(value)
        except ValueError:
            await update.message.reply_text("أرسل رقم مستخدم تيليجرام صحيحاً.")
            return
        if target_id == ADMIN_ID or not get_user(target_id):
            await update.message.reply_text("المستخدم غير صالح أو لم يفتح البوت بعد.")
            return
        manager_action = context.user_data.get("manager_action", "add")
        context.user_data.pop("state", None)
        if manager_action == "remove":
            with db() as conn:
                conn.execute("DELETE FROM managers WHERE user_id=?", (target_id,))
                conn.execute("UPDATE users SET role='user' WHERE user_id=?", (target_id,))
            log_action(user.id, "manager_removed", target_id)
            context.user_data.clear()
            await update.message.reply_text("تمت إزالة صلاحيات المشرف.")
            return
        context.user_data["manager_target"] = target_id
        await update.message.reply_text(
            f"اختر صلاحيات المشرف {target_id}:",
            reply_markup=manager_permissions_keyboard(target_id, get_permissions(target_id)),
        )
        return

    if state == WAIT_COUPON:
        coupon, error = get_valid_coupon(value.upper())
        if error:
            await update.message.reply_text(error + "\nأرسل كوداً آخر أو /cancel.")
            return
        context.user_data["coupon_code"] = value.upper()
        context.user_data.pop("state", None)
        await update.message.reply_text(
            f"✅ تم تسجيل الكود {value.upper()} على طلبك القادم.\n"
            "ملاحظة: تطبيق قيمة الخصم على مبلغ مالي يحتاج تحديد أسعار الباقات أولاً."
        )
        return

    if state == WAIT_NEW_COUPON:
        context.user_data.pop("state", None)
        await create_coupon_from_text(update, context, value)
        return

    if state == WAIT_BROADCAST and is_owner(user.id):
        context.user_data.clear()
        await broadcast_maintenance(update, context, value)
        return

    await update.message.reply_text("اضغط /start للبدء أو /cancel لإلغاء العملية.")


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if is_blocked(user.id):
        await update.message.reply_text("حسابك موقوف.")
        return
    if not is_admin(user.id) and not is_approved(user.id):
        await update.message.reply_text("حسابك بانتظار موافقة الإدارة.")
        return
    if context.user_data.get("state") != WAIT_CARD_PHOTO:
        await update.message.reply_text("لإرسال صورة الكارت، ابدأ أولاً من /start.")
        return
    await create_topup(update, context, photo_file_id=update.message.photo[-1].file_id)


# ================= ADMIN VIEWS =================
async def show_stats(message):
    active_after = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen>=?", (active_after,)).fetchone()[0]
        blocked = conn.execute("SELECT COUNT(*) FROM users WHERE blocked=1").fetchone()[0]
        unapproved = conn.execute("SELECT COUNT(*) FROM users WHERE approved=0").fetchone()[0]
        pending = conn.execute("SELECT COUNT(*) FROM topups WHERE status='pending'").fetchone()[0]
        completed = conn.execute("SELECT COUNT(*) FROM topups WHERE status='completed'").fetchone()[0]
    await message.reply_text(
        "📊 الإحصائيات\n\n"
        f"👥 المستخدمون: {total}\n🟢 نشطون آخر 5 دقائق: {active}\n"
        f"🚫 المحظورون: {blocked}\n🆕 بانتظار الموافقة: {unapproved}\n"
        f"📥 طلبات معلقة: {pending}\n📦 شحنات مكتملة: {completed}"
    )


async def show_pending(message):
    with db() as conn:
        rows = conn.execute("""
            SELECT * FROM topups WHERE status IN ('pending','approved')
            ORDER BY id DESC LIMIT 25
        """).fetchall()
    if not rows:
        await message.reply_text("لا توجد طلبات تحتاج إجراء.")
        return
    for row in rows:
        caption = (
            f"📥 طلب #{row['id']}\nالمستخدم: {row['username']}\n"
            f"Telegram ID: {row['user_id']}\nID الحساب: {row['account_id']}\n"
            f"رقم الكارت: {row['card_number'] or 'صورة كارت'}\n"
            f"الإنشاء: {row['created_at']}\nالحالة: {row['status']}"
        )
        markup = review_keyboard(row["id"]) if row["status"] == "pending" else completed_keyboard(row["id"])
        if row["photo_file_id"]:
            await message.reply_photo(row["photo_file_id"], caption=caption, reply_markup=markup)
        else:
            await message.reply_text(caption, reply_markup=markup)


async def show_unapproved(message):
    with db() as conn:
        rows = conn.execute("""
            SELECT user_id, username, full_name FROM users
            WHERE approved=0 AND blocked=0 ORDER BY first_seen DESC LIMIT 30
        """).fetchall()
    if not rows:
        await message.reply_text("لا يوجد مستخدمون بانتظار الموافقة.")
        return
    for row in rows:
        await message.reply_text(
            f"🆕 {row['full_name'] or row['username'] or 'مستخدم'}\nID: {row['user_id']}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ قبول", callback_data=f"user:approve:{row['user_id']}"),
                InlineKeyboardButton("🚫 حظر", callback_data=f"user:block:{row['user_id']}"),
            ]]),
        )


async def send_user_management(message, target_id, actor_id):
    if target_id == ADMIN_ID:
        await message.reply_text("المدير الرئيسي محمي.")
        return
    row = get_user(target_id)
    if not row:
        await message.reply_text("لم أجد المستخدم. يجب أن يفتح البوت ويرسل /start أولاً.")
        return
    if not can_open_user_management(actor_id):
        await message.reply_text("ليس لديك صلاحية إدارة المستخدمين.")
        return
    await message.reply_text(
        f"إدارة المستخدم: {target_id}\nالاسم: {row['full_name'] or '-'}\n"
        f"الموافقة: {'مقبول' if row['approved'] else 'بانتظار الموافقة'}\n"
        f"الحظر: {'محظور' if row['blocked'] else 'غير محظور'}\n"
        f"الرصيد الداخلي: {row['balance']}\n"
        f"حالة الرصيد: {'مجمّد' if row['balance_frozen'] else 'طبيعي'}",
        reply_markup=manage_user_keyboard(target_id, row, actor_id),
    )


async def show_users(message, actor_id):
    with db() as conn:
        rows = conn.execute("""
            SELECT user_id, username, full_name, blocked, approved
            FROM users WHERE user_id != ? ORDER BY last_seen DESC LIMIT 25
        """, (ADMIN_ID,)).fetchall()
    if not rows:
        await message.reply_text("لا يوجد مستخدمون مسجلون بعد.")
        return
    for row in rows:
        await message.reply_text(
            f"{row['full_name'] or row['username'] or 'مستخدم'} | {row['user_id']} | "
            f"{'مقبول' if row['approved'] else 'بانتظار الموافقة'} | "
            f"{'محظور' if row['blocked'] else 'نشط'}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("إدارة المستخدم", callback_data=f"user:open:{row['user_id']}")
            ]]),
        )


async def show_logs(message):
    with db() as conn:
        rows = conn.execute("""
            SELECT * FROM admin_logs ORDER BY id DESC LIMIT 25
        """).fetchall()
        topup_rows = conn.execute("""
            SELECT id, user_id, status, created_at, reviewed_at, completed_at
            FROM topups ORDER BY id DESC LIMIT 15
        """).fetchall()
    lines = ["📜 سجل العمليات الإدارية:"]
    for r in rows:
        lines.append(
            f"#{r['id']} | {r['action']} | المنفذ {r['actor_id']} | "
            f"الهدف {r['target_id'] or '-'} | {r['created_at']}"
        )
    lines.append("\n🧾 آخر مراحل الطلبات:")
    for r in topup_rows:
        lines.append(
            f"طلب #{r['id']} | مستخدم {r['user_id']} | {r['status']} | "
            f"إنشاء {r['created_at']} | مراجعة {r['reviewed_at'] or '-'} | "
            f"اكتمال {r['completed_at'] or '-'}"
        )
    await message.reply_text("\n".join(lines)[:4000] if rows or topup_rows else "لا توجد عمليات مسجلة.")


async def show_referral_admin(message):
    with db() as conn:
        rows = conn.execute("""
            SELECT u.user_id, u.username, u.full_name,
                   COUNT(q.invited_user_id) AS qualified
            FROM users u LEFT JOIN referral_qualifications q
            ON q.referrer_id=u.user_id
            GROUP BY u.user_id ORDER BY qualified DESC LIMIT 20
        """).fetchall()
    lines = ["👥 تقرير الدعوات (أعلى 20 مستخدم):"]
    for r in rows:
        lines.append(f"{r['full_name'] or r['username'] or r['user_id']} | ID {r['user_id']} | مؤهلون: {r['qualified']}")
    await message.reply_text("\n".join(lines))


def manager_permissions_keyboard(target_id, selected=None):
    selected = selected or set()
    rows = []
    for key, label in PERMISSIONS.items():
        mark = "✅" if key in selected else "⬜"
        rows.append([InlineKeyboardButton(f"{mark} {label}", callback_data=f"owner:perm:{target_id}:{key}")])
    rows.append([InlineKeyboardButton("💾 حفظ الصلاحيات", callback_data=f"owner:save:{target_id}")])
    rows.append([InlineKeyboardButton("🗑️ إزالة المشرف", callback_data=f"owner:remove:{target_id}")])
    rows.append([InlineKeyboardButton("⬅️ رجوع", callback_data="owner:managers")])
    return InlineKeyboardMarkup(rows)


async def show_managers(message):
    with db() as conn:
        rows = conn.execute("SELECT user_id, permissions FROM managers ORDER BY user_id").fetchall()
    lines = ["🛡️ إدارة المشرفين والصلاحيات"]
    for row in rows:
        names = [PERMISSIONS.get(p, p) for p in row["permissions"].split(",") if p]
        lines.append(f"\nالمشرف: {row['user_id']}\nالصلاحيات: {', '.join(names) or 'بدون صلاحيات'}")
    if not rows:
        lines.append("\nلا يوجد مشرفون معينون حالياً.")
    await message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ تعيين / تعديل مشرف", callback_data="owner:manager:add")],
        [InlineKeyboardButton("🗑️ إزالة مشرف", callback_data="owner:manager:remove")],
        [InlineKeyboardButton("⬅️ لوحة التحكم", callback_data="admin:home")],
    ]))


async def show_coupon_admin(message):
    with db() as conn:
        rows = conn.execute("SELECT * FROM coupons ORDER BY created_at DESC LIMIT 20").fetchall()
    lines = ["🎟️ إدارة أكواد الخصم\n\nصيغة إنشاء كود:\nCODE|percent أو fixed|القيمة|الأيام|عدد الاستخدامات\nمثال: WEEK10|percent|10|7|100\n\n"]
    for r in rows:
        lines.append(
            f"{r['code']} | {'فعال' if r['active'] else 'متوقف'} | "
            f"انتهاء {r['expires_at']} | استخدام {r['used_count']}/{r['max_uses'] or '∞'}"
        )
    await message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إنشاء كود خصم", callback_data="coupon:create")],
        [InlineKeyboardButton("⏸️ إيقاف كود", callback_data="coupon:disable")],
        [InlineKeyboardButton("⬅️ لوحة التحكم", callback_data="admin:home")],
    ]))


async def broadcast_maintenance(update, context, message_text):
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("هذه الوظيفة للمدير الرئيسي فقط.")
        return
    with db() as conn:
        rows = conn.execute("SELECT user_id FROM users WHERE user_id!=? AND approved=1 AND blocked=0", (ADMIN_ID,)).fetchall()
    sent = failed = 0
    for row in rows:
        try:
            await context.bot.send_message(row["user_id"], "📢 إشعار من الإدارة\n\n" + message_text)
            sent += 1
        except Exception:
            failed += 1
    log_action(ADMIN_ID, "broadcast", None, message_text[:500])
    await update.effective_message.reply_text(f"انتهى الإرسال.\nتم: {sent}\nتعذر: {failed}")


# ================= MANAGER COMMAND =================
async def setmanager(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = update.effective_user
    if not is_owner(actor.id):
        await update.effective_message.reply_text("هذه الوظيفة للمدير الرئيسي فقط.")
        return
    if not context.args:
        await update.effective_message.reply_text(
            "الصيغة:\n/setmanager USER_ID stats,pending,users,block,freeze,logs,coupons,referrals"
        )
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("رقم المستخدم غير صحيح.")
        return
    if target_id == ADMIN_ID or not get_user(target_id):
        await update.effective_message.reply_text("المستخدم غير صالح أو لم يفتح البوت.")
        return
    selected = sorted({p.strip() for p in (context.args[1] if len(context.args) > 1 else "").split(",") if p.strip()})
    if any(p not in PERMISSIONS for p in selected):
        await update.effective_message.reply_text("توجد صلاحية غير صحيحة.")
        return
    with db() as conn:
        if selected:
            conn.execute("""
                INSERT INTO managers(user_id, permissions) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET permissions=excluded.permissions
            """, (target_id, ",".join(selected)))
            conn.execute("UPDATE users SET role='manager', approved=1 WHERE user_id=?", (target_id,))
        else:
            conn.execute("DELETE FROM managers WHERE user_id=?", (target_id,))
            conn.execute("UPDATE users SET role='user' WHERE user_id=?", (target_id,))
    log_action(actor.id, "manager_permissions_updated", target_id, ",".join(selected))
    await update.effective_message.reply_text("✅ تم تحديث صلاحيات المشرف.")


# ================= TOPUP REVIEW =================
async def review_topup(query, context, action):
    order_id = int(query.data.rsplit(":", 1)[1])
    with db() as conn:
        row = conn.execute("SELECT * FROM topups WHERE id=?", (order_id,)).fetchone()
        if not row:
            await query.message.reply_text("الطلب غير موجود.")
            return
        if row["status"] != "pending":
            await query.message.reply_text("تمت معالجة الطلب سابقاً.")
            return
        new_status = "approved" if action == "approve" else "rejected"
        conn.execute(
            "UPDATE topups SET status=?, reviewed_at=? WHERE id=? AND status='pending'",
            (new_status, now(), order_id),
        )
    log_action(query.from_user.id, f"topup_{new_status}", row["user_id"], f"order={order_id}")
    if new_status == "approved":
        notice = f"✅ تمت الموافقة على طلبك #{order_id}. الشحن بانتظار التنفيذ."
        await query.edit_message_reply_markup(reply_markup=completed_keyboard(order_id))
    else:
        notice = f"❌ تم رفض طلبك #{order_id}. للاستفسار تواصل مع الإدارة."
        await query.edit_message_reply_markup(reply_markup=None)
    try:
        await context.bot.send_message(row["user_id"], notice)
    except Exception:
        logger.exception("تعذر إشعار المستخدم")
    await query.message.reply_text(f"تم تحديث الطلب #{order_id} إلى {new_status}.")


async def complete_topup(query, context):
    order_id = int(query.data.rsplit(":", 1)[1])
    with db() as conn:
        row = conn.execute("SELECT * FROM topups WHERE id=?", (order_id,)).fetchone()
        if not row:
            await query.message.reply_text("الطلب غير موجود.")
            return
        if row["status"] != "approved":
            await query.message.reply_text("يجب قبول الطلب أولاً، ولا يمكن إكماله مرتين.")
            return
        conn.execute(
            "UPDATE topups SET status='completed', completed_at=? WHERE id=? AND status='approved'",
            (now(), order_id),
        )
    log_action(query.from_user.id, "topup_completed", row["user_id"], f"order={order_id}")
    result = qualify_referral(row["user_id"], order_id)
    try:
        await context.bot.send_message(row["user_id"], f"📦 تم تأكيد اكتمال شحن طلبك #{order_id}.")
    except Exception:
        logger.exception("تعذر إشعار المستخدم")
    if result:
        referrer_id, reward, qualified_count = result
        try:
            if reward:
                await context.bot.send_message(
                    referrer_id,
                    f"🎉 مبروك! أكمل 10 أصدقاء شروط الدعوة.\n"
                    f"تمت إضافة {reward:,} رصيد إلى رصيدك الداخلي.\n"
                    f"إجمالي المؤهلين: {qualified_count}."
                )
            else:
                await context.bot.send_message(
                    referrer_id,
                    f"✅ صديق من دعوتك أكمل الشحن. عدد الأصدقاء المؤهلين: {qualified_count}."
                )
        except Exception:
            logger.exception("تعذر إشعار صاحب الدعوة")
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(f"✅ تم تسجيل اكتمال الشحن للطلب #{order_id}.")


# ================= CALLBACK ROUTER =================
async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = query.from_user
    data = query.data or ""

    if is_blocked(user.id):
        await query.message.reply_text("حسابك موقوف.")
        return
    if not is_admin(user.id) and not is_approved(user.id):
        if data.startswith("user:approve:") and is_owner(user.id):
            pass
        else:
            await query.message.reply_text("حسابك بانتظار موافقة الإدارة.")
            return

    if data == "noop":
        return
    if data == "admin:home":
        if not is_admin(user.id):
            await query.message.reply_text("ليس لديك صلاحية.")
            return
        context.user_data.clear()
        await query.message.reply_text("لوحة التحكم", reply_markup=admin_keyboard(user.id))
        return

    if data == "topup:start":
        if not is_approved(user.id) and not is_admin(user.id):
            await query.message.reply_text("حسابك بانتظار موافقة الإدارة.")
            return
        context.user_data.clear()
        context.user_data["state"] = WAIT_ACCOUNT
        await query.message.reply_text("أرسل الآن ID الحساب الذي تريد تعبئته:")
        return
    if data == "topup:number":
        if not context.user_data.get("account_id"):
            await query.message.reply_text("ابدأ الطلب من جديد.")
            return
        context.user_data["state"] = WAIT_CARD_NUMBER
        await query.message.reply_text("أرسل رقم الكارت الآن:")
        return
    if data == "topup:photo":
        if not context.user_data.get("account_id"):
            await query.message.reply_text("ابدأ الطلب من جديد.")
            return
        context.user_data["state"] = WAIT_CARD_PHOTO
        await query.message.reply_text("أرسل صورة واضحة للكارت:")
        return

    if data == "ref:home":
        await referral_dashboard(query.message, user.id, context)
        return
    if data == "coupon:list":
        await show_coupons(query.message)
        return
    if data == "coupon:use":
        context.user_data["state"] = WAIT_COUPON
        await query.message.reply_text("أرسل كود الخصم الذي تريد استخدامه:")
        return
    if data == "coupon:admin":
        if not can(user.id, "coupons"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return
        await show_coupon_admin(query.message)
        return
    if data == "coupon:create":
        if not can(user.id, "coupons"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return
        context.user_data["state"] = WAIT_NEW_COUPON
        await query.message.reply_text(
            "أرسل بيانات الكود بهذا الشكل:\nCODE|percent أو fixed|القيمة|الأيام|عدد الاستخدامات\n"
            "مثال: WEEK10|percent|10|7|100"
        )
        return
    if data == "coupon:disable":
        if not can(user.id, "coupons"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return
        await query.message.reply_text("أرسل اسم الكود بهذا الأمر:\n/disablecoupon CODE")
        return

    if data == "my:requests":
        with db() as conn:
            rows = conn.execute("""
                SELECT id, account_id, status, created_at, reviewed_at, completed_at
                FROM topups WHERE user_id=? ORDER BY id DESC LIMIT 10
            """, (user.id,)).fetchall()
        if not rows:
            await query.message.reply_text("ليس لديك طلبات سابقة.")
            return
        labels = {"pending": "قيد المراجعة", "approved": "مقبول بانتظار الشحن",
                  "rejected": "مرفوض", "completed": "اكتمل الشحن"}
        lines = ["📋 طلباتك وسجل العمليات:\n"]
        for r in rows:
            lines.append(
                f"الطلب #{r['id']}\nID الحساب: {r['account_id']}\n"
                f"الحالة: {labels.get(r['status'], r['status'])}\n"
                f"إنشاء: {r['created_at']}\nمراجعة: {r['reviewed_at'] or '-'}\n"
                f"اكتمال: {r['completed_at'] or '-'}\n"
            )
        await query.message.reply_text("\n".join(lines))
        return

    if data.startswith("topup:approve:") or data.startswith("topup:reject:"):
        if not can(user.id, "pending"):
            await query.message.reply_text("ليس لديك صلاحية مراجعة الطلبات.")
            return
        await review_topup(query, context, "approve" if ":approve:" in data else "reject")
        return
    if data.startswith("topup:complete:"):
        if not can(user.id, "pending"):
            await query.message.reply_text("ليس لديك صلاحية تأكيد الشحن.")
            return
        await complete_topup(query, context)
        return

    if data == "admin:stats":
        if can(user.id, "stats"):
            await show_stats(query.message)
        else:
            await query.message.reply_text("ليس لديك صلاحية.")
        return
    if data == "admin:pending":
        if can(user.id, "pending"):
            await show_pending(query.message)
        else:
            await query.message.reply_text("ليس لديك صلاحية.")
        return
    if data == "admin:users":
        if not can_open_user_management(user.id):
            await query.message.reply_text("ليس لديك صلاحية.")
            return
        context.user_data["state"] = WAIT_USER_ID
        await show_users(query.message, user.id)
        return
    if data == "admin:unapproved":
        if not is_owner(user.id):
            await query.message.reply_text("للمدير الرئيسي فقط.")
            return
        await show_unapproved(query.message)
        return
    if data == "admin:logs":
        if can(user.id, "logs"):
            await show_logs(query.message)
        else:
            await query.message.reply_text("ليس لديك صلاحية.")
        return
    if data == "admin:referrals":
        if can(user.id, "referrals"):
            await show_referral_admin(query.message)
        else:
            await query.message.reply_text("ليس لديك صلاحية.")
        return

    if data == "owner:managers":
        if is_owner(user.id):
            await show_managers(query.message)
        else:
            await query.message.reply_text("للمدير الرئيسي فقط.")
        return
    if data in ("owner:manager:add", "owner:manager:remove"):
        if not is_owner(user.id):
            await query.message.reply_text("للمدير الرئيسي فقط.")
            return
        context.user_data.clear()
        context.user_data["manager_action"] = data.rsplit(":", 1)[1]
        context.user_data["state"] = WAIT_MANAGER_ID
        await query.message.reply_text("أرسل Telegram ID للمستخدم:")
        return
    if data.startswith("owner:perm:"):
        if not is_owner(user.id):
            await query.message.reply_text("للمدير الرئيسي فقط.")
            return
        _, _, target_text, permission = data.split(":", 3)
        target_id = int(target_text)
        selected_map = context.user_data.setdefault("manager_permissions", {})
        selected = set(selected_map.get(str(target_id), get_permissions(target_id)))
        if permission in selected:
            selected.remove(permission)
        else:
            selected.add(permission)
        selected_map[str(target_id)] = sorted(selected)
        await query.edit_message_reply_markup(
            reply_markup=manager_permissions_keyboard(target_id, selected)
        )
        return
    if data.startswith("owner:save:"):
        if not is_owner(user.id):
            await query.message.reply_text("للمدير الرئيسي فقط.")
            return
        target_id = int(data.rsplit(":", 1)[1])
        selected = context.user_data.get("manager_permissions", {}).get(str(target_id), list(get_permissions(target_id)))
        with db() as conn:
            if selected:
                conn.execute("""
                    INSERT INTO managers(user_id, permissions) VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET permissions=excluded.permissions
                """, (target_id, ",".join(sorted(selected))))
                conn.execute("UPDATE users SET role='manager', approved=1 WHERE user_id=?", (target_id,))
            else:
                conn.execute("DELETE FROM managers WHERE user_id=?", (target_id,))
                conn.execute("UPDATE users SET role='user' WHERE user_id=?", (target_id,))
        log_action(user.id, "manager_permissions_saved", target_id)
        context.user_data.pop("manager_permissions", None)
        await query.message.reply_text("تم حفظ الصلاحيات.")
        return
    if data.startswith("owner:remove:"):
        if not is_owner(user.id):
            await query.message.reply_text("للمدير الرئيسي فقط.")
            return
        target_id = int(data.rsplit(":", 1)[1])
        if target_id == ADMIN_ID:
            await query.message.reply_text("المدير الرئيسي محمي.")
            return
        with db() as conn:
            conn.execute("DELETE FROM managers WHERE user_id=?", (target_id,))
            conn.execute("UPDATE users SET role='user' WHERE user_id=?", (target_id,))
        log_action(user.id, "manager_removed", target_id)
        await query.message.reply_text("تمت إزالة المشرف.")
        return
    if data == "owner:broadcast":
        if not is_owner(user.id):
            await query.message.reply_text("للمدير الرئيسي فقط.")
            return
        context.user_data["state"] = WAIT_BROADCAST
        await query.message.reply_text("أرسل نص الإشعار. للإلغاء أرسل /cancel.")
        return

    if data.startswith("user:approve:"):
        if not is_owner(user.id) and not can(user.id, "users"):
            await query.message.reply_text("ليس لديك صلاحية قبول المستخدمين.")
            return
        target_id = int(data.rsplit(":", 1)[1])
        with db() as conn:
            changed = conn.execute(
                "UPDATE users SET approved=1 WHERE user_id=? AND blocked=0 AND approved=0",
                (target_id,),
            ).rowcount
        if changed:
            log_action(user.id, "user_approved", target_id)
            try:
                await context.bot.send_message(
                    target_id,
                    "✅ تمت الموافقة على حسابك. أرسل /start لاستخدام البوت."
                )
            except Exception:
                pass
            await query.message.reply_text("تمت الموافقة على المستخدم.")
        else:
            await query.message.reply_text("المستخدم غير موجود أو تمت الموافقة عليه مسبقاً.")
        return
    if data.startswith("user:open:"):
        if can_open_user_management(user.id):
            await send_user_management(query.message, int(data.rsplit(":", 1)[1]), user.id)
        else:
            await query.message.reply_text("ليس لديك صلاحية.")
        return
    if data.startswith("user:block:"):
        if not can(user.id, "block") and not is_owner(user.id):
            await query.message.reply_text("ليس لديك صلاحية الحظر.")
            return
        target_id = int(data.rsplit(":", 1)[1])
        if target_id == ADMIN_ID:
            await query.message.reply_text("لا يمكن حظر المدير الرئيسي.")
            return
        row = get_user(target_id)
        if not row:
            await query.message.reply_text("المستخدم غير موجود.")
            return
        new_value = 0 if row["blocked"] else 1
        with db() as conn:
            conn.execute("UPDATE users SET blocked=? WHERE user_id=?", (new_value, target_id))
        log_action(user.id, "user_unblocked" if not new_value else "user_blocked", target_id)
        try:
            await context.bot.send_message(
                target_id,
                "تم رفع الحظر عن حسابك." if not new_value else "تم إيقاف حسابك من الإدارة."
            )
        except Exception:
            pass
        await query.message.reply_text("تم تحديث حالة الحظر.")
        return
    if data.startswith("user:freeze:"):
        if not can(user.id, "freeze"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return
        target_id = int(data.rsplit(":", 1)[1])
        if target_id == ADMIN_ID:
            await query.message.reply_text("لا يمكن تجميد رصيد المدير الرئيسي.")
            return
        row = get_user(target_id)
        if not row:
            await query.message.reply_text("المستخدم غير موجود.")
            return
        new_value = 0 if row["balance_frozen"] else 1
        with db() as conn:
            conn.execute("UPDATE users SET balance_frozen=? WHERE user_id=?", (new_value, target_id))
        log_action(user.id, "balance_unfrozen" if not new_value else "balance_frozen", target_id)
        await query.message.reply_text("تم تحديث حالة تجميد الرصيد.")
        return


async def disable_coupon(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not can(user.id, "coupons") or not context.args:
        await update.effective_message.reply_text("الصيغة: /disablecoupon CODE (للمخولين فقط)")
        return
    code = context.args[0].upper()
    with db() as conn:
        changed = conn.execute("UPDATE coupons SET active=0 WHERE code=?", (code,)).rowcount
    if changed:
        log_action(user.id, "coupon_disabled", None, code)
        await update.effective_message.reply_text(f"تم إيقاف الكود {code}.")
    else:
        await update.effective_message.reply_text("لم أجد هذا الكود.")


# ================= ERRORS / STARTUP =================
async def error_handler(update, context):
    logger.error(
        "Unhandled exception while processing update",
        exc_info=(type(context.error), context.error, context.error.__traceback__),
    )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN غير موجود في متغيرات الاستضافة.")
    if ADMIN_ID == 0:
        raise RuntimeError("يجب ضبط ADMIN_ID في متغيرات الاستضافة.")

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("setmanager", setmanager))
    app.add_handler(CommandHandler("disablecoupon", disable_coupon))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.PHOTO, receive_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text))
    app.add_error_handler(error_handler)

    logger.info("Recharge bot started.")
    app.run_polling()


if __name__ == "__main__":
    main()
