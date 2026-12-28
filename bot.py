import os
import json
import html
import hashlib
import requests
import datetime
import random
import re
import string
import sqlite3
import threading
import math
import time
import uuid
from functools import wraps
import pytz
from urllib.parse import urlencode, urlparse, parse_qs


from apscheduler.schedulers.background import BackgroundScheduler
from telebot import TeleBot, types
from telebot.handler_backends import ContinueHandling

def _normalize(text: str) -> str:
    """
    Убирает эмодзи и любые спецсимволы, заменяя их на пробел,
    сводит к нижнему регистру и склеивает повторяющиеся пробелы.
    """
    # всё, что не буква/цифра → пробел
    cleaned = re.sub(r'[^0-9A-Za-zА-Яа-я]+', ' ', text)
    # убрать «лишние» пробелы и привести к lower
    return re.sub(r'\s+', ' ', cleaned).strip().lower()

# ------------------------------------------------------------------------
#   1. Загрузка переменных окружения и инициализация бота
# ------------------------------------------------------------------------
TOKEN = os.getenv("TOKEN")
if not TOKEN:
    raise RuntimeError(
        "Environment variable TOKEN is not set! "
        "Run the container with -e TOKEN=<your_token>."
    )

ADMIN_ID = int(os.getenv("ADMIN_ID", "424751188"))

# Баллы начисляются вдвое медленнее, чем раньше.
PURCHASE_POINTS_DIVISOR = 60
REFERRAL_BONUS_POINTS = 200
CUSTOMER_CANCEL_WINDOW_MINUTES = 5
PUBLIC_REVIEW_LIMIT = 15
REVIEWS_PER_PAGE = 5

GROUP_CHAT_ID    = int(os.getenv("GROUP_CHAT_ID",    "-1002414380144"))
PERSONAL_CHAT_ID = int(os.getenv("PERSONAL_CHAT_ID", "0"))

# Сами платёжные данные задаются только в закрытых Railway Variables.
# В исходном коде и пользовательском профиле реквизиты не хранятся.
PAYMENT_METHODS = {
    "rub": ("🇷🇺 Рубли", "🇷🇺 Rubles", "PAYMENT_RUB"),
    "iban": ("🇹🇷 IBAN", "🇹🇷 IBAN", "PAYMENT_IBAN"),
    "crypto": ("₿ Крипта", "₿ Crypto", "PAYMENT_CRYPTO"),
    "uah": ("🇺🇦 Гривны", "🇺🇦 Hryvnia", "PAYMENT_UAH"),
}

# После доставки подтверждение нужно для переводов и онлайн-оплаты.
# Для наличных и бесплатного заказа пользователь ничего не отправляет.
PROOF_REQUIRED_DELIVERY_METHODS = {
    "rub", "dollar", "euro", "uah", "iban", "crypto",
}

BOT_VERSION = "2026.10.19-order-points-cleanup-v51"
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
# Search context for this Alanya delivery shop; the customer's original text is retained.
DELIVERY_SEARCH_CONTEXT = os.getenv("DELIVERY_SEARCH_CONTEXT", "Alanya, Antalya, Türkiye").strip()
GOOGLE_MAPS_REGION_CODE = os.getenv("GOOGLE_MAPS_REGION_CODE", "tr").strip().lower()

print("GROUP_CHAT_ID =", GROUP_CHAT_ID, flush=True)
print("BOT_VERSION =", BOT_VERSION, flush=True)
print(
    "PAYMENT_VARIABLES =",
    {
        env_name: bool(os.getenv(env_name, "").strip())
        for _label_ru, _label_en, env_name in PAYMENT_METHODS.values()
    },
    flush=True,
)

bot = TeleBot(TOKEN, parse_mode="HTML")

# ------------------------------------------------------------------------
#   2. Пути к JSON-файлам и БД (персистентный том /data)
# ------------------------------------------------------------------------
DATA_DIR = os.getenv("BOT_DATA_DIR", "/data")
os.makedirs(DATA_DIR, exist_ok=True)
MENU_PATH = os.path.join(DATA_DIR, "menu.json")
LANG_PATH = os.path.join(DATA_DIR, "languages.json")