import os
import sqlite3
import logging
from datetime import datetime, timezone

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ================== الإعدادات ==================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

DB_PATH = os.getenv("DB_PATH", "orders.db")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "telegram-webhook")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

# أسعار تجريبية بالدينار العراقي — عدّلها قبل التشغيل
ASIA_PACKAGES = {
    "a1": {"name": "آسيا سيل 5 آلاف", "price": 5000},
    "a2": {"name": "آسيا سيل 10 آلاف", "price": 10000},
    "a3": {"name": "آسيا سيل 20 ألف", "price": 20000},
}

# لا يتم تفعيل شحن Taka تلقائياً قبل إعداد API موثّق
TAKA_API_ENABLED = False

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

WAIT_ASIA_DETAILS = "wait_asia_details"
WAIT_ASIA_RECEIPT = "wait_asia_receipt"


# ================== قاعدة البيانات ==================

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                balance INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                service TEXT NOT NULL,
                account_details TEXT NOT NULL,
                package_key TEXT NOT NULL,
                package_name TEXT NOT NULL,
                price INTEGER NOT NULL,
                receipt_file_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
        """)


def register_user(user):
    with db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO users
            (user_id, username, balance, created_at)
            VALUES (?, ?, 0, ?)
        """, (
            user.id,
            user.username or user.full_name,
            datetime.now(timezone.utc).isoformat(),
        ))
        conn.execute(
            "UPDATE users SET username=? WHERE user_id=?",
            (user.username or user.full_name, user.id),
        )


def get_balance(user_id):
    with db() as conn:
        row = conn.execute(
            "SELECT balance FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        return row["balance"] if row else 0


def add_balance(user_id, amount):
    with db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO users
            (user_id, username, balance, created_at)
            VALUES (?, ?, 0, ?)
        """, (
            user_id,
            str(user_id),
            datetime.now(timezone.utc).isoformat(),
        ))
        conn.execute(
            "UPDATE users SET balance=balance+? WHERE user_id=?",
            (amount, user_id),
        )


# ================== القوائم ==================

def main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📱 شحن آسيا سيل", callback_data="asia")],
        [InlineKeyboardButton("🎮 شحن Taka Live", callback_data="taka")],
        [InlineKeyboardButton("💰 رصيدي", callback_data="balance")],
        [InlineKeyboardButton("📋 طلباتي", callback_data="myorders")],
        [InlineKeyboardButton("ℹ️ التعليمات", callback_data="help")],
    ])


def asia_keyboard():
    rows = []
    for key, item in ASIA_PACKAGES.items():
        rows.append([
            InlineKeyboardButton(
                f"{item['name']} — {item['price']:,} د.ع",
                callback_data=f"asia_package:{key}",
            )
        ])
    rows.append([
        InlineKeyboardButton("رجوع", callback_data="home")
    ])
    return InlineKeyboardMarkup(rows)


# ================== أوامر المستخدم ==================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    register_user(update.effective_user)

    await update.message.reply_text(
        "أهلاً بك في بوت الشحن 🤖\n\n"
        "اختر الخدمة المطلوبة من القائمة:",
        reply_markup=main_keyboard(),
    )


async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_user(update.effective_user)
    balance = get_balance(update.effective_user.id)

    await update.message.reply_text(
        f"💰 رصيد محفظتك: {balance:,} دينار عراقي"
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "تم إلغاء العملية.",
        reply_markup=main_keyboard(),
    )


# ================== استقبال الأزرار ==================

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user = update.effective_user
    register_user(user)
    data = query.data

    if data == "home":
        context.user_data.clear()
        await query.message.reply_text(
            "القائمة الرئيسية:",
            reply_markup=main_keyboard(),
        )
        return

    if data == "asia":
        context.user_data.clear()
        await query.message.reply_text(
            "اختر باقة آسيا سيل:",
            reply_markup=asia_keyboard(),
        )
        return

    if data == "taka":
        await query.message.reply_text(
            "🎮 شحن Taka Live\n\n"
            "خدمة الشحن التلقائي غير مفعّلة حالياً.\n"
            "نحتاج إعداد API موثّق يدعم التحقق من UID "
            "وإرسال طلب الشحن ومتابعة حالته.\n"
            "لن يتم خصم أي مبلغ من محفظتك."
        )
        return

    if data == "balance":
        await query.message.reply_text(
            f"💰 رصيدك الحالي: {get_balance(user.id):,} دينار"
        )
        return

    if data == "help":
        await query.message.reply_text(
            "📌 طريقة شحن آسيا سيل:\n"
            "1- اختر الباقة.\n"
            "2- اكتب رقم البطاقة أو تفاصيل الطلب.\n"
            "3- أرسل صورة الإيصال.\n"
            "4- يُرسل الطلب إلى المشرف للمراجعة.\n"
            "5- عند القبول أو الرفض يصلك إشعار.\n\n"
            "لإلغاء العملية استخدم /cancel."
        )
        return

    if data == "myorders":
        with db() as conn:
            rows = conn.execute("""
                SELECT id, service, package_name, price, status, created_at
                FROM orders
                WHERE user_id=?
                ORDER BY id DESC LIMIT 10
            """, (user.id,)).fetchall()

        if not rows:
            await query.message.reply_text("ليس لديك طلبات حتى الآن.")
            return

        lines = ["📋 آخر طلباتك:"]
        for row in rows:
            lines.append(
                f"#{row['id']} | {row['service']} | "
                f"{row['package_name']} | {row['price']:,} د.ع | "
                f"{row['status']}"
            )

        await query.message.reply_text("\n".join(lines))
        return

    if data.startswith("asia_package:"):
        key = data.split(":", 1)[1]

        if key not in ASIA_PACKAGES:
            await query.message.reply_text("الباقة غير متاحة.")
            return

        item = ASIA_PACKAGES[key]
        context.user_data.clear()
        context.user_data["state"] = WAIT_ASIA_DETAILS
        context.user_data["package_key"] = key

        await query.message.reply_text(
            f"اخترت: {item['name']}\n"
            f"السعر: {item['price']:,} دينار\n\n"
            "أرسل الآن رقم البطاقة أو تفاصيل طلب آسيا سيل:"
        )
        return

    # أزرار المشرف
    if data.startswith("approve:") or data.startswith("reject:"):
        if user.id != ADMIN_ID:
            await query.message.reply_text("هذا الخيار للمشرف فقط.")
            return

        action, order_text = data.split(":", 1)

        try:
            order_id = int(order_text)
        except ValueError:
            await query.message.reply_text("رقم الطلب غير صحيح.")
            return

        await process_admin_order(
            query, context, order_id, action
        )


# ================== تفاصيل الطلب ==================

async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    register_user(user)

    state = context.user_data.get("state")

    if state == WAIT_ASIA_DETAILS:
        details = update.message.text.strip()

        if len(details) < 3 or len(details) > 200:
            await update.message.reply_text(
                "التفاصيل غير واضحة. أرسلها مرة أخرى."
            )
            return

        context.user_data["account_details"] = details
        context.user_data["state"] = WAIT_ASIA_RECEIPT

        await update.message.reply_text(
            "تم استلام التفاصيل.\n"
            "أرسل الآن صورة إيصال الدفع حتى يصل الطلب للمشرف."
        )
        return

    await update.message.reply_text(
        "اختر خدمة من القائمة أو اكتب /start.",
        reply_markup=main_keyboard(),
    )


# ================== استقبال الإيصال ==================

async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    register_user(user)

    if context.user_data.get("state") != WAIT_ASIA_RECEIPT:
        await update.message.reply_text(
            "ابدأ طلباً جديداً من القائمة أولاً."
        )
        return

    if ADMIN_ID == 0:
        await update.message.reply_text(
            "إعداد المشرف غير مكتمل. يرجى التواصل مع الإدارة."
        )
        return

    key = context.user_data.get("package_key")
    details = context.user_data.get("account_details")

    if key not in ASIA_PACKAGES or not details:
        context.user_data.clear()
        await update.message.reply_text(
            "انتهت بيانات الطلب. اكتب /start وابدأ من جديد."
        )
        return

    item = ASIA_PACKAGES[key]
    price = item["price"]
    photo = update.message.photo[-1]
    username = user.username or user.full_name

    # تسجيل الطلب وخصم المبلغ ضمن معاملة واحدة
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")

        wallet = conn.execute(
            "SELECT balance FROM users WHERE user_id=?",
            (user.id,),
        ).fetchone()

        balance = wallet["balance"] if wallet else 0

        if balance < price:
            await update.message.reply_text(
                f"رصيدك غير كافٍ.\n"
                f"السعر: {price:,} دينار\n"
                f"رصيدك: {balance:,} دينار\n"
                "تواصل مع المشرف لإضافة رصيد."
            )
            context.user_data.clear()
            return

        conn.execute(
            "UPDATE users SET balance=balance-? WHERE user_id=?",
            (price, user.id),
        )

        cur = conn.execute("""
            INSERT INTO orders
            (user_id, username, service, account_details,
             package_key, package_name, price, receipt_file_id,
             status, created_at)
            VALUES (?, ?, 'AsiaCell', ?, ?, ?, ?, ?, 'pending', ?)
        """, (
            user.id,
            username,
            details,
            key,
            item["name"],
            price,
            photo.file_id,
            datetime.now(timezone.utc).isoformat(),
        ))

        order_id = cur.lastrowid

    caption = (
        f"🆕 طلب آسيا سيل #{order_id}\n"
        f"👤 العميل: {username}\n"
        f"🆔 رقم المستخدم: {user.id}\n"
        f"📱 التفاصيل: {details}\n"
        f"📦 الباقة: {item['name']}\n"
        f"💰 السعر: {price:,} دينار\n"
        f"💳 تم حجز المبلغ من المحفظة\n"
        f"⏳ الحالة: بانتظار مراجعة المشرف"
    )

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "✅ قبول الطلب",
            callback_data=f"approve:{order_id}",
        ),
        InlineKeyboardButton(
            "❌ رفض الطلب وإرجاع الرصيد",
            callback_data=f"reject:{order_id}",
        ),
    ]])

    try:
        await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=photo.file_id,
            caption=caption,
            reply_markup=keyboard,
        )
    except Exception:
        logger.exception("Failed to notify admin")

        # إذا تعذر إرسال الطلب للمشرف، نعيد المبلغ ونلغي الطلب
        with db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, user_id, price FROM orders WHERE id=?",
                (order_id,),
            ).fetchone()

            if row and row["status"] == "pending":
                conn.execute(
                    "UPDATE orders SET status='rejected' WHERE id=?",
                    (order_id,),
                )
                conn.execute(
                    "UPDATE users SET balance=balance+? WHERE user_id=?",
                    (row["price"], row["user_id"]),
                )

        await update.message.reply_text(
            "تعذر إرسال الطلب للمشرف. تمت إعادة المبلغ إلى محفظتك."
        )
        context.user_data.clear()
        return

    await update.message.reply_text(
        f"✅ تم تسجيل طلبك رقم #{order_id}.\n"
        "طلبك الآن بانتظار مراجعة المشرف.\n"
        f"رصيدك المتبقي: {get_balance(user.id):,} دينار.",
        reply_markup=main_keyboard(),
    )

    context.user_data.clear()


# ================== معالجة قرار المشرف ==================

async def process_admin_order(query, context, order_id, action):
    new_status = "approved" if action == "approve" else "rejected"

    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")

        row = conn.execute(
            "SELECT * FROM orders WHERE id=?",
            (order_id,),
        ).fetchone()

        if not row:
            await query.message.reply_text("الطلب غير موجود.")
            return

        if row["status"] != "pending":
            await query.message.reply_text(
                "تمت معالجة هذا الطلب سابقاً."
            )
            return

        conn.execute(
            "UPDATE orders SET status=? WHERE id=?",
            (new_status, order_id),
        )

        if action == "reject":
            conn.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (row["price"], row["user_id"]),
            )

    if action == "approve":
        message = (
            f"✅ تم قبول طلب آسيا سيل رقم #{order_id}.\n"
            "يرجى متابعة تنفيذ الشحن مع العميل."
        )
    else:
        message = (
            f"❌ تم رفض طلب آسيا سيل رقم #{order_id}.\n"
            f"تمت إعادة {row['price']:,} دينار إلى محفظتك."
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
        f"تم تحديث الطلب #{order_id} إلى: {new_status}"
    )


# ================== أوامر المشرف ==================

async def addbalance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("هذا الأمر للمشرف فقط.")
        return

    if len(context.args) != 2:
        await update.message.reply_text(
            "طريقة الاستخدام:\n"
            "/addbalance رقم_المستخدم المبلغ\n\n"
            "مثال:\n"
            "/addbalance 123456789 10000"
        )
        return

    try:
        user_id = int(context.args[0])
        amount = int(context.args[1])
    except ValueError:
        await update.message.reply_text("تأكد من كتابة الأرقام بشكل صحيح.")
        return

    if user_id <= 0 or amount <= 0:
        await update.message.reply_text("الرقم والمبلغ يجب أن يكونا أكبر من صفر.")
        return

    add_balance(user_id, amount)

    await update.message.reply_text(
        f"✅ تمت إضافة {amount:,} دينار إلى محفظة المستخدم {user_id}."
    )

    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=f"💰 تمت إضافة {amount:,} دينار إلى محفظتك."
                 f"\nرصيدك الحالي: {get_balance(user_id):,} دينار.",
        )
    except Exception:
        logger.warning("Could not notify user %s", user_id)


async def admin_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("هذا الأمر للمشرف فقط.")
        return

    if len(context.args) != 1:
        await update.message.reply_text(
            "الاستخدام: /checkbalance رقم_المستخدم"
        )
        return

    try:
        user_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("رقم المستخدم غير صحيح.")
        return

    await update.message.reply_text(
        f"رصيد المستخدم {user_id}: {get_balance(user_id):,} دينار."
    )


# ================== الأخطاء والتشغيل ==================

async def error_handler(update, context):
    logger.error(
        "Unhandled exception",
        exc_info=context.error,
    )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("أضف BOT_TOKEN في متغيرات Render.")

    if ADMIN_ID == 0:
        raise RuntimeError("أضف ADMIN_ID في متغيرات Render.")

    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("balance", balance_command))
    app.add_handler(CommandHandler("addbalance", addbalance))
    app.add_handler(CommandHandler("checkbalance", admin_balance))

    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.PHOTO, receive_photo))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text)
    )

    app.add_error_handler(error_handler)

    host = os.getenv("RENDER_EXTERNAL_HOSTNAME")
    if not host:
        raise RuntimeError(
            "لم يتم العثور على RENDER_EXTERNAL_HOSTNAME في Render."
        )

    port = int(os.getenv("PORT", "10000"))
    webhook_url = f"https://{host}/{WEBHOOK_PATH}"

    logger.info("Starting webhook: %s", webhook_url)

    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path=WEBHOOK_PATH,
        webhook_url=webhook_url,
        secret_token=WEBHOOK_SECRET or None,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
