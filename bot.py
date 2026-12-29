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
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters,
)

# ============================================================
# SETTINGS - set these in your hosting environment variables
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "orders.db")

# H2H GameOn API. Never paste the API key into public source code.
H2H_API_KEY = os.getenv("H2H_API_KEY", "").strip()
H2H_BASE_URL = os.getenv("H2H_BASE_URL", "https://h2hgameon.com/api/v1").rstrip("/")
# Optional: exact code from GET /lookups/games. If empty, the bot searches for Taka Live.
H2H_GAME_CODE = os.getenv("H2H_GAME_CODE", "").strip()
# Optional: restrict Taka products to a matching brand/product name.
TAKA_PRODUCT_KEYWORD = os.getenv("TAKA_PRODUCT_KEYWORD", "taka").strip().lower()

# Existing manual/Asia-card packages (edit names/prices to your own current offers).
PACKAGES = {
    "p1": {"name": "الباقة الصغيرة", "price": "5,000 دينار"},
    "p2": {"name": "الباقة المتوسطة", "price": "10,000 دينار"},
    "p3": {"name": "الباقة الكبيرة", "price": "20,000 دينار"},
}

WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "telegram-webhook").strip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

WAIT_ACCOUNT_ID = "wait_account_id"
WAIT_RECEIPT = "wait_receipt"
WAIT_TAKA_ID = "wait_taka_id"
WAIT_TAKA_RECEIPT = "wait_taka_receipt"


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
            "SELECT 1 FROM user_blocks WHERE user_id=?", (user_id,)
        ).fetchone() is not None


def main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎮 شحن Taka Live عبر المورد", callback_data="taka_start")],
        [InlineKeyboardButton("🛒 طلب شحن يدوي / بطاقة آسيا", callback_data="buy")],
        [InlineKeyboardButton("📦 الباقات والأسعار اليدوية", callback_data="packages")],
        [InlineKeyboardButton("ℹ️ التعليمات", callback_data="help")],
    ])


def admin_keyboard(kind, order_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ موافقة", callback_data=f"approve_{kind}:{order_id}"),
        InlineKeyboardButton("❌ رفض", callback_data=f"reject_{kind}:{order_id}"),
    ]])


def packages_text():
    lines = ["📦 الباقات اليدوية المتاحة:"]
    for item in PACKAGES.values():
        lines.append(f"• {item['name']} — {item['price']}")
    return "\n".join(lines)


async def h2h_request(method, path, payload=None, params=None):
    if not H2H_API_KEY:
        raise RuntimeError("H2H_API_KEY غير مضبوط في إعدادات الاستضافة.")
    headers = {
        "Authorization": f"Bearer {H2H_API_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.request(
            method, f"{H2H_BASE_URL}{path}",
            headers=headers, json=payload, params=params,
        )
    try:
        data = response.json()
    except Exception:
        data = {"raw": response.text[:1000]}
    if response.status_code >= 400:
        error = data.get("error", {}) if isinstance(data, dict) else {}
        message = error.get("message") or error.get("code") or str(data)
        raise RuntimeError(f"H2H HTTP {response.status_code}: {message}")
    return data


async def get_taka_game():
    data = await h2h_request("GET", "/lookups/games")
    games = data.get("data", []) if isinstance(data, dict) else []
    if H2H_GAME_CODE:
        for game in games:
            if game.get("code") == H2H_GAME_CODE and game.get("available", True):
                return game
        raise RuntimeError("H2H_GAME_CODE غير موجود أو غير متاح ضمن قائمة فحص الحسابات.")
    matches = []
    for game in games:
        text = f"{game.get('code', '')} {game.get('name', '')}".lower()
        if "taka" in text and game.get("available", True):
            matches.append(game)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise RuntimeError(
            "المورد لا يعرض Taka Live ضمن الألعاب المتاحة لفحص ID. "
            "لن نقبل ID ولن ندّعي التحقق منه."
        )
    raise RuntimeError(
        "وجدت أكثر من خيار يحمل اسم Taka. اضبط H2H_GAME_CODE برمز Taka Live الصحيح."
    )


async def lookup_taka_player(account_id):
    game = await get_taka_game()
    payload = {"game": game["code"], "id": account_id}
    if game.get("needs_zone"):
        raise RuntimeError(
            "المورد يطلب Zone/Server لهذا المنتج. هذا الإصدار لا يخمّن المنطقة؛ "
            "يلزم إضافة حقل المنطقة الصحيح قبل قبول الطلب."
        )
    payload["zone"] = None
    data = await h2h_request("POST", "/lookups/player", payload=payload)
    player_name = (data.get("name") or "").strip()
    if not player_name:
        raise RuntimeError("المورد لم يُرجع اسم الحساب؛ لم يتم اعتبار ID متحققاً.")
    return game, player_name


async def get_taka_products(game_code):
    data = await h2h_request("GET", "/catalog/products")
    products = data.get("data", []) if isinstance(data, dict) else []
    selected = []
    for p in products:
        brand = p.get("brand") or {}
        brand_text = f"{brand.get('name', '')} {brand.get('slug', '')}".lower()
        product_text = str(p.get("name", "")).lower()
        if TAKA_PRODUCT_KEYWORD in brand_text or TAKA_PRODUCT_KEYWORD in product_text:
            if p.get("available", True) and int(p.get("price", 0) or 0) > 0:
                selected.append(p)
    # Do not silently show unrelated games if provider's catalog does not identify Taka.
    return selected


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    user = update.effective_user
    if is_blocked(user.id):
        await update.effective_message.reply_text("تم إيقاف استخدامك للبوت. تواصل مع الإدارة.")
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


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text("هذا الأمر للمشرف فقط.")
        return
    with db() as conn:
        pending_manual = conn.execute(
            "SELECT COUNT(*) n FROM orders WHERE status='pending'"
        ).fetchone()["n"]
        pending_taka = conn.execute(
            "SELECT COUNT(*) n FROM taka_orders WHERE status='pending'"
        ).fetchone()["n"]
        total_manual = conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"]
        total_taka = conn.execute("SELECT COUNT(*) n FROM taka_orders").fetchone()["n"]
    await update.effective_message.reply_text(
        f"لوحة المشرف\n"
        f"طلبات الشحن اليدوي المعلقة: {pending_manual}\n"
        f"طلبات Taka Live المعلقة: {pending_taka}\n"
        f"إجمالي الطلبات اليدوية: {total_manual}\n"
        f"إجمالي طلبات Taka Live: {total_taka}\n\n"
        "أوامر الإدارة:\n"
        "/block USER_ID — حظر مستخدم\n"
        "/unblock USER_ID — فك الحظر\n"
        "/taka_status ORDER_ID — تحديث حالة طلب Taka من المورد"
    )


async def block_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("استخدم: /block USER_ID")
        return
    uid = int(context.args[0])
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_blocks(user_id, blocked_at) VALUES (?,?)",
            (uid, now_iso()),
        )
    await update.effective_message.reply_text(f"تم حظر المستخدم {uid}.")


async def unblock_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("استخدم: /unblock USER_ID")
        return
    uid = int(context.args[0])
    with db() as conn:
        conn.execute("DELETE FROM user_blocks WHERE user_id=?", (uid,))
    await update.effective_message.reply_text(f"تم فك حظر المستخدم {uid}.")


async def taka_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("استخدم: /taka_status رقم_الطلب")
        return
    local_id = int(context.args[0])
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM taka_orders WHERE id=?", (local_id,)
        ).fetchone()
    if not row or not row["h2h_order_id"]:
        await update.effective_message.reply_text("لا يوجد رقم طلب لدى المورد لهذا الطلب.")
        return
    try:
        data = await h2h_request("GET", f"/orders/{row['h2h_order_id']}")
        status = data.get("status", "unknown")
        with db() as conn:
            conn.execute(
                "UPDATE taka_orders SET h2h_status=?, h2h_response=? WHERE id=?",
                (status, json.dumps(data, ensure_ascii=False), local_id),
            )
            if status in ("succeeded", "failed"):
                conn.execute(
                    "UPDATE taka_orders SET status=? WHERE id=?",
                    (status, local_id),
                )
        await update.effective_message.reply_text(
            f"طلب Taka #{local_id}\nحالة المورد: {status}\n"
            f"رقم المورد: {row['h2h_order_id']}"
        )
        if status in ("succeeded", "failed"):
            msg = "✅ اكتمل شحن Taka Live بنجاح." if status == "succeeded" else "❌ فشل تنفيذ شحن Taka Live. تواصل مع الإدارة."
            await context.bot.send_message(row["user_id"], f"{msg}\nطلبك المحلي: #{local_id}")
    except Exception as e:
        logger.exception("H2H status check failed")
        await update.effective_message.reply_text(f"تعذر تحديث الحالة: {e}")


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    uid = update.effective_user.id

    if is_blocked(uid) and uid != ADMIN_ID:
        await query.message.reply_text("تم إيقاف استخدامك للبوت.")
        return

    if data == "buy":
        rows = [
            [InlineKeyboardButton(
                f"{item['name']} — {item['price']}",
                callback_data=f"package:{key}",
            )]
            for key, item in PACKAGES.items()
        ]
        rows.append([InlineKeyboardButton("إلغاء", callback_data="cancel")])
        await query.message.reply_text(
            "اختر الباقة اليدوية:", reply_markup=InlineKeyboardMarkup(rows)
        )

    elif data == "packages":
        await query.message.reply_text(packages_text(), reply_markup=main_keyboard())

    elif data == "help":
        await query.message.reply_text(
            "طريقة طلب الشحن اليدوي:\n"
            "1) اختر الباقة.\n2) أرسل ID الحساب.\n"
            "3) أرسل صورة إيصال الدفع.\n4) ينتظر الطلب مراجعة المشرف.\n\n"
            "Taka Live: يتم فحص ID لدى المورد أولاً، ثم تختار الباقة وترسل الإيصال. "
            "لا ينفذ المورد الشحن إلا بعد موافقة المشرف.\n"
            "استخدم /cancel للإلغاء.",
            reply_markup=main_keyboard(),
        )

    elif data == "taka_start":
        if not H2H_API_KEY:
            await query.message.reply_text("خدمة Taka Live غير مفعلة حالياً. يرجى مراجعة الإدارة.")
            return
        context.user_data.clear()
        context.user_data["state"] = WAIT_TAKA_ID
        await query.message.reply_text(
            "🎮 شحن Taka Live\nأرسل ID حسابك فقط. سيتم التحقق منه لدى المورد قبل عرض الباقات."
        )

    elif data.startswith("package:"):
        key = data.split(":", 1)[1]
        if key not in PACKAGES:
            await query.message.reply_text("هذه الباقة غير متاحة حالياً.")
            return
        context.user_data["package_key"] = key
        context.user_data["state"] = WAIT_ACCOUNT_ID
        item = PACKAGES[key]
        await query.message.reply_text(
            f"اخترت {item['name']} بسعر {item['price']}.\n"
            "أرسل الآن معرف الحساب (ID):"
        )

    elif data.startswith("taka_product:"):
        if context.user_data.get("state") != "taka_choose_product":
            await query.message.reply_text("انتهت جلسة الطلب. اكتب /start من جديد.")
            return
        product_code = data.split(":", 1)[1]
        products = context.user_data.get("taka_products", [])
        product = next((p for p in products if p.get("code") == product_code), None)
        if not product:
            await query.message.reply_text("انتهت صلاحية قائمة الباقات. ابدأ من جديد.")
            return
        context.user_data["taka_product"] = product
        context.user_data["state"] = WAIT_TAKA_RECEIPT
        price = int(product.get("price", 0))
        context.user_data["taka_price_idr"] = price
        await query.message.reply_text(
            f"الباقة: {product.get('name')}\n"
            f"سعر المورد الحالي: {price:,} IDR\n\n"
            "أرسل صورة إيصال الدفع ليتم إرسال الطلب إلى الإدارة للمراجعة.\n"
            "لن يتم إرسال أمر الشحن للمورد إلا بعد موافقة المشرف."
        )

    elif data == "cancel":
        context.user_data.clear()
        await query.message.reply_text("تم إلغاء الطلب.", reply_markup=main_keyboard())

    elif data.startswith("approve_manual:") or data.startswith("reject_manual:"):
        if uid != ADMIN_ID:
            await query.message.reply_text("هذا الخيار للمشرف فقط.")
            return
        action, raw_id = data.split(":", 1)
        await process_manual_review(update, context, action, int(raw_id))

    elif data.startswith("approve_taka:") or data.startswith("reject_taka:"):
        if uid != ADMIN_ID:
            await query.message.reply_text("هذا الخيار للمشرف فقط.")
            return
        action, raw_id = data.split(":", 1)
        await process_taka_review(update, context, action, int(raw_id))


async def process_manual_review(update, context, action, order_id):
    new_status = "approved" if action == "approve_manual" else "rejected"
    with db() as conn:
        row = conn.execute(
            "SELECT user_id,status FROM orders WHERE id=?", (order_id,)
        ).fetchone()
        if not row:
            await update.callback_query.message.reply_text("لم يتم العثور على الطلب.")
            return
        if row["status"] != "pending":
            await update.callback_query.message.reply_text("تمت معالجة الطلب سابقاً.")
            return
        conn.execute(
            "UPDATE orders SET status=?, reviewed_at=? WHERE id=?",
            (new_status, now_iso(), order_id),
        )
    msg = (
        f"✅ تمت الموافقة على طلب الشحن اليدوي #{order_id}. يرجى انتظار التنفيذ."
        if new_status == "approved"
        else f"❌ تم رفض طلب الشحن اليدوي #{order_id}. تواصل مع الإدارة عند الحاجة."
    )
    try:
        await context.bot.send_message(row["user_id"], msg)
    except Exception:
        logger.exception("Failed to notify manual order user")
    await update.callback_query.edit_message_reply_markup(reply_markup=None)
    await update.callback_query.message.reply_text(f"تم تحديث الطلب اليدوي #{order_id}.")


async def process_taka_review(update, context, action, order_id):
    if action == "reject_taka":
        with db() as conn:
            row = conn.execute(
                "SELECT user_id,status FROM taka_orders WHERE id=?", (order_id,)
            ).fetchone()
            if not row or row["status"] != "pending":
                await update.callback_query.message.reply_text("الطلب غير موجود أو تمت معالجته.")
                return
            conn.execute(
                "UPDATE taka_orders SET status='rejected', reviewed_at=? WHERE id=?",
                (now_iso(), order_id),
            )
        await context.bot.send_message(
            row["user_id"], f"❌ تم رفض طلب Taka Live #{order_id}. تواصل مع الإدارة."
        )
        await update.callback_query.edit_message_reply_markup(reply_markup=None)
        await update.callback_query.message.reply_text(f"تم رفض طلب Taka #{order_id}.")
        return

    # Claim the pending row first, preventing two admin clicks from creating two orders.
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM taka_orders WHERE id=?", (order_id,)
        ).fetchone()
        if not row or row["status"] != "pending":
            await update.callback_query.message.reply_text("الطلب غير موجود أو تمت معالجته.")
            return
        conn.execute(
            "UPDATE taka_orders SET status='submitting', reviewed_at=? WHERE id=? AND status='pending'",
            (now_iso(), order_id),
        )

    reference = row["h2h_reference"]
    payload = {
        "product": row["product_code"],
        "target": {"id": row["account_id"]},
        "reference": reference,
        "max_price": int(row["max_price_idr"]),
    }
    try:
        result = await h2h_request("POST", "/orders", payload=payload)
        h2h_id = result.get("id")
        h2h_status = result.get("status", "queued")
        with db() as conn:
            conn.execute(
                """UPDATE taka_orders
                   SET status='submitted', h2h_order_id=?, h2h_status=?, h2h_response=?
                   WHERE id=?""",
                (h2h_id, h2h_status, json.dumps(result, ensure_ascii=False), order_id),
            )
        await context.bot.send_message(
            row["user_id"],
            f"✅ تمت الموافقة على طلب Taka Live #{order_id} وإرساله للمورد.\n"
            f"حالة المورد الحالية: {h2h_status}\nسيتم إشعارك عند تحديث الحالة."
        )
        await update.callback_query.edit_message_reply_markup(reply_markup=None)
        await update.callback_query.message.reply_text(
            f"تم إرسال طلب Taka #{order_id} للمورد.\n"
            f"رقم المورد: {h2h_id}\nالحالة: {h2h_status}\n"
            "ملاحظة: استلام HTTP 201 لا يعني أن الشحن اكتمل."
        )
    except Exception as e:
        # Keep the unique reference and do not automatically retry an ambiguous timeout.
        with db() as conn:
            conn.execute(
                "UPDATE taka_orders SET status='submission_error', h2h_response=? WHERE id=?",
                (str(e)[:1500], order_id),
            )
        await update.callback_query.message.reply_text(
            f"تعذر تأكيد إرسال الطلب #{order_id}: {e}\n"
            f"لا تضغط موافقة مرة ثانية ولا تنشئ طلباً جديداً قبل فحص المرجع لدى المورد:\n{reference}"
        )


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_blocked(update.effective_user.id):
        await update.message.reply_text("تم إيقاف استخدامك للبوت.")
        return
    state = context.user_data.get("state")

    if state == WAIT_ACCOUNT_ID:
        account_id = update.message.text.strip()
        if len(account_id) < 2 or len(account_id) > 80:
            await update.message.reply_text("المعرف غير واضح. أرسله مرة أخرى.")
            return
        context.user_data["account_id"] = account_id
        context.user_data["state"] = WAIT_RECEIPT
        await update.message.reply_text(
            "تم حفظ ID الحساب.\nأرسل الآن صورة واضحة لإيصال الدفع."
        )

    elif state == WAIT_TAKA_ID:
        account_id = update.message.text.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", account_id):
            await update.message.reply_text("صيغة ID غير مقبولة. أرسل ID كما يظهر في حساب Taka Live.")
            return
        await update.message.reply_text("⏳ جارٍ فحص ID لدى المورد...")
        try:
            game, player_name = await lookup_taka_player(account_id)
            products = await get_taka_products(game["code"])
            if not products:
                await update.message.reply_text(
                    "تم التحقق من الحساب، لكن لم يعرض كتالوج المورد باقات مرتبطة بـ Taka Live. "
                    "لم يتم إنشاء أي طلب شحن. راجع الإدارة."
                )
                context.user_data.clear()
                return
            context.user_data["taka_account_id"] = account_id
            context.user_data["taka_player_name"] = player_name
            context.user_data["taka_products"] = products
            context.user_data["state"] = "taka_choose_product"
            rows = []
            for p in products[:40]:
                price = int(p.get("price", 0) or 0)
                rows.append([InlineKeyboardButton(
                    f"{p.get('name', p.get('code'))} — {price:,} IDR",
                    callback_data=f"taka_product:{p['code']}",
                )])
            rows.append([InlineKeyboardButton("إلغاء", callback_data="cancel")])
            await update.message.reply_text(
                f"✅ تم التحقق من الحساب لدى المورد.\n"
                f"🎮 الاسم: {player_name}\n🆔 ID: {account_id}\n"
                f"اختر الباقة:",
                reply_markup=InlineKeyboardMarkup(rows),
            )
        except Exception as e:
            logger.warning("Taka lookup/catalog issue: %s", e)
            await update.message.reply_text(
                f"❌ لم نتمكن من تأكيد الحساب أو تجهيز الباقات.\n{e}\n"
                "لم يتم إنشاء طلب شحن. حاول لاحقاً أو تواصل مع الإدارة."
            )
            context.user_data.clear()

    else:
        await update.message.reply_text(
            "اختر أحد الأزرار أو اكتب /start للبدء.",
            reply_markup=main_keyboard(),
        )


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("state")
    if state not in (WAIT_RECEIPT, WAIT_TAKA_RECEIPT):
        await update.message.reply_text("ابدأ عبر /start ثم اختر خدمة الشحن.")
        return
    if ADMIN_ID == 0:
        await update.message.reply_text("البوت غير مكتمل الإعداد: اضبط ADMIN_ID.")
        return

    photo = update.message.photo[-1]
    user = update.effective_user
    username = f"@{user.username}" if user.username else user.full_name

    if state == WAIT_RECEIPT:
        key = context.user_data.get("package_key")
        account_id = context.user_data.get("account_id")
        if key not in PACKAGES or not account_id:
            context.user_data.clear()
            await update.message.reply_text("انتهت بيانات الطلب. اكتب /start.")
            return
        item = PACKAGES[key]
        with db() as conn:
            cur = conn.execute(
                """INSERT INTO orders
                (user_id,username,account_id,package_key,package_name,price,
                 receipt_file_id,status,created_at)
                VALUES (?,?,?,?,?,?,?,'pending',?)""",
                (user.id, username, account_id, key, item["name"],
                 item["price"], photo.file_id, now_iso()),
            )
            order_id = cur.lastrowid
        caption = (
            f"🆕 طلب شحن يدوي #{order_id}\n👤 العميل: {username}\n"
            f"🆔 الحساب: {account_id}\n📦 الباقة: {item['name']}\n"
            f"💰 السعر: {item['price']}\n🕒 بانتظار المراجعة"
        )
        try:
            await context.bot.send_photo(
                ADMIN_ID, photo.file_id, caption=caption,
                reply_markup=admin_keyboard("manual", order_id),
            )
        except Exception:
            logger.exception("Could not notify admin about manual order")
            await update.message.reply_text(
                f"تم تسجيل الطلب #{order_id} لكن تعذر إرسال إشعار للمشرف. تواصل مع الإدارة."
            )
            context.user_data.clear()
            return
        await update.message.reply_text(
            f"✅ تم استلام طلبك اليدوي #{order_id} وإرسال الإيصال للمشرف.",
            reply_markup=main_keyboard(),
        )
        context.user_data.clear()
        return

    # Taka Live request: player ID was verified and package selected before receipt.
    product = context.user_data.get("taka_product")
    account_id = context.user_data.get("taka_account_id")
    player_name = context.user_data.get("taka_player_name")
    if not product or not account_id or not player_name:
        context.user_data.clear()
        await update.message.reply_text("انتهت بيانات الطلب. اكتب /start.")
        return

    price = int(product.get("price", 0) or 0)
    # A small price buffer is not guessed: use provider's price_max when supplied,
    # otherwise exact current price. User/admin should check the catalog if it changes.
    max_price = int(product.get("price_max", price) or price)
    reference = f"tg-{user.id}-{uuid.uuid4().hex[:16]}"
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO taka_orders
            (user_id,username,account_id,player_name,product_code,product_name,
             price_idr,max_price_idr,receipt_file_id,status,h2h_reference,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)""",
            (user.id, username, account_id, player_name, product["code"],
             product.get("name", product["code"]), price, max_price,
             photo.file_id, reference, now_iso()),
        )
        order_id = cur.lastrowid
    caption = (
        f"🎮 طلب Taka Live #{order_id}\n👤 العميل: {username}\n"
        f"🆔 ID: {account_id}\n👑 الاسم المتحقق: {player_name}\n"
        f"📦 الباقة: {product.get('name')}\n"
        f"💰 سعر المورد: {price:,} IDR\n"
        f"🧾 مرجع H2H: {reference}\n"
        "🕒 بانتظار مراجعة الدفع. لن يتم الإرسال للمورد قبل الموافقة."
    )
    try:
        await context.bot.send_photo(
            ADMIN_ID, photo.file_id, caption=caption,
            reply_markup=admin_keyboard("taka", order_id),
        )
    except Exception:
        logger.exception("Could not notify admin about Taka order")
        await update.message.reply_text(
            f"تم تسجيل طلب Taka #{order_id} لكن تعذر إرسال إشعار للمشرف. تواصل مع الإدارة."
        )
        context.user_data.clear()
        return
    await update.message.reply_text(
        f"✅ تم استلام طلب Taka Live #{order_id}.\n"
        f"الحساب: {player_name}\nالباقة: {product.get('name')}\n"
        "الإيصال قيد مراجعة الإدارة.",
        reply_markup=main_keyboard(),
    )
    context.user_data.clear()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.exception("Unhandled exception:", exc_info=context.error)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("اضبط BOT_TOKEN في متغيرات البيئة.")
    if ADMIN_ID == 0:
        raise RuntimeError("اضبط ADMIN_ID على رقم حساب المشرف في تيليجرام.")
    init_db()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("block", block_command))
    app.add_handler(CommandHandler("unblock", unblock_command))
    app.add_handler(CommandHandler("taka_status", taka_status_command))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.PHOTO, receive_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text))
    app.add_error_handler(error_handler)

    host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if not host:
        raise RuntimeError("لم يتم العثور على RENDER_EXTERNAL_HOSTNAME في Render.")
    port = int(os.getenv("PORT", "10000"))
    webhook_url = f"https://{host}/{WEBHOOK_PATH}"
    logger.info("Starting Telegram webhook at %s", webhook_url)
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
