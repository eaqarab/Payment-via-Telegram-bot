"""Telegram Taka top-up bot with H2H GameOn integration.

Safety: this build deliberately accepts only H2H test keys (`itp_test_`).
Live keys (`itp_live_`) and purchases are blocked in code. H2H test-mode responses
are synthetic and do not validate real Taka accounts or deliver coins.
"""
import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any

import requests
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "orders.db")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "telegram-webhook")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
H2H_API_BASE = os.getenv("H2H_API_BASE", "https://h2hgameon.com/api/v1").rstrip("/")
H2H_API_KEY = os.getenv("H2H_API_KEY", "")
H2H_MODE = os.getenv("H2H_MODE", "test").strip().lower()
H2H_TAKA_GAME_CODE = os.getenv("H2H_TAKA_GAME_CODE", "").strip()
H2H_TAKA_BRAND = os.getenv("H2H_TAKA_BRAND", "taka").strip().casefold()
H2H_TAKA_PRODUCT_QUERY = os.getenv("H2H_TAKA_PRODUCT_QUERY", "taka").strip().casefold()

WAIT_ACCOUNT_ID = "wait_account_id"
WAIT_RECEIPT = "wait_receipt"
WAIT_NAME_CONFIRM = "wait_name_confirm"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
)
logger = logging.getLogger(__name__)


class H2HError(RuntimeError):
    def __init__(self, message: str, code: str = "provider_error"):
        super().__init__(message)
        self.code = code


class H2HClient:
    def __init__(self, api_base: str, api_key: str):
        if not api_key.startswith("itp_test_"):
            raise RuntimeError("هذه النسخة مقفلة على H2H Sandbox؛ يلزم مفتاح itp_test_ فقط.")
        self.base = api_base
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "taka-telegram-bot/1.0",
        })

    def request(self, method: str, path: str, *, params=None, payload=None) -> dict[str, Any]:
        try:
            response = self.session.request(
                method, f"{self.base}/{path.lstrip('/')}", params=params,
                json=payload, timeout=(5, 20),
            )
        except requests.RequestException as exc:
            raise H2HError("تعذر الاتصال بمورد الشحن. أعد المحاولة بحذر.", "network_error") from exc

        try:
            body = response.json()
        except ValueError as exc:
            raise H2HError("استجابة غير مفهومة من مورد الشحن.", "invalid_response") from exc

        if not response.ok:
            err = body.get("error", {}) if isinstance(body, dict) else {}
            code = str(err.get("code", "provider_error"))
            messages = {
                "game_not_supported": "المورد لا يدعم التحقق من حساب Taka حاليًا.",
                "account_not_found": "لم يتم العثور على الحساب؛ تحقق من المعرّف.",
                "provider_unavailable": "خدمة التحقق لدى المورد غير متاحة مؤقتًا.",
                "insufficient_balance": "رصيد حساب المورد غير كافٍ.",
                "quota_exceeded": "تم تجاوز حصة فحص الحساب لدى المورد.",
                "unauthorized": "مفتاح المورد غير صالح.",
                "invalid_key": "مفتاح المورد غير صالح.",
            }
            raise H2HError(messages.get(code, f"رفض المورد الطلب ({code})."), code)

        if not isinstance(body, dict):
            raise H2HError("استجابة غير مفهومة من مورد الشحن.", "invalid_response")
        return body

    def supported_taka_game(self) -> str:
        body = self.request("GET", "/lookups/games")
        games = body.get("data", [])

        for game in games if isinstance(games, list) else []:
            if not isinstance(game, dict):
                continue

            code = str(game.get("code", ""))
            name = str(game.get("name", ""))

            if not game.get("available", True):
                continue

            if H2H_TAKA_GAME_CODE:
                if code.casefold() == H2H_TAKA_GAME_CODE.casefold():
                    return code
            elif "taka" in f"{code} {name}".casefold():
                return code

        raise H2HError(
            "فحص اسم Taka غير موجود ضمن الألعاب المتاحة لدى H2H؛ لن نطلب إيصالًا أو ننشئ شحنة.",
            "game_not_supported",
        )

    def products(self) -> list[dict[str, Any]]:
        data: list[dict[str, Any]] = []
        after = None

        for _ in range(10):
            params = {"limit": 200}
            if after:
                params["after"] = after

            body = self.request("GET", "/catalog/products", params=params)
            rows = body.get("data", [])

            if isinstance(rows, list):
                data.extend(row for row in rows if isinstance(row, dict))

            paging = body.get("paging", {}) or {}
            if not paging.get("has_more"):
                break

            after = paging.get("next_after")
            if not after:
                break

        matched = []

        for product in data:
            brand = product.get("brand", {}) or {}
            brand_text = " ".join(
                str(brand.get(k, "")) for k in ("name", "slug", "id")
            )
            product_text = f"{brand_text} {product.get('name', '')}".casefold()

            if (
                H2H_TAKA_BRAND not in product_text
                and H2H_TAKA_PRODUCT_QUERY not in str(product.get("name", "")).casefold()
            ):
                continue

            if not product.get("available", False):
                continue

            try:
                price = int(product["price"])
                max_price = int(product.get("price_max", price))
            except (KeyError, TypeError, ValueError):
                continue

            if not str(product.get("code", "")).startswith("F"):
                continue

            fields = product.get("fields", []) or []
            supported = {"id", "zone"}

            required_unknown = [
                field for field in fields
                if field.get("required") and field.get("key") not in supported
            ]

            if required_unknown:
                continue

            matched.append({
                **product,
                "price": price,
                "price_max": max_price,
            })

        return matched

    def lookup_player(self, game: str, player_id: str) -> str:
        body = self.request(
            "POST",
            "/lookups/player",
            payload={"game": game, "id": player_id},
        )

        name = body.get("name")

        if not isinstance(name, str) or not name.strip():
            raise H2HError(
                "لم يرجع المورد اسمًا موثقًا للحساب؛ أوقفنا الطلب.",
                "name_missing",
            )

        return name.strip()

    def create_order(
        self,
        product: dict[str, Any],
        player_id: str,
        reference: str,
    ) -> dict[str, Any]:

        current = next(
            (p for p in self.products() if p.get("code") == product["code"]),
            None,
        )

        if not current:
            raise H2HError(
                "الباقة لم تعد متاحة في كتالوج المورد.",
                "product_unavailable",
            )

        payload = {
            "product": current["code"],
            "target": {"id": player_id},
            "reference": reference,
            "max_price": current["price_max"],
        }

        return self.request("POST", "/orders", payload=payload)

    def order_status(self, provider_order_id: str) -> dict[str, Any]:
        return self.request("GET", f"/orders/{provider_order_id}")


def db():
    conn = sqlite3.connect(DB_PATH)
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
                player_name TEXT,
                provider_product_code TEXT,
                provider_order_id TEXT,
                provider_reference TEXT,
                provider_status TEXT
            )
        """)

        existing = {
            r[1] for r in conn.execute("PRAGMA table_info(orders)")
        }

        for column, sql_type in (
            ("player_name", "TEXT"),
            ("provider_product_code", "TEXT"),
            ("provider_order_id", "TEXT"),
            ("provider_reference", "TEXT"),
            ("provider_status", "TEXT"),
        ):
            if column not in existing:
                conn.execute(
                    f"ALTER TABLE orders ADD COLUMN {column} {sql_type}"
                )


def h2h() -> H2HClient:
    if H2H_MODE != "test":
        raise RuntimeError(
            "التكامل الحي معطل عمدًا في هذه النسخة؛ H2H_MODE يجب أن يكون test."
        )

    if not H2H_API_KEY:
        raise RuntimeError(
            "أضف مفتاح H2H Sandbox الذي يبدأ بـ itp_test_ إلى متغير البيئة."
        )

    return H2HClient(H2H_API_BASE, H2H_API_KEY)


def main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛒 شراء / شحن", callback_data="buy")],
        [InlineKeyboardButton("📦 الباقات المتاحة", callback_data="packages")],
        [InlineKeyboardButton("ℹ️ التعليمات", callback_data="help")],
    ])


def format_idr(value: int) -> str:
    return f"{value:,} IDR"
