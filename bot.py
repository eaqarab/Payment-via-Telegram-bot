
import os
import sqlite3
import logging
from datetime import datetime, timezone, timedelta

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ================= الإعدادات =================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "orders.db")

WAIT_ACCOUNT = "wait_account"
WAIT_CARD_NUMBER = "wait_card_number"
WAIT_CARD_PHOTO = "wait_card_photo"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ================= قاعدة البيانات =================

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def now():
    return datetime.now(timezone.utc).isoformat()


def init_db():
    with db() as conn:
        # لا نحذف أو نغيّر جدول الطلبات القديم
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

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_topups_status
            ON topups(status)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_topups_user
            ON topups(user_id)
        """)


# ================= المستخدمون =================

def save_user(user):
    timestamp = now()
    username = user.username or ""
    full_name = user.full_name or ""

    with db() as conn:
        conn.execute("""
            INSERT INTO users
            (user_id, username, full_name, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                last_seen = excluded.last_seen
        """, (
            user.id,
            username,
            full_name,
            timestamp,
            timestamp,
        ))


def is_blocked(user_id):
    with db() as conn:
        row = conn.execute(
            "SELECT blocked FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()

    return bool(row and row["blocked"])


def user_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "💳 تعبئة رصيد",
            callback_data="topup:start"
        )],
        [InlineKeyboardButton(
            "📋 طلباتي السابقة",
            callback_data="my:requests"
        )],
    ])


# ================= لوحة المستخدم =================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    user = update.effective_user
    save_user(user)

    if is_blocked(user.id):
        await update.effective_message.reply_text(
            "حسابك موقوف. يرجى التواصل مع الإدارة."
        )
        return

    await update.effective_message.reply_text(
        "أهلاً بك في بوت تعبئة الرصيد 💳\n\n"
        "اختر الخدمة المطلوبة:",
        reply_markup=ReplyKeyboardRemove(),
    )

    await update.effective_message.reply_text(
        "اضغط على تعبئة رصيد للبدء:",
        reply_markup=user_keyboard(),
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    await update.effective_message.reply_text(
        "تم إلغاء العملية.",
        reply_markup=user_keyboard(),
    )


# ================= استقبال طلب التعبئة =================

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user = query.from_user
    save_user(user)

    if is_blocked(user.id):
        await query.message.reply_text("حسابك موقوف.")
        return

    data = query.data

    if data == "topup:start":
        context.user_data.clear()
        context.user_data["state"] = WAIT_ACCOUNT

        await query.message.reply_text(
            "أرسل الآن ID الحساب الذي تريد تعبئته:"
        )

    elif data == "topup:number":
        context.user_data["state"] = WAIT_CARD_NUMBER

        await query.message.reply_text(
            "أرسل رقم الكارت الآن:"
        )

    elif data == "topup:photo":
        context.user_data["state"] = WAIT_CARD_PHOTO

        await query.message.reply_text(
            "أرسل صورة واضحة للكارت:"
        )

    elif data == "my:requests":
        with db() as conn:
            rows = conn.execute("""
                SELECT id, account_id, status, created_at
                FROM topups
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT 10
            """, (user.id,)).fetchall()

        if not rows:
            await query.message.reply_text(
                "ليس لديك طلبات سابقة."
            )
            return

        lines = ["📋 طلباتك السابقة:\n"]

        for row in rows:
            status = {
                "pending": "⏳ قيد المراجعة",
                "approved": "✅ مقبول",
                "rejected": "❌ مرفوض",
            }.get(row["status"], row["status"])

            lines.append(
                f"الطلب #{row['id']}\n"
                f"ID الحساب: {row['account_id']}\n"
                f"الحالة: {status}\n"
            )

        await query.message.reply_text("\n".join(lines))

    elif data == "admin:stats":
        if user.id != ADMIN_ID:
            return

        await show_stats(query.message)

    elif data == "admin:pending":
        if user.id != ADMIN_ID:
            return

        await show_pending(query.message)

    elif data.startswith("topup:approve:") or data.startswith("topup:reject:"):
        if user.id != ADMIN_ID:
            await query.message.reply_text("هذا الخيار للمدير فقط.")
            return

        await review_topup(query, context)


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)

    if is_blocked(user.id):
        await update.message.reply_text("حسابك موقوف.")
        return

    state = context.user_data.get("state")
    text = (update.message.text or "").strip()

    if state == WAIT_ACCOUNT:
        if len(text) < 2 or len(text) > 100:
            await update.message.reply_text("ID غير صحيح، أعد إرساله.")
            return

        context.user_data["account_id"] = text

        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "🔢 إرسال رقم الكارت",
                callback_data="topup:number"
            )],
            [InlineKeyboardButton(
                "📸 إرسال صورة الكارت",
                callback_data="topup:photo"
            )],
        ])

        await update.message.reply_text(
            "اختر طريقة إرسال الكارت:",
            reply_markup=keyboard,
        )

    elif state == WAIT_CARD_NUMBER:
        if len(text) < 3 or len(text) > 100:
            await update.message.reply_text(
                "رقم الكارت غير واضح. أعد إرساله."
            )
            return

        await create_topup(
            update,
            context,
            card_number=text,
            photo_file_id=None,
        )

    else:
        await update.message.reply_text(
            "اضغط /start للبدء بتعبئة الرصيد."
        )


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)

    if is_blocked(user.id):
        await update.message.reply_text("حسابك موقوف.")
        return

    if context.user_data.get("state") != WAIT_CARD_PHOTO:
        await update.message.reply_text(
            "لإرسال صورة الكارت، ابدأ أولاً من /start."
        )
        return

    photo = update.message.photo[-1]

    await create_topup(
        update,
        context,
        card_number=None,
        photo_file_id=photo.file_id,
    )


# ================= تسجيل الطلب =================

async def create_topup(
    update,
    context,
    card_number,
    photo_file_id,
):
    user = update.effective_user
    account_id = context.user_data.get("account_id")

    if not account_id:
        context.user_data.clear()
        await update.effective_message.reply_text(
            "انتهت بيانات الطلب. ابدأ من جديد باستخدام /start."
        )
        return

    if card_number:
        with db() as conn:
            used = conn.execute("""
                SELECT id FROM topups
                WHERE card_number = ?
                AND status = 'approved'
                LIMIT 1
            """, (card_number,)).fetchone()

        if used:
            context.user_data.clear()
            await update.effective_message.reply_text(
                "❌ هذا الرقم مستخدم سابقاً."
            )
            return

    username = user.username or user.full_name

    with db() as conn:
        cur = conn.execute("""
            INSERT INTO topups
            (user_id, username, account_id, card_number,
             photo_file_id, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)
        """, (
            user.id,
            username,
            account_id,
            card_number,
            photo_file_id,
            now(),
        ))

        order_id = cur.lastrowid

    caption = (
        f"🆕 طلب تعبئة رصيد جديد\n\n"
        f"رقم الطلب: #{order_id}\n"
        f"اسم المستخدم: {username}\n"
        f"ID الحساب: {account_id}\n"
        f"رقم المستخدم: {user.id}\n"
        f"رقم الكارت: {card_number or 'تم إرسال صورة'}\n"
        f"التاريخ والوقت: {now()}\n"
        f"الحالة: قيد المراجعة"
    )

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "✅ قبول",
            callback_data=f"topup:approve:{order_id}"
        ),
        InlineKeyboardButton(
            "❌ رفض",
            callback_data=f"topup:reject:{order_id}"
        ),
    ]])

    try:
        if photo_file_id:
            await context.bot.send_photo(
                chat_id=ADMIN_ID,
                photo=photo_file_id,
                caption=caption,
                reply_markup=keyboard,
            )
        else:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=caption,
                reply_markup=keyboard,
            )

    except Exception:
        logger.exception("Failed to notify admin")

        await update.effective_message.reply_text(
            "تم تسجيل الطلب، لكن تعذر إشعار المدير. "
            "يرجى التواصل مع الإدارة."
        )
        context.user_data.clear()
        return

    await update.effective_message.reply_text(
        f"✅ تم استلام طلبك رقم #{order_id}.\n"
        "سيتم إشعارك بعد مراجعة الإدارة.",
        reply_markup=user_keyboard(),
    )

    context.user_data.clear()


# ================= مراجعة الطلبات =================

async def review_topup(query, context):
    data = query.data
    action, order_id_text = data.rsplit(":", 1)

    try:
        order_id = int(order_id_text)
    except ValueError:
        await query.message.reply_text("رقم الطلب غير صحيح.")
        return

    with db() as conn:
        row = conn.execute("""
            SELECT * FROM topups WHERE id = ?
        """, (order_id,)).fetchone()

        if not row:
            await query.message.reply_text("الطلب غير موجود.")
            return

        if row["status"] != "pending":
            await query.message.reply_text(
                "تمت معالجة هذا الطلب سابقاً."
            )
            return

        if action == "topup:approve":
            card_number = row["card_number"]

            if card_number:
                duplicate = conn.execute("""
                    SELECT id FROM topups
                    WHERE card_number = ?
                    AND status = 'approved'
                    AND id != ?
                    LIMIT 1
                """, (card_number, order_id)).fetchone()

                if duplicate:
                    await query.message.reply_text(
                        "لا يمكن قبول الطلب: رقم الكارت مستخدم سابقاً."
                    )
                    return

            new_status = "approved"
        else:
            new_status = "rejected"

        conn.execute("""
            UPDATE topups
            SET status = ?, reviewed_at = ?
            WHERE id = ?
        """, (new_status, now(), order_id))

    if new_status == "approved":
        message = (
            f"✅ تمت الموافقة على طلب تعبئة الرصيد #{order_id}.\n"
            f"ID الحساب: {row['account_id']}\n"
            "يرجى انتظار تنفيذ التعبئة."
        )
    else:
        message = (
            f"❌ تم رفض طلب التعبئة #{order_id}.\n"
            "للاستفسار يرجى التواصل مع الإدارة."
        )

    try:
        await context.bot.send_message(
            chat_id=row["user_id"],
            text=message,
        )
    except Exception:
        logger.exception("Could not notify user")

    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(
        f"تم تحديث حالة الطلب #{order_id}."
    )


# ================= لوحة تحكم المدير =================

def admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "📊 إحصائيات المستخدمين",
            callback_data="admin:stats"
        )],
        [InlineKeyboardButton(
            "📥 طلبات التعبئة المعلقة",
            callback_data="admin:pending"
        )],
    ])


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)

    if user.id != ADMIN_ID:
        await update.effective_message.reply_text(
            "هذه اللوحة مخصصة للمدير فقط."
        )
        return

    await update.effective_message.reply_text(
        "لوحة التحكم الإدارية",
        reply_markup=admin_keyboard(),
    )


async def show_stats(message):
    current_time = datetime.now(timezone.utc)
    active_after = (current_time - timedelta(minutes=5)).isoformat()

    with db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        active = conn.execute("""
            SELECT COUNT(*) FROM users
            WHERE last_seen >= ?
        """, (active_after,)).fetchone()[0]

        blocked = conn.execute("""
            SELECT COUNT(*) FROM users
            WHERE blocked = 1
        """).fetchone()[0]

        pending = conn.execute("""
            SELECT COUNT(*) FROM topups
            WHERE status = 'pending'
        """).fetchone()[0]

    inactive = max(0, total - active)

    await message.reply_text(
        "📊 إحصائيات المستخدمين\n\n"
        f"👥 إجمالي المستخدمين: {total}\n"
        f"🟢 نشطون خلال آخر 5 دقائق: {active}\n"
        f"⚪ غير نشطين: {inactive}\n"
        f"🚫 المستخدمون المحظورون: {blocked}\n\n"
        f"📥 طلبات التعبئة المعلقة: {pending}",
        reply_markup=admin_keyboard(),
    )


async def show_pending(message):
    with db() as conn:
        rows = conn.execute("""
            SELECT * FROM topups
            WHERE status = 'pending'
            ORDER BY id DESC
            LIMIT 20
        """).fetchall()

    if not rows:
        await message.reply_text("لا توجد طلبات معلقة.")
        return

    for row in rows:
        caption = (
            f"📥 طلب تعبئة #{row['id']}\n"
            f"المستخدم: {row['username']}\n"
            f"رقم المستخدم: {row['user_id']}\n"
            f"ID الحساب: {row['account_id']}\n"
            f"رقم الكارت: {row['card_number'] or 'صورة كارت'}\n"
            f"التاريخ: {row['created_at']}"
        )

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "✅ قبول",
                callback_data=f"topup:approve:{row['id']}"
            ),
            InlineKeyboardButton(
                "❌ رفض",
                callback_data=f"topup:reject:{row['id']}"
            ),
        ]])

        if row["photo_file_id"]:
            await message.reply_photo(
                photo=row["photo_file_id"],
                caption=caption,
                reply_markup=keyboard,
            )
        else:
            await message.reply_text(
                caption,
                reply_markup=keyboard,
            )


# ================= الأخطاء والتشغيل =================

async def error_handler(update, context):
    logger.exception(
        "Unhandled exception",
        exc_info=context.error,
    )


def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN غير موجود في متغيرات الاستضافة."
        )

    if ADMIN_ID == 0:
        raise RuntimeError(
            "يجب ضبط ADMIN_ID في متغيرات الاستضافة."
        )

    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin))
    app.add_handler(CommandHandler("cancel", cancel))

    app.add_handler(CallbackQueryHandler(buttons))

    app.add_handler(
        MessageHandler(filters.PHOTO, receive_photo)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            receive_text,
        )
    )

    app.add_error_handler(error_handler)

    logger.info("Top-up bot started successfully.")

    app.run_polling()


if __name__ == "__main__":
    main()
