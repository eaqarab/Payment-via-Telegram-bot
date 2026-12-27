import os
import sqlite3
import logging
from datetime import datetime, timezone, timedelta

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters
)

# ========= الإعدادات =========
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))  # رقم المدير الرئيسي
DB_PATH = os.getenv("DB_PATH", "orders.db")

WAIT_ACCOUNT = "wait_account"
WAIT_CARD_NUMBER = "wait_card_number"
WAIT_CARD_PHOTO = "wait_card_photo"
WAIT_USER_ID = "wait_user_id"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ========= قاعدة البيانات =========
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def now():
    return datetime.now(timezone.utc).isoformat()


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

        # إضافة أعمدة جديدة دون حذف الجداول أو الطلبات القديمة
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        migrations = {
            "balance": "REAL NOT NULL DEFAULT 0",
            "balance_frozen": "INTEGER NOT NULL DEFAULT 0",
            "role": "TEXT NOT NULL DEFAULT 'user'",
            "approved": "INTEGER NOT NULL DEFAULT 1",
        }
        for name, definition in migrations.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")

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
        conn.execute("CREATE INDEX IF NOT EXISTS idx_topups_status ON topups(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_topups_user ON topups(user_id)")
        conn.execute(
            "INSERT OR IGNORE INTO users "
            "(user_id, username, full_name, first_seen, last_seen, role, approved) "
            "VALUES (?, 'owner', 'Main Owner', ?, ?, 'owner', 1)",
            (ADMIN_ID, now(), now()),
        )
        conn.execute(
            "UPDATE users SET role='owner', approved=1, blocked=0 WHERE user_id=?",
            (ADMIN_ID,),
        )


def save_user(user):
    stamp = now()
    with db() as conn:
        conn.execute("""
            INSERT INTO users(user_id, username, full_name, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name,
                last_seen=excluded.last_seen
        """, (user.id, user.username or "", user.full_name or "", stamp, stamp))
        if user.id == ADMIN_ID:
            conn.execute(
                "UPDATE users SET role='owner', approved=1, blocked=0 WHERE user_id=?",
                (ADMIN_ID,),
            )


def get_user(user_id):
    with db() as conn:
        return conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def is_blocked(user_id):
    row = get_user(user_id)
    return bool(row and row["blocked"])


def log_action(actor, action, target=None, details=""):
    with db() as conn:
        conn.execute(
            "INSERT INTO admin_logs(actor_id, action, target_id, details, created_at) VALUES (?, ?, ?, ?, ?)",
            (actor, action, target, details, now()),
        )


# ========= الصلاحيات =========
PERMISSIONS = {
    "stats": "الإحصائيات",
    "pending": "طلبات التعبئة",
    "users": "إدارة المستخدمين",
    "block": "الحظر وفك الحظر",
    "freeze": "تجميد وفك تجميد الرصيد",
    "logs": "سجل العمليات",
}


def is_owner(user_id):
    return user_id == ADMIN_ID


def get_permissions(user_id):
    if is_owner(user_id):
        return set(PERMISSIONS)
    with db() as conn:
        row = conn.execute(
            "SELECT permissions FROM managers WHERE user_id=?", (user_id,)
        ).fetchone()
    return set(row["permissions"].split(",")) if row and row["permissions"] else set()


def can(user_id, permission):
    return is_owner(user_id) or permission in get_permissions(user_id)


def is_admin(user_id):
    return is_owner(user_id) or bool(get_permissions(user_id))


# ========= لوحات المفاتيح =========
def user_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💳 تعبئة رصيد", callback_data="topup:start")],
        [InlineKeyboardButton("📋 طلباتي السابقة", callback_data="my:requests")],
    ])


def admin_keyboard(user_id):
    rows = []
    if can(user_id, "stats"):
        rows.append([InlineKeyboardButton("📊 إحصائيات المستخدمين", callback_data="admin:stats")])
    if can(user_id, "pending"):
        rows.append([InlineKeyboardButton("📥 طلبات التعبئة المعلقة", callback_data="admin:pending")])
    if can(user_id, "users"):
        rows.append([InlineKeyboardButton("👥 إدارة المستخدمين", callback_data="admin:users")])
    if can(user_id, "logs"):
        rows.append([InlineKeyboardButton("📜 سجل العمليات", callback_data="admin:logs")])
    if is_owner(user_id):
        rows.append([InlineKeyboardButton("🛡️ إدارة المشرفين والصلاحيات", callback_data="owner:managers")])
    return InlineKeyboardMarkup(rows or [[InlineKeyboardButton("لا توجد صلاحيات متاحة", callback_data="noop")]])


def manage_user_keyboard(target_id, row, actor_id):
    rows = []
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
    rows.append([InlineKeyboardButton("⬅️ رجوع", callback_data="admin:users")])
    return InlineKeyboardMarkup(rows)


# ========= أوامر البداية =========
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    user = update.effective_user
    save_user(user)

    if is_blocked(user.id):
        await update.effective_message.reply_text("حسابك موقوف. يرجى التواصل مع الإدارة.")
        return

    if is_admin(user.id):
        await update.effective_message.reply_text(
            "لوحة التحكم الإدارية", reply_markup=admin_keyboard(user.id)
        )
        return

    await update.effective_message.reply_text(
        "أهلاً بك في بوت تعبئة الرصيد 💳\nاختر الخدمة المطلوبة:",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.effective_message.reply_text(
        "اضغط على تعبئة رصيد للبدء:", reply_markup=user_keyboard()
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    if not is_admin(user.id):
        await update.effective_message.reply_text("هذه اللوحة مخصصة للإدارة فقط.")
        return
    await update.effective_message.reply_text(
        "لوحة التحكم الإدارية", reply_markup=admin_keyboard(user.id)
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text("تم إلغاء العملية.", reply_markup=user_keyboard())


# ========= إنشاء طلب تعبئة =========
async def create_topup(update, context, card_number=None, photo_file_id=None):
    user = update.effective_user
    account_id = context.user_data.get("account_id")
    if not account_id:
        context.user_data.clear()
        await update.effective_message.reply_text("انتهت بيانات الطلب. ابدأ من جديد باستخدام /start.")
        return

    # يمنع تكرار الرقم في الطلبات المعلقة والمقبولة
    if card_number:
        with db() as conn:
            duplicate = conn.execute(
                "SELECT id FROM topups WHERE card_number=? AND status IN ('pending','approved') LIMIT 1",
                (card_number,),
            ).fetchone()
        if duplicate:
            context.user_data.clear()
            await update.effective_message.reply_text("❌ هذا الرقم مستخدم سابقاً أو قيد المراجعة.")
            return

    username = user.username or user.full_name
    with db() as conn:
        cur = conn.execute("""
            INSERT INTO topups(user_id, username, account_id, card_number,
                photo_file_id, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)
        """, (user.id, username, account_id, card_number, photo_file_id, now()))
        order_id = cur.lastrowid

    caption = (
        f"🆕 طلب تعبئة رصيد جديد\n\nرقم الطلب: #{order_id}\n"
        f"اسم المستخدم: {username}\nID الحساب: {account_id}\n"
        f"رقم المستخدم: {user.id}\nرقم الكارت: {card_number or 'تم إرسال صورة'}\n"
        f"التاريخ والوقت: {now()}\nالحالة: قيد المراجعة"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ قبول", callback_data=f"topup:approve:{order_id}"),
        InlineKeyboardButton("❌ رفض", callback_data=f"topup:reject:{order_id}"),
    ]])
    try:
        if photo_file_id:
            await context.bot.send_photo(
                chat_id=ADMIN_ID, photo=photo_file_id, caption=caption, reply_markup=keyboard
            )
        else:
            await context.bot.send_message(
                chat_id=ADMIN_ID, text=caption, reply_markup=keyboard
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
    save_user(user)
    if is_blocked(user.id):
        await update.message.reply_text("حسابك موقوف.")
        return

    state = context.user_data.get("state")
    value = (update.message.text or "").strip()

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

    if state == WAIT_USER_ID and can(user.id, "users"):
        try:
            target_id = int(value)
        except ValueError:
            await update.message.reply_text("أرسل رقم مستخدم تيليجرام صحيحاً.")
            return
        if target_id == ADMIN_ID:
            await update.message.reply_text("المدير الرئيسي محمي ولا يمكن تعديله.")
            return
        row = get_user(target_id)
        if not row:
            await update.message.reply_text("لم أجد المستخدم. يجب أن يكون قد بدأ البوت أولاً.")
            return
        context.user_data.clear()
        await update.message.reply_text(
            f"إدارة المستخدم: {target_id}",
            reply_markup=manage_user_keyboard(target_id, row, user.id),
        )
        return

    await update.message.reply_text("اضغط /start للبدء بتعبئة الرصيد.")


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user)
    if is_blocked(user.id):
        await update.message.reply_text("حسابك موقوف.")
        return
    if context.user_data.get("state") != WAIT_CARD_PHOTO:
        await update.message.reply_text("لإرسال صورة الكارت، ابدأ أولاً من /start.")
        return
    await create_topup(update, context, photo_file_id=update.message.photo[-1].file_id)


# ========= الإحصائيات والطلبات والسجل =========
async def show_stats(message):
    active_after = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen>=?", (active_after,)).fetchone()[0]
        blocked = conn.execute("SELECT COUNT(*) FROM users WHERE blocked=1").fetchone()[0]
        pending = conn.execute("SELECT COUNT(*) FROM topups WHERE status='pending'").fetchone()[0]
    await message.reply_text(
        "📊 إحصائيات المستخدمين\n\n"
        f"👥 إجمالي المستخدمين: {total}\n"
        f"🟢 نشطون خلال آخر 5 دقائق: {active}\n"
        f"⚪ غير نشطين: {max(0, total-active)}\n"
        f"🚫 المحظورون: {blocked}\n"
        f"📥 طلبات التعبئة المعلقة: {pending}"
    )


async def show_pending(message):
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM topups WHERE status='pending' ORDER BY id DESC LIMIT 20"
        ).fetchall()
    if not rows:
        await message.reply_text("لا توجد طلبات معلقة.")
        return
    for row in rows:
        caption = (
            f"📥 طلب تعبئة #{row['id']}\nالمستخدم: {row['username']}\n"
            f"رقم المستخدم: {row['user_id']}\nID الحساب: {row['account_id']}\n"
            f"رقم الكارت: {row['card_number'] or 'صورة كارت'}\nالتاريخ: {row['created_at']}"
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ قبول", callback_data=f"topup:approve:{row['id']}"),
            InlineKeyboardButton("❌ رفض", callback_data=f"topup:reject:{row['id']}"),
        ]])
        if row["photo_file_id"]:
            await message.reply_photo(row["photo_file_id"], caption=caption, reply_markup=keyboard)
        else:
            await message.reply_text(caption, reply_markup=keyboard)


async def show_users(message):
    with db() as conn:
        rows = conn.execute(
            "SELECT user_id, username, full_name, blocked FROM users "
            "WHERE user_id != ? ORDER BY last_seen DESC LIMIT 20",
            (ADMIN_ID,),
        ).fetchall()
    if not rows:
        await message.reply_text("لا يوجد مستخدمون مسجلون بعد.")
    for row in rows:
        label = f"{row['full_name'] or row['username'] or 'مستخدم'} | {row['user_id']}"
        await message.reply_text(
            label,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("إدارة المستخدم", callback_data=f"user:open:{row['user_id']}")
            ]]),
        )
    await message.reply_text("يمكنك أيضاً إرسال رقم المستخدم مباشرة لإدارته.")


async def show_logs(message):
    with db() as conn:
        rows = conn.execute("SELECT * FROM admin_logs ORDER BY id DESC LIMIT 15").fetchall()
    if not rows:
        await message.reply_text("لا توجد عمليات إدارية مسجلة.")
        return
    lines = ["📜 آخر العمليات الإدارية:\n"]
    for row in rows:
        lines.append(
            f"#{row['id']} | المنفذ: {row['actor_id']} | {row['action']} "
            f"| الهدف: {row['target_id'] or '-'} | {row['created_at']}"
        )
    await message.reply_text("\n".join(lines))


async def show_managers(message):
    with db() as conn:
        rows = conn.execute("SELECT user_id, permissions FROM managers ORDER BY user_id").fetchall()
    lines = ["🛡️ إدارة المشرفين والصلاحيات\n"]
    if not rows:
        lines.append("لا يوجد مشرفون معينون.")
    else:
        for row in rows:
            lines.append(f"المشرف: {row['user_id']} | الصلاحيات: {row['permissions'] or 'بدون صلاحيات'}")
    lines.append(
        "\nلإضافة أو تعديل مشرف استخدم:\n"
        "/setmanager USER_ID stats,pending,users,block,freeze,logs\n"
        "ولإزالة صلاحياته:\n/setmanager USER_ID"
    )
    await message.reply_text("\n".join(lines))


# ========= تعيين المشرفين: المدير الرئيسي فقط =========
async def setmanager(update: Update, context: ContextTypes.DEFAULT_TYPE):
    actor = update.effective_user
    save_user(actor)
    if not is_owner(actor.id):
        await update.effective_message.reply_text("هذه الوظيفة للمدير الرئيسي فقط.")
        return
    if not context.args:
        await update.effective_message.reply_text(
            "الاستخدام:\n/setmanager USER_ID stats,pending,users,block,freeze,logs"
        )
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("رقم المستخدم غير صحيح.")
        return
    if target_id == ADMIN_ID:
        await update.effective_message.reply_text("لا يمكن تغيير صلاحيات المدير الرئيسي.")
        return
    if not get_user(target_id):
        await update.effective_message.reply_text("يجب أن يبدأ هذا المستخدم البوت أولاً.")
        return

    selected = sorted(set(p.strip() for p in (context.args[1] if len(context.args) > 1 else "").split(",") if p.strip()))
    invalid = [p for p in selected if p not in PERMISSIONS]
    if invalid:
        await update.effective_message.reply_text(
            "صلاحيات غير صحيحة. المتاح: " + ", ".join(PERMISSIONS)
        )
        return

    with db() as conn:
        if selected:
            conn.execute(
                "INSERT INTO managers(user_id, permissions) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET permissions=excluded.permissions",
                (target_id, ",".join(selected)),
            )
            conn.execute("UPDATE users SET role='manager' WHERE user_id=?", (target_id,))
        else:
            conn.execute("DELETE FROM managers WHERE user_id=?", (target_id,))
            conn.execute("UPDATE users SET role='user' WHERE user_id=?", (target_id,))
    log_action(actor.id, "manager_permissions_updated", target_id, ",".join(selected))
    await update.effective_message.reply_text(
        f"تم تحديث صلاحيات {target_id}.\n"
        f"الصلاحيات: {', '.join(selected) if selected else 'تمت إزالة صفة المشرف'}"
    )


# ========= معالجة طلبات التعبئة =========
async def review_topup(query, context):
    action, order_text = query.data.rsplit(":", 1)
    try:
        order_id = int(order_text)
    except ValueError:
        await query.message.reply_text("رقم الطلب غير صحيح.")
        return

    with db() as conn:
        row = conn.execute("SELECT * FROM topups WHERE id=?", (order_id,)).fetchone()
        if not row:
            await query.message.reply_text("الطلب غير موجود.")
            return
        if row["status"] != "pending":
            await query.message.reply_text("تمت معالجة هذا الطلب سابقاً.")
            return

        new_status = "approved" if action == "topup:approve" else "rejected"
        if new_status == "approved" and row["card_number"]:
            duplicate = conn.execute(
                "SELECT id FROM topups WHERE card_number=? AND status='approved' AND id!=? LIMIT 1",
                (row["card_number"], order_id),
            ).fetchone()
            if duplicate:
                await query.message.reply_text("لا يمكن قبول الطلب: رقم الكارت مستخدم سابقاً.")
                return

        conn.execute(
            "UPDATE topups SET status=?, reviewed_at=? WHERE id=? AND status='pending'",
            (new_status, now(), order_id),
        )

    log_action(query.from_user.id, f"topup_{new_status}", row["user_id"], f"order={order_id}")
    if new_status == "approved":
        notice = (
            f"✅ تمت الموافقة على طلب التعبئة #{order_id}.\n"
            f"ID الحساب: {row['account_id']}\nيرجى انتظار تنفيذ التعبئة."
        )
    else:
        notice = f"❌ تم رفض طلب التعبئة #{order_id}.\nللاستفسار تواصل مع الإدارة."
    try:
        await context.bot.send_message(chat_id=row["user_id"], text=notice)
    except Exception:
        logger.exception("تعذر إشعار المستخدم")
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(f"تم تحديث حالة الطلب #{order_id}.")


# ========= أزرار البوت =========
async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = query.from_user
    save_user(user)
    data = query.data

    if is_blocked(user.id):
        await query.message.reply_text("حسابك موقوف.")
        return

    if data == "noop":
        return

    if data == "topup:start":
        context.user_data.clear()
        context.user_data["state"] = WAIT_ACCOUNT
        await query.message.reply_text("أرسل الآن ID الحساب الذي تريد تعبئته:")
        return
    if data == "topup:number":
        context.user_data["state"] = WAIT_CARD_NUMBER
        await query.message.reply_text("أرسل رقم الكارت الآن:")
        return
    if data == "topup:photo":
        context.user_data["state"] = WAIT_CARD_PHOTO
        await query.message.reply_text("أرسل صورة واضحة للكارت:")
        return

    if data == "my:requests":
        with db() as conn:
            rows = conn.execute(
                "SELECT id, account_id, status FROM topups WHERE user_id=? ORDER BY id DESC LIMIT 10",
                (user.id,),
            ).fetchall()
        if not rows:
            await query.message.reply_text("ليس لديك طلبات سابقة.")
            return
        labels = {"pending": "⏳ قيد المراجعة", "approved": "✅ مقبول", "rejected": "❌ مرفوض"}
        lines = ["📋 طلباتك السابقة:\n"]
        for row in rows:
            lines.append(
                f"الطلب #{row['id']}\nID الحساب: {row['account_id']}\n"
                f"الحالة: {labels.get(row['status'], row['status'])}\n"
            )
        await query.message.reply_text("\n".join(lines))
        return

    if data.startswith("topup:approve:") or data.startswith("topup:reject:"):
        if not can(user.id, "pending"):
            await query.message.reply_text("ليس لديك صلاحية مراجعة الطلبات.")
            return
        await review_topup(query, context)
        return

    if data == "admin:stats":
        if not can(user.id, "stats"):
            await query.message.reply_text("ليس لديك صلاحية الإحصائيات.")
            return
        await show_stats(query.message)
        return
    if data == "admin:pending":
        if not can(user.id, "pending"):
            await query.message.reply_text("ليس لديك صلاحية عرض الطلبات.")
            return
        await show_pending(query.message)
        return
    if data == "admin:users":
        if not can(user.id, "users"):
            await query.message.reply_text("ليس لديك صلاحية إدارة المستخدمين.")
            return
        context.user_data["state"] = WAIT_USER_ID
        await show_users(query.message)
        return
    if data == "admin:logs":
        if not can(user.id, "logs"):
            await query.message.reply_text("ليس لديك صلاحية عرض السجل.")
            return
        await show_logs(query.message)
        return
    if data == "owner:managers":
        if not is_owner(user.id):
            await query.message.reply_text("هذه الوظيفة للمدير الرئيسي فقط.")
            return
        await show_managers(query.message)
        return

    if data.startswith("user:open:"):
        if not can(user.id, "users"):
            await query.message.reply_text("ليس لديك صلاحية.")
            return
        target_id = int(data.rsplit(":", 1)[1])
        if target_id == ADMIN_ID:
            await query.message.reply_text("المدير الرئيسي محمي ولا يمكن تعديله.")
            return
        row = get_user(target_id)
        if not row:
            await query.message.reply_text("المستخدم غير موجود.")
            return
        await query.message.reply_text(
            f"إدارة المستخدم {target_id}",
            reply_markup=manage_user_keyboard(target_id, row, user.id),
        )
        return

    if data.startswith("user:block:"):
        if not can(user.id, "block"):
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
        log_action(user.id, "user_unblocked" if new_value == 0 else "user_blocked", target_id)
        try:
            await context.bot.send_message(
                target_id,
                "تم رفع الحظر عن حسابك." if new_value == 0 else "تم إيقاف حسابك من الإدارة."
            )
        except Exception:
            pass
        fresh = get_user(target_id)
        await query.edit_message_reply_markup(
            reply_markup=manage_user_keyboard(target_id, fresh, user.id)
        )
        await query.message.reply_text("تم تحديث حالة الحظر.")
        return

    if data.startswith("user:freeze:"):
        if not can(user.id, "freeze"):
            await query.message.reply_text("ليس لديك صلاحية تجميد الرصيد.")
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
        log_action(user.id, "balance_unfrozen" if new_value == 0 else "balance_frozen", target_id)
        fresh = get_user(target_id)
        await query.edit_message_reply_markup(
            reply_markup=manage_user_keyboard(target_id, fresh, user.id)
        )
        await query.message.reply_text(
            "تم فك تجميد الرصيد." if new_value == 0 else
            "تم تجميد حالة الرصيد. (لا توجد محفظة مالية فعلية في هذا الإصدار)."
        )
        return


async def error_handler(update, context):
    logger.exception("Unhandled exception", exc_info=context.error)


# ========= تشغيل البوت =========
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
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.PHOTO, receive_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text))
    app.add_error_handler(error_handler)

    logger.info("Top-up bot started successfully.")
    app.run_polling()


if __name__ == "__main__":
    main()
