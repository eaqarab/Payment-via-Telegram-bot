
import os
import re
import json
import uuid
import sqlite3
import logging
from datetime import datetime, timezone

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =====================================================
# SETTINGS
# =====================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
OWNER_ID = int(os.getenv("OWNER_ID", "0"))

DB_PATH = os.getenv("DB_PATH", "orders.db")

H2H_API_KEY = os.getenv("H2H_API_KEY", "").strip()
H2H_BASE_URL = os.getenv(
    "H2H_BASE_URL",
    "https://h2hgameon.com/api/v1"
).rstrip("/")

H2H_GAME_CODE = os.getenv("H2H_GAME_CODE", "").strip()
TAKA_PRODUCT_KEYWORD = os.getenv(
    "TAKA_PRODUCT_KEYWORD", "taka"
).strip().lower()

# Manual packages
PACKAGES = {
    "p1": {"name": "الباقة الصغيرة", "price": "5,000 دينار"},
    "p2": {"name": "الباقة المتوسطة", "price": "10,000 دينار"},
    "p3": {"name": "الباقة الكبيرة", "price": "20,000 دينار"},
}

# User states
WAIT_ACCOUNT_ID = "wait_account_id"
WAIT_RECEIPT = "wait_receipt"
WAIT_TAKA_ID = "wait_taka_id"
WAIT_TAKA_RECEIPT = "wait_taka_receipt"
TAKA_CHOOSE_PRODUCT = "taka_choose_product"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)


# =====================================================
# DATABASE
# =====================================================

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                account_id TEXT NOT NULL,
                package_key TEXT NOT NULL,
                package_name TEXT NOT NULL,
                price TEXT NOT NULL,
                receipt_file_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS taka_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                account_id TEXT NOT NULL,
                player_name TEXT NOT NULL,
                product_code TEXT NOT NULL,
                product_name TEXT NOT NULL,
                price_idr INTEGER NOT NULL,
                max_price_idr INTEGER NOT NULL,
                receipt_file_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                h2h_reference TEXT NOT NULL UNIQUE,
                h2h_order_id TEXT,
                h2h_status TEXT,
                h2h_response TEXT,
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_blocks (
                user_id INTEGER PRIMARY KEY,
                blocked_at TEXT NOT NULL
            )
        """)


def is_blocked(user_id):
    with db() as conn:
        return conn.execute(
            "SELECT 1 FROM user_blocks WHERE user_id=?",
            (user_id,)
        ).fetchone() is not None


# =====================================================
# KEYBOARDS
# =====================================================

def main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🎮 شحن Taka Live عبر المورد",
            callback_data="taka_start"
        )],
        [InlineKeyboardButton(
            "🛒 طلب شحن يدوي / بطاقة آسيا",
            callback_data="buy"
        )],
        [InlineKeyboardButton(
            "📦 الباقات والأسعار اليدوية",
            callback_data="packages"
        )],
        [InlineKeyboardButton(
            "ℹ️ التعليمات",
            callback_data="help"
        )],
    ])


def admin_keyboard(kind, order_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "✅ موافقة",
            callback_data=f"approve_{kind}:{order_id}"
        ),
        InlineKeyboardButton(
            "❌ رفض",
            callback_data=f"reject_{kind}:{order_id}"
        ),
    ]])


def packages_text():
    lines = ["📦 الباقات اليدوية المتاحة:"]
    for item in PACKAGES.values():
        lines.append(f"• {item['name']} — {item['price']}")
    return "\n".join(lines)


# =====================================================
# H2H API
# =====================================================

async def h2h_request(method, path, payload=None, params=None):
    if not H2H_API_KEY:
        raise RuntimeError("H2H_API_KEY غير مضبوط.")

    headers = {
        "Authorization": f"Bearer {H2H_API_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.request(
            method,
            f"{H2H_BASE_URL}{path}",
            headers=headers,
            json=payload,
            params=params,
        )

    try:
        data = response.json()
    except Exception:
        data = {"raw": response.text[:1000]}

    if response.status_code >= 400:
        error = data.get("error", {}) if isinstance(data, dict) else {}
        message = (
            error.get("message")
            or error.get("code")
            or str(data)
        )
        raise RuntimeError(
            f"H2H HTTP {response.status_code}: {message}"
        )

    if not isinstance(data, dict):
        raise RuntimeError("استجابة H2H غير مفهومة.")

    return data


async def get_taka_game():
    data = await h2h_request("GET", "/lookups/games")
    games = data.get("data", [])

    if not isinstance(games, list):
        raise RuntimeError("قائمة الألعاب من المورد غير صحيحة.")

    if H2H_GAME_CODE:
        for game in games:
            if (
                game.get("code") == H2H_GAME_CODE
                and game.get("available", True)
            ):
                return game

        raise RuntimeError(
            "رمز H2H_GAME_CODE غير موجود أو غير متاح."
        )

    matches = []

    for game in games:
        text = (
            f"{game.get('code', '')} "
            f"{game.get('name', '')}"
        ).lower()

        if "taka" in text and game.get("available", True):
            matches.append(game)

    if len(matches) == 1:
        return matches[0]

    if not matches:
        raise RuntimeError(
            "المورد لا يعرض Taka Live ضمن الألعاب المتاحة."
        )

    raise RuntimeError(
        "وجد أكثر من خيار Taka. يجب ضبط H2H_GAME_CODE."
    )


async def lookup_taka_player(account_id):
    game = await get_taka_game()

    if game.get("needs_zone"):
        raise RuntimeError(
            "المورد يطلب Zone أو Server لهذا الحساب. "
            "يجب إضافة المنطقة الصحيحة قبل متابعة الطلب."
        )

    payload = {
        "game": game["code"],
        "id": account_id,
        "zone": None,
    }

    data = await h2h_request(
        "POST",
        "/lookups/player",
        payload=payload
    )

    player_name = str(data.get("name") or "").strip()

    if not player_name:
        raise RuntimeError(
            "المورد لم يرجع اسم اللاعب. لم يتم اعتماد التحقق."
        )

    return game, player_name


async def get_taka_products():
    data = await h2h_request("GET", "/catalog/products")
    products = data.get("data", [])

    if not isinstance(products, list):
        raise RuntimeError("كتالوج المورد غير مفهوم.")

    selected = []

    for product in products:
        brand = product.get("brand") or {}

        if not isinstance(brand, dict):
            brand = {}

        brand_text = (
            f"{brand.get('name', '')} "
            f"{brand.get('slug', '')}"
        ).lower()

        product_text = str(
            product.get("name", "")
        ).lower()

        try:
            price = int(product.get("price", 0) or 0)
        except (ValueError, TypeError):
            continue

        matches = (
            TAKA_PRODUCT_KEYWORD in brand_text
            or TAKA_PRODUCT_KEYWORD in product_text
        )

        if (
            matches
            and product.get("available", True)
            and price > 0
            and product.get("code")
        ):
            selected.append(product)

    return selected


# =====================================================
# START AND CANCEL
# =====================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    user = update.effective_user

    if is_blocked(user.id):
        await update.effective_message.reply_text(
            "تم إيقاف استخدامك للبوت. تواصل مع الإدارة."
        )
        return

    await update.effective_message.reply_text(
        "أهلاً بك في بوت الشحن 🤖\nاختر الخدمة المطلوبة:",
        reply_markup=main_keyboard(),
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    await update.effective_message.reply_text(
        "تم إلغاء العملية. يمكنك البدء من جديد عبر /start.",
        reply_markup=main_keyboard(),
    )


# =====================================================
# ADMIN COMMANDS
# =====================================================

def is_admin(user_id):
    return user_id == ADMIN_ID or (
        OWNER_ID != 0 and user_id == OWNER_ID
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text(
            "هذا الأمر للمشرف فقط."
        )
        return

    with db() as conn:
        pending_manual = conn.execute(
            "SELECT COUNT(*) n FROM orders WHERE status='pending'"
        ).fetchone()["n"]

        pending_taka = conn.execute(
            "SELECT COUNT(*) n FROM taka_orders WHERE status='pending'"
        ).fetchone()["n"]

        total_manual = conn.execute(
            "SELECT COUNT(*) n FROM orders"
        ).fetchone()["n"]

        total_taka = conn.execute(
            "SELECT COUNT(*) n FROM taka_orders"
        ).fetchone()["n"]

    await update.effective_message.reply_text(
        "📊 لوحة المشرف\n\n"
        f"طلبات الشحن اليدوي المعلقة: {pending_manual}\n"
        f"طلبات Taka المعلقة: {pending_taka}\n"
        f"إجمالي الطلبات اليدوية: {total_manual}\n"
        f"إجمالي طلبات Taka: {total_taka}\n\n"
        "أوامر الإدارة:\n"
        "/block USER_ID\n"
        "/unblock USER_ID\n"
        "/taka_status ORDER_ID"
    )


async def block_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text(
            "استخدم: /block USER_ID"
        )
        return

    uid = int(context.args[0])

    with db() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO user_blocks(user_id, blocked_at)
            VALUES (?,?)
            """,
            (uid, now_iso()),
        )

    await update.effective_message.reply_text(
        f"تم حظر المستخدم {uid}."
    )


async def unblock_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text(
            "استخدم: /unblock USER_ID"
        )
        return

    uid = int(context.args[0])

    with db() as conn:
        conn.execute(
            "DELETE FROM user_blocks WHERE user_id=?",
            (uid,)
        )

    await update.effective_message.reply_text(
        f"تم فك حظر المستخدم {uid}."
    )


async def taka_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text(
            "استخدم: /taka_status ORDER_ID"
        )
        return

    local_id = int(context.args[0])

    with db() as conn:
        row = conn.execute(
            "SELECT * FROM taka_orders WHERE id=?",
            (local_id,)
        ).fetchone()

    if not row or not row["h2h_order_id"]:
        await update.effective_message.reply_text(
            "لا يوجد رقم طلب لدى المورد لهذا الطلب."
        )
        return

    try:
        data = await h2h_request(
            "GET",
            f"/orders/{row['h2h_order_id']}"
        )

        status = data.get("status", "unknown")

        with db() as conn:
            conn.execute(
                """
                UPDATE taka_orders
                SET h2h_status=?, h2h_response=?
                WHERE id=?
                """,
                (
                    status,
                    json.dumps(data, ensure_ascii=False),
                    local_id,
                ),
            )

            if status in ("succeeded", "failed"):
                conn.execute(
                    "UPDATE taka_orders SET status=? WHERE id=?",
                    (status, local_id),
                )

        await update.effective_message.reply_text(
            f"طلب Taka #{local_id}\n"
            f"حالة المورد: {status}\n"
            f"رقم المورد: {row['h2h_order_id']}"
        )

        if status in ("succeeded", "failed"):
            message = (
                "✅ اكتمل شحن Taka Live بنجاح."
                if status == "succeeded"
                else "❌ فشل تنفيذ شحن Taka Live."
            )

            await context.bot.send_message(
                row["user_id"],
                f"{message}\nطلبك المحلي: #{local_id}"
            )

    except Exception:
        logger.exception("H2H status check failed")

        await update.effective_message.reply_text(
            "تعذر تحديث حالة الطلب. راجع سجلات الاستضافة."
        )


# =====================================================
# BUTTON HANDLER
# =====================================================

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data
    uid = update.effective_user.id

    if is_blocked(uid) and not is_admin(uid):
        await query.message.reply_text(
            "تم إيقاف استخدامك للبوت."
        )
        return

    if data == "buy":
        rows = []

        for key, item in PACKAGES.items():
            rows.append([
                InlineKeyboardButton(
                    f"{item['name']} — {item['price']}",
                    callback_data=f"package:{key}",
                )
            ])

        rows.append([
            InlineKeyboardButton("إلغاء", callback_data="cancel")
        ])

        await query.message.reply_text(
            "اختر الباقة اليدوية:",
            reply_markup=InlineKeyboardMarkup(rows),
        )

    elif data == "packages":
        await query.message.reply_text(
            packages_text(),
            reply_markup=main_keyboard(),
        )

    elif data == "help":
        await query.message.reply_text(
            "طريقة الشحن اليدوي:\n"
            "1- اختر الباقة.\n"
            "2- أرسل ID الحساب.\n"
            "3- أرسل صورة إيصال الدفع.\n"
            "4- انتظر مراجعة الإدارة.\n\n"
            "Taka Live:\n"
            "يتم التحقق من الحساب لدى المورد أولاً، "
            "ثم اختيار الباقة وإرسال الإيصال.\n"
            "لا ينفذ الشحن قبل موافقة المشرف.\n\n"
            "استخدم /cancel للإلغاء.",
            reply_markup=main_keyboard(),
        )

    elif data == "taka_start":
        if not H2H_API_KEY:
            await query.message.reply_text(
                "خدمة Taka Live غير مفعلة حالياً."
            )
            return

        context.user_data.clear()
        context.user_data["state"] = WAIT_TAKA_ID

        await query.message.reply_text(
            "🎮 شحن Taka Live\n"
            "أرسل ID حسابك فقط للتحقق منه لدى المورد."
        )

    elif data.startswith("package:"):
        key = data.split(":", 1)[1]

        if key not in PACKAGES:
            await query.message.reply_text(
                "هذه الباقة غير متاحة."
            )
            return

        context.user_data["package_key"] = key
        context.user_data["state"] = WAIT_ACCOUNT_ID

        item = PACKAGES[key]

        await query.message.reply_text(
            f"اخترت {item['name']} بسعر {item['price']}.\n"
            "أرسل الآن معرف الحساب ID."
        )

    elif data.startswith("taka_product:"):
        if context.user_data.get("state") != TAKA_CHOOSE_PRODUCT:
            await query.message.reply_text(
                "انتهت جلسة الطلب. اكتب /start."
            )
            return

        product_code = data.split(":", 1)[1]

        products = context.user_data.get("taka_products", [])

        product = next(
            (
                p for p in products
                if str(p.get("code")) == product_code
            ),
            None,
        )

        if not product:
            await query.message.reply_text(
                "انتهت صلاحية قائمة الباقات. ابدأ من جديد."
            )
            return

        context.user_data["taka_product"] = product
        context.user_data["state"] = WAIT_TAKA_RECEIPT

        price = int(product.get("price", 0))

        context.user_data["taka_price_idr"] = price

        await query.message.reply_text(
            f"الباقة: {product.get('name')}\n"
            f"سعر المورد الحالي: {price:,} IDR\n\n"
            "أرسل صورة إيصال الدفع.\n"
            "لن يتم إرسال طلب الشحن للمورد إلا بعد موافقة المشرف."
        )

    elif data == "cancel":
        context.user_data.clear()

        await query.message.reply_text(
            "تم إلغاء الطلب.",
            reply_markup=main_keyboard(),
        )

    elif data.startswith("approve_manual:") or data.startswith("reject_manual:"):
        if not is_admin(uid):
            await query.message.reply_text(
                "هذا الخيار للمشرف فقط."
            )
            return

        action, raw_id = data.split(":", 1)

        await process_manual_review(
            update, context, action, int(raw_id)
        )

    elif data.startswith("approve_taka:") or data.startswith("reject_taka:"):
        if not is_admin(uid):
            await query.message.reply_text(
                "هذا الخيار للمشرف فقط."
            )
            return

        action, raw_id = data.split(":", 1)

        await process_taka_review(
            update, context, action, int(raw_id)
        )


# =====================================================
# MANUAL ORDER REVIEW
# =====================================================

async def process_manual_review(update, context, action, order_id):
    new_status = (
        "approved"
        if action == "approve_manual"
        else "rejected"
    )

    with db() as conn:
        row = conn.execute(
            "SELECT user_id,status FROM orders WHERE id=?",
            (order_id,)
        ).fetchone()

        if not row:
            await update.callback_query.message.reply_text(
                "لم يتم العثور على الطلب."
            )
            return

        if row["status"] != "pending":
            await update.callback_query.message.reply_text(
                "تمت معالجة الطلب سابقاً."
            )
            return

        conn.execute(
            """
            UPDATE orders
            SET status=?, reviewed_at=?
            WHERE id=? AND status='pending'
            """,
            (new_status, now_iso(), order_id),
        )

    message = (
        f"✅ تمت الموافقة على طلب الشحن اليدوي #{order_id}."
        if new_status == "approved"
        else f"❌ تم رفض طلب الشحن اليدوي #{order_id}."
    )

    try:
        await context.bot.send_message(
            row["user_id"],
            message + " يرجى التواصل مع الإدارة عند الحاجة."
        )
    except Exception:
        logger.exception("Could not notify manual order user")

    await update.callback_query.edit_message_reply_markup(
        reply_markup=None
    )

    await update.callback_query.message.reply_text(
        f"تم تحديث الطلب اليدوي #{order_id}."
    )


# =====================================================
# TAKA ORDER REVIEW
# =====================================================

async def process_taka_review(update, context, action, order_id):

    if action == "reject_taka":
        with db() as conn:
            row = conn.execute(
                """
                SELECT user_id,status FROM taka_orders
                WHERE id=?
                """,
                (order_id,)
            ).fetchone()

            if not row or row["status"] != "pending":
                await update.callback_query.message.reply_text(
                    "الطلب غير موجود أو تمت معالجته."
                )
                return

            conn.execute(
                """
                UPDATE taka_orders
                SET status='rejected', reviewed_at=?
                WHERE id=? AND status='pending'
                """,
                (now_iso(), order_id),
            )

        await context.bot.send_message(
            row["user_id"],
            f"❌ تم رفض طلب Taka Live #{order_id}. "
            "تواصل مع الإدارة."
        )

        await update.callback_query.edit_message_reply_markup(
            reply_markup=None
        )

        await update.callback_query.message.reply_text(
            f"تم رفض طلب Taka #{order_id}."
        )
        return

    # Claim the order before submitting it.
    with db() as conn:
        cur = conn.execute(
            """
            UPDATE taka_orders
            SET status='submitting', reviewed_at=?
            WHERE id=? AND status='pending'
            """,
            (now_iso(), order_id),
        )

        if cur.rowcount != 1:
            await update.callback_query.message.reply_text(
                "الطلب غير موجود أو تمت معالجته سابقاً."
            )
            return

        row = conn.execute(
            "SELECT * FROM taka_orders WHERE id=?",
            (order_id,)
        ).fetchone()

    reference = row["h2h_reference"]

    payload = {
        "product": row["product_code"],
        "target": {
            "id": row["account_id"]
        },
        "reference": reference,
        "max_price": int(row["max_price_idr"]),
    }

    try:
        result = await h2h_request(
            "POST",
            "/orders",
            payload=payload
        )

        h2h_id = result.get("id")
        h2h_status = result.get("status", "queued")

        if not h2h_id:
            raise RuntimeError(
                "لم يرجع المورد رقم الطلب. يجب فحص المرجع قبل أي إعادة إرسال."
            )

        with db() as conn:
            conn.execute(
                """
                UPDATE taka_orders
                SET status='submitted',
                    h2h_order_id=?,
                    h2h_status=?,
                    h2h_response=?
                WHERE id=?
                """,
                (
                    str(h2h_id),
                    h2h_status,
                    json.dumps(result, ensure_ascii=False),
                    order_id,
                ),
            )

        await context.bot.send_message(
            row["user_id"],
            f"✅ تمت الموافقة على طلب Taka Live #{order_id} "
            "وإرساله للمورد.\n"
            f"حالة المورد: {h2h_status}\n"
            "سيتم إشعارك عند تحديث الحالة."
        )

        await update.callback_query.edit_message_reply_markup(
            reply_markup=None
        )

        await update.callback_query.message.reply_text(
            f"تم إرسال طلب Taka #{order_id} للمورد.\n"
            f"رقم المورد: {h2h_id}\n"
            f"الحالة: {h2h_status}\n"
            "استلام الطلب لا يعني اكتمال الشحن."
        )

    except Exception as e:
        logger.exception("Taka order submission failed")

        with db() as conn:
            conn.execute(
                """
                UPDATE taka_orders
                SET status='submission_error', h2h_response=?
                WHERE id=?
                """,
                (str(e)[:1500], order_id),
            )

        await update.callback_query.message.reply_text(
            f"تعذر تأكيد إرسال الطلب #{order_id}.\n"
            f"الخطأ: {str(e)[:700]}\n"
            f"مرجع المورد: {reference}\n"
            "لا تعاود الموافقة قبل فحص المرجع لدى المورد."
        )


# =====================================================
# RECEIVE TEXT
# =====================================================

async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_blocked(update.effective_user.id):
        await update.message.reply_text(
            "تم إيقاف استخدامك للبوت."
        )
        return

    if not update.message or not update.message.text:
        return

    state = context.user_data.get("state")

    if state == WAIT_ACCOUNT_ID:
        account_id = update.message.text.strip()

        if len(account_id) < 2 or len(account_id) > 80:
            await update.message.reply_text(
                "المعرف غير واضح. أرسله مرة أخرى."
            )
            return

        context.user_data["account_id"] = account_id
        context.user_data["state"] = WAIT_RECEIPT

        await update.message.reply_text(
            "تم حفظ ID الحساب.\n"
            "أرسل الآن صورة واضحة لإيصال الدفع."
        )

    elif state == WAIT_TAKA_ID:
        account_id = update.message.text.strip()

        if not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", account_id):
            await update.message.reply_text(
                "صيغة ID غير مقبولة. أرسل ID كما يظهر في حساب Taka Live."
            )
            return

        await update.message.reply_text(
            "⏳ جارٍ فحص ID لدى المورد..."
        )

        try:
            game, player_name = await lookup_taka_player(account_id)

            products = await get_taka_products()

            if not products:
                await update.message.reply_text(
                    "تم التحقق من الحساب، لكن لم يعرض المورد "
                    "باقات مطابقة لـ Taka Live.\n"
                    "لم يتم إنشاء أي طلب شحن."
                )
                context.user_data.clear()
                return

            context.user_data["taka_account_id"] = account_id
            context.user_data["taka_player_name"] = player_name
            context.user_data["taka_game_code"] = game["code"]
            context.user_data["taka_products"] = products
            context.user_data["state"] = TAKA_CHOOSE_PRODUCT

            rows = []

            for product in products[:40]:
                price = int(product.get("price", 0) or 0)

                rows.append([
                    InlineKeyboardButton(
                        f"{product.get('name', product.get('code'))} "
                        f"— {price:,} IDR",
                        callback_data=f"taka_product:{product['code']}",
                    )
                ])

            rows.append([
                InlineKeyboardButton(
                    "إلغاء",
                    callback_data="cancel"
                )
            ])

            await update.message.reply_text(
                "✅ تم التحقق من الحساب لدى المورد.\n"
                f"🎮 الاسم: {player_name}\n"
                f"🆔 ID: {account_id}\n\n"
                "اختر الباقة:",
                reply_markup=InlineKeyboardMarkup(rows),
            )

        except Exception as e:
            logger.exception("Taka lookup/catalog issue")

            await update.message.reply_text(
                "❌ لم نتمكن من تأكيد الحساب أو تجهيز الباقات.\n"
                f"{str(e)[:700]}\n"
                "لم يتم إنشاء طلب شحن."
            )

            context.user_data.clear()

    else:
        await update.message.reply_text(
            "اختر أحد الأزرار أو اكتب /start للبدء.",
            reply_markup=main_keyboard(),
        )


# =====================================================
# RECEIVE PAYMENT RECEIPT
# =====================================================

async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_blocked(update.effective_user.id):
        await update.message.reply_text(
            "تم إيقاف استخدامك للبوت."
        )
        return

    state = context.user_data.get("state")

    if state not in (WAIT_RECEIPT, WAIT_TAKA_RECEIPT):
        await update.message.reply_text(
            "ابدأ عبر /start ثم اختر خدمة الشحن."
        )
        return

    if ADMIN_ID == 0:
        await update.message.reply_text(
            "البوت غير مكتمل الإعداد: اضبط ADMIN_ID."
        )
        return

    photo = update.message.photo[-1]
    user = update.effective_user

    username = (
        f"@{user.username}"
        if user.username
        else user.full_name
    )

    # ---------------- Manual order ----------------

    if state == WAIT_RECEIPT:
        key = context.user_data.get("package_key")
        account_id = context.user_data.get("account_id")

        if key not in PACKAGES or not account_id:
            context.user_data.clear()

            await update.message.reply_text(
                "انتهت بيانات الطلب. اكتب /start."
            )
            return

        item = PACKAGES[key]

        with db() as conn:
            cur = conn.execute(
                """
                INSERT INTO orders
                (
                    user_id, username, account_id,
                    package_key, package_name, price,
                    receipt_file_id, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    user.id,
                    username,
                    account_id,
                    key,
                    item["name"],
                    item["price"],
                    photo.file_id,
                    now_iso(),
                ),
            )

            order_id = cur.lastrowid

        caption = (
            f"🆕 طلب شحن يدوي #{order_id}\n"
            f"👤 العميل: {username}\n"
            f"🆔 الحساب: {account_id}\n"
            f"📦 الباقة: {item['name']}\n"
            f"💰 السعر: {item['price']}\n"
            "🕒 بانتظار المراجعة"
        )

        try:
            await context.bot.send_photo(
                ADMIN_ID,
                photo.file_id,
                caption=caption,
                reply_markup=admin_keyboard("manual", order_id),
            )

        except Exception:
            logger.exception("Could not notify admin")

            await update.message.reply_text(
                f"تم تسجيل الطلب #{order_id} لكن تعذر إرسال إشعار للمشرف."
            )

            context.user_data.clear()
            return

        await update.message.reply_text(
            f"✅ تم استلام طلبك اليدوي #{order_id}.\n"
            "الإيصال قيد مراجعة الإدارة.",
            reply_markup=main_keyboard(),
        )

        context.user_data.clear()
        return

    # ---------------- Taka order ----------------

    product = context.user_data.get("taka_product")
    account_id = context.user_data.get("taka_account_id")
    player_name = context.user_data.get("taka_player_name")

    if not product or not account_id or not player_name:
        context.user_data.clear()

        await update.message.reply_text(
            "انتهت بيانات الطلب. اكتب /start."
        )
        return

    price = int(product.get("price", 0) or 0)
    max_price = int(product.get("price_max", price) or price)

    if max_price < price:
        max_price = price

    reference = f"tg-{user.id}-{uuid.uuid4().hex[:16]}"

    with db() as conn:
        cur = conn.execute(
            """
            INSERT INTO taka_orders
            (
                user_id, username, account_id, player_name,
                product_code, product_name, price_idr,
                max_price_idr, receipt_file_id, status,
                h2h_reference, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                user.id,
                username,
                account_id,
                player_name,
                product["code"],
                product.get("name", product["code"]),
                price,
                max_price,
                photo.file_id,
                reference,
                now_iso(),
            ),
        )

        order_id = cur.lastrowid

    caption = (
        f"🎮 طلب Taka Live #{order_id}\n"
        f"👤 العميل: {username}\n"
        f"🆔 ID: {account_id}\n"
        f"👑 الاسم المتحقق: {player_name}\n"
        f"📦 الباقة: {product.get('name')}\n"
        f"💰 سعر المورد: {price:,} IDR\n"
        f"🧾 مرجع H2H: {reference}\n"
        "🕒 بانتظار مراجعة الدفع."
    )

    try:
        await context.bot.send_photo(
            ADMIN_ID,
            photo.file_id,
            caption=caption,
            reply_markup=admin_keyboard("taka", order_id),
        )

    except Exception:
        logger.exception("Could not notify admin about Taka order")

        await update.message.reply_text(
            f"تم تسجيل طلب Taka #{order_id} "
            "لكن تعذر إرسال إشعار للمشرف."
        )

        context.user_data.clear()
        return

    await update.message.reply_text(
        f"✅ تم استلام طلب Taka Live #{order_id}.\n"
        f"الحساب: {player_name}\n"
        f"الباقة: {product.get('name')}\n"
        "الإيصال قيد مراجعة الإدارة.",
        reply_markup=main_keyboard(),
    )

    context.user_data.clear()


# =====================================================
# ERROR HANDLER
# =====================================================

async def error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE
):
    logger.error(
        "Unhandled exception",
        exc_info=context.error
    )


# =====================================================
# MAIN - SKYHOST WORKER POLLING
# =====================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "اضبط BOT_TOKEN في متغيرات البيئة."
        )

    if ADMIN_ID == 0:
        raise RuntimeError(
            "اضبط ADMIN_ID على رقم حساب المشرف."
        )

    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("block", block_command))
    app.add_handler(CommandHandler("unblock", unblock_command))
    app.add_handler(CommandHandler("taka_status", taka_status_command))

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

    logger.info("Starting Telegram bot using Polling on SKYHOST")

    app.run_polling(
        drop_pending_updates=False,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
