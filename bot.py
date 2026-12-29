import os
import re
import sqlite3
import logging
import secrets
from datetime import datetime, timezone, timedelta

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardRemove
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

# ==================================================
# SETTINGS
# ==================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "orders.db")

REWARD_PER_10 = 5000

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

STATES = {
    "card": "card",
    "photo": "photo",
    "support": "support",
    "refund": "refund",
    "user": "user",
    "manager": "manager",
    "coupon": "coupon",
    "broadcast": "broadcast",
    "reason": "reason",
}

PERMISSIONS = {
    "stats": "الإحصائيات",
    "pending": "طلبات الشحن",
    "users": "إدارة المستخدمين",
    "block": "الحظر",
    "logs": "السجلات",
    "coupons": "أكواد الخصم",
    "referrals": "الدعوات",
    "support": "الدعم الفني",
    "refunds": "الاسترجاع والتعويض",
}

# ==================================================
# TIME / DATABASE
# ==================================================

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db():
    with db() as con:

        con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT DEFAULT '',
            full_name TEXT DEFAULT '',
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            blocked INTEGER DEFAULT 0,
            approved INTEGER DEFAULT 0,
            role TEXT DEFAULT 'user',
            language TEXT DEFAULT 'ar',
            referred_by INTEGER,
            balance INTEGER DEFAULT 0
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS topups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_code TEXT UNIQUE,
            user_id INTEGER NOT NULL,
            username TEXT,
            account_id TEXT DEFAULT '',
            card_number TEXT,
            photo_file_id TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            completed_at TEXT,
            updated_at TEXT,
            reject_reason TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS managers (
            user_id INTEGER PRIMARY KEY,
            permissions TEXT DEFAULT ''
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS admin_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id INTEGER,
            action TEXT,
            target_id INTEGER,
            details TEXT,
            created_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS security_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            event TEXT,
            details TEXT,
            created_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS support_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            message TEXT,
            status TEXT DEFAULT 'open',
            created_at TEXT,
            closed_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS refunds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            order_id INTEGER,
            reason TEXT,
            status TEXT DEFAULT 'pending',
            manager_id INTEGER,
            manager_reason TEXT,
            created_at TEXT,
            reviewed_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER UNIQUE,
            user_id INTEGER,
            stars INTEGER,
            comment TEXT,
            created_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS coupons (
            code TEXT PRIMARY KEY,
            discount_type TEXT,
            discount_value REAL,
            expires_at TEXT,
            max_uses INTEGER DEFAULT 0,
            used_count INTEGER DEFAULT 0,
            active INTEGER DEFAULT 1,
            created_by INTEGER,
            created_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS coupon_uses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT,
            user_id INTEGER,
            order_id INTEGER,
            used_at TEXT,
            UNIQUE(code, user_id, order_id)
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS referral_qualifications (
            invited_user_id INTEGER PRIMARY KEY,
            referrer_id INTEGER,
            order_id INTEGER UNIQUE,
            qualified_at TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS referral_rewards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            milestone INTEGER,
            amount INTEGER,
            status TEXT DEFAULT 'pending',
            created_at TEXT,
            UNIQUE(user_id, milestone)
        )
        """)

        # Migrate older database columns safely.
        migrations = {
            "users": {
                "username": "TEXT DEFAULT ''",
                "full_name": "TEXT DEFAULT ''",
                "blocked": "INTEGER DEFAULT 0",
                "approved": "INTEGER DEFAULT 0",
                "role": "TEXT DEFAULT 'user'",
                "language": "TEXT DEFAULT 'ar'",
                "referred_by": "INTEGER",
                "balance": "INTEGER DEFAULT 0",
            },
            "topups": {
                "order_code": "TEXT",
                "card_number": "TEXT",
                "photo_file_id": "TEXT",
                "reviewed_at": "TEXT",
                "completed_at": "TEXT",
                "updated_at": "TEXT",
                "reject_reason": "TEXT",
            },
        }

        for table, columns in migrations.items():
            existing = {
                r["name"]
                for r in con.execute(f"PRAGMA table_info({table})")
            }
            for col, definition in columns.items():
                if col not in existing:
                    con.execute(
                        f"ALTER TABLE {table} ADD COLUMN {col} {definition}"
                    )

        # Old database compatibility: card numbers are permanently unique.
        con.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS unique_card_number
            ON topups(card_number)
            WHERE card_number IS NOT NULL AND card_number != ''
        """)

        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_orders_user
            ON topups(user_id)
        """)

        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_orders_status
            ON topups(status)
        """)

        if ADMIN_ID:
            stamp = now()
            con.execute("""
                INSERT OR IGNORE INTO users
                (user_id, username, full_name, first_seen, last_seen,
                 approved, role)
                VALUES (?, 'owner', 'Main Owner', ?, ?, 1, 'owner')
            """, (ADMIN_ID, stamp, stamp))

            con.execute("""
                UPDATE users
                SET approved=1, blocked=0, role='owner'
                WHERE user_id=?
            """, (ADMIN_ID,))


# ==================================================
# USERS / SECURITY / PERMISSIONS
# ==================================================

def get_user(uid):
    with db() as con:
        return con.execute(
            "SELECT * FROM users WHERE user_id=?", (uid,)
        ).fetchone()


def is_owner(uid):
    return uid == ADMIN_ID and ADMIN_ID != 0


def permissions(uid):
    if is_owner(uid):
        return set(PERMISSIONS)

    with db() as con:
        row = con.execute(
            "SELECT permissions FROM managers WHERE user_id=?",
            (uid,)
        ).fetchone()

    if not row or not row["permissions"]:
        return set()

    return set(row["permissions"].split(","))


def can(uid, permission):
    return is_owner(uid) or permission in permissions(uid)


def is_admin(uid):
    return is_owner(uid) or bool(permissions(uid))


def log_action(actor, action, target=None, details=""):
    with db() as con:
        con.execute("""
            INSERT INTO admin_logs
            (actor_id, action, target_id, details, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (actor, action, target, details, now()))


def security_log(uid, event, details=""):
    with db() as con:
        con.execute("""
            INSERT INTO security_logs
            (user_id, event, details, created_at)
            VALUES (?, ?, ?, ?)
        """, (uid, event, details, now()))


def save_user(user, referrer=None):
    stamp = now()

    with db() as con:
        old = con.execute(
            "SELECT user_id FROM users WHERE user_id=?",
            (user.id,)
        ).fetchone()

        if old:
            con.execute("""
                UPDATE users
                SET username=?, full_name=?, last_seen=?
                WHERE user_id=?
            """, (
                user.username or "",
                user.full_name or "",
                stamp,
                user.id
            ))
            return False

        valid_referrer = None

        if referrer and referrer != user.id:
            ref = con.execute(
                "SELECT user_id FROM users WHERE user_id=?",
                (referrer,)
            ).fetchone()

            if ref:
                valid_referrer = referrer

        approved = 1 if is_owner(user.id) else 0

        con.execute("""
            INSERT INTO users
            (user_id, username, full_name, first_seen,
             last_seen, approved, referred_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            user.id,
            user.username or "",
            user.full_name or "",
            stamp,
            stamp,
            approved,
            valid_referrer
        ))

        return True


def allowed(uid):
    row = get_user(uid)
    return bool(row and row["approved"] and not row["blocked"])


def make_order_code(order_id):
    return f"ORD-{datetime.now().strftime('%Y%m%d')}-{order_id:06d}"


# ==================================================
# LANGUAGE
# ==================================================

TEXTS = {
    "ar": {
        "welcome": "أهلاً بك في بوت الشحن 💳",
        "pending": "حسابك بانتظار موافقة الإدارة.",
        "blocked": "حسابك موقوف. تواصل مع الإدارة.",
        "menu": "اختر الخدمة المطلوبة:",
        "card": "أرسل رقم بطاقة آسيا الآن:",
        "photo": "أرسل صورة واضحة لبطاقة آسيا:",
        "received": "تم استلام طلبك ورقمه",
        "support": "اكتب رسالتك للدعم الفني:",
        "cancel": "تم إلغاء العملية.",
    },
    "en": {
        "welcome": "Welcome to the recharge bot 💳",
        "pending": "Your account is awaiting admin approval.",
        "blocked": "Your account is blocked. Contact support.",
        "menu": "Choose a service:",
        "card": "Send your Asia card number:",
        "photo": "Send a clear photo of your Asia card:",
        "received": "Your order was received. Order number:",
        "support": "Write your message to technical support:",
        "cancel": "Operation cancelled.",
    }
}


def lang(uid):
    row = get_user(uid)
    return row["language"] if row and row["language"] in TEXTS else "ar"


def tr(uid, key):
    return TEXTS[lang(uid)].get(key, TEXTS["ar"].get(key, key))


# ==================================================
# KEYBOARDS
# ==================================================

def user_keyboard(uid):
    language_buttons = [
        InlineKeyboardButton("🇮🇶 العربية", callback_data="lang:ar"),
        InlineKeyboardButton("🇬🇧 English", callback_data="lang:en")
    ]

    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💳 طلب شحن آسيا", callback_data="order:start")],
        [InlineKeyboardButton("📋 طلباتي وتتبع الطلب", callback_data="orders")],
        [InlineKeyboardButton("🎧 الدعم الفني", callback_data="support:start")],
        [InlineKeyboardButton("↩️ استرجاع أو تعويض", callback_data="refund:start")],
        [InlineKeyboardButton("⭐ تقييم الخدمة", callback_data="rating:list")],
        [InlineKeyboardButton("👥 دعوة الأصدقاء", callback_data="referrals")],
        [InlineKeyboardButton("🎟️ أكواد الخصم", callback_data="coupons")],
        language_buttons
    ])


def admin_keyboard(uid):
    rows = []

    items = [
        ("stats", "📊 الإحصائيات", "admin:stats"),
        ("pending", "📥 طلبات الشحن", "admin:pending"),
        ("users", "👥 المستخدمون", "admin:users"),
        ("logs", "📜 سجل العمليات", "admin:logs"),
        ("coupons", "🎟️ أكواد الخصم", "admin:coupons"),
        ("referrals", "👥 الدعوات والمكافآت", "admin:referrals"),
        ("support", "🎧 الدعم الفني", "admin:support"),
        ("refunds", "↩️ طلبات الاسترجاع", "admin:refunds"),
    ]

    for permission, title, callback in items:
        if can(uid, permission):
            rows.append([
                InlineKeyboardButton(title, callback_data=callback)
            ])

    if is_owner(uid):
        rows.extend([
            [InlineKeyboardButton(
                "🛡️ إدارة المديرين",
                callback_data="owner:managers"
            )],
            [InlineKeyboardButton(
                "🆕 طلبات انضمام المستخدمين",
                callback_data="admin:unapproved"
            )],
            [InlineKeyboardButton(
                "📢 إرسال إشعار جماعي",
                callback_data="owner:broadcast"
            )]
        ])

    return InlineKeyboardMarkup(rows)


def review_keyboard(order_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "✅ قبول",
            callback_data=f"order:approve:{order_id}"
        ),
        InlineKeyboardButton(
            "❌ رفض",
            callback_data=f"order:reject:{order_id}"
        )
    ]])


def complete_keyboard(order_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "📦 تأكيد إتمام الشحن",
            callback_data=f"order:complete:{order_id}"
        )
    ]])


# ==================================================
# START / CANCEL
# ==================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    user = update.effective_user
    referrer = None

    if context.args and context.args[0].startswith("ref_"):
        try:
            referrer = int(context.args[0][4:])
        except ValueError:
            pass

    new_user = save_user(user, referrer)

    if new_user and ADMIN_ID:
        try:
            await context.bot.send_message(
                ADMIN_ID,
                "🆕 مستخدم جديد ينتظر الموافقة\n"
                f"الاسم: {user.full_name}\n"
                f"المعرف: @{user.username or '-'}\n"
                f"ID: {user.id}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "✅ قبول",
                        callback_data=f"user:approve:{user.id}"
                    ),
                    InlineKeyboardButton(
                        "🚫 حظر",
                        callback_data=f"user:block:{user.id}"
                    )
                ]])
            )
        except Exception:
            logger.exception("New user notification failed")

    row = get_user(user.id)

    if row["blocked"]:
        await update.message.reply_text(tr(user.id, "blocked"))
        return

    if is_admin(user.id):
        await update.message.reply_text(
            "🛡️ لوحة التحكم",
            reply_markup=admin_keyboard(user.id)
        )
        return

    if not row["approved"]:
        await update.message.reply_text(tr(user.id, "pending"))
        return

    await update.message.reply_text(
        tr(user.id, "welcome") + "\n" + tr(user.id, "menu"),
        reply_markup=ReplyKeyboardRemove()
    )

    await update.message.reply_text(
        "الخدمات:",
        reply_markup=user_keyboard(user.id)
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    uid = update.effective_user.id

    await update.message.reply_text(
        tr(uid, "cancel"),
        reply_markup=admin_keyboard(uid) if is_admin(uid)
        else user_keyboard(uid)
    )


# ==================================================
# ORDER CREATION / ANTI FRAUD
# ==================================================

async def create_order(update, context, card=None, photo=None):
    user = update.effective_user

    if not allowed(user.id) and not is_admin(user.id):
        await update.effective_message.reply_text(
            "حسابك غير مفعل أو محظور."
        )
        return

    card = re.sub(r"\s+", "", card or "")

    if card:
        if not 5 <= len(card) <= 100:
            await update.effective_message.reply_text(
                "رقم البطاقة غير صحيح. أعد الإرسال."
            )
            return

        with db() as con:
            duplicate = con.execute("""
                SELECT id, user_id, status
                FROM topups
                WHERE card_number=?
                LIMIT 1
            """, (card,)).fetchone()

        if duplicate:
            security_log(
                user.id,
                "duplicate_card_attempt",
                f"existing_order={duplicate['id']}"
            )

            await update.effective_message.reply_text(
                "❌ تم رفض الطلب. رقم البطاقة مستخدم أو سبق تسجيله.\n"
                "تم تسجيل محاولة الاستخدام لحماية النظام."
            )

            if ADMIN_ID:
                await context.bot.send_message(
                    ADMIN_ID,
                    "⚠️ محاولة استخدام بطاقة مكررة\n"
                    f"المستخدم: {user.id}\n"
                    f"الطلب السابق: #{duplicate['id']}\n"
                    f"التاريخ: {now()}"
                )
            return

    stamp = now()

    try:
        with db() as con:
            cur = con.execute("""
                INSERT INTO topups
                (user_id, username, card_number, photo_file_id,
                 status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)
            """, (
                user.id,
                user.username or user.full_name,
                card or None,
                photo,
                stamp,
                stamp
            ))

            order_id = cur.lastrowid
            code = make_order_code(order_id)

            con.execute(
                "UPDATE topups SET order_code=? WHERE id=?",
                (code, order_id)
            )

    except sqlite3.IntegrityError:
        security_log(user.id, "duplicate_order_blocked", card or "photo")
        await update.effective_message.reply_text(
            "هذه البطاقة مسجلة سابقاً. لم يتم إنشاء طلب جديد."
        )
        return

    caption = (
        "🆕 طلب شحن جديد\n\n"
        f"رقم الطلب: {code}\n"
        f"Telegram ID: {user.id}\n"
        f"الاسم: {user.full_name}\n"
        f"اسم المستخدم: @{user.username or '-'}\n"
        f"رقم البطاقة: {card or 'صورة بطاقة'}\n"
        f"التاريخ والوقت: {stamp}\n"
        "الحالة: قيد المراجعة"
    )

    try:
        if photo:
            await context.bot.send_photo(
                ADMIN_ID,
                photo=photo,
                caption=caption,
                reply_markup=review_keyboard(order_id)
            )
        else:
            await context.bot.send_message(
                ADMIN_ID,
                caption,
                reply_markup=review_keyboard(order_id)
            )

    except Exception:
        logger.exception("Admin notification failed")

    log_action(user.id, "order_created", user.id, code)

    context.user_data.clear()

    await update.effective_message.reply_text(
        f"✅ تم استلام طلبك.\n"
        f"رقم الطلب: {code}\n"
        "الحالة: قيد المراجعة.\n"
        "يمكنك متابعة الطلب من قائمة طلباتي.",
        reply_markup=user_keyboard(user.id)
    )


# ==================================================
# SUPPORT
# ==================================================

async def create_support_ticket(update, context, message):
    uid = update.effective_user.id

    with db() as con:
        cur = con.execute("""
            INSERT INTO support_tickets
            (user_id, message, status, created_at)
            VALUES (?, ?, 'open', ?)
        """, (uid, message, now()))

        ticket_id = cur.lastrowid

    await update.message.reply_text(
        f"🎧 تم فتح تذكرة الدعم رقم #{ticket_id}.\n"
        "سيتم الرد عليك من الإدارة."
    )

    if ADMIN_ID:
        await context.bot.send_message(
            ADMIN_ID,
            f"🎧 تذكرة دعم جديدة #{ticket_id}\n"
            f"المستخدم: {uid}\n"
            f"الرسالة:\n{message}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "🔒 إغلاق التذكرة",
                    callback_data=f"support:close:{ticket_id}"
                ),
                InlineKeyboardButton(
                    "↩️ رد",
                    callback_data=f"support:reply:{ticket_id}"
                )
            ]])
        )


async def show_support(message):
    with db() as con:
        rows = con.execute("""
            SELECT * FROM support_tickets
            WHERE status='open'
            ORDER BY id DESC LIMIT 20
        """).fetchall()

    if not rows:
        await message.reply_text("لا توجد تذاكر دعم مفتوحة.")
        return

    for r in rows:
        await message.reply_text(
            f"🎧 تذكرة #{r['id']}\n"
            f"المستخدم: {r['user_id']}\n"
            f"التاريخ: {r['created_at']}\n"
            f"الرسالة: {r['message']}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "🔒 إغلاق",
                    callback_data=f"support:close:{r['id']}"
                ),
                InlineKeyboardButton(
                    "↩️ رد",
                    callback_data=f"support:reply:{r['id']}"
                )
            ]])
        )


# ==================================================
# REFUND / COMPENSATION
# ==================================================

async def show_refund_orders(message, uid):
    with db() as con:
        rows = con.execute("""
            SELECT id, order_code, status
            FROM topups
            WHERE user_id=? AND status IN ('completed','rejected')
            ORDER BY id DESC LIMIT 10
        """, (uid,)).fetchall()

    if not rows:
        await message.reply_text(
            "لا توجد طلبات مؤهلة لطلب الاسترجاع حالياً."
        )
        return

    buttons_list = []

    for row in rows:
        buttons_list.append([InlineKeyboardButton(
            f"{row['order_code']} - {row['status']}",
            callback_data=f"refund:order:{row['id']}"
        )])

    await message.reply_text(
        "اختر الطلب الذي تريد تقديم طلب استرجاع أو تعويض عنه:",
        reply_markup=InlineKeyboardMarkup(buttons_list)
    )


async def create_refund(update, context, reason):
    uid = update.effective_user.id
    order_id = context.user_data.get("refund_order")

    with db() as con:
        order = con.execute("""
            SELECT * FROM topups WHERE id=? AND user_id=?
        """, (order_id, uid)).fetchone()

        if not order:
            await update.message.reply_text("الطلب غير موجود.")
            return

        old = con.execute("""
            SELECT id FROM refunds
            WHERE order_id=? AND status='pending'
        """, (order_id,)).fetchone()

        if old:
            await update.message.reply_text(
                "يوجد طلب استرجاع مفتوح لهذا الطلب بالفعل."
            )
            return

        cur = con.execute("""
            INSERT INTO refunds
            (user_id, order_id, reason, status, created_at)
            VALUES (?, ?, ?, 'pending', ?)
        """, (uid, order_id, reason, now()))

        refund_id = cur.lastrowid

    context.user_data.clear()

    await update.message.reply_text(
        f"✅ تم إرسال طلبك رقم #{refund_id} للإدارة."
    )

    if ADMIN_ID:
        await context.bot.send_message(
            ADMIN_ID,
            f"↩️ طلب استرجاع جديد #{refund_id}\n"
            f"رقم الطلب: {order['order_code']}\n"
            f"المستخدم: {uid}\n"
            f"السبب: {reason}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "✅ قبول",
                    callback_data=f"refund:approve:{refund_id}"
                ),
                InlineKeyboardButton(
                    "❌ رفض",
                    callback_data=f"refund:reject:{refund_id}"
                )
            ]])
        )


# ==================================================
# RATINGS
# ==================================================

async def show_rating_orders(message, uid):
    with db() as con:
        rows = con.execute("""
            SELECT id, order_code
            FROM topups
            WHERE user_id=? AND status='completed'
              AND id NOT IN (SELECT order_id FROM ratings)
            ORDER BY id DESC LIMIT 10
        """, (uid,)).fetchall()

    if not rows:
        await message.reply_text(
            "لا توجد طلبات مكتملة تحتاج إلى تقييم."
        )
        return

    buttons_list = []

    for row in rows:
        buttons_list.append([InlineKeyboardButton(
            f"⭐ تقييم {row['order_code']}",
            callback_data=f"rating:order:{row['id']}"
        )])

    await message.reply_text(
        "اختر الطلب الذي تريد تقييمه:",
        reply_markup=InlineKeyboardMarkup(buttons_list)
    )


async def save_rating(update, context, stars):
    uid = update.effective_user.id
    order_id = context.user_data.get("rating_order")

    with db() as con:
        order = con.execute("""
            SELECT id FROM topups
            WHERE id=? AND user_id=? AND status='completed'
        """, (order_id, uid)).fetchone()

        if not order:
            await update.callback_query.message.reply_text(
                "الطلب غير صالح للتقييم."
            )
            return

        try:
            con.execute("""
                INSERT INTO ratings
                (order_id, user_id, stars, created_at)
                VALUES (?, ?, ?, ?)
            """, (order_id, uid, stars, now()))
        except sqlite3.IntegrityError:
            await update.callback_query.message.reply_text(
                "سبق أن قيّمت هذا الطلب."
            )
            return

    context.user_data.clear()

    await update.callback_query.message.reply_text(
        f"شكراً لك ⭐ تم تسجيل تقييمك: {stars}/5"
    )


# ==================================================
# REFERRALS
# ==================================================

async def referral_dashboard(message, context, uid):
    bot = await context.bot.get_me()
    link = f"https://t.me/{bot.username}?start=ref_{uid}"

    with db() as con:
        invited = con.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by=?",
            (uid,)
        ).fetchone()[0]

        qualified = con.execute(
            "SELECT COUNT(*) FROM referral_qualifications WHERE referrer_id=?",
            (uid,)
        ).fetchone()[0]

        rewards = con.execute("""
            SELECT COALESCE(SUM(amount),0)
            FROM referral_rewards
            WHERE user_id=? AND status='approved'
        """, (uid,)).fetchone()[0]

    await message.reply_text(
        "👥 نظام الدعوات\n\n"
        f"رابطك:\n{link}\n\n"
        f"المسجلون من رابطك: {invited}\n"
        f"المؤهلون بعد الشحن: {qualified}\n"
        f"المكافآت المعتمدة: {rewards:,}\n\n"
        "مكافأة 5,000 رصيد بعد كل 10 أصدقاء مؤهلين، "
        "بعد مراجعة وموافقة المدير.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "📤 مشاركة الرابط",
                url=f"https://t.me/share/url?url={link}"
            )
        ]])
    )


async def qualify_referral(uid, order_id, context):
    with db() as con:
        user = con.execute(
            "SELECT referred_by FROM users WHERE user_id=?",
            (uid,)
        ).fetchone()

        if not user or not user["referred_by"]:
            return

        referrer = user["referred_by"]

        cur = con.execute("""
            INSERT OR IGNORE INTO referral_qualifications
            (invited_user_id, referrer_id, order_id, qualified_at)
            VALUES (?, ?, ?, ?)
        """, (uid, referrer, order_id, now()))

        if cur.rowcount != 1:
            return

        count = con.execute("""
            SELECT COUNT(*) FROM referral_qualifications
            WHERE referrer_id=?
        """, (referrer,)).fetchone()[0]

        if count > 0 and count % 10 == 0:
            milestone = count // 10

            con.execute("""
                INSERT OR IGNORE INTO referral_rewards
                (user_id, milestone, amount, status, created_at)
                VALUES (?, ?, ?, 'pending', ?)
            """, (referrer, milestone, REWARD_PER_10, now()))

            await context.bot.send_message(
                referrer,
                f"🎉 وصلت إلى {count} أصدقاء مؤهلين.\n"
                "تم إرسال مكافأتك إلى الإدارة للمراجعة."
            )


# ==================================================
# ADMIN ORDER REVIEW
# ==================================================

async def order_review(query, context, action):
    order_id = int(query.data.rsplit(":", 1)[1])

    with db() as con:
        row = con.execute(
            "SELECT * FROM topups WHERE id=?",
            (order_id,)
        ).fetchone()

        if not row or row["status"] != "pending":
            await query.message.reply_text(
                "الطلب غير موجود أو تمت معالجته سابقاً."
            )
            return

        status = "approved" if action == "approve" else "rejected"

        con.execute("""
            UPDATE topups
            SET status=?, reviewed_at=?, updated_at=?
            WHERE id=? AND status='pending'
        """, (status, now(), now(), order_id))

    log_action(query.from_user.id, f"order_{status}", row["user_id"])

    if status == "approved":
        await query.edit_message_reply_markup(
            reply_markup=complete_keyboard(order_id)
        )
        notice = (
            f"✅ تمت الموافقة على طلبك {row['order_code']}.\n"
            "الشحن بانتظار التنفيذ."
        )
    else:
        await query.edit_message_reply_markup(reply_markup=None)
        notice = (
            f"❌ تم رفض طلبك {row['order_code']}.\n"
            "يمكنك التواصل مع الدعم الفني."
        )

    await context.bot.send_message(row["user_id"], notice)
    await query.message.reply_text("تم تحديث حالة الطلب.")


async def complete_order(query, context):
    order_id = int(query.data.rsplit(":", 1)[1])

    with db() as con:
        row = con.execute(
            "SELECT * FROM topups WHERE id=?",
            (order_id,)
        ).fetchone()

        if not row or row["status"] != "approved":
            await query.message.reply_text(
                "الطلب غير موجود أو غير مقبول."
            )
            return

        con.execute("""
            UPDATE topups
            SET status='completed', completed_at=?, updated_at=?
            WHERE id=? AND status='approved'
        """, (now(), now(), order_id))

    log_action(query.from_user.id, "order_completed", row["user_id"])

    await context.bot.send_message(
        row["user_id"],
        f"📦 اكتمل شحن طلبك {row['order_code']} بنجاح.\n"
        "شكراً لاستخدامك خدماتنا.",
        reply_markup=user_keyboard(row["user_id"])
    )

    await qualify_referral(row["user_id"], order_id, context)

    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text("✅ تم تأكيد إتمام الشحن.")


# ==================================================
# ADMIN VIEWS
# ==================================================

async def show_pending(message):
    with db() as con:
        rows = con.execute("""
            SELECT * FROM topups
            WHERE status IN ('pending','approved')
            ORDER BY id DESC LIMIT 20
        """).fetchall()

    if not rows:
        await message.reply_text("لا توجد طلبات حالياً.")
        return

    for row in rows:
        caption = (
            f"📦 {row['order_code']}\n"
            f"المستخدم: {row['user_id']}\n"
            f"البطاقة: {row['card_number'] or 'صورة'}\n"
            f"التاريخ: {row['created_at']}\n"
            f"الحالة: {row['status']}"
        )

        markup = (
            review_keyboard(row["id"])
            if row["status"] == "pending"
            else complete_keyboard(row["id"])
        )

        if row["photo_file_id"]:
            await message.reply_photo(
                row["photo_file_id"],
                caption=caption,
                reply_markup=markup
            )
        else:
            await message.reply_text(
                caption,
                reply_markup=markup
            )


async def show_stats(message):
    with db() as con:
        total = con.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        pending = con.execute(
            "SELECT COUNT(*) FROM topups WHERE status='pending'"
        ).fetchone()[0]

        completed = con.execute(
            "SELECT COUNT(*) FROM topups WHERE status='completed'"
        ).fetchone()[0]

        blocked = con.execute(
            "SELECT COUNT(*) FROM users WHERE blocked=1"
        ).fetchone()[0]

        tickets = con.execute(
            "SELECT COUNT(*) FROM support_tickets WHERE status='open'"
        ).fetchone()[0]

        refunds = con.execute(
            "SELECT COUNT(*) FROM refunds WHERE status='pending'"
        ).fetchone()[0]

    await message.reply_text(
        "📊 إحصائيات البوت\n\n"
        f"👥 المستخدمون: {total}\n"
        f"📥 الطلبات المعلقة: {pending}\n"
        f"📦 الطلبات المكتملة: {completed}\n"
        f"🚫 المحظورون: {blocked}\n"
        f"🎧 تذاكر الدعم المفتوحة: {tickets}\n"
        f"↩️ طلبات الاسترجاع المعلقة: {refunds}"
    )


async def show_users(message):
    with db() as con:
        rows = con.execute("""
            SELECT user_id, full_name, username, approved, blocked
            FROM users
            ORDER BY last_seen DESC LIMIT 25
        """).fetchall()

    if not rows:
        await message.reply_text("لا يوجد مستخدمون.")
        return

    for row in rows:
        await message.reply_text(
            f"👤 {row['full_name']}\n"
            f"ID: {row['user_id']}\n"
            f"الموافقة: {'نعم' if row['approved'] else 'لا'}\n"
            f"الحظر: {'نعم' if row['blocked'] else 'لا'}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "قبول",
                    callback_data=f"user:approve:{row['user_id']}"
                ),
                InlineKeyboardButton(
                    "حظر / فك الحظر",
                    callback_data=f"user:block:{row['user_id']}"
                )
            ]])
        )


async def show_logs(message):
    with db() as con:
        rows = con.execute("""
            SELECT * FROM admin_logs
            ORDER BY id DESC LIMIT 20
        """).fetchall()

        security = con.execute("""
            SELECT * FROM security_logs
            ORDER BY id DESC LIMIT 10
        """).fetchall()

    lines = ["📜 سجل الإدارة"]

    for r in rows:
        lines.append(
            f"#{r['id']} | {r['action']} | "
            f"{r['actor_id']} | {r['created_at']}"
        )

    lines.append("\n🛡️ محاولات الأمان")

    for r in security:
        lines.append(
            f"{r['event']} | المستخدم {r['user_id']} | "
            f"{r['created_at']}"
        )

    await message.reply_text("\n".join(lines)[:4000])


async def show_refunds(message):
    with db() as con:
        rows = con.execute("""
            SELECT * FROM refunds
            WHERE status='pending'
            ORDER BY id DESC LIMIT 20
        """).fetchall()

    if not rows:
        await message.reply_text("لا توجد طلبات استرجاع.")
        return

    for row in rows:
        await message.reply_text(
            f"↩️ طلب استرجاع #{row['id']}\n"
            f"المستخدم: {row['user_id']}\n"
            f"الطلب: #{row['order_id']}\n"
            f"السبب: {row['reason']}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "✅ قبول",
                    callback_data=f"refund:approve:{row['id']}"
                ),
                InlineKeyboardButton(
                    "❌ رفض",
                    callback_data=f"refund:reject:{row['id']}"
                )
            ]])
        )


async def show_unapproved(message):
    with db() as con:
        rows = con.execute("""
            SELECT * FROM users
            WHERE approved=0 AND blocked=0
            ORDER BY first_seen DESC LIMIT 25
        """).fetchall()

    if not rows:
        await message.reply_text("لا يوجد مستخدمون بانتظار الموافقة.")
        return

    for row in rows:
        await message.reply_text(
            f"🆕 {row['full_name']}\nID: {row['user_id']}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "✅ قبول",
                    callback_data=f"user:approve:{row['user_id']}"
                ),
                InlineKeyboardButton(
                    "🚫 حظر",
                    callback_data=f"user:block:{row['user_id']}"
                )
            ]])
        )


# ==================================================
# REFUND ADMIN DECISION
# ==================================================

async def refund_decision(query, context, action):
    refund_id = int(query.data.rsplit(":", 1)[1])

    with db() as con:
        row = con.execute(
            "SELECT * FROM refunds WHERE id=?",
            (refund_id,)
        ).fetchone()

        if not row or row["status"] != "pending":
            await query.message.reply_text(
                "تمت معالجة الطلب مسبقاً."
            )
            return

        status = "approved" if action == "approve" else "rejected"

        con.execute("""
            UPDATE refunds
            SET status=?, manager_id=?, manager_reason=?, reviewed_at=?
            WHERE id=? AND status='pending'
        """, (
            status,
            query.from_user.id,
            "قرار الإدارة",
            now(),
            refund_id
        ))

    await context.bot.send_message(
        row["user_id"],
        f"نتيجة طلب الاسترجاع #{refund_id}: "
        f"{'تمت الموافقة' if status == 'approved' else 'تم الرفض'}."
    )

    log_action(query.from_user.id, f"refund_{status}", row["user_id"])

    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text("تم تسجيل القرار.")


# ==================================================
# MANAGER PERMISSIONS
# ==================================================

async def setmanager(update, context):
    uid = update.effective_user.id

    if not is_owner(uid):
        await update.message.reply_text("للمدير الرئيسي فقط.")
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "الصيغة:\n"
            "/setmanager USER_ID stats,pending,users,block,logs,"
            "coupons,referrals,support,refunds"
        )
        return

    try:
        target = int(context.args[0])
    except ValueError:
        await update.message.reply_text("رقم المستخدم غير صحيح.")
        return

    if not get_user(target) or target == ADMIN_ID:
        await update.message.reply_text("المستخدم غير موجود أو غير صالح.")
        return

    selected = {
        x.strip() for x in context.args[1].split(",") if x.strip()
    }

    if not selected.issubset(PERMISSIONS):
        await update.message.reply_text("توجد صلاحية غير صحيحة.")
        return

    with db() as con:
        con.execute("""
            INSERT INTO managers(user_id, permissions)
            VALUES (?, ?)
            ON CONFLICT(user_id)
            DO UPDATE SET permissions=excluded.permissions
        """, (target, ",".join(sorted(selected))))

        con.execute("""
            UPDATE users SET role='manager', approved=1
            WHERE user_id=?
        """, (target,))

    log_action(uid, "manager_updated", target, ",".join(selected))

    await update.message.reply_text("✅ تم تحديث صلاحيات المدير.")


async def removemanager(update, context):
    uid = update.effective_user.id

    if not is_owner(uid) or not context.args:
        await update.message.reply_text(
            "الصيغة: /removemanager USER_ID"
        )
        return

    try:
        target = int(context.args[0])
    except ValueError:
        await update.message.reply_text("رقم غير صحيح.")
        return

    with db() as con:
        con.execute("DELETE FROM managers WHERE user_id=?", (target,))
        con.execute(
            "UPDATE users SET role='user' WHERE user_id=?",
            (target,)
        )

    log_action(uid, "manager_removed", target)

    await update.message.reply_text("تمت إزالة صلاحيات المدير.")


# ==================================================
# COUPONS
# ==================================================

async def create_coupon(update, context, value):
    if not can(update.effective_user.id, "coupons"):
        await update.message.reply_text("ليس لديك صلاحية.")
        return

    parts = [p.strip() for p in value.split("|")]

    if len(parts) != 5:
        await update.message.reply_text(
            "الصيغة:\n"
            "CODE|percent أو fixed|القيمة|الأيام|عدد الاستخدامات\n"
            "مثال:\nWEEK10|percent|10|7|100"
        )
        return

    code, kind, amount, days, maximum = parts

    try:
        amount = float(amount)
        days = int(days)
        maximum = int(maximum)
    except ValueError:
        await update.message.reply_text("القيم غير صحيحة.")
        return

    if (
        not code.isalnum()
        or kind not in ("percent", "fixed")
        or amount <= 0
        or days <= 0
        or maximum < 0
        or (kind == "percent" and amount > 100)
    ):
        await update.message.reply_text("بيانات الكود غير صالحة.")
        return

    expires = (
        datetime.now(timezone.utc) + timedelta(days=days)
    ).isoformat(timespec="seconds")

    try:
        with db() as con:
            con.execute("""
                INSERT INTO coupons
                (code, discount_type, discount_value, expires_at,
                 max_uses, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                code.upper(),
                kind,
                amount,
                expires,
                maximum,
                update.effective_user.id,
                now()
            ))
    except sqlite3.IntegrityError:
        await update.message.reply_text("الكود موجود مسبقاً.")
        return

    log_action(update.effective_user.id, "coupon_created", None, code)

    await update.message.reply_text("✅ تم إنشاء الكود.")


async def disable_coupon(update, context):
    uid = update.effective_user.id

    if not can(uid, "coupons") or not context.args:
        await update.message.reply_text(
            "الصيغة: /disablecoupon CODE"
        )
        return

    code = context.args[0].upper()

    with db() as con:
        changed = con.execute(
            "UPDATE coupons SET active=0 WHERE code=?",
            (code,)
        ).rowcount

    await update.message.reply_text(
        "تم إيقاف الكود." if changed else "الكود غير موجود."
    )


async def show_coupons(message):
    with db() as con:
        rows = con.execute("""
            SELECT * FROM coupons
            WHERE active=1 AND expires_at>=?
            ORDER BY created_at DESC
        """, (now(),)).fetchall()

    if not rows:
        await message.reply_text("لا توجد أكواد فعالة.")
        return

    lines = ["🎟️ أكواد الخصم المتاحة:"]

    for row in rows:
        discount = (
            f"{row['discount_value']}%"
            if row["discount_type"] == "percent"
            else str(row["discount_value"])
        )
        lines.append(
            f"\nالكود: {row['code']}\n"
            f"الخصم: {discount}\n"
            f"الصلاحية: {row['expires_at']}"
        )

    await message.reply_text("\n".join(lines))


# ==================================================
# BROADCAST
# ==================================================

async def broadcast(update, context, content):
    if not is_owner(update.effective_user.id):
        return

    with db() as con:
        rows = con.execute("""
            SELECT user_id FROM users
            WHERE approved=1 AND blocked=0 AND user_id!=?
        """, (ADMIN_ID,)).fetchall()

    sent = failed = 0

    for row in rows:
        try:
            await context.bot.send_message(
                row["user_id"],
                "📢 إشعار من الإدارة\n\n" + content
            )
            sent += 1
        except Exception:
            failed += 1

    log_action(ADMIN_ID, "broadcast", None, content[:300])

    await update.message.reply_text(
        f"انتهى الإرسال.\nتم: {sent}\nفشل: {failed}"
    )


# ==================================================
# MESSAGE HANDLER
# ==================================================

async def receive_text(update, context):
    user = update.effective_user
    uid = user.id
    value = (update.message.text or "").strip()
    state = context.user_data.get("state")

    row = get_user(uid)

    if not row:
        await update.message.reply_text("أرسل /start أولاً.")
        return

    if row["blocked"]:
        await update.message.reply_text(tr(uid, "blocked"))
        return

    if not row["approved"] and not is_admin(uid):
        await update.message.reply_text(tr(uid, "pending"))
        return

    if state == STATES["card"]:
        await create_order(update, context, card=value)
        return

    if state == STATES["support"]:
        await create_support_ticket(update, context, value)
        context.user_data.clear()
        return

    if state == STATES["refund"]:
        await create_refund(update, context, value)
        return

    if state == STATES["coupon"]:
        code = value.upper()

        with db() as con:
            coupon = con.execute("""
                SELECT * FROM coupons
                WHERE code=? AND active=1
            """, (code,)).fetchone()

        if (
            not coupon
            or coupon["expires_at"] < now()
            or (
                coupon["max_uses"] > 0
                and coupon["used_count"] >= coupon["max_uses"]
            )
        ):
            await update.message.reply_text("الكود غير صالح أو منتهي.")
            return

        context.user_data.pop("state", None)
        context.user_data["coupon_code"] = code

        await update.message.reply_text(
            "تم تسجيل الكود لطلبك القادم. "
            "قيمة الخصم تحتاج إلى تحديد أسعار الباقات قبل تطبيقها."
        )
        return

    if state == STATES["broadcast"] and is_owner(uid):
        context.user_data.clear()
        await broadcast(update, context, value)
        return

    if state == "support_reply" and is_admin(uid):
        ticket_id = context.user_data.get("ticket_id")

        with db() as con:
            ticket = con.execute(
                "SELECT * FROM support_tickets WHERE id=?",
                (ticket_id,)
            ).fetchone()

        if ticket:
            await context.bot.send_message(
                ticket["user_id"],
                f"🎧 رد الدعم على تذكرتك #{ticket_id}:\n\n{value}"
            )

        context.user_data.clear()
        await update.message.reply_text("تم إرسال الرد.")
        return

    await update.message.reply_text(
        "استخدم أزرار القائمة أو أرسل /start."
    )


async def receive_photo(update, context):
    uid = update.effective_user.id

    if not allowed(uid) and not is_admin(uid):
        await update.message.reply_text("حسابك غير مفعل.")
        return

    if context.user_data.get("state") != STATES["photo"]:
        await update.message.reply_text(
            "ابدأ طلب الشحن أولاً من القائمة."
        )
        return

    photo_id = update.message.photo[-1].file_id

    await create_order(update, context, photo=photo_id)


# ==================================================
# CALLBACK ROUTER
# ==================================================

async def buttons(update, context):
    query = update.callback_query
    await query.answer()

    uid = query.from_user.id
    data = query.data or ""

    row = get_user(uid)

    if row and row["blocked"]:
        await query.message.reply_text("حسابك موقوف.")
        return

    if row and not row["approved"] and not is_admin(uid):
        if not data.startswith("user:approve:"):
            await query.message.reply_text("حسابك بانتظار الموافقة.")
            return

    # Main menu
    if data == "order:start":
        context.user_data.clear()
        context.user_data["state"] = STATES["card"]

        await query.message.reply_text(
            "💳 أرسل رقم بطاقة آسيا أو اختر إرسال صورة البطاقة:",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "📸 إرسال صورة البطاقة",
                    callback_data="order:photo"
                )
            ]])
        )
        return

    if data == "order:photo":
        context.user_data["state"] = STATES["photo"]
        await query.message.reply_text(tr(uid, "photo"))
        return

    if data == "orders":
        with db() as con:
            rows = con.execute("""
                SELECT * FROM topups
                WHERE user_id=?
                ORDER BY id DESC LIMIT 10
            """, (uid,)).fetchall()

        if not rows:
            await query.message.reply_text("لا توجد طلبات.")
            return

        labels = {
            "pending": "قيد المراجعة",
            "approved": "مقبول بانتظار الشحن",
            "rejected": "مرفوض",
            "completed": "مكتمل"
        }

        for r in rows:
            await query.message.reply_text(
                f"📦 {r['order_code']}\n"
                f"الحالة: {labels.get(r['status'], r['status'])}\n"
                f"تاريخ الطلب: {r['created_at']}\n"
                f"آخر تحديث: {r['updated_at'] or r['created_at']}\n"
                f"تاريخ المراجعة: {r['reviewed_at'] or '-'}\n"
                f"تاريخ الاكتمال: {r['completed_at'] or '-'}"
            )
        return

    # Support
    if data == "support:start":
        context.user_data.clear()
        context.user_data["state"] = STATES["support"]
        await query.message.reply_text(tr(uid, "support"))
        return

    if data == "admin:support":
        if can(uid, "support"):
            await show_support(query.message)
        return

    if data.startswith("support:close:"):
        if not can(uid, "support"):
            return

        ticket_id = int(data.rsplit(":", 1)[1])

        with db() as con:
            con.execute("""
                UPDATE support_tickets
                SET status='closed', closed_at=?
                WHERE id=? AND status='open'
            """, (now(), ticket_id))

        await query.message.reply_text("تم إغلاق التذكرة.")
        await query.edit_message_reply_markup(reply_markup=None)
        return

    if data.startswith("support:reply:"):
        if not can(uid, "support"):
            return

        ticket_id = int(data.rsplit(":", 1)[1])
        context.user_data["state"] = "support_reply"
        context.user_data["ticket_id"] = ticket_id

        await query.message.reply_text(
            f"أرسل ردك على تذكرة #{ticket_id}:"
        )
        return

    # Refunds
    if data == "refund:start":
        await show_refund_orders(query.message, uid)
        return

    if data.startswith("refund:order:"):
        order_id = int(data.rsplit(":", 1)[1])
        context.user_data["refund_order"] = order_id
        context.user_data["state"] = STATES["refund"]

        await query.message.reply_text(
            "اكتب سبب طلب الاسترجاع أو التعويض:"
        )
        return

    if data == "admin:refunds":
        if can(uid, "refunds"):
            await show_refunds(query.message)
        return

    if data.startswith("refund:approve:") or data.startswith("refund:reject:"):
        if not can(uid, "refunds"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return

        await refund_decision(
            query,
            context,
            "approve" if ":approve:" in data else "reject"
        )
        return

    # Ratings
    if data == "rating:list":
        await show_rating_orders(query.message, uid)
        return

    if data.startswith("rating:order:"):
        order_id = int(data.rsplit(":", 1)[1])
        context.user_data["rating_order"] = order_id

        buttons_list = [
            InlineKeyboardButton(
                f"{n} ⭐",
                callback_data=f"rating:save:{n}"
            )
            for n in range(1, 6)
        ]

        await query.message.reply_text(
            "اختر تقييمك للخدمة:",
            reply_markup=InlineKeyboardMarkup([buttons_list])
        )
        return

    if data.startswith("rating:save:"):
        stars = int(data.rsplit(":", 1)[1])

        if 1 <= stars <= 5:
            await save_rating(update, context, stars)
        return

    # Language
    if data.startswith("lang:"):
        selected = data.split(":")[1]

        if selected not in ("ar", "en"):
            return

        with db() as con:
            con.execute(
                "UPDATE users SET language=? WHERE user_id=?",
                (selected, uid)
            )

        await query.message.reply_text(
            "تم تغيير اللغة." if selected == "ar"
            else "Language updated."
        )
        return

    # Referrals
    if data == "referrals":
        await referral_dashboard(query.message, context, uid)
        return

    # Coupons
    if data == "coupons":
        await show_coupons(query.message)
        return

    # Admin home
    if data == "admin:home":
        if is_admin(uid):
            await query.message.reply_text(
                "🛡️ لوحة الإدارة",
                reply_markup=admin_keyboard(uid)
            )
        return

    if data == "admin:stats":
        if can(uid, "stats"):
            await show_stats(query.message)
        return

    if data == "admin:pending":
        if can(uid, "pending"):
            await show_pending(query.message)
        return

    if data == "admin:users":
        if can(uid, "users"):
            await show_users(query.message)
        return

    if data == "admin:logs":
        if can(uid, "logs"):
            await show_logs(query.message)
        return

    if data == "admin:unapproved":
        if is_owner(uid):
            await show_unapproved(query.message)
        return

    if data.startswith("order:approve:") or data.startswith("order:reject:"):
        if not can(uid, "pending"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return

        await order_review(
            query,
            context,
            "approve" if ":approve:" in data else "reject"
        )
        return

    if data.startswith("order:complete:"):
        if not can(uid, "pending"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return

        await complete_order(query, context)
        return

    # User approval
    if data.startswith("user:approve:"):
        if not is_owner(uid) and not can(uid, "users"):
            return

        target = int(data.rsplit(":", 1)[1])

        with db() as con:
            changed = con.execute("""
                UPDATE users SET approved=1
                WHERE user_id=? AND blocked=0 AND approved=0
            """, (target,)).rowcount

        if changed:
            log_action(uid, "user_approved", target)

            await context.bot.send_message(
                target,
                "✅ تمت الموافقة على حسابك. أرسل /start."
            )

            await query.message.reply_text("تم قبول المستخدم.")
        else:
            await query.message.reply_text("المستخدم غير موجود أو مقبول مسبقاً.")
        return

    # Block / unblock
    if data.startswith("user:block:"):
        if not can(uid, "block"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return

        target = int(data.rsplit(":", 1)[1])

        if target == ADMIN_ID:
            await query.message.reply_text("لا يمكن حظر المدير الرئيسي.")
            return

        target_user = get_user(target)

        if not target_user:
            await query.message.reply_text("المستخدم غير موجود.")
            return

        new_value = 0 if target_user["blocked"] else 1

        with db() as con:
            con.execute(
                "UPDATE users SET blocked=? WHERE user_id=?",
                (new_value, target)
            )

        log_action(uid, "user_blocked" if new_value else "user_unblocked", target)

        await query.message.reply_text("تم تحديث حالة الحظر.")
        return

    # Owner broadcast
    if data == "owner:broadcast":
        if not is_owner(uid):
            return

        context.user_data["state"] = STATES["broadcast"]
        await query.message.reply_text(
            "أرسل نص الإشعار الجماعي. للإلغاء /cancel"
        )
        return

    # Manager management
    if data == "owner:managers":
        if not is_owner(uid):
            return

        await query.message.reply_text(
            "إدارة المديرين:\n"
            "لإضافة أو تعديل مدير استخدم:\n"
            "/setmanager USER_ID stats,pending,users,block,logs,support,refunds,coupons,referrals\n\n"
            "لإزالة مدير:\n"
            "/removemanager USER_ID"
        )
        return

    if data == "admin:coupons":
        if can(uid, "coupons"):
            await query.message.reply_text(
                "إنشاء كود:\n"
                "/newcoupon CODE|percent أو fixed|القيمة|الأيام|الاستخدامات\n"
                "إيقاف كود:\n/disablecoupon CODE"
            )
        return


# ==================================================
# COUPON COMMAND
# ==================================================

async def newcoupon(update, context):
    if not context.args:
        await update.message.reply_text(
            "أرسل بيانات الكود بعد الأمر."
        )
        return

    await create_coupon(
        update,
        context,
        " ".join(context.args)
    )


# ==================================================
# ADMIN COMMAND
# ==================================================

async def admin_command(update, context):
    uid = update.effective_user.id

    if not is_admin(uid):
        await update.message.reply_text("هذه اللوحة للإدارة فقط.")
        return

    await update.message.reply_text(
        "🛡️ لوحة التحكم",
        reply_markup=admin_keyboard(uid)
    )


# ==================================================
# ERROR HANDLER
# ==================================================

async def error_handler(update, context):
    logger.error(
        "Unhandled error",
        exc_info=(
            type(context.error),
            context.error,
            context.error.__traceback__
        )
    )


# ==================================================
# START APPLICATION
# ==================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN غير موجود.")

    if ADMIN_ID == 0:
        raise RuntimeError("ADMIN_ID غير موجود أو غير صحيح.")

    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("setmanager", setmanager))
    app.add_handler(CommandHandler("removemanager", removemanager))
    app.add_handler(CommandHandler("newcoupon", newcoupon))
    app.add_handler(CommandHandler("disablecoupon", disable_coupon))

    app.add_handler(CallbackQueryHandler(buttons))

    app.add_handler(
        MessageHandler(filters.PHOTO, receive_photo)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            receive_text
        )
    )

    app.add_error_handler(error_handler)

    logger.info("Recharge bot started successfully.")

    app.run_polling()


if __name__ == "__main__":
    main()
