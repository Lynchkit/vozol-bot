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
import logging
import threading
import math
import time
import uuid
import unicodedata
from functools import wraps
from contextlib import closing, contextmanager
from copy import deepcopy
from decimal import Decimal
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

BOT_VERSION = "2026.12.29-address-history-v66"
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
# Search context for this Alanya delivery shop; the customer's original text is retained.
DELIVERY_SEARCH_CONTEXT = os.getenv("DELIVERY_SEARCH_CONTEXT", "Alanya, Antalya, Türkiye").strip()
GOOGLE_MAPS_REGION_CODE = os.getenv("GOOGLE_MAPS_REGION_CODE", "tr").strip().lower()
# Disable customer text searches independently of courier routes and live location.
CHECKOUT_PLACES_ENABLED = os.getenv("CHECKOUT_PLACES_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}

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
DB_PATH = os.path.join(DATA_DIR, "database.db")
# ------------------------------------------------------------------------
#   3. Функция для получения локального подключения к БД
# ------------------------------------------------------------------------
def get_db_connection():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    return conn

# ------------------------------------------------------------------------

# ------------------------------------------------------------------------
# ------------------------------------------------------------------------
#   4. Инициализация SQLite и создание таблиц (при старте)
# ------------------------------------------------------------------------


conn_init = get_db_connection()
cursor_init = conn_init.cursor()

# лог всех нажатий "Order Delivered"
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS delivered_log (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id   INTEGER,
        currency   TEXT,
        qty        INTEGER,
        timestamp  TEXT
    )
""")
conn_init.commit()

#   Инициализация таблицы для хранения счётчиков доставленных товаров
# ------------------------------------------------------------------------
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS delivered_counts (
        currency TEXT PRIMARY KEY,
        count    INTEGER DEFAULT 0
    )
""")
conn_init.commit()

# Создание таблицы users
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS users (
        chat_id        INTEGER PRIMARY KEY,
        points         INTEGER DEFAULT 0,
        referral_code  TEXT UNIQUE,
        referred_by    INTEGER,
        last_address   TEXT,
        last_place_id  TEXT,
        last_contact   TEXT,
        language       TEXT,
        username       TEXT,
        first_name     TEXT,
        last_name      TEXT,
        registered_at  TEXT,
        last_seen_at   TEXT,
        is_active      INTEGER,
        inactive_reason TEXT,
        status_updated_at TEXT
    )
""")
# Миграция существующей БД Railway: каждый отсутствующий столбец добавляется
# отдельно, поэтому наличие одного поля не мешает добавить остальные.
cursor_init.execute("PRAGMA table_info(users)")
user_columns = {row[1] for row in cursor_init.fetchall()}
for column_name, column_type in (
    ("last_address", "TEXT"),
    ("last_place_id", "TEXT"),
    ("last_contact", "TEXT"),
    ("language", "TEXT"),
    ("username", "TEXT"),
    ("first_name", "TEXT"),
    ("last_name", "TEXT"),
    ("registered_at", "TEXT"),
    ("last_seen_at", "TEXT"),
    # NULL у старых записей означает: Telegram ещё не подтвердил доступность.
    ("is_active", "INTEGER"),
    ("inactive_reason", "TEXT"),
    ("status_updated_at", "TEXT"),
):
    if column_name not in user_columns:
        cursor_init.execute(f"ALTER TABLE users ADD COLUMN {column_name} {column_type}")
cursor_init.execute(
    "CREATE INDEX IF NOT EXISTS idx_users_registered_at ON users(registered_at)"
)
cursor_init.execute(
    "CREATE INDEX IF NOT EXISTS idx_users_is_active ON users(is_active)"
)
conn_init.commit()

# Создание таблицы orders (с новыми полями уже учтёнными через ALTER)
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS orders (
        order_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id        INTEGER,
        items_json     TEXT,
        total          INTEGER,
        timestamp      TEXT,
        points_spent   INTEGER DEFAULT 0,
        points_earned  INTEGER DEFAULT 0,
        promo_code     TEXT,
        promo_discount INTEGER DEFAULT 0,
        delivery_currency TEXT,
        delivered_at   TEXT,
        payment_status TEXT,
        order_status TEXT NOT NULL DEFAULT 'active',
        order_group_message_id INTEGER,
        order_customer_message_id INTEGER,
        delivery_address TEXT,
        delivery_place_id TEXT,
        delivery_address_issue TEXT,
        delivery_deferred INTEGER NOT NULL DEFAULT 0
    )
""")

# Railway может хранить старую версию таблицы. Проверяем каждый столбец
# отдельно: наличие одного поля больше не мешает добавить второе.
cursor_init.execute("PRAGMA table_info(orders)")
order_columns = {row[1] for row in cursor_init.fetchall()}
for column_name, column_type in (
    ("points_spent", "INTEGER DEFAULT 0"),
    ("points_balance_before", "INTEGER"),
    ("points_balance_after", "INTEGER"),
    ("points_earned", "INTEGER DEFAULT 0"),
    ("promo_code", "TEXT"),
    ("promo_discount", "INTEGER DEFAULT 0"),
    ("delivery_currency", "TEXT"),
    ("delivered_at", "TEXT"),
    ("payment_status", "TEXT"),
    ("order_status", "TEXT NOT NULL DEFAULT 'active'"),
    ("order_group_message_id", "INTEGER"),
    ("order_customer_message_id", "INTEGER"),
    ("delivery_address", "TEXT"),
    ("delivery_place_id", "TEXT"),
    ("delivery_address_issue", "TEXT"),
    ("delivery_deferred", "INTEGER NOT NULL DEFAULT 0"),
):
    if column_name not in order_columns:
        cursor_init.execute(
            f"ALTER TABLE orders ADD COLUMN {column_name} {column_type}"
        )

cursor_init.execute(
    "CREATE INDEX IF NOT EXISTS idx_orders_address_history "
    "ON orders(chat_id, delivered_at DESC, order_id DESC) WHERE delivery_address IS NOT NULL"
)

# Older releases recorded positive order credits in this table. Keep their IDs and
# Telegram message keys when extending the ledger to debits, reservations and accounts.
def migrate_manual_points(connection):
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        columns = {r[1] for r in connection.execute("PRAGMA table_info(manual_point_credits)")}
        legacy = bool(columns) and "reservation_id" not in columns
        if legacy:
            connection.execute("ALTER TABLE manual_point_credits RENAME TO manual_point_credits_v57")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS manual_point_credits (
                credit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER, reservation_id INTEGER,
                chat_id INTEGER NOT NULL, admin_id INTEGER NOT NULL,
                points INTEGER NOT NULL CHECK(typeof(points) = 'integer' AND points != 0),
                source_chat_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                CHECK(order_id IS NULL OR reservation_id IS NULL),
                UNIQUE(source_chat_id, source_message_id)
            )""")
        if legacy:
            fields = "credit_id,order_id,chat_id,admin_id,points,source_chat_id,source_message_id,created_at"
            connection.execute(f"INSERT INTO manual_point_credits ({fields}) SELECT {fields} FROM manual_point_credits_v57")
            connection.execute("DROP TABLE manual_point_credits_v57")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_manual_point_credits_order "
                           "ON manual_point_credits(order_id, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_manual_points_reservation "
                           "ON manual_point_credits(reservation_id) WHERE reservation_id IS NOT NULL")


migrate_manual_points(conn_init)
cursor_init.execute("""CREATE TABLE IF NOT EXISTS admin_point_prompts (
    chat_id INTEGER NOT NULL, admin_id INTEGER NOT NULL, prompt_message_id INTEGER NOT NULL,
    scope TEXT NOT NULL CHECK(scope IN ('user','order','reservation')), target_id INTEGER NOT NULL,
    customer_id INTEGER NOT NULL, card_message_id INTEGER NOT NULL, direction INTEGER NOT NULL CHECK(direction IN (-1,1)),
    PRIMARY KEY(chat_id, admin_id)
)""")

# Незавершённая корзина хранится отдельно от оперативного состояния бота.
# Поэтому redeploy/restart Railway не уничтожает выбранные пользователем товары.
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS user_carts (
        chat_id     INTEGER PRIMARY KEY,
        items_json  TEXT NOT NULL DEFAULT '[]',
        updated_at  TEXT NOT NULL
    )
""")

# Пользователь отправляет подтверждение оплаты только после доставки.
# В SQLite сохраняются идентификаторы Telegram-сообщений и статус проверки;
# сами фотографии и документы бот не скачивает на Railway.
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS payment_proofs (
        proof_id                INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id                INTEGER NOT NULL,
        chat_id                 INTEGER NOT NULL,
        user_message_id         INTEGER NOT NULL,
        admin_message_id        INTEGER,
        message_type            TEXT NOT NULL,
        status                  TEXT NOT NULL DEFAULT 'uploading',
        created_at              TEXT NOT NULL,
        reviewed_at             TEXT,
        UNIQUE(chat_id, user_message_id)
    )
""")
cursor_init.execute(
    "CREATE INDEX IF NOT EXISTS idx_payment_proofs_order "
    "ON payment_proofs(order_id, created_at)"
)

# Промокод хранит общий лимит кампании. Отдельная таблица использований
# гарантирует, что один пользователь применит конкретную кампанию только раз.
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS promo_codes (
        promo_id         INTEGER PRIMARY KEY AUTOINCREMENT,
        code             TEXT NOT NULL UNIQUE,
        discount_amount  INTEGER NOT NULL,
        usage_limit      INTEGER NOT NULL,
        used_count       INTEGER NOT NULL DEFAULT 0,
        active           INTEGER NOT NULL DEFAULT 1,
        created_at       TEXT NOT NULL,
        validity_days    INTEGER,
        expires_at       TEXT
    )
""")
# Старые промокоды остаются без ограничения по дате. Для всех новых кампаний
# оба поля заполняются при создании через /change.
cursor_init.execute("PRAGMA table_info(promo_codes)")
promo_code_columns = {row[1] for row in cursor_init.fetchall()}
for column_name, column_type in (
    ("validity_days", "INTEGER"),
    ("expires_at", "TEXT"),
):
    if column_name not in promo_code_columns:
        cursor_init.execute(
            f"ALTER TABLE promo_codes ADD COLUMN {column_name} {column_type}"
        )
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS promo_redemptions (
        promo_id         INTEGER NOT NULL,
        chat_id          INTEGER NOT NULL,
        order_id         INTEGER NOT NULL,
        discount_amount  INTEGER NOT NULL,
        redeemed_at      TEXT NOT NULL,
        PRIMARY KEY (promo_id, chat_id)
    )
""")
cursor_init.execute(
    "CREATE INDEX IF NOT EXISTS idx_promo_redemptions_order "
    "ON promo_redemptions(order_id)"
)

# Последние успешно полученные курсы сохраняются на постоянном диске Railway.
# Если внешний сервис временно недоступен, итог заказа всё равно можно показать
# по последнему известному набору курсов, не подставляя выдуманные значения.
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS exchange_rate_cache (
        currency   TEXT PRIMARY KEY,
        rate       REAL NOT NULL,
        updated_at TEXT NOT NULL
    )
""")

# Создание таблицы reviews
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS reviews (
        review_id   INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id    INTEGER,
        chat_id     INTEGER,
        category    TEXT,
        flavor      TEXT,
        rating      INTEGER,
        comment     TEXT,
        comment_visible INTEGER NOT NULL DEFAULT 1,
        timestamp   TEXT
    )
""")
cursor_init.execute("PRAGMA table_info(reviews)")
review_columns = {row[1] for row in cursor_init.fetchall()}
for column_name, column_type in (
    ("order_id", "INTEGER"),
    ("comment_visible", "INTEGER NOT NULL DEFAULT 1"),
):
    if column_name not in review_columns:
        cursor_init.execute(
            f"ALTER TABLE reviews ADD COLUMN {column_name} {column_type}"
        )
cursor_init.execute(
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_reviews_order "
    "ON reviews(order_id) WHERE order_id IS NOT NULL"
)
cursor_init.execute(
    "CREATE INDEX IF NOT EXISTS idx_reviews_timestamp ON reviews(timestamp)"
)

# Настройки, которые владелец меняет прямо из Telegram. Группа публикаций
# хранится отдельно от GROUP_CHAT_ID, поэтому заказы продолжат приходить в
# прежнюю административную группу.
cursor_init.execute("""
    CREATE TABLE IF NOT EXISTS bot_settings (
        setting_key   TEXT PRIMARY KEY,
        setting_value TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    )
""")

# Delivery tracking is independent of checkout, payment and loyalty tables.
# The notification flags are never reset when OMW is pressed again.
cursor_init.executescript("""
    CREATE TABLE IF NOT EXISTS delivery_tracking (
        order_id INTEGER PRIMARY KEY,
        customer_chat_id INTEGER NOT NULL,
        group_order_message_id INTEGER,
        state TEXT NOT NULL DEFAULT 'await_location',
        destination_address TEXT,
        destination_revision INTEGER NOT NULL DEFAULT 0,
        places_search_attempted INTEGER NOT NULL DEFAULT 0,
        destination_source TEXT NOT NULL DEFAULT 'address',
        destination_place_id TEXT,
        destination_lat REAL,
        destination_lon REAL,
        destination_confirmed INTEGER NOT NULL DEFAULT 0,
        courier_user_id INTEGER,
        courier_chat_id INTEGER,
        courier_message_id INTEGER,
        courier_lat REAL,
        courier_lon REAL,
        courier_accuracy REAL,
        location_at REAL,
        live_until REAL,
        location_revision INTEGER NOT NULL DEFAULT 0,
        initial_notified INTEGER NOT NULL DEFAULT 0,
        five_min_notified INTEGER NOT NULL DEFAULT 0,
        arrival_notified INTEGER NOT NULL DEFAULT 0,
        initial_notification_status TEXT,
        five_min_notification_status TEXT,
        arrival_notification_status TEXT,
        eta_seconds REAL,
        eta_location_revision INTEGER,
        eta_origin_lat REAL,
        eta_origin_lon REAL,
        eta_at REAL,
        last_route_at REAL NOT NULL DEFAULT 0,
        next_route_at REAL NOT NULL DEFAULT 0,
        lease_token TEXT,
        lease_until REAL NOT NULL DEFAULT 0,
        error_count INTEGER NOT NULL DEFAULT 0,
        last_admin_notice TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_delivery_due
        ON delivery_tracking(state, next_route_at);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_delivery_location_message
        ON delivery_tracking(courier_chat_id, courier_message_id)
        WHERE courier_message_id IS NOT NULL;
    CREATE TABLE IF NOT EXISTS delivery_tracking_prompts (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        order_id INTEGER NOT NULL,
        purpose TEXT NOT NULL,
        destination_revision INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(chat_id, message_id)
    );
    CREATE TABLE IF NOT EXISTS delivery_group_messages (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        order_id INTEGER,
        kind TEXT NOT NULL,
        is_live INTEGER NOT NULL DEFAULT 0,
        fulfilled INTEGER NOT NULL DEFAULT 0,
        message_date REAL,
        first_seen_at REAL NOT NULL,
        delete_after REAL NOT NULL,
        delete_status TEXT NOT NULL DEFAULT 'pending',
        next_attempt_at REAL NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        lease_token TEXT,
        lease_until REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(chat_id, message_id)
    );
    CREATE INDEX IF NOT EXISTS idx_delivery_group_cleanup
        ON delivery_group_messages(delete_status, next_attempt_at, lease_until);
    CREATE TABLE IF NOT EXISTS delivery_api_gate (
        gate_id INTEGER PRIMARY KEY CHECK(gate_id = 1),
        lease_token TEXT,
        lease_until REAL NOT NULL DEFAULT 0,
        next_allowed_at REAL NOT NULL DEFAULT 0
    );
    INSERT OR IGNORE INTO delivery_api_gate(gate_id) VALUES (1);
    CREATE TABLE IF NOT EXISTS delivery_notification_receipts (
        order_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        message_text TEXT NOT NULL,
        attempted_at REAL NOT NULL,
        sent_at REAL,
        telegram_message_id INTEGER,
        error_text TEXT,
        PRIMARY KEY(order_id, kind)
    );
    CREATE TABLE IF NOT EXISTS delivery_admin_cards (
        order_id INTEGER PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        body_html TEXT NOT NULL,
        body_text TEXT NOT NULL,
        keyboard_json TEXT NOT NULL,
        rendered_html TEXT NOT NULL DEFAULT '',
        final_html TEXT,
        edit_attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL DEFAULT 0,
        edit_lease_token TEXT,
        edit_lease_until REAL NOT NULL DEFAULT 0,
        disabled INTEGER NOT NULL DEFAULT 0,
        UNIQUE(chat_id, message_id)
    );
    CREATE TRIGGER IF NOT EXISTS stop_delivery_on_order_delete
    AFTER DELETE ON orders BEGIN
        UPDATE delivery_tracking
           SET state = 'stopped', lease_token = NULL, lease_until = 0
         WHERE order_id = OLD.order_id;
    END;
    CREATE TRIGGER IF NOT EXISTS stop_delivery_on_order_status
    AFTER UPDATE OF order_status ON orders
    WHEN NEW.order_status != 'omw' BEGIN
        UPDATE delivery_tracking
           SET state = 'stopped', lease_token = NULL, lease_until = 0
         WHERE order_id = NEW.order_id;
    END;
""")

cursor_init.executescript("""
    CREATE TABLE IF NOT EXISTS preorder_shipments (
        id INTEGER PRIMARY KEY,
        received_at TEXT
    );
    CREATE TABLE IF NOT EXISTS preorder_quantity_clicks (
        shipment_id INTEGER NOT NULL REFERENCES preorder_shipments(id),
        callback_id TEXT NOT NULL,
        PRIMARY KEY (shipment_id, callback_id)
    );
    CREATE UNIQUE INDEX IF NOT EXISTS preorder_one_open_shipment
        ON preorder_shipments((1)) WHERE received_at IS NULL;
    INSERT INTO preorder_shipments(received_at)
        SELECT NULL WHERE NOT EXISTS (SELECT 1 FROM preorder_shipments WHERE received_at IS NULL);
    CREATE TABLE IF NOT EXISTS preorder_lots (
        id INTEGER PRIMARY KEY,
        shipment_id INTEGER NOT NULL REFERENCES preorder_shipments(id),
        model_key TEXT NOT NULL,
        category TEXT NOT NULL,
        flavor TEXT NOT NULL,
        flavor_key TEXT NOT NULL,
        model_json TEXT NOT NULL,
        flavor_json TEXT NOT NULL,
        incoming INTEGER NOT NULL CHECK(incoming >= 0),
        UNIQUE(shipment_id, model_key, flavor_key)
    );
    CREATE TABLE IF NOT EXISTS preorder_reservations (
        id INTEGER PRIMARY KEY,
        lot_id INTEGER NOT NULL REFERENCES preorder_lots(id),
        chat_id INTEGER NOT NULL,
        quantity INTEGER NOT NULL CHECK(quantity > 0),
        unit_price REAL NOT NULL,
        request_key TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('reserved', 'ready', 'cancelled', 'collected')),
        created_at TEXT NOT NULL,
        UNIQUE(chat_id, request_key)
    );
    CREATE INDEX IF NOT EXISTS preorder_lot_holds ON preorder_reservations(lot_id, status);
    CREATE INDEX IF NOT EXISTS preorder_customer_holds ON preorder_reservations(chat_id, status);
    CREATE TABLE IF NOT EXISTS preorder_extra_items (
        reservation_id INTEGER NOT NULL REFERENCES preorder_reservations(id),
        lot_id INTEGER NOT NULL REFERENCES preorder_lots(id),
        quantity INTEGER NOT NULL CHECK(quantity > 0),
        unit_price REAL NOT NULL,
        PRIMARY KEY(reservation_id, lot_id)
    );
    CREATE INDEX IF NOT EXISTS preorder_extra_by_lot ON preorder_extra_items(lot_id);
    -- Existing reservations store their first item on the reservation itself.
    CREATE VIEW IF NOT EXISTS preorder_reservation_lines AS
        SELECT id AS reservation_id, lot_id, quantity, unit_price FROM preorder_reservations
        UNION ALL SELECT reservation_id, lot_id, quantity, unit_price FROM preorder_extra_items;
    CREATE TABLE IF NOT EXISTS preorder_cart_items (
        chat_id INTEGER NOT NULL,
        lot_id INTEGER NOT NULL REFERENCES preorder_lots(id),
        quantity INTEGER NOT NULL CHECK(quantity > 0),
        edit_key TEXT NOT NULL,
        PRIMARY KEY(chat_id, lot_id)
    );
    CREATE TABLE IF NOT EXISTS preorder_stock_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lot_id INTEGER NOT NULL REFERENCES preorder_lots(id),
        quantity INTEGER NOT NULL CHECK(quantity > 0)
    );
    CREATE TABLE IF NOT EXISTS preorder_contact_drafts (
        chat_id INTEGER PRIMARY KEY,
        lot_id INTEGER NOT NULL REFERENCES preorder_lots(id),
        quantity INTEGER NOT NULL,
        request_key TEXT NOT NULL,
        price_tag TEXT NOT NULL,
        prompt_message_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS preorder_group_cards (
        reservation_id INTEGER PRIMARY KEY REFERENCES preorder_reservations(id),
        group_id INTEGER NOT NULL,
        message_id INTEGER,
        rendered_status TEXT,
        cancelled_by TEXT,
        cancel_message_id INTEGER,
        cancel_delete_at REAL,
        next_attempt_at REAL NOT NULL DEFAULT 0,
        lease_token TEXT
    );
""")
inventory_view = cursor_init.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name='preorder_inventory'").fetchone()
if not inventory_view or "preorder_reservation_lines" not in inventory_view[0]:
    cursor_init.executescript("""
        BEGIN IMMEDIATE;
        DROP VIEW IF EXISTS preorder_inventory;
        CREATE VIEW preorder_inventory AS
            SELECT l.*, COALESCE((SELECT SUM(i.quantity) FROM preorder_reservation_lines i
                                  JOIN preorder_reservations r ON r.id=i.reservation_id
                                  WHERE i.lot_id=l.id AND r.status='reserved'), 0) AS held
              FROM preorder_lots l;
        COMMIT;
    """)
reservation_columns = {row[1] for row in cursor_init.execute("PRAGMA table_info(preorder_reservations)")}
if "rendered_points" not in {r[1] for r in cursor_init.execute("PRAGMA table_info(preorder_group_cards)")}:
    cursor_init.execute("ALTER TABLE preorder_group_cards ADD COLUMN rendered_points INTEGER")
if "contact" not in reservation_columns:
    cursor_init.execute("ALTER TABLE preorder_reservations ADD COLUMN contact TEXT")
if "contact_message_id" not in reservation_columns:
    cursor_init.execute("ALTER TABLE preorder_reservations ADD COLUMN contact_message_id INTEGER")
cursor_init.execute("""CREATE UNIQUE INDEX IF NOT EXISTS preorder_contact_messages
    ON preorder_reservations(chat_id, contact_message_id) WHERE contact_message_id IS NOT NULL""")


# Additive v49 migration: preserve orders, coordinates and notification flags.
for delivery_table, delivery_columns in (
    ("delivery_tracking", (("destination_revision", "INTEGER NOT NULL DEFAULT 0"),
                           ("places_search_attempted", "INTEGER NOT NULL DEFAULT 0"))),
    ("delivery_tracking_prompts", (("destination_revision", "INTEGER NOT NULL DEFAULT 0"),)),
):
    existing_delivery_columns = {row[1] for row in cursor_init.execute(f"PRAGMA table_info({delivery_table})")}
    for delivery_column, delivery_sql_type in delivery_columns:
        if delivery_column not in existing_delivery_columns:
            cursor_init.execute(f"ALTER TABLE {delivery_table} ADD COLUMN {delivery_column} {delivery_sql_type}")

# Older v41 rows have known message IDs but no original send dates. Keep
# unresolved prompts during delivery, and clean known messages on completion.
cleanup_migration_now = time.time()
cursor_init.execute(
    "INSERT OR IGNORE INTO delivery_group_messages "
    "(chat_id, message_id, order_id, kind, first_seen_at, delete_after) "
    "SELECT p.chat_id, p.message_id, p.order_id, p.purpose || '_prompt', ?, ? "
    "FROM delivery_tracking_prompts p WHERE p.chat_id = ?",
    (cleanup_migration_now, cleanup_migration_now + 10, GROUP_CHAT_ID),
)
cursor_init.execute(
    "INSERT OR IGNORE INTO delivery_group_messages "
    "(chat_id, message_id, order_id, kind, is_live, first_seen_at, delete_after) "
    "SELECT courier_chat_id, courier_message_id, order_id, 'courier_location', "
    "CASE WHEN live_until IS NULL THEN 0 ELSE 1 END, ?, ? "
    "FROM delivery_tracking WHERE courier_chat_id = ? AND courier_message_id IS NOT NULL",
    (cleanup_migration_now, cleanup_migration_now + 10, GROUP_CHAT_ID),
)

conn_init.commit()
cursor_init.close()
conn_init.close()
# ------------------------------------------------------------------------
#   5. Загрузка menu.json и languages.json
# ------------------------------------------------------------------------
def load_json(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError:
        return {}


menu = load_json(MENU_PATH)
translations = load_json(LANG_PATH)
menu_lock = threading.RLock()


def save_menu_safely(catalog=None) -> None:
    """Атомарно сохраняет каталог, не оставляя частично записанный JSON."""
    with menu_lock:
        temporary_path = f"{MENU_PATH}.tmp"
        with open(temporary_path, "w", encoding="utf-8") as file_obj:
            json.dump(menu if catalog is None else catalog, file_obj, ensure_ascii=False, indent=2)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.replace(temporary_path, MENU_PATH)


def blank_flavor_item(flavor_name: str) -> dict:
    """Новая позиция списка выбранной модели с нулевым остатком."""
    return {
        "emoji": "",
        "flavor": flavor_name,
        "stock": 0,
        "tags": [],
        "description_ru": "",
        "description_en": "",
        "taste_sweetness": 0,
        "taste_cooling": 0,
        "taste_sourness": 0,
        "taste_info_ready": False,
        "photo_url": "",
    }

# 0. Убедимся, что у пользователя всегда есть запись в user_data, новое добавленное
def init_user(chat_id: int):
    if chat_id not in user_data:
        saved_language = None
        saved_cart = []
        conn_local = get_db_connection()
        cursor_local = conn_local.cursor()
        try:
            cursor_local.execute("SELECT language FROM users WHERE chat_id = ?", (chat_id,))
            row = cursor_local.fetchone()
            if row and row[0] in ("ru", "en"):
                saved_language = row[0]

            cursor_local.execute(
                "SELECT items_json FROM user_carts WHERE chat_id = ?",
                (chat_id,),
            )
            cart_row = cursor_local.fetchone()
            if cart_row and cart_row[0]:
                parsed_cart = json.loads(cart_row[0])
                if isinstance(parsed_cart, list):
                    saved_cart = [
                        item for item in parsed_cart
                        if isinstance(item, dict)
                        and isinstance(item.get("category"), str)
                        and isinstance(item.get("flavor"), str)
                        and isinstance(item.get("price"), (int, float))
                    ]
        except (sqlite3.OperationalError, json.JSONDecodeError, TypeError):
            # На случай первого запуска во время миграции старой БД.
            saved_language = None
        finally:
            cursor_local.close()
            conn_local.close()

        user_data[chat_id] = {
            "lang": saved_language,
            "cart": saved_cart,
            "current_category": None,
            "wait_for_points": False,
            "wait_for_address": False,
            "wait_for_contact": False,
            "wait_for_comment": False,
            "wait_for_promo": False,
            "address": "",
            "contact": "",
            "comment": "",
            "pending_discount": 0,
            "pending_points_spent": 0,
            "promo_code": "",
            "promo_discount": 0,
            "temp_total_try": 0,
            "temp_user_points": 0,
            "edit_phase": None,
            "edit_cat": None,
            "edit_flavor": None,
            "edit_index": None,
            "edit_cart_phase": None,
            "awaiting_review_flavor": None,
            "awaiting_review_rating": False,
            "awaiting_review_comment": False,
            "temp_review_flavor": None,
            "temp_review_rating": 0
        }

# ------------------------------------------------------------------------
#   6. Хранилище данных пользователей (in-memory)
# ------------------------------------------------------------------------
user_data = {}  # структура объяснялась ранее

# Ввод ручного начисления начинается кнопкой в карточке заказа. Состояние
# краткоживущее: после рестарта достаточно снова нажать кнопку.

# Черновик публикации живёт только до отправки либо отмены. Сам выбранный чат
# хранится в SQLite и поэтому не теряется после redeploy Railway.
post_drafts = {}
post_drafts_lock = threading.RLock()
_bot_username_cache = None


def save_user_cart(chat_id: int) -> None:
    """Сохраняет текущую корзину пользователя в SQLite."""
    cart = user_data.get(chat_id, {}).get("cart", [])
    with preorder_db() as db:
        db.execute(
            """INSERT INTO user_carts (chat_id, items_json, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET items_json=excluded.items_json, updated_at=excluded.updated_at""",
            (chat_id, json.dumps(cart, ensure_ascii=False), datetime.datetime.utcnow().isoformat()),
        )
# 6.2 Декоратор для гарантированной инициализации
def ensure_user(handler):
    def wrapper(message_or_call, *args, **kwargs):
        # для Message и CallbackQuery chat_id берём по-разному:
        if hasattr(message_or_call, "from_user"):
            cid = message_or_call.from_user.id
        else:
            cid = message_or_call.chat.id
        init_user(cid)
        return handler(message_or_call, *args, **kwargs)

    return wrapper
def push_state(chat_id: int, state: str):
    """Пушит текущее имя шага в стек."""
    stack = user_data[chat_id].setdefault("state_stack", [])
    stack.append(state)

def pop_state(chat_id: int) -> str | None:
    """Удаляет текущее состояние и возвращает предыдущее."""
    stack = user_data[chat_id].get("state_stack", [])
    if not stack:
        return None
    stack.pop()
    return stack[-1] if stack else None

# ------------------------------------------------------------------------
#   7. Утилиты
# ------------------------------------------------------------------------
import time

def t(chat_id: int, key: str) -> str:
    """
    Возвращает перевод из languages.json по ключу.
    Если перевод не найден — возвращает сам ключ.
    """
    if chat_id not in user_data:
        init_user(chat_id)
    lang = user_data.get(chat_id, {}).get("lang") or "ru"
    fallback = {
        "ru": {
            "error_out_of_stock": "Этого товара больше нет в наличии.",
        },
        "en": {
            "error_out_of_stock": "This item is no longer in stock.",
        },
    }
    return translations.get(lang, {}).get(key, fallback.get(lang, {}).get(key, key))


def tr(chat_id: int, ru_text: str, en_text: str) -> str:
    """Возвращает короткий встроенный перевод без зависимости от JSON-файла."""
    if chat_id not in user_data:
        init_user(chat_id)
    lang = user_data.get(chat_id, {}).get("lang") or "ru"
    return en_text if lang == "en" else ru_text


def format_money(value) -> str:
    """Форматирует сумму без лишнего .0."""
    number = float(value)
    return str(int(number)) if number.is_integer() else f"{number:.2f}"


def normalize_promo_code(value: str) -> str:
    """Промокоды нечувствительны к регистру и не содержат пробелов по краям."""
    return str(value or "").strip().upper()


def is_valid_promo_code(value: str) -> bool:
    """Разрешает удобные короткие коды на русском или английском языке."""
    return bool(re.fullmatch(r"[0-9A-ZА-ЯЁ_-]{2,32}", value))


def clear_promo_state(data: dict) -> None:
    data.update({
        "wait_for_promo": False,
        "promo_code": "",
        "promo_discount": 0,
    })
    data.pop("points_before_promo", None)


def clear_promo_creation_state(data: dict) -> None:
    """Удаляет временные поля мастера создания промокода."""
    for key in (
        "promo_create_code",
        "promo_create_limit",
        "promo_create_discount",
        "promo_create_days",
    ):
        data.pop(key, None)


def promo_is_expired(expires_at, now: datetime.datetime | None = None) -> bool:
    """Проверяет ISO-время окончания; NULL у старых кампаний значит без срока."""
    raw_value = str(expires_at or "").strip()
    if not raw_value:
        return False
    try:
        expiry = datetime.datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
    except ValueError:
        # Повреждённая дата не должна превращать промокод в бессрочный.
        return True
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=datetime.timezone.utc)
    current = now or datetime.datetime.now(datetime.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=datetime.timezone.utc)
    return expiry <= current


class PromoCodeError(Exception):
    """Ожидаемая ошибка повторного либо недоступного промокода."""


def _stable_token(*parts: str) -> str:
    payload = "\x1f".join(str(part) for part in parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def category_token(category: str) -> str:
    return _stable_token("category", category)


def product_token(category: str, flavor: str) -> str:
    return _stable_token("product", category, flavor)


def resolve_category(token: str) -> str | None:
    """Поддерживает новые ID и старые сообщения с названием категории."""
    if token in menu:
        return token
    for category in menu:
        if category_token(category) == token:
            return category
    return None


def resolve_product(token: str) -> tuple[str, dict] | None:
    for category, category_data in menu.items():
        for item in category_data.get("flavors", []):
            if product_token(category, str(item.get("flavor", ""))) == token:
                return category, item
    return None


def cart_quantity(chat_id: int, category: str, flavor: str) -> int:
    return sum(
        1 for item in user_data.get(chat_id, {}).get("cart", [])
        if item.get("category") == category and item.get("flavor") == flavor
    )


def cart_totals(chat_id: int) -> tuple[int, float]:
    cart = user_data.get(chat_id, {}).get("cart", [])
    return len(cart), sum(float(item.get("price", 0)) for item in cart)


def disable_inline_keyboard(call) -> None:
    """Убирает кнопки у устаревшего сообщения, если Telegram это позволяет."""
    try:
        bot.edit_message_reply_markup(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=None,
        )
    except Exception:
        pass


def render_inline_screen(
    chat_id: int,
    text: str,
    reply_markup,
    call=None,
    *,
    allow_media_edit: bool = True,
) -> None:
    """Обновляет активный экран; при невозможности безопасно создаёт новый."""
    if call is not None:
        message = getattr(call, "message", None)
        if message is not None:
            is_media = bool(getattr(message, "photo", None)) or getattr(
                message, "content_type", None
            ) == "photo"
            try:
                if is_media and allow_media_edit:
                    bot.edit_message_caption(
                        caption=text,
                        chat_id=message.chat.id,
                        message_id=message.message_id,
                        parse_mode="HTML",
                        reply_markup=reply_markup,
                    )
                elif not is_media:
                    bot.edit_message_text(
                        text,
                        chat_id=message.chat.id,
                        message_id=message.message_id,
                        parse_mode="HTML",
                        reply_markup=reply_markup,
                    )
                else:
                    raise RuntimeError("text screen requested from media message")
                return
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    return
                disable_inline_keyboard(call)
    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)


def is_owner(user_id: int) -> bool:
    """Единственный владелец бота задаётся переменной Railway ADMIN_ID."""
    return user_id == ADMIN_ID


def utc_now_iso() -> str:
    """Единый UTC timestamp для регистрации и статуса пользователя."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def get_bot_setting(key: str) -> str | None:
    """Читает постоянную настройку бота из SQLite."""
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    try:
        cursor_local.execute(
            "SELECT setting_value FROM bot_settings WHERE setting_key = ?",
            (key,),
        )
        row = cursor_local.fetchone()
        return row[0] if row else None
    finally:
        cursor_local.close()
        conn_local.close()


def set_bot_setting(key: str, value: str) -> None:
    """Сохраняет постоянную настройку бота с защитой от дубликатов."""
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    try:
        cursor_local.execute(
            """
            INSERT INTO bot_settings (setting_key, setting_value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                setting_value = excluded.setting_value,
                updated_at = excluded.updated_at
            """,
            (key, str(value), utc_now_iso()),
        )
        conn_local.commit()
    finally:
        cursor_local.close()
        conn_local.close()


def daily_report_enabled() -> bool:
    """По умолчанию сохраняет прежнее поведение: отчёт включён."""
    raw_value = get_bot_setting("daily_sold_report_enabled")
    if raw_value is None:
        return True
    return str(raw_value).strip().lower() in {"1", "true", "yes", "on"}


def configured_post_chat_id() -> int | None:
    """Возвращает отдельную группу для публичных постов."""
    raw_value = get_bot_setting("public_post_chat_id")
    if not raw_value:
        return None
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return None


def bot_public_username() -> str:
    """Получает username бота для deep-link кнопки магазина."""
    global _bot_username_cache
    if _bot_username_cache:
        return _bot_username_cache

    env_username = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    if env_username:
        _bot_username_cache = env_username
        return _bot_username_cache

    username = str(getattr(bot.get_me(), "username", "") or "").strip().lstrip("@")
    if not username:
        raise RuntimeError("Telegram did not return the bot username")
    _bot_username_cache = username
    return _bot_username_cache


def shop_post_keyboard() -> types.InlineKeyboardMarkup:
    """Одна заметная кнопка под опубликованным постом."""
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    keyboard.add(
        types.InlineKeyboardButton(
            "🛒 Выбрать и заказать",
            url=f"https://t.me/{bot_public_username()}?start=shop",
        )
    )
    return keyboard


def telegram_profile_values(profile) -> tuple[str | None, str | None, str | None]:
    """Возвращает username, имя и фамилию из User либо приватного Chat."""
    return (
        getattr(profile, "username", None),
        getattr(profile, "first_name", None),
        getattr(profile, "last_name", None),
    )


def mark_user_active(profile) -> None:
    """Подтверждает доступность пользователя по входящему сообщению."""
    chat_id = getattr(profile, "id", None)
    if chat_id is None:
        return

    username, first_name, last_name = telegram_profile_values(profile)
    now = utc_now_iso()
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    try:
        # Не создаём запись здесь: новая регистрация и referral обрабатываются
        # только в /start. Для существующей записи обновляем профиль и статус.
        cursor_local.execute(
            """
            UPDATE users
               SET username = ?,
                   first_name = ?,
                   last_name = ?,
                   last_seen_at = ?,
                   is_active = 1,
                   inactive_reason = NULL,
                   status_updated_at = ?
             WHERE chat_id = ?
            """,
            (username, first_name, last_name, now, now, int(chat_id)),
        )
        conn_local.commit()
    except sqlite3.Error as exc:
        print(f"Could not update user activity for {chat_id}: {exc}", flush=True)
    finally:
        cursor_local.close()
        conn_local.close()


def mark_user_inactive(profile, reason: str) -> None:
    """Помечает существующего пользователя недоступным для рассылок."""
    chat_id = getattr(profile, "id", None)
    if chat_id is None:
        return

    username, first_name, last_name = telegram_profile_values(profile)
    now = utc_now_iso()
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    try:
        cursor_local.execute(
            """
            UPDATE users
               SET username = COALESCE(?, username),
                   first_name = COALESCE(?, first_name),
                   last_name = COALESCE(?, last_name),
                   is_active = 0,
                   inactive_reason = ?,
                   status_updated_at = ?
             WHERE chat_id = ?
            """,
            (username, first_name, last_name, reason, now, int(chat_id)),
        )
        conn_local.commit()
    except sqlite3.Error as exc:
        print(f"Could not update user status for {chat_id}: {exc}", flush=True)
    finally:
        cursor_local.close()
        conn_local.close()


def track_private_message_activity(messages) -> None:
    """Сохраняет имя и доступность при любом сообщении пользователя боту."""
    for message in messages:
        if getattr(getattr(message, "chat", None), "type", None) == "private":
            mark_user_active(message.from_user)


bot.set_update_listener(track_private_message_activity)


@bot.my_chat_member_handler(
    func=lambda update: getattr(getattr(update, "chat", None), "type", None) == "private"
)
def track_private_bot_membership(update):
    """Telegram присылает это событие, когда пользователь блокирует/разблокирует бота."""
    status = getattr(update.new_chat_member, "status", "")
    if status in {"kicked", "left"}:
        mark_user_inactive(update.chat, "blocked")
    elif status in {"member", "administrator"}:
        mark_user_active(update.chat)


@bot.callback_query_handler(func=lambda call: True)
def track_private_callback_activity(call):
    """Обновляет статус при нажатии любой кнопки и продолжает цепочку хендлеров."""
    if getattr(getattr(call, "message", None), "chat", None) is not None:
        if call.message.chat.type == "private":
            mark_user_active(call.from_user)
            if not (call.data or "").startswith(("po:book:", "po:checkout:")):
                clear_preorder_draft(call.from_user.id)
    return ContinueHandling()


def payment_detail(method_key: str) -> str:
    """Читает один реквизит из Railway, не записывая его в БД или код."""
    method = PAYMENT_METHODS.get(method_key)
    if not method:
        return ""
    return os.getenv(method[2], "").replace("\\r\\n", "\n").replace("\\n", "\n").strip()


# Isolate the original TR number, including its spaces. Do not reformat account data.
_PAYMENT_IBAN = re.compile(
    r"(?:[,;|/–—-]\s*)?(?<!\w)(?:IBAN[\s:：=–—-]*)?"
    r"(TR[0-9]{2}(?:[^\S\r\n]*[0-9]){22})(?!\w)(?:\s*[,;|/–—-])?", re.I,
)
_PAYMENT_FIRST = r"имя|first name|given name|ad[ıi]?|isim"
_PAYMENT_LAST = r"фамилия|last name|surname|family name|soyad[ıi]?|soyisim"
_PAYMENT_HOLDER = (
    r"(?:ф\.?\s*и\.?\s*о\.?|имя) (?:получателя|владельца(?: карты)?)|ф\.?\s*и\.?\s*о\.?|"
    r"имя (?:и )?фамилия|полное имя|получатель|держатель(?: карты)?|владелец(?: сч[её]та| карты)?|"
    r"full name|name(?: surname)?|recipient(?: name)?|account holder|cardholder|ad[ıi]? soyad[ıi]?|isim soyisim|al[ıi]c[ıi]"
)
_PAYMENT_LABEL = re.compile(
    rf"(?<!\w)({_PAYMENT_HOLDER}|{_PAYMENT_FIRST}|{_PAYMENT_LAST}|IBAN|банк|карта|телефон|bank(?: name)?|card|phone)"
    r"(?:[ \t]*[:：=][ \t]*|[ \t]+[-–—][ \t]+)", re.I,
)


def payment_input_lines(detail: str, method_key: str):
    for raw in detail.splitlines():
        line = raw.strip()
        if method_key == "crypto" or "://" in line:
            yield line
            continue
        # Isolate bank details even when the entire entry was pasted on one line.
        line = _PAYMENT_IBAN.sub(r"\nIBAN: \1\n", line)
        line = _PAYMENT_LABEL.sub(r"\n\1: ", line)
        for part in line.splitlines():
            part = part.strip(" \t,;|–—").lstrip("👤💳🏦🇹🇷 ").strip()
            if method_key == "iban" and part.casefold() == "iban":
                part += ":"
            yield part


def payment_detail_lines(detail: str, *, method_key: str = "") -> list[tuple[str, str]]:
    """Разделяем и многострочные, и записанные в одну строку реквизиты."""
    result = []
    pending_label = ""
    for line in payment_input_lines(detail, method_key):
        if not line:
            continue
        label, separator, value = line.partition(":")
        if (not separator or not 1 <= len(label) <= 60 or value.startswith("//")
                or re.fullmatch(r"-?\d+:[a-fA-F0-9]{64}", line)):
            result.append((pending_label, line))
        elif value.strip():
            result.append((label.strip(), value.strip()))
        else:
            pending_label = label.strip()
            continue
        pending_label = ""
    if pending_label:
        result.append(("", pending_label + ":"))
    return result


def payment_holder_parts(fields, method_key):
    """Locate a recipient without guessing the order of explicitly labelled names."""
    if method_key == "crypto":
        return [], []
    first = [i for i, (label, _) in enumerate(fields) if re.fullmatch(_PAYMENT_FIRST, label, re.I)]
    last = [i for i, (label, _) in enumerate(fields) if re.fullmatch(_PAYMENT_LAST, label, re.I)]
    if len(first) == len(last) == 1:
        return [first[0], last[0]], [fields[first[0]][1], fields[last[0]][1]]
    if last:
        return [], []

    named = [i for i, (label, _) in enumerate(fields) if re.fullmatch(_PAYMENT_HOLDER, label, re.I)]
    candidates = named or first
    if not candidates and (method_key == "iban" or any(k.lower() == "iban" for k, _ in fields)):
        candidates = [i for i, (label, value) in enumerate(fields) if not label
                      and not re.search(r"\d|\b(?:iban|bank|bankası|bankasi|банк)\b", value, re.I)]
    if not 1 <= len(candidates) <= 2:
        return [], []
    parts = [word for i in candidates for word in fields[i][1].split()]
    if not 2 <= len(parts) <= 4 or not all(re.fullmatch(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*", p) for p in parts):
        return [], []
    if len(candidates) == 2 and len(parts) != 2:
        return [], []
    return candidates, parts


def payment_detail_html(detail: str, *, method_key: str = "") -> str:
    """Показывает каждую часть реквизитов отдельной строкой."""
    blocks = []
    for label, value in payment_detail_lines(detail, method_key=method_key):
        if label and not (method_key == "iban" and label.casefold() == "iban"):
            blocks.append(
                f"<b>{html.escape(label)}:</b>\n"
                f"<code>{html.escape(value)}</code>"
            )
        else:
            blocks.append(f"<code>{html.escape(value)}</code>")
    return "\n\n".join(blocks) or f"<pre>{html.escape(detail)}</pre>"


def payment_copy_keyboard(chat_id: int, detail: str, *, method_key: str = ""):
    """Copy only the chosen value. Full name and individual parts share one card."""
    copy_button_type = getattr(types, "CopyTextButton", None)
    if copy_button_type is None:
        return None

    kb = types.InlineKeyboardMarkup()

    def add_row(*items):
        buttons = [
            types.InlineKeyboardButton(
                text="📋 " + (label if len(label) <= 60 else label[:59] + "…"),
                copy_text=copy_button_type(text=value),
            )
            for label, value in items if 1 <= len(value) <= 256
        ]
        if buttons:
            kb.row(*buttons)

    fields = payment_detail_lines(detail, method_key=method_key)
    holder, parts = payment_holder_parts(fields, method_key)
    for index, (label, value) in enumerate(fields):
        if index in holder:
            if index != min(holder):
                continue
            full_name = value if len(holder) == 1 else " ".join(parts)
            add_row((tr(chat_id, "Имя и фамилия" if len(parts) == 2 else "Полное имя", "Full name"), full_name))
            if len(parts) == 2:
                add_row((tr(chat_id, "Имя", "First name"), parts[0]),
                        (tr(chat_id, "Фамилия", "Last name"), parts[1]))
            else:
                # For a multi-part name, let the user choose the exact word.
                add_row(*[(part, part) for part in parts])
            continue
        if not label:
            if len(fields) == 1:
                label = tr(chat_id, "Скопировать", "Copy")
            else:
                label = tr(chat_id, f"Реквизит {index + 1}", f"Detail {index + 1}")
        add_row((label, value))
    return kb if kb.keyboard else None


# ------------------------------------------------------------------------
# Automatic delivery tracking. All coordinates and flags stay in SQLite.
# Routes computes ETA; Places API (New) is a bounded text-search fallback.
# Only the place ID is requested/stored from Places, not cached place details.
# ------------------------------------------------------------------------
DELIVERY_LOCATION_MAX_AGE = 180
DELIVERY_ARRIVAL_METERS = 250
DELIVERY_MAX_ACCURACY = 100
DELIVERY_ROUTE_LEASE_SECONDS = 90
_delivery_worker_lock = threading.Lock()
_delivery_lifecycle_lock = threading.RLock()
_delivery_cleanup_lock = threading.Lock()
_delivery_card_worker_lock = threading.Lock()
DELIVERY_CARD_HEADING = "📨 Уведомления клиенту"


def delivery_lifecycle_guard(handler):
    """Serialize local completion/cancellation with customer notifications."""
    @wraps(handler)
    def guarded(*args, **kwargs):
        with _delivery_lifecycle_lock:
            return handler(*args, **kwargs)
    return guarded


def is_delivery_operator(user_id: int) -> bool:
    # Optional comma-separated Telegram user IDs; no other admin privileges.
    configured = {int(value) for value in re.findall(r"\d+", os.getenv("COURIER_IDS", ""))}
    return is_owner(user_id) or user_id in configured


def delivery_read(order_id: int) -> dict | None:
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT d.*, o.order_status, o.delivery_deferred, o.delivery_address_issue FROM delivery_tracking d "
            "JOIN orders o ON o.order_id = d.order_id WHERE d.order_id = ?",
            (order_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def delivery_keyboard_json(markup) -> str:
    if markup is None:
        return 'null'
    if isinstance(markup, str):
        return json.dumps(json.loads(markup), ensure_ascii=False, sort_keys=True)
    value = markup if isinstance(markup, dict) else markup.to_dict()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def delivery_remember_admin_card(order_id: int, message) -> bool:
    """Keep the original card, including HTML and buttons, across restarts."""
    conn = None
    try:
        if message.chat.id != GROUP_CHAT_ID:
            return False
        plain = str(message.text or '').split('\n\n' + DELIVERY_CARD_HEADING, 1)[0]
        body_html = str(getattr(message, 'html_text', None) or html.escape(plain))
        body_html = body_html.split('\n\n<b>' + DELIVERY_CARD_HEADING + '</b>', 1)[0]
        plain = re.sub(r'\n\n🚗 In Delivery\s*$', '', plain)
        body_html = re.sub(r'\n\n🚗 In Delivery\s*$', '', body_html)
        conn = get_db_connection()
        order = conn.execute(
            'SELECT order_status, order_group_message_id FROM orders WHERE order_id = ?',
            (order_id,),
        ).fetchone()
        if not order or (order[1] and int(order[1]) != int(message.message_id)):
            return False
        final_html = (str(getattr(message, 'html_text', None) or html.escape(message.text or ''))
                      if order[0] == 'delivered' else None)
        saved = conn.execute(
            'INSERT INTO delivery_admin_cards '
            '(order_id, chat_id, message_id, body_html, body_text, keyboard_json, final_html) '
            'VALUES (?, ?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(order_id) DO UPDATE SET keyboard_json = excluded.keyboard_json, '
            'final_html = COALESCE(delivery_admin_cards.final_html, excluded.final_html), '
            "rendered_html = '', next_attempt_at = 0, disabled = 0 "
            'WHERE delivery_admin_cards.chat_id = excluded.chat_id '
            'AND delivery_admin_cards.message_id = excluded.message_id',
            (order_id, GROUP_CHAT_ID, message.message_id, body_html, plain,
             delivery_keyboard_json(message.reply_markup), final_html),
        ).rowcount
        conn.commit()
        return saved == 1
    except Exception as exc:
        print(f'Delivery card capture {order_id}: {type(exc).__name__}', flush=True)
        return False
    finally:
        if conn is not None:
            conn.close()


def delivery_telegram_error(exc) -> tuple[int | None, str]:
    result = getattr(exc, 'result_json', None)
    result = result if isinstance(result, dict) else {}
    code = getattr(exc, 'error_code', None) or result.get('error_code')
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = None
    description = str(getattr(exc, 'description', None) or result.get('description', '')).lower()
    return code, description


def delivery_notification_error(exc) -> tuple[str, str]:
    code, _ = delivery_telegram_error(exc)
    if code in (400, 401, 403, 404, 429):
        reason = 'Telegram ограничил отправку' if code == 429 else 'Telegram отклонил отправку'
        return 'failed', f'{reason} (код {code}).'
    return 'uncertain', 'Ответ Telegram не получен; результат отправки неизвестен.'


def delivery_admin_status(row: dict, receipts: dict) -> str:
    """Compact send history; ETA comes only from the message actually sent."""
    lines = ['<b>' + DELIVERY_CARD_HEADING + '</b>']
    state = row['state']
    finished = state in ('arrived', 'stopped')
    attention = ''
    if state == 'await_destination':
        attention = ('📍 Согласуйте место с клиентом в личке и отправьте его точку.'
                     if row.get('destination_source') == 'deferred'
                     else '📍 Уточните адрес клиента в ответ на запрос бота.')
    elif state == 'confirm_destination':
        attention = '📍 Подтвердите адрес клиента.'
    elif not finished:
        problems = {
            'missing_key': 'Настройте ключ Google Maps.',
            'authorization': 'Проверьте доступ ключа к Routes API.',
            'quota': 'Лимит расчёта маршрутов. Ждём повторной попытки.',
            'network': 'Нет связи с Google Maps. Повторим расчёт.',
            'address_ambiguous': 'Уточните адрес клиента.',
            'no_route': 'Маршрут не найден. Проверьте адрес.',
            'invalid_request': 'Не удалось рассчитать маршрут.',
            'google_error': 'Ошибка Google Maps. Повторим расчёт.',
            'places_authorization': 'Разрешите ключу доступ к Places API (New).',
            'places_quota': 'Лимит поиска мест. Повторите поиск позже.',
            'places_network': 'Поиск места прерван. Нажмите «Повторить поиск».',
            'places_not_found': 'Место не найдено. Уточните адрес клиента.',
            'places_retry': 'Нажмите «Повторить поиск» под сохранённым адресом.',
            'bad_location': 'Отправьте геопозицию заново.',
            'inaccurate_location': 'Нужна более точная геопозиция.',
            'old_location': 'Отправьте свежую геопозицию.',
            'location_stale': 'Обновите геопозицию курьера.',
            'courier_prompt': 'Нажмите OMW ещё раз для запроса геопозиции.',
        }
        problem = problems.get(row.get('last_admin_notice'))
        if problem:
            attention = '⚠️ ' + problem
        elif row.get('courier_lat') is None:
            attention = '⏳ Ожидаем геопозицию курьера.'
        elif not delivery_location_fresh(row, time.time()):
            attention = '⚠️ Обновите геопозицию курьера.'
        elif not row.get('five_min_notified') and row.get('eta_seconds') is None:
            attention = '⏳ Рассчитываем время доставки.'
    for kind, label, column in (
        ('initial', 'Выезд', 'initial_notification_status'),
        ('five_min', 'За 5 минут', 'five_min_notification_status'),
        ('arrival', 'Прибытие', 'arrival_notification_status'),
    ):
        status = row.get(column)
        flag = {'initial': 'initial_notified', 'five_min': 'five_min_notified', 'arrival': 'arrival_notified'}[kind]
        if status is None and row.get(flag):
            status = 'uncertain'  # A legacy attempt flag alone is not a confirmed send.
        receipt = receipts.get(kind) or {}
        if status == 'sent':
            sent_at = receipt.get('sent_at')
            stamp = (datetime.datetime.fromtimestamp(sent_at, datetime.timezone.utc)
                     .astimezone(pytz.timezone('Europe/Istanbul')).strftime('%H:%M')) if sent_at is not None else ''
            # Never use the changing route ETA to describe an earlier notification.
            minutes = re.search(r'(?:примерно через|approximately)\s+(\d+)\s+(?:минут[уы]?|minutes?)\b',
                                receipt.get('message_text') or '') if kind == 'initial' else None
            detail = f' · ≈{minutes.group(1)} мин' if minutes else ''
            lines.append(f'✅ {label}{detail} · ' + (stamp or 'отправлено'))
        elif status == 'failed':
            lines.append(f'❌ {label} · <b>не отправлено</b>')
        elif status == 'uncertain':
            lines.append(f'⚠️ {label} · <b>не подтверждено</b>')
        elif status == 'claimed':
            lines.append(f'⏳ {label} · отправляется')
        elif status == 'covered_by_initial':
            if row.get('initial_notification_status') == 'sent':
                lines.append('↳ За 5 минут · учтено при выезде')
            else:
                lines.append('— За 5 минут · отдельной отправки нет')
        elif not finished:
            lines.append(f'◦ {label} · ожидается')
    if (row.get("delivery_deferred") or row.get("delivery_address_issue")) and state not in ("await_destination", "confirm_destination"):
        url = None
        point = row.get("destination_lat"), row.get("destination_lon")
        if row.get("destination_source") == "confirmed_places" and row.get("destination_place_id"):
            url = checkout_place_url(row.get("destination_address"), row["destination_place_id"])
        elif row.get("destination_confirmed") and delivery_in_zone(point):
            url = google_maps_url(f"{point[0]},{point[1]}")
        if url:
            lines.append(f'📍 <a href="{html.escape(url, quote=True)}">Открыть место встречи в Google Maps</a>')
    if attention:
        lines.extend(['', attention])
    return '\n'.join(lines) if len(lines) > 1 else ''


def order_card_points_text(text, row):
    # Telegram may return an already-rendered card, including the older credit footer.
    text = re.sub(r'\n\n🎁 Начислено баллов: (?:<b>)?\d+(?:</b>)?(?=\n\n|$)', '', text)
    text = re.sub(r'\n\n🎁 Баллы покупателя\nДо заказа: (?:-?\d+|нет данных)\nСписано на заказ: \d+'
                  r'(?:\n(?:Начислено за покупку|После оформления|Начислено вручную|Снято вручную|'
                  r'Баланс при обновлении): -?\d+)*', '', text).rstrip()
    before, after = row.get("points_balance_before"), row.get("points_balance_after")
    spent, earned = int(row.get("points_spent") or 0), int(row.get("points_earned") or 0)
    added, removed = int(row.get("manual_added") or 0), int(row.get("manual_removed") or 0)
    current = row.get("customer_points")
    lines = ["🎁 Баллы покупателя", f"До заказа: {before if before is not None else 'нет данных'}",
             f"Списано на заказ: {spent}"]
    if earned:
        lines.append(f"Начислено за покупку: {earned}")
    if after is not None:
        lines.append(f"После оформления: {after}")
    if added:
        lines.append(f"Начислено вручную: {added}")
    if removed:
        lines.append(f"Снято вручную: {removed}")
    if current is not None and (current != after or added or removed):
        lines.append(f"Баланс при обновлении: {current}")
    section = "\n\n" + "\n".join(lines)
    if len((text + section).encode('utf-16-le')) > 8000:
        plain = html.unescape(re.sub(r'<[^>]+>', '', text))
        room = 3900 - len(section.encode('utf-16-le')) // 2
        text = html.escape(plain.encode('utf-16-le')[:room * 2].decode('utf-16-le', errors='ignore').rstrip()) + '…'
    return text + section


def delivery_admin_card_text(row: dict, receipts: dict) -> str:
    if row.get('final_html') is not None:
        return order_card_points_text(row['final_html'], row)
    status = delivery_admin_status(row, receipts) if row.get('state') is not None else ''
    section = '\n\n' + status if status else ''
    result = row['body_html'] + section
    # For unusually long orders, retain valid HTML and reserve room for statuses.
    # The complete original text stays in SQLite; no order data is changed.
    if len(result.encode('utf-16-le')) > 8000:
        plain = row['body_text']
        limit = max(0, 3900 - len(html.unescape(re.sub(r'<[^>]+>', '', section)).encode('utf-16-le')) // 2)
        units = plain.encode('utf-16-le')
        if len(units) > limit * 2:
            plain = units[:limit * 2].decode('utf-16-le', errors='ignore').rstrip() + '…'
        result = html.escape(plain) + section
    return order_card_points_text(result, row)


def delivery_completed_card_text(order_id: int, current_html: str) -> str:
    """Keep sent/failed history on completion, remove pending tracking prompts."""
    marker = '\n\n<b>' + DELIVERY_CARD_HEADING + '</b>'
    body = current_html.split(marker, 1)[0].rstrip()
    conn = None
    try:
        row = delivery_read(order_id)
        if row:
            conn = get_db_connection()
            conn.row_factory = sqlite3.Row
            receipts = {item['kind']: dict(item) for item in conn.execute(
                'SELECT * FROM delivery_notification_receipts WHERE order_id = ?', (order_id,),
            )}
            section = delivery_admin_status(row, receipts)
            if section:
                return body + '\n\n' + section
    except Exception as exc:
        print(f'Delivery history {order_id}: {type(exc).__name__}', flush=True)
    finally:
        if conn is not None:
            conn.close()
    return body


def delivery_admin_cards_tick(order_id: int | None = None) -> None:
    """Edit only changed cards; persist retries and leases, without Google calls."""
    if not _delivery_card_worker_lock.acquire(blocking=False):
        return
    try:
        now = time.time()
        pause_key = f'delivery_card_pause_{GROUP_CHAT_ID}'
        if float(get_bot_setting(pause_key) or 0) > now:
            return
        conn = get_db_connection()
        try:
            ids = [item[0] for item in conn.execute(
                'SELECT c.order_id FROM delivery_admin_cards c JOIN orders o ON o.order_id = c.order_id '
                'LEFT JOIN delivery_tracking d ON d.order_id = c.order_id '
                "WHERE c.chat_id = ? AND ((o.order_status = 'omw' AND d.state != 'stopped' AND c.final_html IS NULL) "
                "OR (o.order_status = 'delivered' AND c.final_html IS NOT NULL) "
                "OR (o.order_status IN ('active','omw') AND c.final_html IS NULL AND EXISTS "
                "(SELECT 1 FROM manual_point_credits p WHERE p.order_id = c.order_id))) "
                'AND c.disabled = 0 AND c.next_attempt_at <= ? AND c.edit_lease_until <= ? '
                'AND (? IS NULL OR c.order_id = ?) ORDER BY c.next_attempt_at, c.order_id',
                (GROUP_CHAT_ID, now, now, order_id, order_id),
            ).fetchall()]
        finally:
            conn.close()
        attempts = 0
        for current_id in ids:
            if attempts >= 3:
                break
            with _delivery_lifecycle_lock:
                conn = get_db_connection()
                conn.row_factory = sqlite3.Row
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    now = time.time()
                    raw = conn.execute(
                        'SELECT c.*, d.*, o.order_status, o.delivery_deferred, o.delivery_address_issue, o.points_balance_before, o.points_balance_after, '
                        'o.points_spent, o.points_earned, (SELECT COALESCE(u.points,0) FROM users u '
                        'WHERE u.chat_id=o.chat_id) AS customer_points, '
                        '(SELECT SUM(p.points) FROM manual_point_credits p WHERE p.order_id=c.order_id AND p.points>0) AS manual_added, '
                        '(SELECT -SUM(p.points) FROM manual_point_credits p WHERE p.order_id=c.order_id AND p.points<0) AS manual_removed '
                        'FROM delivery_admin_cards c '
                        'LEFT JOIN delivery_tracking d ON d.order_id = c.order_id '
                        'JOIN orders o ON o.order_id = c.order_id '
                        "WHERE c.order_id = ? AND c.chat_id = ? AND ((o.order_status = 'omw' "
                        "AND d.state != 'stopped' AND c.final_html IS NULL) "
                        "OR (o.order_status = 'delivered' AND c.final_html IS NOT NULL) "
                        "OR (o.order_status IN ('active','omw') AND c.final_html IS NULL AND EXISTS "
                        "(SELECT 1 FROM manual_point_credits p WHERE p.order_id = c.order_id))) AND c.disabled = 0 "
                        'AND c.next_attempt_at <= ? AND c.edit_lease_until <= ?',
                        (current_id, GROUP_CHAT_ID, now, now),
                    ).fetchone()
                    if raw is None:
                        conn.rollback()
                        continue
                    row = dict(raw)
                    markup = (types.InlineKeyboardMarkup.de_json(row['keyboard_json'])
                              if row['keyboard_json'] != 'null' else types.InlineKeyboardMarkup())
                    if row['order_status'] == 'delivered':
                        # Preserve the payment picker across status/points refreshes.
                        # Never reintroduce Cancel, OMW or Delivered on a final card.
                        choosing = any(b.callback_data == f"payment_back|{current_id}|done"
                                       for buttons in markup.keyboard for b in buttons)
                        markup = (payment_methods_keyboard(current_id, "done") if choosing
                                  else delivered_order_keyboard(current_id))
                    else:
                        update_order_point_buttons(markup, current_id)
                    keyboard_json = delivery_keyboard_json(markup)
                    if keyboard_json != row['keyboard_json']:
                        conn.execute(
                            "UPDATE delivery_admin_cards SET keyboard_json = ?, rendered_html = '' WHERE order_id = ?",
                            (keyboard_json, current_id),
                        )
                        row['keyboard_json'], row['rendered_html'] = keyboard_json, ''
                    receipts = {item['kind']: dict(item) for item in conn.execute(
                        'SELECT * FROM delivery_notification_receipts WHERE order_id = ?', (current_id,),
                    )}
                    text = delivery_admin_card_text(row, receipts)
                    if text == row['rendered_html']:
                        conn.rollback()
                        continue
                    token = uuid.uuid4().hex
                    conn.execute(
                        'UPDATE delivery_admin_cards SET edit_lease_token = ?, edit_lease_until = ?, '
                        'edit_attempts = edit_attempts + 1 WHERE order_id = ?', (token, now + 45, current_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
                attempts += 1
                updated, disabled, delay = False, False, min(300, 10 * 2 ** min(row['edit_attempts'], 5))
                try:
                    markup = (types.InlineKeyboardMarkup.de_json(row['keyboard_json'])
                              if row['keyboard_json'] != 'null' else None)
                    bot.edit_message_text(text, chat_id=GROUP_CHAT_ID, message_id=row['message_id'],
                                          parse_mode='HTML', reply_markup=markup, timeout=10)
                    updated = True
                except Exception as exc:
                    code, description = delivery_telegram_error(exc)
                    if code == 400 and 'message is not modified' in description:
                        updated = True
                    elif code == 400 and 'message to edit not found' in description:
                        disabled = True
                    elif code == 429:
                        result = getattr(exc, 'result_json', {}) or {}
                        delay = max(5, float(result.get('parameters', {}).get('retry_after', 60)))
                        set_bot_setting(pause_key, str(time.time() + delay))
                    if not updated:
                        print(f'Delivery card update {current_id}: {type(exc).__name__}', flush=True)
                conn = get_db_connection()
                try:
                    # A menu callback may have queued a newer keyboard during this edit.
                    conn.execute(
                        'UPDATE delivery_admin_cards SET '
                        "rendered_html = CASE WHEN final_html IS NOT ? THEN '' "
                        'WHEN ? AND keyboard_json = ? THEN ? ELSE rendered_html END, '
                        'edit_attempts = CASE WHEN ? THEN 0 ELSE edit_attempts END, '
                        'next_attempt_at = ?, disabled = ?, edit_lease_token = NULL, edit_lease_until = 0 '
                        'WHERE order_id = ? AND edit_lease_token = ?',
                        (row['final_html'], updated, row['keyboard_json'], text, updated, 0 if updated else time.time() + delay,
                         int(disabled), current_id, token),
                    )
                    conn.commit()
                finally:
                    conn.close()
                if not updated:
                    break
    except Exception as exc:
        print(f'Delivery card worker: {type(exc).__name__}', flush=True)
    finally:
        _delivery_card_worker_lock.release()


def delivery_edit_order_markup(chat_id: int, message_id: int, reply_markup, *, delivered=False) -> bool:
    """Switch menus immediately, even when the tracking worker cannot edit the card."""
    with _delivery_lifecycle_lock:
        try:
            bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id, reply_markup=reply_markup, timeout=8,
            )
        except Exception as exc:
            code, description = delivery_telegram_error(exc)
            if code != 400 or 'message is not modified' not in description:
                print(f'Order menu {message_id}: {type(exc).__name__} ({code})', flush=True)
                return False

        # Only cache a menu Telegram accepted. A concurrent status edit in another
        # process may still be using the previous keyboard, so force a refresh then.
        conn = get_db_connection()
        try:
            conn.execute(
                "UPDATE delivery_admin_cards SET keyboard_json = ?, "
                "rendered_html = CASE WHEN edit_lease_until > 0 THEN '' ELSE rendered_html END "
                "WHERE chat_id = ? AND message_id = ? AND (final_html IS NOT NULL) = ?",
                (delivery_keyboard_json(reply_markup), chat_id, message_id, int(delivered)),
            )
            conn.commit()
        except sqlite3.Error as exc:
            print(f'Order menu cache {message_id}: {type(exc).__name__}', flush=True)
            return False
        finally:
            conn.close()
        return True


def delivery_finalize_admin_card(order_id: int, text: str, confirmed: bool = False) -> None:
    """A late edit from another process must not restore an in-delivery card."""
    conn = None
    try:
        conn = get_db_connection()
        if confirmed:
            conn.execute(
                'UPDATE delivery_admin_cards SET rendered_html = ? '
                'WHERE order_id = ? AND final_html = ? AND edit_lease_until <= ?',
                (text, order_id, text, time.time()),
            )
        else:
            conn.execute(
                "UPDATE delivery_admin_cards SET final_html = ?, keyboard_json = ?, "
                "rendered_html = '', next_attempt_at = 0 WHERE order_id = ? "
                "AND EXISTS (SELECT 1 FROM orders WHERE order_id = ? AND order_status = 'delivered')",
                (text, delivery_keyboard_json(delivered_order_keyboard(order_id)), order_id, order_id),
            )
        conn.commit()
    except Exception as exc:
        print(f'Delivery final card {order_id}: {type(exc).__name__}', flush=True)
    finally:
        if conn is not None:
            conn.close()


def delivery_coordinates(lat, lon) -> tuple[float, float] | None:
    try:
        lat, lon = float(lat), float(lon)
        if math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
    except (TypeError, ValueError, OverflowError):
        pass
    return None


# Shop service area, not cadastral boundaries. Each row is (longitude,
# southern latitude, northern latitude). West to east, inclusive, with
# an inland edge for the mountain villages and a separate coastal edge.
# Reference points: İncekum, Avsallar, Konaklı, Alanya, Mahmutlar,
# Demirtaş, Gazipaşa. Keep the rows in ascending longitude order.
DELIVERY_ZONE = (
    (31.718, 36.628, 36.707),
    (31.750, 36.619, 36.727),
    (31.775, 36.603, 36.732),
    (31.810, 36.586, 36.749),
    (31.850, 36.579, 36.756),
    (31.897, 36.565, 36.772),
    (31.936, 36.551, 36.775),
    (31.966, 36.536, 36.748),
    (31.986, 36.514, 36.732),
    (32.000, 36.514, 36.728),
    (32.016, 36.530, 36.725),
    (32.050, 36.514, 36.720),
    (32.090, 36.477, 36.712),
    (32.106, 36.457, 36.710),
    (32.140, 36.427, 36.701),
    (32.175, 36.390, 36.695),
    (32.215, 36.343, 36.699),
    (32.235, 36.313, 36.697),  # Aytap
    (32.245, 36.301, 36.696),
    (32.265, 36.285, 36.687),
    (32.278, 36.255, 36.680),
    (32.293, 36.231, 36.681),
    (32.315, 36.222, 36.681),
    (32.350, 36.222, 36.670),
)


def delivery_in_zone(point):
    """Check the destination only. Courier positions may be outside this zone."""
    if not isinstance(point, (tuple, list)) or len(point) != 2:
        return False
    coords = delivery_coordinates(*point)
    if coords is None:
        return False
    lat, lon = coords
    for (x0, low0, high0), (x1, low1, high1) in zip(DELIVERY_ZONE, DELIVERY_ZONE[1:]):
        if x0 <= lon <= x1:
            weight = (lon - x0) / (x1 - x0)
            return low0 + weight * (low1 - low0) <= lat <= high0 + weight * (high1 - high0)
    return False


def delivery_place_point(place):
    """Never infer serviceability from a street name, search context or place ID."""
    location = place.get("location")
    if not isinstance(location, dict):
        raise DeliveryRoutesError("places_not_found")
    point = delivery_coordinates(location.get("latitude"), location.get("longitude"))
    if not point:
        raise DeliveryRoutesError("places_not_found")
    if not delivery_in_zone(point):
        raise DeliveryRoutesError("outside_zone")
    # An explicit district can rule out a neighbour close to the inland edge.
    components = place.get("addressComponents", [])
    if not isinstance(components, list):
        raise DeliveryRoutesError("places_not_found")
    for part in components:
        if not isinstance(part, dict) or not isinstance(part.get("types", []), list):
            raise DeliveryRoutesError("places_not_found")
        if "administrative_area_level_2" not in part.get("types", []):
            continue
        district = str(part.get("longText") or "").strip().casefold().replace("ş", "s").replace("\u0307", "")
        if district and district not in ("alanya", "gazipasa"):
            raise DeliveryRoutesError("outside_zone")
    return point


def delivery_zone_error(chat_id):
    return tr(
        chat_id,
        "📍 Этот адрес за пределами зоны доставки. Выберите точку между Инджекумом и Газипашей.",
        "📍 This address is outside our delivery area. Choose a location between İncekum and Gazipaşa.",
    )


def delivery_address_coordinates(address: str) -> tuple[float, float] | None:
    """Accept explicit pins, never a Maps viewport's @latitude,longitude."""
    pattern = r"\s*([-+]?\d+(?:\.\d+)?)\s*,\s*([-+]?\d+(?:\.\d+)?)\s*"
    match = re.fullmatch(pattern, str(address or ""))
    if match:
        return delivery_coordinates(*match.groups())
    coordinates = set()
    for raw_url in re.findall(r"https?://[^\s<>]+", str(address or "")):
        try:
            parsed = urlparse(html.unescape(raw_url))
        except ValueError:
            return None
        if parsed.hostname not in ("maps.google.com", "google.com", "www.google.com"):
            continue
        for key in ("q", "query"):
            for value in parse_qs(parsed.query).get(key, []):
                match = re.fullmatch(pattern, value)
                if match:
                    point = delivery_coordinates(*match.groups())
                    if point is not None:
                        coordinates.add(point)
    return next(iter(coordinates)) if len(coordinates) == 1 else None


def delivery_distance_m(lat1, lon1, lat2, lon2) -> float:
    """Great-circle distance, calculated locally without a Google request."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi, dlon = phi2 - phi1, math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlon / 2) ** 2
    return 6371000 * 2 * math.atan2(math.sqrt(max(0, a)), math.sqrt(max(0, 1 - a)))


def delivery_location_fresh(row: dict, now: float) -> bool:
    if delivery_coordinates(row.get("courier_lat"), row.get("courier_lon")) is None:
        return False
    location_at = row.get("location_at")
    if location_at is None or not -30 <= now - float(location_at) <= DELIVERY_LOCATION_MAX_AGE:
        return False
    # The last sample of a stopped/expired broadcast must not predict movement.
    if row.get("live_until") is not None and now >= float(row["live_until"]):
        return False
    accuracy = row.get("courier_accuracy")
    return accuracy is None or 0 <= float(accuracy) <= DELIVERY_MAX_ACCURACY


def delivery_queue_cancelled_order_card(cursor, order_id: int, message_id,
                                       message_date=None) -> None:
    """Queue the known card in the cancellation transaction, before deleting the order."""
    if not message_id:
        return
    now = time.time()
    cursor.execute(
        "INSERT INTO delivery_group_messages "
        "(chat_id, message_id, order_id, kind, fulfilled, message_date, first_seen_at, delete_after) "
        "VALUES (?, ?, ?, 'cancelled_order_card', 1, ?, ?, ?) "
        "ON CONFLICT(chat_id, message_id) DO UPDATE SET "
        "order_id = excluded.order_id, kind = excluded.kind, is_live = 0, fulfilled = 1, "
        "message_date = COALESCE(excluded.message_date, delivery_group_messages.message_date), "
        "delete_after = excluded.delete_after, delete_status = 'pending', "
        "next_attempt_at = 0, lease_token = NULL, lease_until = 0",
        (GROUP_CHAT_ID, int(message_id), int(order_id),
         float(message_date) if message_date is not None else None, now, now),
    )


def delivery_remember_group_message(order_id, message_id: int, kind: str,
                                    message_date=None, is_live: bool = False) -> None:
    """Register known service messages only; never scan/delete chat history."""
    allowed = {'courier_prompt', 'destination_prompt', 'candidate_prompt', 'ack',
               'courier_location', 'destination_location', 'notice', 'hint', 'cancellation_notice',
               'points_prompt', 'points_reply', 'points_notice'}
    if kind not in allowed:
        return
    now = time.time()
    conn = None
    try:
        conn = get_db_connection()
        # Refuse the order card even if a caller accidentally registers it.
        card = conn.execute(
            "SELECT 1 FROM delivery_tracking WHERE group_order_message_id = ? "
            "UNION ALL SELECT 1 FROM orders WHERE order_group_message_id = ? "
            "UNION ALL SELECT 1 FROM delivery_admin_cards WHERE chat_id = ? AND message_id = ? LIMIT 1",
            (message_id, message_id, GROUP_CHAT_ID, message_id),
        ).fetchone()
        if card:
            return
        # Leave ten seconds for the cleanup job to meet the five-minute limit.
        delete_after = ((float(message_date) if message_date is not None else now) + 290
                        if kind == 'cancellation_notice' else now + 10)
        if kind == 'points_notice':
            delete_after = now + 60  # Leave time to read a failed-credit warning.
        conn.execute(
            "INSERT INTO delivery_group_messages "
            "(chat_id, message_id, order_id, kind, is_live, message_date, first_seen_at, delete_after) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id, message_id) DO UPDATE SET is_live = excluded.is_live",
            (GROUP_CHAT_ID, message_id, order_id, kind, int(is_live),
             float(message_date) if message_date is not None else None, now, delete_after),
        )
        conn.commit()
    except Exception as exc:
        # Cleanup failures must not interrupt checkout or delivery tracking.
        print(f"Delivery cleanup registration: {type(exc).__name__}", flush=True)
    finally:
        if conn is not None:
            conn.close()


def delivery_group_send(order_id, text: str, kind: str, **kwargs):
    message = bot.send_message(GROUP_CHAT_ID, text, **kwargs)
    delivery_remember_group_message(order_id, message.message_id, kind, getattr(message, 'date', None))
    return message


def delivery_fulfill_group_prompts(order_id: int, purpose: str) -> None:
    conn = None
    try:
        conn = get_db_connection()
        conn.execute(
            "UPDATE delivery_group_messages SET fulfilled = 1 "
            "WHERE order_id = ? AND kind = ? AND delete_status = 'pending'",
            (order_id, purpose + '_prompt'),
        )
        conn.commit()
    except Exception as exc:
        print(f"Delivery cleanup step: {type(exc).__name__}", flush=True)
    finally:
        if conn is not None:
            conn.close()


def delivery_group_message_ready(message: dict, row: dict | None, now: float) -> bool:
    if message['chat_id'] != GROUP_CHAT_ID or now < message['delete_after']:
        return False
    if message['kind'] in ('points_prompt', 'points_reply', 'points_notice'):
        if row and message['message_id'] == row['group_order_message_id']:
            return False
        if message['kind'] == 'points_prompt':
            # The current prompt survives restarts. Completed and superseded prompts can be removed.
            with preorder_db() as db:
                return db.execute("SELECT 1 FROM admin_point_prompts WHERE chat_id=? AND prompt_message_id=?",
                                  (message['chat_id'], message['message_id'])).fetchone() is None
        return True
    if message['kind'] == 'cancelled_order_card':
        return message['order_id'] is not None and (row is None or row['state'] == 'stopped')
    if message['kind'] == 'cancellation_notice':
        return True
    if message['kind'] == 'hint' and message['order_id'] is None:
        return True
    if row is None or message['message_id'] == row['group_order_message_id']:
        return False
    if row['state'] == 'stopped':
        # Delivery failure warnings remain useful after completion.
        return message['kind'] != 'notice'
    if row['state'] == 'arrived' and row['arrival_notification_status'] == 'sent':
        return message['kind'] != 'notice'
    if message['kind'] == 'ack':
        return True
    if message['kind'] in ('destination_prompt', 'candidate_prompt', 'destination_location', 'destination_text'):
        return bool(message['fulfilled']) or bool(row['destination_confirmed'])
    started = any(row[column] == 'sent' for column in
                  ('initial_notification_status', 'five_min_notification_status', 'arrival_notification_status'))
    if message['kind'] == 'courier_prompt':
        return bool(message['fulfilled']) and started
    if message['kind'] == 'courier_location':
        if message['message_id'] != row['courier_message_id']:
            return True  # Superseded by a newer accepted courier message.
        if row['live_until'] is not None and row['live_until'] > now:
            return False  # Keep the message receiving edited_message updates.
        return started
    if message['kind'] == 'notice':
        uncertain = any(row[column] in ('claimed', 'uncertain') for column in
                        ('initial_notification_status', 'five_min_notification_status', 'arrival_notification_status'))
        # A fresh location alone does not prove that a key/address/API error
        # was resolved. Require a successful route computed after the warning.
        recovered = (row['state'] == 'tracking' and row['destination_confirmed']
                     and row['eta_at'] is not None and row['eta_at'] > message['first_seen_at']
                     and delivery_location_fresh(row, now))
        return started and recovered and row['last_admin_notice'] is None and not uncertain
    return False


def delivery_cleanup_warning() -> None:
    key = f'delivery_cleanup_permission_notice_{GROUP_CHAT_ID}'
    conn = get_db_connection()
    try:
        changed = conn.execute(
            'INSERT OR IGNORE INTO bot_settings(setting_key, setting_value, updated_at) VALUES (?, ?, ?)',
            (key, '1', utc_now_iso()),
        ).rowcount
        conn.commit()
        if changed != 1:
            return
    finally:
        conn.close()
    try:
        bot.send_message(
            GROUP_CHAT_ID,
            "⚠️ Telegram не разрешил удалить часть сообщений в админской группе. "
            "Проверьте право администратора «Удалять сообщения» у бота. "
            "Удаление сообщений старше 48 часов ограничено Telegram. "
            "Бот продолжает обработку заказов.",
            timeout=10,
        )
    except Exception as exc:
        print(f"Delivery cleanup warning: {type(exc).__name__}", flush=True)


def delivery_group_cleanup_tick(cancelled_order_id: int | None = None) -> None:
    """Separate job: persistent retry queue, bounded requests, protected live pin."""
    if not _delivery_cleanup_lock.acquire(blocking=False):
        return
    try:
        now = time.time()
        pause_key = f'delivery_cleanup_pause_{GROUP_CHAT_ID}'
        if float(get_bot_setting(pause_key) or 0) > now:
            return
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        try:
            pending = [dict(row) for row in conn.execute(
                "SELECT * FROM delivery_group_messages WHERE chat_id = ? "
                "AND delete_status = 'pending' AND next_attempt_at <= ? AND lease_until <= ? "
                "AND (? IS NULL OR (order_id = ? AND kind = 'cancelled_order_card')) "
                "ORDER BY CASE WHEN kind = 'cancelled_order_card' THEN 0 "
                "WHEN kind = 'cancellation_notice' AND delete_after <= ? THEN 1 ELSE 2 END, first_seen_at, message_id",
                (GROUP_CHAT_ID, now, now, cancelled_order_id, cancelled_order_id, now),
            ).fetchall()]
        finally:
            conn.close()
        attempts = 0
        for message in pending:
            if attempts >= 10:
                break
            with _delivery_lifecycle_lock:
                conn = get_db_connection()
                conn.row_factory = sqlite3.Row
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    raw = conn.execute(
                        'SELECT * FROM delivery_tracking WHERE order_id = ?', (message['order_id'],),
                    ).fetchone()
                    row = dict(raw) if raw else None
                    card = conn.execute(
                        'SELECT 1 FROM orders WHERE order_group_message_id = ? '
                        'UNION ALL SELECT 1 FROM delivery_admin_cards WHERE chat_id = ? AND message_id = ? '
                        "AND ? != 'cancelled_order_card' LIMIT 1",
                        (message['message_id'], GROUP_CHAT_ID, message['message_id'], message['kind']),
                    ).fetchone()
                    cancelled_card = (
                        message['kind'] == 'cancelled_order_card'
                        and message['order_id'] is not None
                        and (row is None or row['state'] == 'stopped')
                        and conn.execute('SELECT 1 FROM orders WHERE order_id = ?',
                                         (message['order_id'],)).fetchone() is None
                    )
                    if card or (message['kind'] == 'cancelled_order_card' and not cancelled_card) or (
                            row and message['message_id'] == row['group_order_message_id'] and not cancelled_card):
                        conn.execute("UPDATE delivery_group_messages SET delete_status = 'protected' WHERE chat_id = ? AND message_id = ?",
                                     (GROUP_CHAT_ID, message['message_id']))
                        conn.commit()
                        continue
                    now = time.time()
                    sent_at = message['message_date']
                    # With unknown legacy dates, first_seen_at is an upper bound
                    # on send time. The extra 30 s also covers accepted clock skew.
                    age_limit = 48 * 3600 + (30 if sent_at is None else 0)
                    too_old = now - (sent_at if sent_at is not None else message['first_seen_at']) >= age_limit
                    if too_old:
                        conn.execute("UPDATE delivery_group_messages SET delete_status = 'expired' WHERE chat_id = ? AND message_id = ?",
                                     (GROUP_CHAT_ID, message['message_id']))
                        conn.commit()
                        if cancelled_card:
                            delivery_cleanup_warning()
                        continue
                    if not delivery_group_message_ready(message, row, now):
                        conn.rollback()
                        continue
                    token = uuid.uuid4().hex
                    changed = conn.execute(
                        "UPDATE delivery_group_messages SET lease_token = ?, lease_until = ?, attempts = attempts + 1 "
                        "WHERE chat_id = ? AND message_id = ? AND delete_status = 'pending' "
                        "AND next_attempt_at <= ? AND lease_until <= ?",
                        (token, now + 45, GROUP_CHAT_ID, message['message_id'], now, now),
                    ).rowcount
                    conn.commit()
                    if changed != 1:
                        continue
                finally:
                    conn.close()
                attempts += 1
                deleted, retry_after, permission_error = False, 60, False
                try:
                    deleted = bot.delete_message(GROUP_CHAT_ID, message['message_id'], timeout=10) is True
                except Exception as exc:
                    result = getattr(exc, 'result_json', None) or {}
                    if not isinstance(result, dict):
                        result = {}
                    code = getattr(exc, 'error_code', None) or result.get('error_code')
                    description = str(getattr(exc, 'description', None) or result.get('description', '')).lower()
                    if code == 400 and 'message to delete not found' in description:
                        deleted = True  # A previous attempt or an admin already removed it.
                    elif code == 429:
                        retry_after = max(30, float(result.get('parameters', {}).get('retry_after', 60)))
                        set_bot_setting(pause_key, str(time.time() + retry_after))
                    elif code in (400, 403):
                        retry_after, permission_error = 900, True
                    print(f"Delivery cleanup {message['message_id']}: {type(exc).__name__}", flush=True)
                conn = get_db_connection()
                try:
                    conn.execute(
                        "UPDATE delivery_group_messages SET delete_status = ?, next_attempt_at = ?, "
                        "lease_token = NULL, lease_until = 0 WHERE chat_id = ? AND message_id = ? AND lease_token = ?",
                        ('deleted' if deleted else 'pending', 0 if deleted else time.time() + retry_after,
                         GROUP_CHAT_ID, message['message_id'], token),
                    )
                    conn.commit()
                finally:
                    conn.close()
                if permission_error:
                    delivery_cleanup_warning()
                if not deleted:
                    break  # Avoid a burst of failures/rate-limit retries.
    except Exception as exc:
        print(f"Delivery cleanup worker: {type(exc).__name__}", flush=True)
    finally:
        _delivery_cleanup_lock.release()


def delivery_admin_notice(order_id: int, code: str, text: str) -> None:
    """Persistently deduplicate errors; never send them to the customer."""
    conn = get_db_connection()
    try:
        result = conn.execute(
            "UPDATE delivery_tracking SET last_admin_notice = ?, updated_at = ? "
            "WHERE order_id = ? AND (state NOT IN ('stopped', 'arrived') "
            "OR (state = 'arrived' AND ? LIKE 'notification_%')) "
            "AND (last_admin_notice IS NULL OR last_admin_notice != ?)",
            (code, time.time(), order_id, code, code),
        )
        conn.commit()
        if result.rowcount != 1:
            return
    finally:
        conn.close()
    try:
        delivery_group_send(order_id, f"⚠️ Заказ №{order_id}: {text}", 'notice')
    except Exception as exc:
        # Exception text can contain URLs/credentials; only log its class.
        print(f"Delivery admin notice {order_id}: {type(exc).__name__}", flush=True)


def delivery_search_query(address: str, with_context: bool = True) -> str:
    query = re.sub(r"\s+", " ", str(address or "")).strip()
    query = query.translate(str.maketrans({"–": "-", "—": "-", "‑": "-"}))
    context = DELIVERY_SEARCH_CONTEXT[:160]
    city = context.split(",", 1)[0].strip().casefold()
    has_city = bool(city and city in query.casefold())
    if city == "alanya" and re.search(r"алан(?:ья|ия|ии|ье|ию|ью)", query, re.I):
        has_city = True
    if city == "alanya" and re.search(r"\b(?:gazipa[şs]a|газипаш[аеиуы])\b", query, re.I):
        has_city = True
    if with_context and context and not has_city:
        query += ", " + context
    return query


def delivery_clear_destination_prompts(conn, order_id: int) -> None:
    # Retire old buttons/replies before accepting a changed destination.
    conn.execute(
        "UPDATE delivery_group_messages SET fulfilled = 1 WHERE order_id = ? "
        "AND kind IN ('destination_prompt', 'candidate_prompt', 'destination_text', 'destination_location')",
        (order_id,),
    )
    conn.execute(
        "DELETE FROM delivery_tracking_prompts WHERE order_id = ? AND purpose IN ('destination', 'candidate')",
        (order_id,),
    )


def delivery_destination_reply_current(conn, message, order_id: int) -> bool:
    reply = getattr(message, "reply_to_message", None)
    if reply is None:
        return False
    return conn.execute(
        "SELECT 1 FROM delivery_tracking_prompts p JOIN delivery_tracking d ON d.order_id = p.order_id "
        "WHERE p.chat_id = ? AND p.message_id = ? AND p.order_id = ? "
        "AND p.purpose IN ('destination', 'candidate') AND p.destination_revision = d.destination_revision "
        "AND d.state IN ('await_destination', 'confirm_destination')",
        (message.chat.id, reply.message_id, order_id),
    ).fetchone() is not None


def delivery_save_prompt(order_id: int, message_id: int, purpose: str, message_date=None,
                         destination_revision: int = 0) -> None:
    conn = get_db_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO delivery_tracking_prompts "
            "(chat_id, message_id, order_id, purpose, destination_revision) VALUES (?, ?, ?, ?, ?)",
            (GROUP_CHAT_ID, message_id, order_id, purpose, destination_revision),
        )
        conn.commit()
    finally:
        conn.close()
    delivery_remember_group_message(order_id, message_id, purpose + '_prompt', message_date)


@delivery_lifecycle_guard
def delivery_request_destination(order_id: int, reason: str = "", force: bool = False,
                                 refresh_existing: bool = False) -> None:
    row = delivery_read(order_id)
    if not row or row["order_status"] != "omw" or row["state"] != "await_destination":
        return
    conn = get_db_connection()
    try:
        existing = conn.execute(
            "SELECT message_id FROM delivery_tracking_prompts WHERE order_id = ? AND purpose = 'destination' "
            "AND destination_revision = ? ORDER BY message_id DESC LIMIT 1",
            (order_id, row["destination_revision"]),
        ).fetchone()
    finally:
        conn.close()
    if existing and not force and not refresh_existing:
        return
    address = str(row['destination_address'] or '').strip()
    if row['destination_source'] == 'deferred':
        reason = "Согласуйте место с клиентом в личке."
    if row['destination_source'] == 'manual_text':
        reason = "Уточните адрес у клиента. Для расчёта маршрута нужна проверенная точка."
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    if row['destination_source'] != 'manual_text' and address and len(address) <= 512 and 'http' not in address.lower():
        keyboard.add(types.InlineKeyboardButton(
            "🔄 Повторить поиск",
            callback_data=f"delivery_retry|{order_id}|{row['destination_revision']}",
        ))
        instruction = "Повторный поиск использует сохранённый адрес.\n\n"
    else:
        instruction = ''
    text = (
        f"📍 <b>Адрес доставки · заказ №{order_id}</b>\n\n"
        f"{html.escape(address[:512] or 'Адрес не указан')}\n\n"
        + (f"{html.escape(reason)}\n\n" if reason else '')
        + instruction
        + "Ответьте на это сообщение точкой клиента на карте или точным адресом."
    )
    if existing and not force:
        # Refresh once at startup. Telegram may refuse to edit old ForceReply messages;
        # only a definite rejection permits replacing them with a new prompt.
        try:
            bot.edit_message_text(text, chat_id=GROUP_CHAT_ID, message_id=existing[0],
                                  reply_markup=keyboard)
        except Exception as exc:
            code, description = delivery_telegram_error(exc)
            if code == 400 and 'message is not modified' in description:
                return
            if not (code == 400 and any(part in description for part in (
                    "message can't be edited", 'message can not be edited',
                    'message cannot be edited', 'message to edit not found'))):
                print(f"Delivery destination controls {order_id}: {type(exc).__name__}", flush=True)
                return
        else:
            return
    try:
        message = bot.send_message(
            GROUP_CHAT_ID, text, reply_markup=keyboard,
        )
        delivery_save_prompt(order_id, message.message_id, "destination", getattr(message, 'date', None),
                             row["destination_revision"])
        if existing:
            conn = get_db_connection()
            try:
                # Save the new prompt first: a failed send must leave the old one usable.
                conn.execute(
                    "UPDATE delivery_group_messages SET fulfilled = 1 WHERE order_id = ? "
                    "AND kind = 'destination_prompt' AND message_id != ?",
                    (order_id, message.message_id),
                )
                conn.execute(
                    "DELETE FROM delivery_tracking_prompts WHERE order_id = ? AND purpose = 'destination' "
                    "AND message_id != ?", (order_id, message.message_id),
                )
                conn.commit()
            finally:
                conn.close()
    except Exception as exc:
        print(f"Delivery destination prompt {order_id}: {type(exc).__name__}", flush=True)


def delivery_restore_destination_controls() -> None:
    """Refresh existing waiting prompts after an upgrade; do not restart searches."""
    conn = get_db_connection()
    try:
        orders = conn.execute(
            "SELECT d.order_id FROM delivery_tracking d JOIN orders o ON o.order_id = d.order_id "
            "WHERE o.order_status = 'omw' AND d.state = 'await_destination' "
            "AND d.initial_notified = 0 AND d.five_min_notified = 0 AND d.arrival_notified = 0",
        ).fetchall()
    finally:
        conn.close()
    for (order_id,) in orders:
        delivery_request_destination(order_id, refresh_existing=True)


@bot.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith('delivery_retry|'))
@delivery_lifecycle_guard
def handle_delivery_search_retry(call):
    if not getattr(call, 'message', None) or call.message.chat.id != GROUP_CHAT_ID or not is_delivery_operator(call.from_user.id):
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    try:
        _, order_value, revision_value = call.data.split('|')
        order_id, revision = int(order_value), int(revision_value)
    except (AttributeError, TypeError, ValueError):
        return bot.answer_callback_query(call.id, "Некорректный заказ", show_alert=True)
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute(
            "SELECT d.* FROM delivery_tracking d JOIN orders o ON o.order_id = d.order_id "
            "JOIN delivery_tracking_prompts p ON p.order_id = d.order_id "
            "WHERE d.order_id = ? AND o.order_status = 'omw' AND d.state = 'await_destination' "
            "AND d.destination_confirmed = 0 AND d.destination_revision = ? AND d.destination_source != 'manual_text' "
            "AND p.destination_revision = d.destination_revision AND p.purpose = 'destination' "
            "AND p.chat_id = ? AND p.message_id = ? "
            "AND d.initial_notified = 0 AND d.five_min_notified = 0 AND d.arrival_notified = 0",
            (order_id, revision, GROUP_CHAT_ID, call.message.message_id),
        ).fetchone()
        if not row:
            conn.rollback()
            return bot.answer_callback_query(call.id, "Поиск уже запущен, адрес изменён или заказ завершён.", show_alert=True)
        address = str(row['destination_address'] or '').strip()
        if not address or len(address) > 512 or 'http' in address.lower():
            conn.rollback()
            return bot.answer_callback_query(call.id, "Для поиска нужен текстовый адрес. Ответьте адресом или точкой клиента.", show_alert=True)
        now = time.time()
        # The saved search text (including any earlier correction) stays unchanged.
        # A new revision consumes ALL old buttons/replies, even across workers/restarts.
        conn.execute(
            "UPDATE delivery_tracking SET destination_revision = destination_revision + 1, "
            "places_search_attempted = 0, destination_place_id = NULL, destination_source = 'address', "
            "destination_lat = NULL, destination_lon = NULL, destination_confirmed = 0, "
            "state = CASE WHEN courier_lat IS NULL THEN 'await_location' ELSE 'tracking' END, "
            "eta_seconds = NULL, eta_at = NULL, eta_location_revision = NULL, "
            "lease_token = NULL, lease_until = 0, next_route_at = MAX(?, last_route_at + 60), "
            "last_admin_notice = NULL, error_count = 0, updated_at = ? WHERE order_id = ?",
            (now, now, order_id),
        )
        delivery_clear_destination_prompts(conn, order_id)
        conn.commit()
    finally:
        conn.close()
    fresh = delivery_location_fresh(dict(row), now)
    bot.answer_callback_query(
        call.id,
        "Повторный поиск запланирован по сохранённому адресу." if fresh else
        "Адрес сохранён. Для поиска нужна свежая геопозиция курьера — отправьте её после OMW.",
        show_alert=not fresh,
    )
    try:
        bot.edit_message_reply_markup(chat_id=GROUP_CHAT_ID, message_id=call.message.message_id,
                                      reply_markup=None)
    except Exception as exc:
        print(f"Delivery retry controls {order_id}: {type(exc).__name__}", flush=True)


def delivery_request_courier(order_id: int) -> None:
    row = delivery_read(order_id)
    if not row or row["order_status"] != "omw" or row["state"] in ("stopped", "arrived"):
        return
    message = bot.send_message(
        GROUP_CHAT_ID,
        f"🚗 Геопозиция курьера для заказа №{order_id}.\n"
        "Ответьте на ЭТО сообщение: 📎 → Геопозиция → «Транслировать геопозицию» "
        "(например, на 1 час).\n"
        "Обычная геопозиция тоже принимается. Обновляйте её вручную ответом "
        "на карточку заказа или новый запрос после OMW.\n"
        "После расчёта Google клиент получит время доставки в минутах. "
        "Геопозиция останется только в админской группе.",
        reply_markup=types.ForceReply(selective=False),
    )
    delivery_save_prompt(order_id, message.message_id, "courier", getattr(message, 'date', None))
    if not GOOGLE_MAPS_API_KEY:
        delivery_admin_notice(order_id, "missing_key", "В Railway не задан GOOGLE_MAPS_API_KEY.")
    address = str(row.get("destination_address") or "").strip()
    if row["state"] == "await_destination" or (not row["destination_confirmed"] and not row.get("destination_place_id")
                                                and (not address or "http" in address)):
        conn = get_db_connection()
        try:
            conn.execute("UPDATE delivery_tracking SET state = 'await_destination' WHERE order_id = ?", (order_id,))
            conn.commit()
        finally:
            conn.close()
        delivery_request_destination(order_id, "Для расчёта нужна точная точка клиента.", force=True)


def delivery_find_location_order(message, edited: bool) -> tuple[int, str] | None:
    conn = get_db_connection()
    try:
        if edited:
            row = conn.execute(
                "SELECT order_id FROM delivery_tracking WHERE courier_chat_id = ? "
                "AND courier_message_id = ? AND courier_user_id = ?",
                (message.chat.id, message.message_id, message.from_user.id),
            ).fetchone()
            return (int(row[0]), "courier") if row else None
        reply = getattr(message, "reply_to_message", None)
        if not reply:
            return None
        row = conn.execute(
            "SELECT p.order_id, p.purpose FROM delivery_tracking_prompts p "
            "JOIN delivery_tracking d ON d.order_id = p.order_id "
            "WHERE p.chat_id = ? AND p.message_id = ? "
            "AND (p.purpose = 'courier' OR p.destination_revision = d.destination_revision)",
            (message.chat.id, reply.message_id),
        ).fetchone()
        if row:
            return int(row[0]), "destination" if row[1] == "candidate" else row[1]
        row = conn.execute(
            "SELECT order_id FROM delivery_tracking WHERE group_order_message_id = ? "
            "OR (courier_chat_id = ? AND courier_message_id = ? AND courier_user_id = ?)",
            (reply.message_id, message.chat.id, reply.message_id, message.from_user.id),
        ).fetchone()
        return (int(row[0]), "courier") if row else None
    finally:
        conn.close()


@delivery_lifecycle_guard
def delivery_receive_location(message, edited: bool = False) -> None:
    if message.chat.id != GROUP_CHAT_ID or not is_delivery_operator(message.from_user.id):
        return
    target = delivery_find_location_order(message, edited)
    if target is None:
        if not edited:
            delivery_group_send(None, "Для привязки к заказу отправьте геопозицию ответом на сообщение бота после 🚗 OMW.", 'hint')
        return
    order_id, purpose = target
    row = delivery_read(order_id)
    if not row or row["order_status"] != "omw" or row["state"] in ("stopped", "arrived"):
        return
    location = getattr(message, "location", None)
    if location is None and getattr(message, "venue", None):
        location = message.venue.location
    coords = delivery_coordinates(getattr(location, "latitude", None), getattr(location, "longitude", None))
    if coords is None:
        delivery_admin_notice(order_id, "bad_location", "Некорректная геопозиция. Отправьте её заново.")
        return
    now = time.time()
    sampled_at = float(getattr(message, "edit_date", None) or message.date)
    if sampled_at > now + 30 or now - sampled_at > DELIVERY_LOCATION_MAX_AGE:
        delivery_admin_notice(order_id, "old_location", "Получена старая геопозиция. Отправьте свежую точку или Live Location.")
        return
    live_period = getattr(location, "live_period", None)
    if purpose == "destination" and not delivery_in_zone(coords):
        delivery_group_send(order_id, "📍 Точка вне зоны доставки. Отправьте другую точку в ответ на тот же запрос.", "ack")
        return
    if purpose == "destination" and live_period:
        delivery_admin_notice(order_id, "live_destination", "Для адреса клиента нужна обычная точка на карте, не Live Location.")
        return
    accuracy = getattr(location, "horizontal_accuracy", None)
    if accuracy is not None and (not math.isfinite(float(accuracy)) or not 0 <= float(accuracy) <= DELIVERY_MAX_ACCURACY):
        delivery_admin_notice(order_id, "inaccurate_location", "Точность геопозиции хуже 100 м. Дождитесь более точной позиции.")
        return
    accepted = False
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT location_at, courier_message_id, courier_user_id, live_until "
            "FROM delivery_tracking WHERE order_id = ? AND state NOT IN ('stopped', 'arrived') "
            "AND EXISTS (SELECT 1 FROM orders WHERE order_id = ? AND order_status = 'omw')",
            (order_id, order_id),
        ).fetchone()
        if not current:
            conn.rollback()
            return
        if purpose == "destination":
            if not delivery_destination_reply_current(conn, message, order_id):
                conn.rollback()
                return
            conn.execute(
                "UPDATE delivery_tracking SET destination_lat = ?, destination_lon = ?, "
                "destination_revision = destination_revision + 1, places_search_attempted = 0, "
                "destination_confirmed = 1, destination_source = 'admin_pin', destination_place_id = NULL, "
                "state = CASE WHEN courier_lat IS NULL THEN 'await_location' ELSE 'tracking' END, "
                "eta_seconds = NULL, eta_at = NULL, eta_location_revision = NULL, "
                "lease_token = NULL, lease_until = 0, next_route_at = MAX(?, last_route_at + 60), "
                "last_admin_notice = NULL, updated_at = ? WHERE order_id = ?",
                (*coords, now, now, order_id),
            )
            delivery_clear_destination_prompts(conn, order_id)
        else:
            # Edits must belong to the courier message already bound in SQLite.
            if edited and (current[1] != message.message_id or current[2] != message.from_user.id):
                conn.rollback()
                return
            if current[0] is not None and (sampled_at < float(current[0]) or
                    (sampled_at == float(current[0]) and (edited or message.message_id <= (current[1] or 0)))):
                conn.rollback()
                return
            live_until = float(message.date) + float(live_period) if live_period else None
            if edited and current[3] is not None and not live_period:
                live_until = now  # Telegram removed live_period: broadcast ended.
            conn.execute(
                "UPDATE delivery_tracking SET courier_user_id = ?, courier_chat_id = ?, courier_message_id = ?, "
                "courier_lat = ?, courier_lon = ?, courier_accuracy = ?, location_at = ?, live_until = ?, "
                "location_revision = location_revision + 1, "
                "state = CASE WHEN state = 'await_location' THEN 'tracking' ELSE state END, "
                "last_admin_notice = NULL, updated_at = ? WHERE order_id = ?",
                (message.from_user.id, message.chat.id, message.message_id, *coords, accuracy,
                 sampled_at, live_until, now, order_id),
            )
        conn.commit()
        accepted = True
    finally:
        conn.close()
    if accepted:
        delivery_remember_group_message(
            order_id, message.message_id,
            'destination_location' if purpose == 'destination' else 'courier_location',
            message.date, bool(live_period),
        )
        if not edited:
            delivery_fulfill_group_prompts(order_id, purpose)
    if accepted and not edited:
        if purpose == "destination":
            text = f"✅ Точка клиента для заказа №{order_id} сохранена."
        else:
            text = f"✅ Геопозиция курьера привязана к заказу №{order_id}."
            if not live_period:
                text += " Это обычная точка. Для автоматического отслеживания нажмите OMW и отправьте Live Location. "
                text += "Следующую обычную точку можно отправить ответом на карточку заказа."
        delivery_group_send(order_id, text, 'ack')
        if purpose == "destination":
            delivery_request_missing_courier(order_id)


def delivery_request_missing_courier(order_id):
    # With deferred delivery, the first OMW prompt is for the customer pin only.
    delivery_admin_cards_tick(order_id=order_id)
    row = delivery_read(order_id)
    if not row or row["state"] != "await_location" or row["order_status"] != "omw":
        return
    with preorder_db() as db:
        pending = db.execute(
            "SELECT 1 FROM delivery_tracking_prompts WHERE order_id = ? AND purpose = 'courier'", (order_id,),
        ).fetchone()
    if not pending:
        try:
            delivery_request_courier(order_id)
        except Exception as exc:
            print(f"Courier prompt {order_id}: {type(exc).__name__}", flush=True)
            delivery_admin_notice(order_id, "courier_prompt", "Нажмите OMW, чтобы отправить геопозицию курьера.")


@bot.message_handler(func=lambda m: m.chat.id == GROUP_CHAT_ID, content_types=['location', 'venue'])
def handle_delivery_location(message):
    delivery_receive_location(message)


@bot.edited_message_handler(func=lambda m: m.chat.id == GROUP_CHAT_ID, content_types=['location'])
def handle_delivery_live_update(message):
    delivery_receive_location(message, edited=True)


@bot.message_handler(func=lambda m: m.chat.id == GROUP_CHAT_ID and bool(getattr(m, 'reply_to_message', None)),
                     content_types=['text'])
@delivery_lifecycle_guard
def handle_delivery_address_reply(message):
    conn = get_db_connection()
    try:
        target = conn.execute(
            "SELECT order_id FROM delivery_tracking_prompts WHERE chat_id = ? AND message_id = ? "
            "AND purpose = 'destination'", (message.chat.id, message.reply_to_message.message_id),
        ).fetchone()
    finally:
        conn.close()
    if not target:
        return ContinueHandling()
    if not is_delivery_operator(message.from_user.id):
        return
    address = str(message.text or '').strip()
    if address.startswith('/'):
        return ContinueHandling()
    order_id = int(target[0])
    coords = delivery_address_coordinates(address)
    if coords and not delivery_in_zone(coords):
        return delivery_group_send(order_id, "📍 Точка вне зоны доставки. Отправьте другую точку в ответ на тот же запрос.", "ack")
    if not address or len(address) > 512 or ('http' in address.lower() and coords is None):
        delivery_group_send(order_id, "Отправьте название места или адрес текстом (до 512 символов), "
                            "либо точку клиента. Ссылка без координат для этого поиска не подходит.", 'ack')
        return
    place_id = None
    if coords:
        address = checkout_pin_text(*coords)
    else:
        query = checkout_address_query(address)
        if not query:
            return delivery_group_send(order_id, "Уточните адрес или отправьте точку клиента на карте.", "ack")
        try:
            place, _ = delivery_precise_place(query)
        except DeliveryRoutesError as exc:
            reason = ("Место вне зоны доставки." if exc.code == "outside_zone"
                      else "Не удалось проверить адрес.")
            return delivery_group_send(order_id, reason + " Ответьте на тот же запрос точкой клиента на карте.", "ack")
        address, place_id = query, place["id"]
    conn = get_db_connection()
    try:
        conn.execute('BEGIN IMMEDIATE')
        if not delivery_destination_reply_current(conn, message, order_id):
            conn.rollback()
            return
        now = time.time()
        changed = conn.execute(
            "UPDATE delivery_tracking SET destination_address = ?, destination_revision = destination_revision + 1, "
            "places_search_attempted = 0, destination_place_id = ?, destination_source = ?, "
            "destination_lat = ?, destination_lon = ?, destination_confirmed = ?, "
            "state = CASE WHEN ? THEN 'confirm_destination' WHEN courier_lat IS NULL THEN 'await_location' ELSE 'tracking' END, "
            "eta_seconds = NULL, eta_at = NULL, eta_location_revision = NULL, "
            "lease_token = NULL, lease_until = 0, next_route_at = MAX(?, last_route_at + 60), "
            "last_admin_notice = NULL, error_count = 0, updated_at = ? "
            "WHERE order_id = ? AND state = 'await_destination' "
            "AND initial_notified = 0 AND five_min_notified = 0 AND arrival_notified = 0 "
            "AND EXISTS (SELECT 1 FROM orders WHERE order_id = ? AND order_status = 'omw')",
            (address, place_id, 'admin_pin' if coords else 'places_candidate', coords[0] if coords else None,
             coords[1] if coords else None, int(coords is not None), bool(place_id), now, now, order_id, order_id),
        ).rowcount
        if changed:
            delivery_clear_destination_prompts(conn, order_id)
        conn.commit()
    finally:
        conn.close()
    if changed:
        delivery_remember_group_message(order_id, message.message_id, 'destination_text', message.date)
        if place_id:
            return delivery_show_candidate(order_id)
        delivery_group_send(order_id, f"✅ Точка клиента для заказа №{order_id} сохранена.", 'ack')
        delivery_request_missing_courier(order_id)
    else:
        delivery_group_send(order_id, "Этот запрос адреса уже закрыт.", 'ack')


def delivery_eta_fresh(row: dict, now: float) -> bool:
    if row.get("eta_seconds") is None or row.get("eta_at") is None or not 0 <= now - row["eta_at"] <= 60:
        return False
    if delivery_coordinates(row.get("eta_origin_lat"), row.get("eta_origin_lon")) is None:
        return False
    return delivery_distance_m(row["courier_lat"], row["courier_lon"], row["eta_origin_lat"], row["eta_origin_lon"]) <= 150


def delivery_send_once(order_id: int, kind: str, ru_text: str, en_text: str) -> bool:
    """Commit a claim BEFORE Telegram: at most one send attempt, even on crash.

    Telegram sendMessage has no idempotency key. A timeout/crash after this
    commit is deliberately not retried, since the message may have arrived.
    """
    columns = {
        "initial": ("initial_notified", "initial_notification_status"),
        "five_min": ("five_min_notified", "five_min_notification_status"),
        "arrival": ("arrival_notified", "arrival_notification_status"),
    }
    flag, status = columns[kind]
    with _delivery_lifecycle_lock:
        row = delivery_read(order_id)
        now = time.time()
        if not row or row["order_status"] != "omw" or row["state"] != "tracking" or not row["destination_confirmed"]:
            return False
        if not delivery_location_fresh(row, now) or (kind != "arrival" and not delivery_eta_fresh(row, now)):
            return False
        if kind == "arrival":
            distance = delivery_distance_m(row["courier_lat"], row["courier_lon"], row["destination_lat"], row["destination_lon"])
            if distance + float(row.get("courier_accuracy") or 0) > DELIVERY_ARRIVAL_METERS:
                return False
        elif kind == "five_min" and float(row["eta_seconds"]) > 300:
            return False
        elif kind == "initial":
            minutes = max(1, int(math.ceil(float(row["eta_seconds"]) / 60)))
            ru_text = f"🚗 Курьер принял ваш заказ и будет у вас примерно через {minutes} {delivery_minutes_ru(minutes)}."
            en_text = f"🚗 The courier has accepted your order and will arrive in approximately {minutes} {'minute' if minutes == 1 else 'minutes'}."
        additional_state = ", state = 'arrived', lease_token = NULL, lease_until = 0" if kind == "arrival" else ""
        if kind == "initial" and float(row["eta_seconds"]) <= 300:
            # If tracking starts inside five minutes, the initial ETA already
            # covers this threshold; avoid two contradictory messages at once.
            additional_state += ", five_min_notified = 1, five_min_notification_status = 'covered_by_initial'"
        message_text = tr(row["customer_chat_id"], ru_text, en_text)
        conn = get_db_connection()
        try:
            result = conn.execute(
                f"UPDATE delivery_tracking SET {flag} = 1, {status} = 'claimed', updated_at = ?{additional_state} "
                "WHERE order_id = ? AND state = 'tracking' AND destination_confirmed = 1 "
                f"AND {flag} = 0 AND EXISTS (SELECT 1 FROM orders WHERE order_id = ? AND order_status = 'omw')",
                (now, order_id, order_id),
            )
            if result.rowcount != 1:
                conn.rollback()
                return False
            conn.execute(
                'INSERT INTO delivery_notification_receipts '
                '(order_id, kind, message_text, attempted_at) VALUES (?, ?, ?, ?)',
                (order_id, kind, message_text, now),
            )
            conn.commit()
        finally:
            conn.close()
        outcome = "sent"
        sent_at, telegram_message_id, error_text = None, None, None
        try:
            message = bot.send_message(row["customer_chat_id"], message_text, timeout=15)
            telegram_message_id = int(getattr(message, 'message_id', 0) or 0)
            if telegram_message_id <= 0:
                raise RuntimeError('Telegram did not return a message identifier')
            sent_at = float(getattr(message, 'date', None) or time.time())
        except Exception as exc:
            outcome, error_text = delivery_notification_error(exc)
            print(f"Delivery notification {order_id}/{kind}: {type(exc).__name__}", flush=True)
            delivery_admin_notice(
                order_id, f"notification_{kind}",
                error_text + ' ' +
                "Автоматического повтора не будет, чтобы избежать дубля.",
            )
        conn = get_db_connection()
        try:
            conn.execute(f"UPDATE delivery_tracking SET {status} = ? WHERE order_id = ?", (outcome, order_id))
            conn.execute(
                'UPDATE delivery_notification_receipts SET sent_at = ?, telegram_message_id = ?, '
                'error_text = ? WHERE order_id = ? AND kind = ?',
                (sent_at, telegram_message_id, error_text, order_id, kind),
            )
            if kind == "arrival":
                conn.execute(
                    "UPDATE delivery_tracking SET state = 'arrived', lease_token = NULL, lease_until = 0 "
                    "WHERE order_id = ? AND state = 'tracking'", (order_id,),
                )
            conn.commit()
        finally:
            conn.close()
        return True


def delivery_minutes_ru(minutes: int) -> str:
    if minutes % 100 in (11, 12, 13, 14):
        return "минут"
    return "минуту" if minutes % 10 == 1 else "минуты" if minutes % 10 in (2, 3, 4) else "минут"


def delivery_check_notifications(order_id: int) -> None:
    row = delivery_read(order_id)
    now = time.time()
    if not row or row["order_status"] != "omw" or row["state"] != "tracking" or not row["destination_confirmed"]:
        return
    if not delivery_in_zone((row["destination_lat"], row["destination_lon"])):
        return
    if not delivery_location_fresh(row, now):
        if row.get("location_at") is not None:
            delivery_admin_notice(order_id, "location_stale", "Геопозиция устарела или трансляция закончилась. Нажмите OMW ещё раз и отправьте свежую Live Location ответом на новый запрос.")
        return
    distance = delivery_distance_m(row["courier_lat"], row["courier_lon"], row["destination_lat"], row["destination_lon"])
    # Requiring the uncertainty circle to fit inside 250 m prevents a noisy
    # GPS reading from incorrectly announcing arrival.
    if distance + float(row.get("courier_accuracy") or 0) <= DELIVERY_ARRIVAL_METERS:
        delivery_send_once(order_id, "arrival", "📍 Курьер прибыл и ожидает вас на месте.", "📍 The courier has arrived and is waiting for you.")
        return
    if not delivery_eta_fresh(row, now):
        return
    eta = float(row["eta_seconds"])
    if not row["initial_notified"]:
        minutes = max(1, int(math.ceil(eta / 60)))
        delivery_send_once(
            order_id, "initial",
            f"🚗 Курьер принял ваш заказ и будет у вас примерно через {minutes} {delivery_minutes_ru(minutes)}.",
            f"🚗 The courier has accepted your order and will arrive in approximately {minutes} {'minute' if minutes == 1 else 'minutes'}.",
        )
    if eta <= 300 and not row["five_min_notified"]:
        delivery_send_once(order_id, "five_min", "🚗 Курьер будет у вас примерно через 5 минут.", "🚗 The courier will arrive in approximately 5 minutes.")


@delivery_lifecycle_guard
def delivery_show_candidate(order_id: int) -> None:
    row = delivery_read(order_id)
    if not row or row["order_status"] != "omw" or row["state"] != "confirm_destination":
        return
    conn = get_db_connection()
    try:
        existing = conn.execute(
            "SELECT 1 FROM delivery_tracking_prompts WHERE order_id = ? AND purpose = 'candidate' "
            "AND destination_revision = ?", (order_id, row["destination_revision"]),
        ).fetchone()
    finally:
        conn.close()
    if existing:
        return
    if row["destination_source"] == "places_candidate":
        url = "https://www.google.com/maps/search/?" + urlencode({
            "api": 1, "query": delivery_search_query(row["destination_address"])[:100],
            "query_place_id": row["destination_place_id"],
        })
        explanation = "Google Maps нашёл вариант по названию. Откройте место и проверьте, что это адрес клиента."
    else:
        url = google_maps_url(f"{row['destination_lat']},{row['destination_lon']}")
        explanation = "Google Maps вернул конец автомобильного маршрута. Проверьте, что это место встречи с клиентом."
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    keyboard.add(types.InlineKeyboardButton("📍 Посмотреть в Google Maps", url=url))
    revision = row["destination_revision"]
    keyboard.add(types.InlineKeyboardButton("✅ Верная точка", callback_data=f"delivery_confirm|{order_id}|{revision}"))
    keyboard.add(types.InlineKeyboardButton("✏️ Уточнить адрес", callback_data=f"delivery_edit|{order_id}|{revision}"))
    keyboard.add(types.InlineKeyboardButton("📌 Выбрать точку вручную", callback_data=f"delivery_pin|{order_id}|{revision}"))
    try:
        message = bot.send_message(
            GROUP_CHAT_ID,
            f"📍 <b>Проверьте место · заказ №{order_id}</b>\n\n"
            f"Запрос: {html.escape(str(row['destination_address'] or '')[:512])}\n\n"
            f"{explanation}\n\nДо подтверждения уведомления клиенту не отправляются.",
            reply_markup=keyboard,
        )
        delivery_save_prompt(order_id, message.message_id, "candidate", getattr(message, 'date', None), revision)
    except Exception as exc:
        print(f"Delivery candidate {order_id}: {type(exc).__name__}", flush=True)


@bot.callback_query_handler(func=lambda call: bool(call.data) and call.data.startswith(
    ("delivery_confirm|", "delivery_pin|", "delivery_edit|")))
@delivery_lifecycle_guard
def handle_delivery_destination_callback(call):
    if call.message.chat.id != GROUP_CHAT_ID or not is_delivery_operator(call.from_user.id):
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    try:
        parts = call.data.split("|")
        if len(parts) not in (2, 3):
            raise ValueError()
        action, order_id = parts[0], int(parts[1])
        revision = int(parts[2]) if len(parts) == 3 else 0  # v48 buttons remain usable.
    except (AttributeError, TypeError, ValueError):
        return bot.answer_callback_query(call.id, "Некорректный заказ", show_alert=True)
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT d.* FROM delivery_tracking d JOIN orders o ON o.order_id = d.order_id "
            "JOIN delivery_tracking_prompts p ON p.order_id = d.order_id "
            "WHERE d.order_id = ? AND o.order_status = 'omw' AND d.state = 'confirm_destination' "
            "AND d.destination_revision = ? AND p.destination_revision = d.destination_revision "
            "AND p.chat_id = ? AND p.message_id = ? AND p.purpose = 'candidate' "
            "AND d.initial_notified = 0 AND d.five_min_notified = 0 AND d.arrival_notified = 0",
            (order_id, revision, GROUP_CHAT_ID, call.message.message_id),
        ).fetchone()
        if not row or row['destination_source'] not in ('google_candidate', 'places_candidate'):
            conn.rollback()
            return bot.answer_callback_query(call.id, "Этот вариант уже подтверждён, изменён или заказ завершён.", show_alert=True)
        now = time.time()
        if action in ('delivery_pin', 'delivery_edit'):
            conn.execute(
                "UPDATE delivery_tracking SET state = 'await_destination', destination_confirmed = 0, "
                "destination_revision = destination_revision + 1, places_search_attempted = 0, "
                "destination_source = 'address', destination_place_id = NULL, destination_lat = NULL, destination_lon = NULL, "
                "eta_seconds = NULL, eta_at = NULL, eta_location_revision = NULL, last_admin_notice = NULL, "
                "lease_token = NULL, lease_until = 0, updated_at = ? WHERE order_id = ?", (now, order_id),
            )
        else:
            places = row['destination_source'] == 'places_candidate'
            conn.execute(
                "UPDATE delivery_tracking SET destination_confirmed = ?, destination_source = ?, "
                "state = CASE WHEN courier_lat IS NULL THEN 'await_location' ELSE 'tracking' END, "
                "next_route_at = MAX(?, last_route_at + ?), last_admin_notice = NULL, updated_at = ? WHERE order_id = ?",
                (0 if places else 1, 'confirmed_places' if places else 'confirmed_google', now,
                 5 if places else 60, now, order_id),
            )
        delivery_clear_destination_prompts(conn, order_id)
        conn.commit()
    finally:
        conn.close()
    if action in ('delivery_pin', 'delivery_edit'):
        bot.answer_callback_query(call.id, "Ответьте на новый запрос бота")
        delivery_request_destination(order_id, force=True)
    else:
        bot.answer_callback_query(call.id, "Место подтверждено.")
        delivery_request_missing_courier(order_id)
        delivery_check_notifications(order_id)


class DeliveryRoutesError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def delivery_compute_google_route(row: dict) -> dict:
    if not GOOGLE_MAPS_API_KEY:
        raise DeliveryRoutesError("missing_key")
    origin = {"location": {"latLng": {"latitude": row["courier_lat"], "longitude": row["courier_lon"]}}}
    if row["destination_source"] == "confirmed_places" and row.get("destination_place_id"):
        destination = {"placeId": row["destination_place_id"]}
    elif row["destination_confirmed"]:
        destination = {"location": {"latLng": {"latitude": row["destination_lat"], "longitude": row["destination_lon"]}}}
    else:
        destination = {"address": delivery_search_query(row["destination_address"], with_context=False)}
    try:
        response = requests.post(
            "https://routes.googleapis.com/directions/v2:computeRoutes",
            headers={
                "X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
                "X-Goog-FieldMask": "routes.duration,routes.distanceMeters,routes.legs.endLocation,geocodingResults.destination",
                "Content-Type": "application/json",
            },
            json={"origin": origin, "destination": destination, "travelMode": "DRIVE", "routingPreference": "TRAFFIC_AWARE", "computeAlternativeRoutes": False,
                  **({"regionCode": GOOGLE_MAPS_REGION_CODE} if re.fullmatch(r"[a-z]{2}", GOOGLE_MAPS_REGION_CODE) else {})},
            timeout=(5, 15),
            allow_redirects=False,
        )
    except requests.exceptions.RequestException:
        raise DeliveryRoutesError("network") from None
    if response.status_code != 200:
        code = "quota" if response.status_code == 429 else "authorization" if response.status_code in (401, 403) else "invalid_request" if response.status_code == 400 else "google_error"
        raise DeliveryRoutesError(code)
    try:
        body = response.json()
        route = body["routes"][0]
        duration = str(route.get("duration", ""))
        if not re.fullmatch(r"\d+(?:\.\d{1,9})?s", duration):
            raise ValueError("invalid duration")
        eta = float(duration[:-1])
        if not math.isfinite(eta) or not 0 <= eta <= 7 * 24 * 3600:
            raise ValueError("invalid eta")
        result = {"eta": eta}
        if not row["destination_confirmed"]:
            geocoded = body.get("geocodingResults", {}).get("destination", {})
            exact_types = {"street_address", "premise", "subpremise", "establishment", "point_of_interest"}
            if row["destination_source"] != "confirmed_places" and (geocoded.get("geocoderStatus", {}).get("code", 0) != 0 or geocoded.get("partialMatch") or not exact_types.intersection(geocoded.get("type", [])) or not geocoded.get("placeId")):
                raise DeliveryRoutesError("address_ambiguous")
            endpoint = route["legs"][-1]["endLocation"]["latLng"]
            coords = delivery_coordinates(endpoint.get("latitude", 0), endpoint.get("longitude", 0))
            if coords is None or not endpoint:
                raise DeliveryRoutesError("address_ambiguous")
            if not delivery_in_zone(coords):
                raise DeliveryRoutesError("outside_zone")
            result.update({"coordinates": coords, "place_id": row["destination_place_id"] if row["destination_source"] == "confirmed_places" else geocoded["placeId"]})
        return result
    except DeliveryRoutesError:
        raise
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise DeliveryRoutesError("no_route") from None


def delivery_api_claim_current(row: dict) -> bool:
    conn = get_db_connection()
    try:
        return conn.execute(
            "SELECT 1 FROM delivery_tracking d JOIN orders o ON o.order_id = d.order_id "
            "JOIN delivery_api_gate g ON g.gate_id = 1 WHERE d.order_id = ? AND o.order_status = 'omw' "
            "AND d.state = 'tracking' AND d.lease_token = ? AND g.lease_token = d.lease_token "
            "AND d.lease_until > ? AND g.lease_until > ? AND d.destination_revision = ? "
            "AND d.five_min_notified = 0 AND d.arrival_notified = 0",
            (row['order_id'], row['lease_token'], time.time() + 20, time.time() + 20,
             row['destination_revision']),
        ).fetchone() is not None
    finally:
        conn.close()


def delivery_search_place(row: dict) -> dict:
    # Claim BEFORE the external call. A crash/timeout requires an explicit retry,
    # not another billable search on every location edit or Railway restart.
    if not delivery_api_claim_current(row):
        raise DeliveryRoutesError('superseded')
    conn = get_db_connection()
    try:
        changed = conn.execute(
            "UPDATE delivery_tracking SET places_search_attempted = 1 WHERE order_id = ? AND lease_token = ? "
            "AND destination_revision = ? AND places_search_attempted = 0 AND state = 'tracking' "
            "AND destination_confirmed = 0 AND five_min_notified = 0 AND arrival_notified = 0 "
            "AND EXISTS (SELECT 1 FROM orders WHERE order_id = ? AND order_status = 'omw')",
            (row['order_id'], row['lease_token'], row['destination_revision'], row['order_id']),
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    if not changed:
        raise DeliveryRoutesError('superseded')
    place = delivery_lookup_place(row['destination_address'])
    delivery_place_point(place)
    return {'places_candidate': True, 'place_id': place['id']}


_ADDRESS_NUMBER = r"\d{1,5}(?:\s*[/\-]\s*(?:[a-z]|\d{1,5}[a-z]?)|[a-z])?(?!\w)"
_ADDRESS_HOUSE = re.compile(
    r"(?<!\w)(?:no\.?|numara|numarasi|дом|д\.?|house|№|#)\s*:?\s*(" + _ADDRESS_NUMBER + ")", re.I)
_ADDRESS_UNIT = re.compile(
    r"(?<!\w)(?:da[iıİ]re(?:s[iıİ])?|d(?=[\s:.])|kat|кв(?:артира)?|этаж|подъезд|"
    r"floor|flat|unit|apartment\s*(?=[#:])|room)\s*\.?\s*(?:no\.?)?\s*[:#№]?\s*"
    r"-?\d{1,5}[a-zа-я]?(?!\w)", re.I)
_ADDRESS_STREET = {"sk", "sok", "sokak", "sokagi", "cd", "cad", "cadde", "caddesi",
              "blv", "bulvari", "bulvar", "street", "avenue", "road", "ул", "улица"}
_ADDRESS_BUILDING = {"apt", "apartmani", "apartman", "sitesi", "site", "residence",
                "rezidans", "residences", "жк", "резиденс", "апартаменты", "apartments"}
_ADDRESS_AREA = {"mh", "mah", "mahalle", "mahallesi", "merkez", "район", "district"}
_ADDRESS_CONTEXT = {"tr", "turkiye", "turkey", "турция", "alanya", "antalya"}
_ADDRESS_TOWNS = {"tosmur", "oba", "mahmutlar", "kestel", "cikcilli", "kargicak",
             "konakli", "incekum", "avsallar", "okurcalar", "payallar", "turkler",
             "saray", "gullerpinari", "demirtas", "gazipasa", "sugozu", "ciplakli",
             "cumhuriyet", "kadipasa", "hacet"}
_ADDRESS_ALIASES = {"аланья": "alanya", "алания": "alanya", "анталья": "antalya",
               "анталия": "antalya", "тосмур": "tosmur", "оба": "oba",
               "махмутлар": "mahmutlar", "кестель": "kestel", "каргыджак": "kargicak",
               "газипаша": "gazipasa", "конаклы": "konakli", "авсаллар": "avsallar",
               "отель": "hotel", "otel": "hotel", "oteli": "hotel", "аптека": "eczane",
               "eczanesi": "eczane", "pharmacy": "eczane", "dimcayi": "dimcay"}
_ADDRESS_RESIDENTIAL = {"street_address", "premise", "subpremise", "apartment_building",
                   "apartment_complex", "housing_complex", "condominium_complex",
                   "residential_building", "apartment"}
_ADDRESS_GENERIC = {"establishment", "point_of_interest", "geocode"}
_ADDRESS_BROAD = {"locality", "sublocality", "country", "political", "neighborhood", "route",
             "intersection", "postal_code", "plus_code", "town_square", "postal_town"}
_ADDRESS_KIND = {"hotel", "hotels", "resort", "spa", "apart", "mall", "avm", "тц",
            "market", "shopping", "center", "centre", "eczane", "restaurant", "cafe"}


def _address_fold(value):
    if not isinstance(value, str):
        return ""
    value = value.replace("№", " no ").replace("–", "-").replace("—", "-")
    norm = unicodedata.normalize("NFKD", value.casefold().replace("ı", "i"))
    return "".join(c for c in norm if not unicodedata.combining(c))


def _address_words(value):
    return [_ADDRESS_ALIASES.get(w, w) for w in re.findall(r"[^\W_]+", _address_fold(value))]


def _address_spacing(text):
    # Turkish street abbreviations can run into numbers or names. The order keeps the original.
    text = re.sub(r"\b(\d{1,5})\.(?=(?:sk|sok|sokak|cd|cad|cadde|caddesi)\b)", r"\1. ", text, flags=re.I)
    text = re.sub(r"(?i:\b(mh|mah|apt|sk|sok|cd|cad|blv))\.(?=[A-ZİÇŞĞÖÜ][^\W\d_])", r"\1. ", text)
    return re.sub(r"(?<=\s)/(?=(?:alanya|antalya|gazipa[şs]a|türkiye|turkiye|turkey)\b)", "/ ", text, flags=re.I)


def _address_clean(value):
    # Never change the original value kept by the Telegram handler.
    text = _ADDRESS_UNIT.sub(" ", _address_spacing(value).replace("📍", " ").replace("📌", " "))
    text = re.sub(r"(?i)(?<!\w)apt\b\.?", "Apartmanı", text)
    text = re.sub(r"(?i)(?<!\w)(?:mh|mah)\b\.?", "Mahallesi", text)
    text = _ADDRESS_HOUSE.sub(lambda m: "No:" + m[1].strip(), text)
    text = re.sub(r"\s*/\s*(?=[^\W\d_]{2,})|\s*[,;]+\s*", ", ", text)
    return re.sub(r"\s+", " ", text).strip(", ")


def _address_search_text(query):
    # Label the three groups separately when they are unambiguous. Retain
    # all district words; do not invent a route, a house number or a city.
    cleaned = _address_clean(query)
    m = re.fullmatch(
        r"(?P<area>.+?\bMahallesi)[, ]+(?P<building>[^,]+? Apartmanı No:" + _ADDRESS_NUMBER +
        r")(?:[, ]+(?P<rest>.+))?", cleaned, re.I)
    if not m:
        return cleaned
    return ", ".join(x for x in (m["building"], m["area"], m["rest"]) if x)


def _address_parts(place, *names):
    """Both forms of components, selected by type, never by position."""
    values = []
    for component in place.get("addressComponents") or []:
        if not isinstance(component, dict) or not isinstance(component.get("types"), list):
            continue
        if any(name in component["types"] for name in names):
            for key in ("longText", "shortText"):
                s = component.get(key)
                if isinstance(s, str) and s.strip():
                    values.append(s)
    return values


def _address_houseno(value):
    # 7/A and 7A are equivalent; 7/5 is NOT silently interpreted as house 7.
    s = re.sub(r"\s+", "", _address_fold(value))
    return re.sub(r"(?<=\d)/(?=[a-z]$)", "", s)


def _address_profile(query):
    text = _address_fold(_address_clean(query))
    # A house following 'Sk.' or 'Cd.' often has no 'No:' label.
    text = re.sub(r"(\b(?:sk|sok|sokak|cd|cad|caddesi|bulvari|street)\.?)"
                      r"\s*,?\s+(" + _ADDRESS_NUMBER + ")", r"\1 no:\2", text)
    numbers = {_address_houseno(m[1]) for m in _ADDRESS_HOUSE.finditer(text)}
    if len(numbers) > 1 or re.search(r"\bno\s*:(?!\s*\d)", text):
        return None
    words = _address_words(_ADDRESS_HOUSE.sub(" ", text))
    towns = set(words) & _ADDRESS_TOWNS
    # Gazipaşa in 'Eski Gazipaşa Cad.' names the road, not a delivery district.
    if any(a == "gazipasa" and b in _ADDRESS_STREET for a, b in zip(words, words[1:])):
        towns.discard("gazipasa")
    street = bool(set(words) & _ADDRESS_STREET)
    building = bool(set(words) & _ADDRESS_BUILDING)
    ignore = _ADDRESS_CONTEXT | towns | _ADDRESS_AREA | _ADDRESS_STREET | _ADDRESS_BUILDING
    terms = [w for w in words if w not in ignore]
    # A second locality phrase before 'Mah.' is context, never the building name.
    if building and not street:
        boundary = max((i for i, w in enumerate(words) if w in _ADDRESS_AREA), default=-1)
        suffix = [w for w in words[boundary+1:] if w not in ignore]
        if boundary >= 0 and suffix and any(w in _ADDRESS_BUILDING for w in words[boundary+1:]):
            terms = suffix
    if not terms or not (set(terms) - _ADDRESS_KIND) or (not street and all(s.isdigit() for s in terms)):
        return None
    if street and not building and not numbers:
        return None
    return (next(iter(numbers), ""), towns, terms, street, building)


def _address_tokens_match(needed, values):
    for value in values:
        words = _address_words(value)
        # Whole tokens, not substrings: 7 != 17, Dost != Dostlar.
        if all(words.count(w) >= needed.count(w) for w in set(needed)):
            return True
    return False


def _address_match(profile, place):
    if not profile or not isinstance(place, dict):
        return False
    if not isinstance(place.get("id"), str) or not place["id"].strip() or len(place["id"]) > 512:
        return False
    kinds = place.get("types", [])
    if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
        return False
    primary = place.get("primaryType") or ""
    if not isinstance(primary, str) or not isinstance(place.get("addressComponents", []), list):
        return False
    kinds = set(kinds) | {primary}
    kinds.discard("")
    if not kinds or kinds & _ADDRESS_BROAD or any(
        t.startswith(("administrative_area_level_", "sublocality_level_")) for t in kinds
    ):
        return False
    country = _address_parts(place, "country")
    if country and not any(_address_fold(c) in {"tr", "turkiye", "turkey", "турция"} for c in country):
        return False

    num, districts, terms, street, building = profile
    formatted = place.get("formattedAddress") or ""
    title = place.get("displayName") or {}
    if not isinstance(title, dict) or not isinstance(formatted, str) or not formatted.strip():
        return False
    district_names = _address_parts(place, "neighborhood", "sublocality_level_1",
                                "sublocality", "sublocality_level_2")
    local = " ".join(district_names + _address_parts(place, "locality", "administrative_area_level_2"))
    if districts and not districts.issubset(_address_words(local if district_names else local + " " + formatted)):
        return False
    if num:
        numbers = {_address_houseno(x) for x in _address_parts(place, "street_number")}
        numbers.update(_address_houseno(m[1]) for m in _ADDRESS_HOUSE.finditer(_address_fold(formatted)))
        if numbers != {num}:
            return False

    names = [title.get("text", "")] + _address_parts(place, "premise")
    routes = _address_parts(place, "route")
    if street:
        if not routes:
            return False
        if building:
            # Require both the named building and the route when both were supplied.
            rwords = set(w for r in routes for w in _address_words(r)) - _ADDRESS_STREET
            if not rwords or not rwords.issubset(terms):
                return False
            terms = [w for w in terms if w not in rwords]
        elif not _address_tokens_match(terms, routes):
            return False
    if building or num:
        # An unrelated shop inside a building is not the requested entrance.
        if not kinds <= (_ADDRESS_RESIDENTIAL | _ADDRESS_GENERIC):
            return False
        if not kinds & _ADDRESS_RESIDENTIAL and not any(set(_address_words(n)) & _ADDRESS_BUILDING for n in names):
            return False
        if street and not building:
            return True
        if num and not building and _address_tokens_match(terms, routes):
            return True
    if building:
        # "Mavi Deniz 2" and "Mavi Deniz" may be different buildings.
        ignored = _ADDRESS_CONTEXT | districts | _ADDRESS_AREA | _ADDRESS_BUILDING
        return bool(terms) and any(
            [w for w in _address_words(_ADDRESS_HOUSE.sub(" ", _address_fold(n))) if w not in ignored] == terms
            for n in names)
    if not terms or not _address_tokens_match(terms, names):
        return False
    # Never accept a different numbered complex based only on a common name.
    digits = {t for t in terms if t.isdigit()}
    if digits and not any(digits == {w for w in _address_words(n) if w.isdigit()} and
                          _address_tokens_match(terms, [n]) for n in names):
        return False
    return True


def checkout_place_match(query, places):
    """Require one specific, in-area candidate. Do not accept a district or an unrelated shop."""
    profile = _address_profile(query)
    hits = {}
    outside = False
    for place in places:
        if not _address_match(profile, place):
            continue
        try:
            delivery_place_point(place)
        except DeliveryRoutesError as exc:
            outside |= exc.code == "outside_zone"
            continue
        hits.setdefault(place["id"], place)
    if not hits and outside:
        raise DeliveryRoutesError("outside_zone")
    if len(hits) != 1:
        raise DeliveryRoutesError("places_mismatch")
    return next(iter(hits.values()))


def delivery_lookup_place(address: str, *, checkout=False) -> dict:
    if not GOOGLE_MAPS_API_KEY:
        raise DeliveryRoutesError("missing_key")
    original = address
    fields = "places.id,places.location,places.addressComponents"
    if checkout:
        fields += ",places.displayName,places.formattedAddress,places.types,places.primaryType"
        address = _address_search_text(address)
        if not address:
            raise DeliveryRoutesError("places_not_found")
    try:
        response = requests.post(
            'https://places.googleapis.com/v1/places:searchText',
            headers={'X-Goog-Api-Key': GOOGLE_MAPS_API_KEY, 'X-Goog-FieldMask': fields,
                     'Content-Type': 'application/json'},
            json={'textQuery': delivery_search_query(address), 'pageSize': 5 if checkout else 1,
                  'languageCode': 'tr',
                  **({'regionCode': GOOGLE_MAPS_REGION_CODE.upper()} if re.fullmatch(r'[a-z]{2}', GOOGLE_MAPS_REGION_CODE) else {})},
            timeout=(3, 6) if checkout else (5, 15), allow_redirects=False,
        )
    except requests.exceptions.RequestException:
        raise DeliveryRoutesError('places_network') from None
    if response.status_code != 200:
        code = ('places_authorization' if response.status_code in (401, 403) else
                'places_quota' if response.status_code == 429 else
                'places_invalid_request' if response.status_code == 400 else 'places_unavailable')
        raise DeliveryRoutesError(code)
    try:
        body = response.json()
        if not isinstance(body, dict) or "error" in body:
            raise ValueError()
        places = body.get('places', [])
        if not isinstance(places, list):
            raise ValueError()
        if not places:
            raise DeliveryRoutesError('places_not_found')
        if checkout:
            return checkout_place_match(original, places)
        place_id = places[0].get('id')
        if not isinstance(place_id, str) or not place_id.strip() or len(place_id) > 512:
            raise ValueError()
        return places[0]
    except (ValueError, TypeError, KeyError, AttributeError):
        raise DeliveryRoutesError('places_unavailable') from None


def delivery_compute_route(row: dict) -> dict:
    if row.get("destination_source") == "manual_text":
        raise DeliveryRoutesError("address_ambiguous")
    if not delivery_api_claim_current(row):
        raise DeliveryRoutesError('superseded')
    if row['destination_confirmed'] and not delivery_in_zone((row['destination_lat'], row['destination_lon'])):
        raise DeliveryRoutesError('outside_zone')
    search_eligible = not row['destination_confirmed'] and row['destination_source'] != 'confirmed_places'
    if search_eligible and row['places_search_attempted']:
        raise DeliveryRoutesError('places_retry')
    if search_eligible and (not str(row['destination_address'] or '').strip() or len(row['destination_address']) > 512):
        raise DeliveryRoutesError('address_ambiguous')
    try:
        return delivery_compute_google_route(row)
    except DeliveryRoutesError as exc:
        if not search_eligible or exc.code not in ('address_ambiguous', 'no_route', 'invalid_request'):
            raise
    return delivery_search_place(row)


def delivery_claim_route() -> dict | None:
    """Persistent per-order interval plus one global paid-request lease."""
    now, token = time.time(), uuid.uuid4().hex
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        gate = conn.execute("SELECT * FROM delivery_api_gate WHERE gate_id = 1").fetchone()
        if gate["lease_until"] > now or gate["next_allowed_at"] > now:
            conn.rollback()
            return None
        rows = conn.execute(
            "SELECT d.* FROM delivery_tracking d JOIN orders o ON o.order_id = d.order_id "
            "WHERE o.order_status = 'omw' AND d.state = 'tracking' AND d.five_min_notified = 0 "
            "AND d.arrival_notified = 0 AND d.next_route_at <= ? AND d.lease_until <= ? "
            "AND d.location_at BETWEEN ? AND ? "
            "AND (d.live_until IS NULL OR d.live_until > ?) "
            "AND (d.courier_accuracy IS NULL OR d.courier_accuracy BETWEEN 0 AND ?) "
            "AND (d.eta_location_revision IS NULL OR d.eta_location_revision != d.location_revision) "
            "AND (d.destination_confirmed = 1 OR LENGTH(TRIM(COALESCE(d.destination_address, ''))) > 0) "
            "ORDER BY d.next_route_at, d.order_id LIMIT 1",
            (now, now, now - DELIVERY_LOCATION_MAX_AGE, now + 30, now, DELIVERY_MAX_ACCURACY),
        ).fetchall()
        for item in rows:
            row = dict(item)
            if not delivery_location_fresh(row, now):
                continue
            if not row["destination_confirmed"] and not str(row.get("destination_address") or "").strip():
                continue
            # Never bill repeatedly for the same ordinary/static location.
            if row["eta_location_revision"] is not None and row["eta_location_revision"] == row["location_revision"]:
                continue
            interval = 60 if row["eta_seconds"] is None or row["eta_seconds"] <= 600 else 180
            conn.execute(
                "UPDATE delivery_tracking SET lease_token = ?, lease_until = ?, last_route_at = ?, next_route_at = ? WHERE order_id = ?",
                (token, now + DELIVERY_ROUTE_LEASE_SECONDS, now, now + interval, row["order_id"]),
            )
            conn.execute(
                "UPDATE delivery_api_gate SET lease_token = ?, lease_until = ?, next_allowed_at = ? WHERE gate_id = 1",
                (token, now + DELIVERY_ROUTE_LEASE_SECONDS, now + 5),
            )
            conn.commit()
            row.update({"lease_token": token, "route_started_at": now})
            return row
        conn.rollback()
        return None
    finally:
        conn.close()


def delivery_finish_route(claim: dict, result: dict | None, error: str | None) -> None:
    now, order_id, token = time.time(), claim["order_id"], claim["lease_token"]
    conn = get_db_connection()
    actionable = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT error_count FROM delivery_tracking WHERE order_id = ? AND lease_token = ? "
            "AND destination_revision = ? AND lease_until > ? "
            "AND state = 'tracking' AND five_min_notified = 0 AND arrival_notified = 0 "
            "AND EXISTS (SELECT 1 FROM orders WHERE order_id = ? AND order_status = 'omw')",
            (order_id, token, claim['destination_revision'], now, order_id),
        ).fetchone()
        if current and error != 'superseded':
            actionable = True
            if result is not None and result.get('places_candidate'):
                conn.execute(
                    "UPDATE delivery_tracking SET state = 'confirm_destination', destination_source = 'places_candidate', "
                    "destination_place_id = ?, destination_lat = NULL, destination_lon = NULL, destination_confirmed = 0, "
                    "eta_seconds = NULL, eta_at = NULL, eta_location_revision = NULL, "
                    "lease_token = NULL, lease_until = 0, error_count = 0, last_admin_notice = NULL, updated_at = ? "
                    "WHERE order_id = ?", (result['place_id'], now, order_id),
                )
            elif result is not None:
                eta = result["eta"]
                interval = 180 if eta > 600 else 60
                conn.execute(
                    "UPDATE delivery_tracking SET eta_seconds = ?, eta_location_revision = ?, "
                    "eta_origin_lat = ?, eta_origin_lon = ?, eta_at = ?, next_route_at = ?, "
                    "lease_token = NULL, lease_until = 0, error_count = 0, last_admin_notice = NULL WHERE order_id = ?",
                    (eta, claim["location_revision"], claim["courier_lat"], claim["courier_lon"], now, now + interval, order_id),
                )
                if not claim["destination_confirmed"]:
                    places = claim['destination_source'] == 'confirmed_places'
                    conn.execute(
                        "UPDATE delivery_tracking SET state = ?, destination_source = ?, destination_confirmed = ?, "
                        "destination_lat = ?, destination_lon = ?, destination_place_id = ? WHERE order_id = ?",
                        ('tracking' if places else 'confirm_destination', 'confirmed_places' if places else 'google_candidate',
                         int(places), *result['coordinates'], result['place_id'], order_id),
                    )
            else:
                errors = int(current[0]) + 1
                backoff = min(1800, 60 * (2 ** min(errors, 5)))
                needs_pin = error == 'outside_zone' or (not claim['destination_confirmed'] and (
                    error in ('address_ambiguous', 'no_route', 'invalid_request') or str(error).startswith('places_')))
                conn.execute(
                    "UPDATE delivery_tracking SET lease_token = NULL, lease_until = 0, error_count = ?, next_route_at = ?, "
                    "state = CASE WHEN ? THEN 'await_destination' ELSE state END WHERE order_id = ?",
                    (errors, now + backoff, needs_pin, order_id),
                )
        conn.execute(
            "UPDATE delivery_api_gate SET lease_token = NULL, lease_until = 0, "
            "next_allowed_at = MAX(next_allowed_at, ?) WHERE gate_id = 1 AND lease_token = ?",
            (now + (60 if error in ('quota', 'authorization', 'missing_key', 'places_quota', 'places_authorization') else 5), token),
        )
        conn.commit()
    finally:
        conn.close()
    if not actionable:
        return
    if result is not None:
        delivery_show_candidate(order_id)
        delivery_check_notifications(order_id)
    else:
        errors_text = {
            'missing_key': 'В Railway не задан GOOGLE_MAPS_API_KEY.',
            'authorization': 'Google отклонил ключ. Проверьте Routes API, ограничения ключа и Billing.',
            'quota': 'Достигнут лимит Google Routes. Запросы временно замедлены.',
            'network': 'Google Routes временно недоступен. Повтор будет с задержкой.',
            'outside_zone': 'Точка вне зоны доставки. Уточните место встречи у клиента.',
            'address_ambiguous': 'Точный адрес не подтверждён. Уточните его текстом или отправьте точку клиента.',
            'no_route': 'Google не нашёл маршрут. Клиенту уведомления не отправлены.',
            'invalid_request': 'Google отклонил расчёт маршрута. Проверьте адрес и настройки запроса.',
            'google_error': 'Ошибка Google Routes. Повтор будет с задержкой.',
            'places_authorization': 'Поиск мест недоступен. Включите Places API (New) и разрешите его для ключа. '
                                    'Затем нажмите «Повторить поиск» под сохранённым адресом.',
            'places_quota': 'Лимит поиска мест. Нажмите «Повторить поиск» позже или отправьте точку клиента.',
            'places_network': 'Не удалось получить ответ поиска мест. Нажмите «Повторить поиск».',
            'places_not_found': 'Место по этому названию не найдено. Уточните название и город или отправьте точку клиента.',
            'places_invalid_request': 'Google отклонил поиск места. Уточните адрес или отправьте точку клиента.',
            'places_unavailable': 'Поиск мест временно недоступен. Нажмите «Повторить поиск».',
            'places_retry': 'Предыдущая попытка поиска не завершилась подтверждением. Нажмите «Повторить поиск».',
        }
        delivery_admin_notice(order_id, str(error), errors_text.get(error, 'Не удалось рассчитать маршрут.'))
        row = delivery_read(order_id)
        if row and row['state'] == 'await_destination':
            delivery_request_destination(order_id)


def delivery_tracking_tick() -> None:
    if not _delivery_worker_lock.acquire(blocking=False):
        return
    try:
        conn = get_db_connection()
        try:
            rows = conn.execute(
                "SELECT d.order_id, d.state FROM delivery_tracking d JOIN orders o ON o.order_id = d.order_id "
                "WHERE o.order_status = 'omw' AND d.state NOT IN ('stopped', 'arrived')",
            ).fetchall()
        finally:
            conn.close()
        for order_id, state in rows:
            delivery_check_notifications(order_id)
            if state == "confirm_destination":
                delivery_show_candidate(order_id)
            elif state == "await_destination":
                delivery_request_destination(order_id)
        claim = delivery_claim_route()
        if claim:
            try:
                result = delivery_compute_route(claim)
            except DeliveryRoutesError as exc:
                delivery_finish_route(claim, None, exc.code)
            else:
                delivery_finish_route(claim, result, None)
    except Exception as exc:
        print(f"Delivery worker: {type(exc).__name__}", flush=True)
    finally:
        _delivery_worker_lock.release()


def delivery_recover_notifications() -> None:
    """A crashed send is uncertain, never automatically replayed on restart."""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT order_id FROM delivery_tracking WHERE "
            "initial_notification_status = 'claimed' OR five_min_notification_status = 'claimed' "
            "OR arrival_notification_status = 'claimed'",
        ).fetchall()
        for (order_id,) in rows:
            for column in ("initial_notification_status", "five_min_notification_status", "arrival_notification_status"):
                conn.execute(f"UPDATE delivery_tracking SET {column} = 'uncertain' WHERE order_id = ? AND {column} = 'claimed'", (order_id,))
        conn.commit()
    finally:
        conn.close()
    for (order_id,) in rows:
        delivery_admin_notice(
            order_id, "notification_restart",
            "После перезапуска найдено уведомление с неизвестным результатом отправки. "
            "Повтор отключён, чтобы клиент не получил дубль.",
        )



def payment_order_target(order_id: int, *, group_message_id: int | None = None, delivered=False):
    """Group actions must match both the original card and its current delivery state."""
    connection = get_db_connection()
    try:
        row = connection.execute(
            "SELECT o.chat_id, o.total, o.items_json, o.delivery_currency, o.delivery_address, o.delivery_place_id, "
            "o.delivery_address_issue, o.order_status, o.delivered_at, COALESCE(o.order_group_message_id, c.message_id) "
            "FROM orders o LEFT JOIN delivery_admin_cards c ON c.order_id = o.order_id AND c.chat_id = ? "
            "WHERE o.order_id = ?", (GROUP_CHAT_ID, order_id),
        ).fetchone()
    finally:
        connection.close()
    if not row:
        return None
    if group_message_id is not None:
        status, delivered_at, card_id = row[7:]
        if card_id is not None and card_id != group_message_id:
            return None
        if delivered:
            if status != "delivered" or not delivered_at or card_id is None:
                return None
        elif status not in ("active", "omw") or delivered_at is not None:
            return None
    return row[:7]


def google_maps_url(address: str | None) -> str | None:
    """Создаёт ссылку Google Maps для координат или обычного текстового адреса."""
    value = str(address or "").strip()
    if not value:
        return None

    existing_link = re.search(
        r"https?://(?:www\.)?(?:maps\.google\.com|google\.com/maps|maps\.app\.goo\.gl)/?[^\s<]*",
        value,
        flags=re.IGNORECASE,
    )
    if existing_link:
        return existing_link.group(0)

    return "https://www.google.com/maps/search/?" + urlencode({
        "api": "1",
        "query": value,
    })


def admin_order_keyboard(
    order_id: int,
    customer_chat_id: int,
    sent_method: str | None = None,
) -> types.InlineKeyboardMarkup:
    """Все действия над заказом в одном сообщении админ-группы."""
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(
        types.InlineKeyboardButton(
            text="❌ Cancel Order",
            callback_data=f"cancel_order|{order_id}|{customer_chat_id}",
        ),
        types.InlineKeyboardButton(
            text="✅ Delivered",
            callback_data=f"order_delivered|{order_id}|{customer_chat_id}",
        ),
        types.InlineKeyboardButton(
            text="🚗 OMW",
            callback_data=f"courier_on_way|{order_id}|{customer_chat_id}",
        ),
    )
    if sent_method in PAYMENT_METHODS:
        label = PAYMENT_METHODS[sent_method][0]
        text = f"✅ Реквизиты отправлены: {label} · отправить другие"
    else:
        text = "💳 Выслать реквизиты"
    order_row = payment_order_target(order_id)
    maps_url = None
    if order_row and not order_row[6]:
        maps_url = (checkout_place_url(order_row[4], order_row[5]) if order_row[5]
                    else google_maps_url(order_row[4]))
    if maps_url:
        kb.add(types.InlineKeyboardButton(
            text="📍 Открыть в Google Maps",
            url=maps_url,
        ))
    kb.add(types.InlineKeyboardButton(
        text=text,
        callback_data=f"payment_menu|{order_id}",
    ))
    kb.row(*point_buttons("order", order_id))
    return kb


def point_buttons(scope, target_id):
    return (types.InlineKeyboardButton("➕ Начислить баллы", callback_data=f"bal:{scope}:{target_id}:add"),
            types.InlineKeyboardButton("➖ Снять баллы", callback_data=f"bal:{scope}:{target_id}:sub"))


def update_order_point_buttons(markup, order_id):
    buttons = point_buttons("order", order_id)
    actions = {f"credit_points|{order_id}", *(b.callback_data for b in buttons)}
    rows = [[b for b in row if b.callback_data not in actions] for row in markup.keyboard]
    markup.keyboard = [row for row in rows if row]
    markup.row(*buttons)


def payment_menu_button(order_id: int, source: str):
    return types.InlineKeyboardButton(
        text="💳 Выслать реквизиты", callback_data=f"payment_menu|{order_id}|{source}",
    )


def delivered_order_keyboard(order_id: int) -> types.InlineKeyboardMarkup:
    """Доступны реквизиты и баллы, повторное завершение заказа исключено."""
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(payment_menu_button(order_id, "done"))
    kb.row(*point_buttons("order", order_id))
    return kb


def customer_order_keyboard(
    chat_id: int,
    order_id: int,
    *,
    confirm_cancel: bool = False,
) -> types.InlineKeyboardMarkup:
    """Отмена доступна ограниченное время; основное меню всегда остаётся."""
    kb = types.InlineKeyboardMarkup(row_width=2)
    if confirm_cancel:
        kb.row(
            types.InlineKeyboardButton(
                text=tr(chat_id, "✅ Да, отменить", "✅ Yes, cancel"),
                callback_data=f"customer_cancel_confirm|{order_id}",
            ),
            types.InlineKeyboardButton(
                text=tr(chat_id, "⬅️ Нет", "⬅️ No"),
                callback_data=f"customer_cancel_back|{order_id}",
            ),
        )
    else:
        kb.add(types.InlineKeyboardButton(
            text=tr(
                chat_id,
                f"❌ Отменить заказ ({CUSTOMER_CANCEL_WINDOW_MINUTES} мин.)",
                f"❌ Cancel order ({CUSTOMER_CANCEL_WINDOW_MINUTES} min)",
            ),
            callback_data=f"customer_cancel_request|{order_id}",
        ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    return kb


class ManualPointCreditError(Exception):
    """Операция с балансом не может быть выполнена."""


def point_account(db, scope, target_id, card_message_id=None):
    customer_id = target_id
    if scope == "order":
        link = db.execute("""SELECT o.chat_id, COALESCE(o.order_group_message_id, c.message_id) AS message_id
            FROM orders o LEFT JOIN delivery_admin_cards c ON c.order_id=o.order_id
            WHERE o.order_id=? AND COALESCE(o.order_status,'active') IN ('active','omw','delivered')""",
                          (target_id,)).fetchone()
        if not link:
            raise ManualPointCreditError("order_not_found")
    elif scope == "reservation":
        link = db.execute("""SELECT r.chat_id, g.message_id FROM preorder_reservations r
            JOIN preorder_group_cards g ON g.reservation_id=r.id AND g.group_id=?
            WHERE r.id=? AND r.status IN ('reserved','ready','collected')""", (GROUP_CHAT_ID, target_id)).fetchone()
        if not link:
            raise ManualPointCreditError("reservation_not_found")
    elif scope != "user":
        raise ManualPointCreditError("invalid_target")
    if scope != "user":
        if card_message_id is not None and link["message_id"] != card_message_id:
            raise ManualPointCreditError("invalid_target")
        customer_id = link["chat_id"]
    account = db.execute("""SELECT chat_id, username, first_name, last_name, COALESCE(points,0) AS points
        FROM users WHERE chat_id=?""", (customer_id,)).fetchone()
    if not account:
        raise ManualPointCreditError("user_not_found")
    return account


def apply_point_adjustment(db, scope, target_id, customer_id, delta, admin_id, source_chat_id, source_message_id,
                           card_message_id=None):
    """Called inside BEGIN IMMEDIATE, shared with the checkout balance transaction."""
    if not is_owner(admin_id):
        raise ManualPointCreditError("invalid_target")
    if type(delta) is not int or not 0 < abs(delta) <= 2**63 - 1:
        raise ManualPointCreditError("invalid_amount")
    if db.execute("SELECT 1 FROM manual_point_credits WHERE source_chat_id=? AND source_message_id=?",
                  (source_chat_id, source_message_id)).fetchone():
        raise ManualPointCreditError("already_processed")
    account = point_account(db, scope, target_id, card_message_id)
    if account["chat_id"] != customer_id:
        raise ManualPointCreditError("order_changed")
    balance = int(account["points"]) + delta
    if delta < 0 and balance < 0:
        raise ManualPointCreditError("insufficient")
    if balance > 2**63 - 1:
        raise ManualPointCreditError("overflow")
    db.execute("""INSERT INTO manual_point_credits
        (order_id,reservation_id,chat_id,admin_id,points,source_chat_id,source_message_id,created_at)
        VALUES (?,?,?,?,?,?,?,?)""", (target_id if scope == "order" else None,
                  target_id if scope == "reservation" else None, customer_id, admin_id, delta,
                  source_chat_id, source_message_id, utc_now_iso()))
    db.execute("UPDATE users SET points=? WHERE chat_id=?", (balance, customer_id))
    return customer_id, balance


def apply_manual_point_credit(order_id, expected_chat_id, amount, admin_id, source_chat_id, source_message_id):
    """Compatibility entry point for existing positive order credits."""
    if amount <= 0:
        raise ManualPointCreditError("invalid_amount")
    with preorder_db(write=True) as db:
        return apply_point_adjustment(db, "order", order_id, expected_chat_id, amount, admin_id,
                                      source_chat_id, source_message_id)


def payment_methods_keyboard(order_id: int, source: str = "") -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    suffix = f"|{source}" if source else ""
    buttons = [
        types.InlineKeyboardButton(
            text=method[0],
            callback_data=f"payment_send|{order_id}|{method_key}{suffix}",
        )
        for method_key, method in PAYMENT_METHODS.items()
    ]
    kb.add(*buttons)
    kb.add(types.InlineKeyboardButton(
        text="⬅️ Назад к управлению заказом",
        callback_data=f"payment_back|{order_id}{suffix}",
    ))
    kb.row(*point_buttons("order", order_id))
    return kb


def save_user_language(chat_id: int, lang_code: str) -> None:
    """Сохраняет язык в SQLite, чтобы Railway restart его не сбрасывал."""
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "UPDATE users SET language = ? WHERE chat_id = ?",
        (lang_code, chat_id),
    )
    if cursor_local.rowcount == 0:
        referral_code = generate_ref_code()
        while True:
            cursor_local.execute(
                "SELECT 1 FROM users WHERE referral_code = ?",
                (referral_code,),
            )
            if cursor_local.fetchone() is None:
                break
            referral_code = generate_ref_code()
        now = utc_now_iso()
        cursor_local.execute(
            """
            INSERT INTO users (
                chat_id, points, referral_code, language,
                registered_at, last_seen_at, is_active, status_updated_at
            )
            VALUES (?, 0, ?, ?, ?, ?, 1, ?)
            """,
            (chat_id, referral_code, lang_code, now, now, now),
        )
    conn_local.commit()
    cursor_local.close()
    conn_local.close()


def send_referral_info(chat_id: int, referral_code: str) -> None:
    """Отправляет реферальные данные на выбранном пользователем языке."""
    bot_username = bot.get_me().username
    invite_link = f"https://t.me/{bot_username}?start=ref={referral_code}"
    if user_data.get(chat_id, {}).get("lang") == "en":
        text = (
            f"🎁 <b>Get {REFERRAL_BONUS_POINTS} points when your invited friend "
            "places their first order!</b>\n\n"
            f"<b>Referral code:</b> <code>{referral_code}</code>\n"
            f"<b>Invitation link:</b>\n{invite_link}"
        )
    else:
        text = (
            f"🎁 <b>{REFERRAL_BONUS_POINTS} баллов, когда приглашённый друг "
            "оформит первый заказ!</b>\n\n"
            f"<b>Реферальный код:</b> <code>{referral_code}</code>\n"
            f"<b>Ссылка для приглашения:</b>\n{invite_link}"
        )
    bot.send_message(chat_id, text, parse_mode="HTML")


def is_permanent_delivery_error(exc: Exception) -> bool:
    """Отличает блокировку/удалённый чат от временной ошибки Telegram."""
    if getattr(exc, "error_code", None) == 403:
        return True
    description = str(exc).casefold()
    return any(
        marker in description
        for marker in (
            "bot was blocked by the user",
            "blocked by the user",
            "user is deactivated",
            "chat not found",
            "bot was kicked",
            "bot can't initiate conversation",
        )
    )


BROADCAST_RECIPIENTS = (
    "SELECT chat_id, language FROM users WHERE chat_id > 0 AND (is_active IS NULL OR is_active = 1)"
)


def broadcast_to_users(deliver, *, still_available=None):
    """Share recipient filtering, pacing and delivery status updates between broadcasts."""
    with closing(get_db_connection()) as db:
        recipients = db.execute(BROADCAST_RECIPIENTS).fetchall()
        sent = failed = 0
        updates = []

        def flush():
            if updates:
                with db:
                    db.executemany(
                        "UPDATE users SET is_active=?, inactive_reason=?, status_updated_at=? WHERE chat_id=?",
                        updates,
                    )
                updates.clear()

        for chat_id, language in recipients:
            if still_available and not still_available(db):
                break
            try:
                deliver(chat_id, language)
            except Exception as exc:
                failed += 1
                logging.warning("Broadcast delivery to %s failed: %s", chat_id, type(exc).__name__)
                if is_permanent_delivery_error(exc):
                    updates.append((0, "blocked_or_unavailable", utc_now_iso(), chat_id))
            else:
                sent += 1
                updates.append((1, None, utc_now_iso(), chat_id))
            if len(updates) >= 25:
                flush()
            time.sleep(0.05)
        flush()
        return sent, failed, len(recipients) - sent - failed


def broadcast_message_to_users(source_chat_id: int, source_message_id: int) -> tuple[int, int]:
    """Копирует подтверждённое сообщение из MESSAGE с исходным форматированием."""
    def deliver(chat_id, language):
        bot.copy_message(chat_id=chat_id, from_chat_id=source_chat_id, message_id=source_message_id, parse_mode="")

    sent, failed, _ = broadcast_to_users(deliver)
    return sent, failed


POINT_ERRORS = {
    "order_not_found": "Заказ закрыт или удалён.",
    "reservation_not_found": "Бронь закрыта или удалена.",
    "invalid_target": "Эта кнопка устарела. Откройте нужную карточку.",
    "order_changed": "Покупатель в карточке изменился. Откройте её заново.",
    "user_not_found": "Аккаунт покупателя не найден в базе бота.",
    "overflow": "Эта сумма превышает допустимый баланс.",
    "invalid_amount": "Введите целое количество баллов.",
}


def account_title(row):
    name = " ".join(v for v in (row["first_name"], row["last_name"]) if v)
    nick = (row["username"] or "").lstrip("@")
    return " · ".join(v for v in (("@" + nick) if nick else None, name, f"ID {row['chat_id']}") if v)


def admin_balance_card(chat_id, row, notice=None, call=None):
    kb = types.InlineKeyboardMarkup()
    kb.row(*point_buttons("user", row["chat_id"]))
    text = f"<b>{html.escape(account_title(row))}</b>\n🎁 Баланс: <b>{row['points']}</b> баллов"
    if notice:
        text += "\n\n" + html.escape(notice)
    render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)


def dismiss_private_point_prompt(chat_id):
    with preorder_db() as db:
        db.execute("DELETE FROM admin_point_prompts WHERE chat_id=? AND admin_id=?", (chat_id, chat_id))


def lookup_customer_points(chat_id, query=""):
    init_user(chat_id)
    dismiss_private_point_prompt(chat_id)
    user_data[chat_id]["edit_phase"] = "points_lookup"
    query = query.strip()
    if not query:
        kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
        kb.add("⬅️ Back")
        return bot.send_message(chat_id, "Введите Telegram-ник покупателя, например @username, или его Telegram ID.",
                                reply_markup=kb)
    nick = query.removeprefix("@")
    with preorder_db() as db:
        if query.isascii() and query.isdecimal() and len(query) <= 19 and int(query) <= 2**63 - 1:
            hits = db.execute("SELECT chat_id FROM users WHERE chat_id=?", (int(query),)).fetchall()
        elif re.fullmatch(r"[A-Za-z0-9_]{1,32}", nick):
            hits = db.execute("""SELECT chat_id FROM users WHERE LTRIM(TRIM(username),'@')=? COLLATE NOCASE
                ORDER BY chat_id LIMIT 11""", (nick,)).fetchall()
        else:
            return bot.send_message(chat_id, "Введите ник в формате @username или числовой Telegram ID.")
        matches = [point_account(db, "user", r["chat_id"]) for r in hits]
    if not matches:
        return bot.send_message(chat_id, "Покупатель не найден. Проверьте ник или введите Telegram ID.")
    if len(matches) == 1:
        return admin_balance_card(chat_id, matches[0])
    kb = types.InlineKeyboardMarkup()
    for row in matches[:10]:
        kb.row(types.InlineKeyboardButton(account_title(row), callback_data=f"bal:open:{row['chat_id']}"))
    return bot.send_message(chat_id, "Этот ник сохранён у нескольких покупателей. Выберите по имени и ID "
                            "или введите точный Telegram ID.", reply_markup=kb)


@bot.message_handler(commands=["balance"])
def cmd_customer_balance(message):
    if message.chat.type != "private" or not is_owner(message.from_user.id):
        return
    args = (message.text or "").split(maxsplit=1)
    clear_preorder_draft(message.chat.id)
    init_user(message.chat.id)
    for flag in ("wait_for_points", "wait_for_contact", "wait_for_address", "wait_for_comment", "wait_for_promo"):
        user_data[message.chat.id][flag] = False
    lookup_customer_points(message.chat.id, args[1] if len(args) == 2 else "")


def point_context(scope, target_id):
    if scope == "order":
        return f" · заказ №{target_id}"
    if scope == "reservation":
        return f" · бронь №{target_id}"
    return ""


def send_point_prompt(chat_id, admin_id, scope, target_id, card_id, direction, previous_id=None, error=None):
    with preorder_db() as db:
        account = point_account(db, scope, target_id, card_id)
    verb = "начислить" if direction == 1 else "снять"
    heading = html.escape(account_title(account)) + point_context(scope, target_id)
    text = (f"<b>{heading}</b>\n🎁 Баланс: <b>{account['points']}</b> баллов.\n\n"
            f'<a href="tg://user?id={admin_id}">Администратор</a>, сколько баллов {verb}?\n'
            "Ответьте целым числом. Для отмены введите 0.")
    if error:
        text = html.escape(error) + "\n\n" + text
    opts = dict(reply_to_message_id=card_id, reply_markup=types.ForceReply(selective=True, input_field_placeholder="Количество баллов"))
    if scope == "user":
        prompt = bot.send_message(chat_id, text, **opts)
    else:
        prompt = delivery_group_send(target_id if scope == "order" else None, text, "points_prompt", **opts)
    with preorder_db(write=True) as db:
        if previous_id is None:
            db.execute("""INSERT INTO admin_point_prompts
                (chat_id,admin_id,prompt_message_id,scope,target_id,customer_id,card_message_id,direction)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(chat_id,admin_id) DO UPDATE SET
                prompt_message_id=excluded.prompt_message_id,scope=excluded.scope,target_id=excluded.target_id,
                customer_id=excluded.customer_id,card_message_id=excluded.card_message_id,direction=excluded.direction
                WHERE excluded.prompt_message_id>admin_point_prompts.prompt_message_id""",
                       (chat_id, admin_id, prompt.message_id, scope, target_id, account["chat_id"], card_id, direction))
        else:
            db.execute("""UPDATE admin_point_prompts SET prompt_message_id=?
                WHERE chat_id=? AND admin_id=? AND prompt_message_id=?""", (prompt.message_id, chat_id, admin_id, previous_id))
    if scope == "user":
        user_data[chat_id]["edit_phase"] = "points_amount"


@bot.callback_query_handler(func=lambda c: bool(c.data and c.data.startswith(("bal:", "credit_points|"))))
@delivery_lifecycle_guard
def admin_point_callback(call):
    chat = getattr(getattr(call, "message", None), "chat", None)
    admin_id = call.from_user.id
    if not is_owner(admin_id) or chat is None:
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    try:
        if call.data.startswith("credit_points|"):
            scope, target, action = "order", call.data.split("|", 1)[1], "add"
        else:
            _, scope, target, *tail = call.data.split(":")
            action = tail[0] if len(tail) == 1 else None
        target_id = int(target)
        if not 0 < target_id <= 2**63 - 1:
            raise ValueError
        if scope in ("open", "user"):
            if chat.type != "private" or chat.id != admin_id:
                raise ManualPointCreditError("invalid_target")
            init_user(admin_id)
            if scope == "open":
                dismiss_private_point_prompt(admin_id)
                user_data[admin_id]["edit_phase"] = "points_lookup"
                with preorder_db() as db:
                    account = point_account(db, "user", target_id)
                bot.answer_callback_query(call.id)
                return admin_balance_card(chat.id, account, call=call)
        elif scope not in ("order", "reservation") or chat.type not in ("group", "supergroup") or chat.id != GROUP_CHAT_ID:
            raise ManualPointCreditError("invalid_target")
        if action not in ("add", "sub"):
            raise ValueError
        if scope == "order":
            if not delivery_remember_admin_card(target_id, call.message):
                raise ManualPointCreditError("invalid_target")
            if call.data.startswith("credit_points|") and call.message.reply_markup:
                markup = types.InlineKeyboardMarkup.de_json(call.message.reply_markup.to_json())
                update_order_point_buttons(markup, target_id)
                delivery_edit_order_markup(chat.id, call.message.message_id, markup)
        send_point_prompt(chat.id, admin_id, scope, target_id, call.message.message_id, 1 if action == "add" else -1)
    except (ValueError, IndexError, ManualPointCreditError) as exc:
        return bot.answer_callback_query(call.id, POINT_ERRORS.get(str(exc), "Эта кнопка устарела."), show_alert=True)
    bot.answer_callback_query(call.id)


def point_reply_matches(message, prompt):
    if not prompt or message.message_id <= prompt["prompt_message_id"]:
        return False
    reply = getattr(message, "reply_to_message", None)
    if reply is not None:
        return reply.message_id == prompt["prompt_message_id"]
    return message.chat.type == "private" and user_data.get(message.chat.id, {}).get("edit_phase") == "points_amount"


def is_admin_point_reply(message):
    if (not is_owner(message.from_user.id) or not (message.text or "").strip()
            or message.text.startswith("/") or message.chat.id not in (message.from_user.id, GROUP_CHAT_ID)):
        return False
    if message.chat.type != "private" and not message.reply_to_message:
        return False
    with preorder_db() as db:
        if db.execute("SELECT 1 FROM manual_point_credits WHERE source_chat_id=? AND source_message_id=?",
                      (message.chat.id, message.message_id)).fetchone():
            return True
        prompt = db.execute("SELECT * FROM admin_point_prompts WHERE chat_id=? AND admin_id=?",
                            (message.chat.id, message.from_user.id)).fetchone()
        return point_reply_matches(message, prompt)


@bot.message_handler(func=is_admin_point_reply, content_types=["text"])
@delivery_lifecycle_guard
def handle_admin_point_reply(message):
    chat_id, admin_id = message.chat.id, message.from_user.id
    raw = message.text.strip()
    error = None
    cancel = raw.casefold() in ("0", "отмена", "cancel", "❌ cancel", "⬅️ back")
    try:
        with preorder_db(write=True) as db:
            prompt = db.execute("SELECT * FROM admin_point_prompts WHERE chat_id=? AND admin_id=?", (chat_id, admin_id)).fetchone()
            if not point_reply_matches(message, prompt):
                return
            scope, target, buyer = prompt["scope"], prompt["target_id"], prompt["customer_id"]
            order_id = target if scope == "order" else None
            if not cancel:
                try:
                    pattern = r"\+?[0-9]{1,19}" if prompt["direction"] == 1 else r"[+-]?[0-9]{1,19}"
                    if not re.fullmatch(pattern, raw):
                        raise ManualPointCreditError("invalid_amount")
                    delta = prompt["direction"] * abs(int(raw))
                    _, balance = apply_point_adjustment(db, scope, target, buyer, delta, admin_id, chat_id,
                                                        message.message_id, prompt["card_message_id"])
                except ManualPointCreditError as exc:
                    if str(exc) == "already_processed":
                        return
                    error = str(exc)
            if cancel or error not in ("insufficient", "invalid_amount", "overflow"):
                db.execute("DELETE FROM admin_point_prompts WHERE chat_id=? AND admin_id=? AND prompt_message_id=?",
                           (chat_id, admin_id, prompt["prompt_message_id"]))
    except sqlite3.Error:
        return bot.send_message(chat_id, "Не удалось сохранить изменение баланса. Повторите число ответом на вопрос бота.")
    if scope != "user":
        delivery_remember_group_message(order_id, message.message_id, "points_reply", getattr(message, "date", None))
    if error in ("insufficient", "invalid_amount", "overflow"):
        reason = "Недостаточно баллов. Введите меньшую сумму." if error == "insufficient" else POINT_ERRORS[error]
        try:
            return send_point_prompt(chat_id, admin_id, scope, target, prompt["card_message_id"], prompt["direction"],
                                     previous_id=prompt["prompt_message_id"], error=reason)
        except ManualPointCreditError as exc:
            error = str(exc)
            with preorder_db() as db:
                db.execute("DELETE FROM admin_point_prompts WHERE chat_id=? AND admin_id=? AND prompt_message_id=?",
                           (chat_id, admin_id, prompt["prompt_message_id"]))
    if scope == "user":
        user_data.setdefault(chat_id, {})["edit_phase"] = "points_lookup"
    if error:
        reason = POINT_ERRORS.get(error, "Не удалось изменить баланс.")
        return bot.send_message(chat_id, reason) if scope == "user" else delivery_group_send(order_id, reason, "points_notice")
    if cancel and scope != "user":
        return
    if scope == "user":
        with preorder_db() as db:
            account = point_account(db, scope, target)
        note = "Изменение отменено." if cancel else (f"Начислено: {delta}." if delta > 0 else f"Снято: {-delta}.")
        admin_balance_card(chat_id, account, note)
    elif scope == "order":
        delivery_admin_cards_tick(order_id=target)
    else:
        sync_preorder_group_cards(target)
    if cancel or buyer == chat_id:
        return
    origin_ru = {"order": f" по заказу №{target}", "reservation": f" по брони №{target}", "user": ""}[scope]
    origin_en = {"order": f" for order #{target}", "reservation": f" for reservation #{target}", "user": ""}[scope]
    verb_ru, verb_en = ("Начислено", "added") if delta > 0 else ("Снято", "deducted")
    try:
        bot.send_message(buyer, tr(buyer, f"🎁 {verb_ru}{origin_ru}: <b>{abs(delta)}</b>.\nБаланс: <b>{balance}</b> баллов.",
                                   f"🎁 Points {verb_en}{origin_en}: <b>{abs(delta)}</b>.\nBalance: <b>{balance}</b> points."))
    except Exception:
        warning = "Баланс обновлён. Уведомление покупателю доставить не удалось."
        if scope == "user":
            bot.send_message(chat_id, warning)
        else:
            delivery_group_send(order_id, warning, "points_notice")


broadcast_lock = threading.Lock()


def start_broadcast_draft(chat_id, data, message_id):
    data["edit_phase"] = "broadcast_message"
    data["broadcast_draft"] = {"last_input_id": message_id}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("⬅️ Back", "❌ Cancel")
    bot.send_message(chat_id, tr(chat_id,
        "Пришлите текст или одно фото с подписью. Можно также прислать фото, а затем текст отдельным "
        "сообщением. Проверьте предпросмотр и нажмите «✅ SEND TO ALL».",
        "Send text or one photo with a caption. You can also send a photo first and type its caption next. "
        "Review the preview, then tap “✅ SEND TO ALL”."),
        reply_markup=kb)


def is_broadcast_input(message):
    return (message.chat.type == "private" and is_owner(message.from_user.id)
            and user_data.get(message.chat.id, {}).get("edit_phase") in
            ("broadcast_message", "broadcast_confirm", "broadcast_sending")
            and not (message.text or "").startswith("/"))


@bot.message_handler(func=is_broadcast_input, content_types=["text", "photo", "contact", "location", "venue"])
def handle_broadcast_input(message):
    chat_id = message.chat.id
    text = message.text or ""
    with broadcast_lock:
        data = user_data[chat_id]
        phase = data.get("edit_phase")
        draft = data.get("broadcast_draft")
        if not draft or phase == "broadcast_sending" or message.message_id <= draft["last_input_id"]:
            return
        draft["last_input_id"] = message.message_id
        if text == "❌ Cancel":
            data.pop("broadcast_draft")
            data["edit_phase"] = None
            bot.send_message(chat_id, "Editing cancelled.", reply_markup=types.ReplyKeyboardRemove())
            return bot.send_message(chat_id, t(chat_id, "choose_category"), reply_markup=get_inline_main_menu(chat_id))
        if text == "⬅️ Back" and phase == "broadcast_message":
            data.pop("broadcast_draft")
            data["edit_phase"] = "choose_action"
            return bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
        if phase == "broadcast_confirm" and text in ("⬅️ Back", "✏️ EDIT MESSAGE"):
            return start_broadcast_draft(chat_id, data, message.message_id)
        if phase == "broadcast_confirm" and text == "✅ SEND TO ALL":
            source_id = draft["preview_id"]
            data["edit_phase"] = "broadcast_sending"
        else:
            return preview_broadcast_input(chat_id, data, draft, message)

    try:
        sent, failed = broadcast_message_to_users(chat_id, source_id)
        result = tr(chat_id, f"✅ Рассылка завершена. Отправлено: {sent}. Ошибок: {failed}.",
                    f"✅ Broadcast finished. Sent: {sent}. Failed: {failed}.")
    except Exception:
        logging.exception("Broadcast from preview %s interrupted", source_id)
        result = tr(chat_id, "Рассылка прервалась. Часть получателей могла получить сообщение.",
                    "Broadcast interrupted. Some recipients may have received the message.")
    with broadcast_lock:
        kb = None
        if data.get("broadcast_draft") is draft and data.get("edit_phase") == "broadcast_sending":
            data.pop("broadcast_draft")
            data["edit_phase"] = "choose_action"
            kb = edit_action_keyboard()
        bot.send_message(chat_id, result, reply_markup=kb)


def preview_broadcast_input(chat_id, data, draft, message):
    album = getattr(message, "media_group_id", None)
    if album:
        if draft.get("album_id") != album:
            draft["album_id"] = album
            bot.send_message(chat_id, tr(chat_id, "Пришлите одно фото с подписью.",
                                         "Please send one photo with a caption."))
        return
    is_photo = message.content_type == "photo"
    if not is_photo and (message.content_type != "text" or not (message.text or "").strip()):
        return bot.send_message(chat_id, tr(chat_id, "Пришлите текст или фото с подписью.",
                                            "Please send text or a photo with a caption."))
    source_id = message.message_id
    caption_options = {}
    if not is_photo and draft.get("photo_id"):
        if len(message.text) > 1024:
            return bot.send_message(chat_id, tr(chat_id, "Сократите подпись до 1024 символов.",
                                                "Shorten the caption to 1024 characters."))
        source_id = draft["photo_id"]
        caption_options = dict(caption=message.text, caption_entities=message.entities or [])
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("✅ SEND TO ALL", "✏️ EDIT MESSAGE")
    kb.add("⬅️ Back", "❌ Cancel")
    try:
        preview = bot.copy_message(chat_id=chat_id, from_chat_id=chat_id, message_id=source_id,
                                   reply_markup=kb, parse_mode="", **caption_options)
    except Exception:
        logging.exception("Could not prepare broadcast preview")
        return bot.send_message(chat_id, tr(chat_id, "Не удалось подготовить предпросмотр. Пришлите сообщение ещё раз.",
                                            "Couldn't create the preview. Please send the message again."))
    old_preview = draft.get("preview_id")
    draft["preview_id"] = preview.message_id
    if is_photo:
        draft["photo_id"] = source_id
    data["edit_phase"] = "broadcast_confirm"
    if old_preview:
        try:
            bot.delete_message(chat_id, old_preview)
        except Exception:
            pass


def generate_ref_code(length: int = 6) -> str:
    """
    Генерирует случайный реферальный код из заглавных букв и цифр.
    """
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=length))

# ─── Кешированные курсы валют ───────────────────────────────────────────────
_RATE_CACHE: dict[str, float] | None = None
_RATE_CACHE_TS: float = 0.0
_RATE_TTL: int = 10 * 60  # 10 минут


def valid_exchange_rates(rates: dict[str, float] | None) -> bool:
    required = ("RUB", "USD", "EUR", "UAH")
    if not rates:
        return False
    try:
        return all(float(rates.get(code, 0)) > 0 for code in required)
    except (TypeError, ValueError):
        return False


def save_exchange_rates(rates: dict[str, float]) -> None:
    """Сохраняет только полный и положительный набор курсов."""
    if not valid_exchange_rates(rates):
        return
    connection = get_db_connection()
    cursor = connection.cursor()
    updated_at = datetime.datetime.utcnow().isoformat()
    for currency in ("RUB", "USD", "EUR", "UAH"):
        cursor.execute(
            """
            INSERT INTO exchange_rate_cache (currency, rate, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(currency) DO UPDATE SET
                rate = excluded.rate,
                updated_at = excluded.updated_at
            """,
            (currency, float(rates[currency]), updated_at),
        )
    connection.commit()
    cursor.close()
    connection.close()


def load_saved_exchange_rates() -> dict[str, float]:
    connection = get_db_connection()
    cursor = connection.cursor()
    try:
        cursor.execute(
            "SELECT currency, rate FROM exchange_rate_cache "
            "WHERE currency IN ('RUB', 'USD', 'EUR', 'UAH')"
        )
        result = {str(currency): float(rate) for currency, rate in cursor.fetchall()}
    except sqlite3.Error:
        result = {}
    finally:
        cursor.close()
        connection.close()
    return result if valid_exchange_rates(result) else {}

def fetch_rates() -> dict[str, float]:
    """
    Возвращает курсы валют TRY → RUB, USD, UAH, EUR,
    кешируя результат на _RATE_TTL секунд.
    """
    global _RATE_CACHE, _RATE_CACHE_TS

    now = time.time()
    # Если кеш ещё «жив» — отдаём его
    if valid_exchange_rates(_RATE_CACHE) and (now - _RATE_CACHE_TS) < _RATE_TTL:
        return _RATE_CACHE

    # Иначе запрашиваем из внешних источников
    sources = [
        ("https://api.exchangerate.host/latest", {"base": "TRY", "symbols": "RUB,USD,UAH,EUR"}),
        ("https://open.er-api.com/v6/latest/TRY", {})
    ]
    for url, params in sources:
        try:
            r = requests.get(url, params=params, timeout=5)
            data = r.json()
            rates = data.get("rates") or data.get("conversion_rates")
            if rates:
                result = {
                    code: float(rates[code])
                    for code in ("RUB", "USD", "UAH", "EUR")
                    if code in rates
                }
            else:
                result = {}
            if valid_exchange_rates(result):
                _RATE_CACHE = result
                _RATE_CACHE_TS = now
                save_exchange_rates(result)
                return result
        except Exception:
            continue

    # При временной ошибке используем последний успешный набор — сначала из
    # памяти, затем с постоянного диска Railway.
    if valid_exchange_rates(_RATE_CACHE):
        return _RATE_CACHE
    saved_rates = load_saved_exchange_rates()
    if saved_rates:
        _RATE_CACHE = saved_rates
        _RATE_CACHE_TS = now
        return saved_rates
    return {"RUB": 0, "USD": 0, "EUR": 0, "UAH": 0}

def translate_to_en(text: str) -> str:
    """
    Переводит русский текст на английский через Google Translate API.
    Если что-то пошло не так — возвращает исходный текст.
    """
    if not text:
        return ""
    try:
        base_url = "https://translate.googleapis.com/translate_a/single"
        params = {
            "client": "gtx",
            "sl": "ru",
            "tl": "en",
            "dt": "t",
            "q": text
        }
        # отправка POST вместо GET — так передаётся весь текст
        res = requests.post(base_url, data=params, timeout=10)
        data = res.json()
        # data[0] — список сегментов, каждый seg[0] содержит часть перевода
        return "".join(seg[0] for seg in data[0])
    except Exception:
        return text

# ------------------------------------------------------------------------
#   8. Inline-кнопки для выбора языка
# ------------------------------------------------------------------------
def get_inline_language_buttons(
    chat_id: int,
    include_back: bool = False,
    back_callback: str | None = None,
) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(text="Русский 🇷🇺", callback_data="set_lang|ru"),
        types.InlineKeyboardButton(text="English 🇬🇧", callback_data="set_lang|en")
    )
    kb.add(types.InlineKeyboardButton(
        text="📢 Новости и акции / News & promotions",
        url="https://t.me/vozol_alanya",
    ))
    if include_back:
        kb.add(types.InlineKeyboardButton(
            text=tr(chat_id, "⬅️ Назад", "⬅️ Back"),
            callback_data=back_callback or "go_back_to_categories",
        ))
    return kb

# ------------------------------------------------------------------------
#   9. Inline-кнопки для главного меню
# ------------------------------------------------------------------------
def get_inline_main_menu(chat_id: int, show_language: bool = False) -> types.InlineKeyboardMarkup:
    # show_language оставлен в сигнатуре для совместимости со старыми вызовами.
    # Язык находится только в разделе «Профиль».
    kb = types.InlineKeyboardMarkup(row_width=1)

    # Категории для пользователя:
    # показываем только те категории, где есть хотя бы один вкус со stock > 0.
    # Пустые категории НЕ удаляются из menu.json и остаются доступными в /change.
    for cat, cat_data in menu.items():
        flavors = cat_data.get("flavors", [])
        total_stock = sum(int(item.get("stock", 0)) for item in flavors)

        if total_stock <= 0:
            continue

        price = format_money(cat_data.get("price", 0))
        kb.add(types.InlineKeyboardButton(
            text=f"{cat} · {price}₺",
            callback_data=f"category|{category_token(cat)}"
        ))

    # Кнопки корзины и дальнейших действий — только если в корзине есть товары
    cart_count, cart_total = cart_totals(chat_id)
    if cart_count > 0:
        kb.add(types.InlineKeyboardButton(
            text=tr(
                chat_id,
                f"🛒 Корзина · {cart_count} шт. · {format_money(cart_total)}₺",
                f"🛒 Cart · {cart_count} pcs · {format_money(cart_total)}₺",
            ),
            callback_data="view_cart"
        ))

    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "👤 Профиль", "👤 Profile"),
        callback_data="profile",
    ))
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "📦 Предзаказ", "📦 Preorder"),
        callback_data="po:home",
    ))
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "📢 Новости и акции", "📢 News and promotions"),
        url="https://t.me/vozol_alanya",
    ))

    return kb
def points_choice_keyboard(chat_id: int, max_points: int):
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        text=tr(
            chat_id,
            f"🎁 Использовать все {max_points}",
            f"🎁 Use all {max_points}",
        ),
        callback_data="points_all",
    ))
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "✏️ Ввести другую сумму", "✏️ Enter another amount"),
        callback_data="points_custom",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "review"),
        callback_data="review_order",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    return kb


def skip_points_keyboard(chat_id: int):
    """Совместимость со старым именем функции."""
    data = user_data.get(chat_id, {})
    max_points = min(
        int(data.get("temp_user_points", 0) or 0),
        int(data.get("temp_total_try", 0) or 0),
    )
    return points_choice_keyboard(chat_id, max_points)


def back_to_main_keyboard(chat_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    return kb
# ------------------------------------------------------------------------
#   10. Inline-кнопки для выбора вкусов
# ------------------------------------------------------------------------
def catalog_flavor_name(category, item):
    if is_neon_60k(category):
        return neon_flavor_name(item)
    return f"{item.get('emoji', '')} {item['flavor']}".strip()


def catalog_flavor_label(chat_id, category, item, count):
    name = catalog_flavor_name(category, item)
    rating = f" ⭐{item['rating']}" if item.get("rating") else ""
    return f"{name}{rating} · {count} {tr(chat_id, 'шт', 'pcs')}"


def get_inline_flavors(chat_id: int, cat: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)

    # Сохраняем в user_data текущий список «живых» вкусов
    user_data[chat_id]["current_flavors"] = [
        item for item in menu[cat]["flavors"]
        if int(item.get("stock", 0)) > 0
    ]

    for item in user_data[chat_id]["current_flavors"]:
        flavor = item["flavor"]
        stock  = int(item.get("stock", 0))
        label = catalog_flavor_label(chat_id, cat, item, stock)
        token = product_token(cat, flavor)
        kb.row(types.InlineKeyboardButton(text=label, callback_data=f"product|{token}"))

    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "models"),
        callback_data="go_back_to_categories"
    ))
    return kb


def main_menu_text(chat_id: int) -> str:
    return tr(
        chat_id,
        "<b>🛍 Главное меню</b>\n\nВыберите модель:",
        "<b>🛍 Main menu</b>\n\nChoose a model:",
    )


def show_main_menu(chat_id: int, call=None) -> None:
    render_inline_screen(
        chat_id,
        main_menu_text(chat_id),
        get_inline_main_menu(chat_id),
        call,
        allow_media_edit=False,
    )


def catalog_category_caption(chat_id, category, price, max_price=None):
    if max_price is None or max_price == price:
        display = f"<b>{format_money(price)}₺</b>{checkout_conversion_text(chat_id, price, 1)}"
    else:
        display = f"<b>{format_money(price)}–{format_money(max_price)}₺</b>"
    return f"<b>{html.escape(category)}</b>\n{tr(chat_id, 'Цена', 'Price')}: {display}"


def render_catalog_photo(chat_id, text, keyboard, photo, call=None):
    photo = str(photo or "").strip()
    if not photo:
        return render_inline_screen(chat_id, text, keyboard, call, allow_media_edit=False)
    message = getattr(call, "message", None)
    is_photo = bool(getattr(message, "photo", None)) or getattr(message, "content_type", None) == "photo"
    data = user_data[chat_id]
    if is_photo:
        identity = (message.message_id, photo)
        if data.get("catalog_photo") == identity:
            return render_inline_screen(chat_id, text, keyboard, call)
        try:
            bot.edit_message_media(types.InputMediaPhoto(photo, caption=text, parse_mode="HTML"),
                                   chat_id=chat_id, message_id=message.message_id, reply_markup=keyboard)
            data["catalog_photo"] = identity
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                data["catalog_photo"] = identity
                return
    try:
        sent = bot.send_photo(chat_id, photo, caption=text, parse_mode="HTML", reply_markup=keyboard)
    except Exception:
        return render_inline_screen(chat_id, text, keyboard, call, allow_media_edit=False)
    data["catalog_photo"] = (sent.message_id, photo)
    if call is not None:
        disable_inline_keyboard(call)


def show_category_screen(chat_id: int, category: str, call=None) -> None:
    if category not in menu:
        return show_main_menu(chat_id, call)
    user_data[chat_id]["current_category"] = category
    model = menu[category]
    text = catalog_category_caption(chat_id, category, model.get("price", 0))
    text += "\n\n" + tr(chat_id, "Выберите вкус:", "Choose a flavor:")
    render_catalog_photo(chat_id, text, get_inline_flavors(chat_id, category), model.get("photo_url"), call)


def recover_catalog_screen(chat_id: int, call=None) -> None:
    """Возвращает пользователя с устаревшей кнопки в актуальный каталог."""
    category = user_data.get(chat_id, {}).get("current_category")
    if category in menu:
        show_category_screen(chat_id, category, call)
    else:
        show_main_menu(chat_id, call)

# ------------------------------------------------------------------------
#   11. Reply-клавиатуры (альтернатива inline)
# ------------------------------------------------------------------------
def nav_text(chat_id: int, destination: str) -> str:
    labels = {
        "models": ("⬅️ Назад к моделям", "⬅️ Back to models"),
        "flavors": ("⬅️ Назад к вкусам", "⬅️ Back to flavors"),
        "cart": ("⬅️ Назад в корзину", "⬅️ Back to cart"),
        "address": ("⬅️ Назад к адресу", "⬅️ Back to address"),
        "contact": ("⬅️ Назад к контакту", "⬅️ Back to contact"),
        "points": ("⬅️ Назад к баллам", "⬅️ Back to points"),
        "review": ("⬅️ Назад к заказу", "⬅️ Back to order"),
        "menu": ("🏠 В главное меню", "🏠 Main menu"),
    }
    ru_text, en_text = labels.get(destination, ("⬅️ Назад", "⬅️ Back"))
    return tr(chat_id, ru_text, en_text)


def is_navigation_text(chat_id: int, text: str, destination: str | None = None) -> bool:
    accepted = {t(chat_id, "back"), nav_text(chat_id, "back")}
    if destination:
        accepted.add(nav_text(chat_id, destination))
    return text in accepted


def no_comment_text(chat_id: int) -> str:
    return tr(chat_id, "Без комментария", "No comment")


def leave_checkout_to_main(chat_id: int) -> None:
    """Закрывает checkout, сохраняя товары пользователя в корзине."""
    data = user_data.get(chat_id, {})
    data.update({
        "current_category": None,
        "wait_for_points": False,
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
        "wait_for_promo": False,
        "pending_discount": 0,
        "pending_points_spent": 0,
    })
    clear_promo_state(data)
    reset_checkout_destination(data)
    data.pop("return_to_review_after_contact", None)
    data.pop("return_to_review_after_comment", None)
    user_data[chat_id] = data
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            "Оформление закрыто. Товары остались в корзине.",
            "Checkout closed. Your items are still in the cart.",
        ),
        reply_markup=types.ReplyKeyboardRemove(),
    )
    show_main_menu(chat_id)


def delivery_later_label(chat_id):
    return tr(chat_id, "🤷 Пока не знаю, где буду", "🤷 I don’t know where I’ll be yet")


def delivery_later_text(chat_id):
    return tr(chat_id, "Место встречи согласуете с курьером в личных сообщениях.",
              "You’ll agree on a meeting point with the courier in a private chat.")


def address_keyboard(chat_id: int, back_destination: str = "cart") -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(types.KeyboardButton(t(chat_id, "share_location"), request_location=True))
    kb.add(t(chat_id, "choose_on_map"))
    kb.add(t(chat_id, "enter_address_text"))
    kb.add(delivery_later_label(chat_id))
    kb.add(nav_text(chat_id, back_destination), nav_text(chat_id, "menu"))
    return kb



def contact_keyboard(chat_id: int, back_destination: str = "address") -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(types.KeyboardButton(t(chat_id, "share_contact"), request_contact=True))
    kb.add(t(chat_id, "enter_nickname"))
    kb.add(nav_text(chat_id, back_destination), nav_text(chat_id, "menu"))
    return kb



def comment_keyboard(chat_id: int) -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(no_comment_text(chat_id))
    kb.add(nav_text(chat_id, "contact"), nav_text(chat_id, "menu"))
    return kb


def text_entry_back_keyboard(
    chat_id: int,
    destination: str = "back",
    *,
    include_no_comment: bool = False,
) -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    if include_no_comment:
        kb.add(no_comment_text(chat_id))
    kb.add(nav_text(chat_id, destination), nav_text(chat_id, "menu"))
    return kb
# ------------------------------------------------------------------------
#   12. Клавиатура редактирования меню (/change) — ВСЁ НА АНГЛИЙСКОМ
# ------------------------------------------------------------------------
def edit_action_keyboard() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add("➕ Add Category", "➖ Remove Category", "✏️ Rename Category")
    kb.add("💲 Fix Price", "📋 Full Flavor List", "🔄 Actual Tastes")
    kb.add("❓ Flavor Information")
    kb.add("🖼️ Add Category Picture")
    kb.add(PREORDER_EDIT, PREORDER_RECEIVE)
    kb.add("📦 New Supply", "MESSAGE")
    kb.add("PROMO CREATE", "🎁 Баллы покупателя")
    kb.add("⬅️ Back", "❌ Cancel")
    return kb


ACTUAL_TASTES_PAGE_SIZE = 12


def admin_model_inline_keyboard(
    callback_prefix: str,
    back_callback: str,
) -> types.InlineKeyboardMarkup:
    """Выбор одной модели для складского инструмента."""
    kb = types.InlineKeyboardMarkup(row_width=1)
    for category in menu:
        label = str(category)
        if len(label) > 56:
            label = label[:53] + "…"
        kb.add(types.InlineKeyboardButton(
            text=label,
            callback_data=f"{callback_prefix}|{category_token(category)}",
        ))
    kb.add(types.InlineKeyboardButton(
        text="⬅️ Back to /change",
        callback_data=back_callback,
    ))
    return kb


def parse_full_flavor_names(payload: str) -> list[str]:
    """Принимает полный список: один вкус в строке, без остатков."""
    result = []
    seen = set()
    for raw_line in str(payload or "").splitlines():
        name = raw_line.strip()
        if not name:
            continue
        name = re.sub(r"^(?:\d+[.)]\s*|[•·▪▫]\s*)", "", name).strip()
        # Совместимость со старым форматом списка: "NAME - 5".
        old_format = re.fullmatch(r"(.+?)\s+-\s+(\d+)", name)
        if old_format:
            name = old_format.group(1).strip()
        name = re.sub(r"\s+", " ", name).strip()
        if not name or len(name) > 120:
            continue
        identity = name.casefold()
        if identity in seen:
            continue
        seen.add(identity)
        result.append(name)
        if len(result) >= 200:
            break
    return result


def send_full_flavor_list_prompt(chat_id: int, category: str) -> None:
    """Показывает полный сохранённый список вкусов одной модели."""
    flavor_names = [
        str(item.get("flavor", "")).strip()
        for item in menu.get(category, {}).get("flavors", [])
        if str(item.get("flavor", "")).strip()
    ]
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add("⬅️ Back", "❌ Cancel")
    header = (
        f"📋 Full Flavor List · {html.escape(category)}\n\n"
        "Below are ALL flavors stored for this model, including flavors with stock 0."
    )
    bot.send_message(chat_id, header)
    if flavor_names:
        chunks = []
        current = []
        current_length = 0
        for name in flavor_names:
            line_length = len(name) + 1
            if current and current_length + line_length > 3200:
                chunks.append("\n".join(current))
                current = []
                current_length = 0
            current.append(name)
            current_length += line_length
        if current:
            chunks.append("\n".join(current))
        for chunk in chunks:
            bot.send_message(chat_id, f"<pre>{html.escape(chunk)}</pre>")
    else:
        bot.send_message(chat_id, "(empty)")
    bot.send_message(
        chat_id,
        "Send the COMPLETE updated list: one flavor per line.\n\n"
        "Only this model will be changed. Existing matching flavors keep their "
        "descriptions, pictures and stock. New flavors are saved with stock 0.",
        reply_markup=kb,
    )


def full_flavor_models_screen(chat_id: int, call=None) -> None:
    render_inline_screen(
        chat_id,
        "<b>📋 Full Flavor List</b>\n\nSelect the model whose full flavor list you want to replace:",
        admin_model_inline_keyboard("full_flavor_model", "full_flavor_done"),
        call,
        allow_media_edit=False,
    )


def flavor_info_models_screen(chat_id: int, call=None) -> None:
    render_inline_screen(
        chat_id,
        "<b>❓ Flavor Information</b>\n\nSelect a model to edit flavor descriptions:",
        admin_model_inline_keyboard("flavor_info_model", "flavor_info_done"),
        call,
        allow_media_edit=False,
    )


NEON_TASTE_SCALES = (
    ("taste_sweetness", "🍬 Сладость", "🍬 Sweetness"),
    ("taste_cooling", "🧊 Охлаждение", "🧊 Cooling"),
    ("taste_aroma_intensity", "🌸 Интенсивность аромата", "🌸 Aroma intensity"),
)
NEON_RATING_STEPS = frozenset(Decimal(n) / 2 for n in range(11))


def is_neon_60k(category: str) -> bool:
    return re.fullmatch(r"VOZOL\s+NEON(?:\s*[-‐‑–—]\s*|\s+)60K",
                        category.strip(), re.IGNORECASE) is not None


def neon_flavor_name(item: dict) -> str:
    """The catalog can store emojis in the name itself or in a separate field."""
    name = str(item.get("flavor") or "").strip()
    emoji = str(item.get("emoji") or "").strip()
    if name and emoji and emoji.replace("\ufe0f", "") not in name.replace("\ufe0f", ""):
        name = f"{name} {emoji}"
    return re.sub(r"\s+", " ", name).replace("|", "/")


def parse_neon_rating(raw: str | int | float) -> float:
    text = str(raw).strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        raise ValueError("Expected a decimal rating")
    value = Decimal(text)
    if value not in NEON_RATING_STEPS:
        raise ValueError("Expected a half-step rating between 0 and 5")
    return float(value)


def neon_rating_text(item: dict, key: str) -> str:
    raw = item.get(key, None if key == "taste_aroma_intensity" else 0)
    if raw is None:
        return ""
    try:
        return f"{parse_neon_rating(raw):g}"
    except ValueError:
        return ""


def taste_scale_dots(value: float) -> str:
    """Draw five circles for a validated whole or half-step score."""
    full, half = divmod(int(value * 2), 2)
    return "●" * full + "◐" * half + "○" * (5 - full - half)


def neon_rating_lines(item: dict, language: str) -> list[str]:
    lines = []
    for key, ru_label, en_label in NEON_TASTE_SCALES:
        text = neon_rating_text(item, key)
        if text:
            label = en_label if language == "en" else ru_label
            dots = taste_scale_dots(float(text))
            lines.append(f"{label}: {dots}")
    return lines


def send_flavor_info_prompt(chat_id: int, category: str) -> None:
    """Отправляет редактируемый шаблон описаний всех вкусов модели."""
    neon = is_neon_60k(category)
    lines = []
    for item in menu.get(category, {}).get("flavors", []):
        name = neon_flavor_name(item) if neon else str(item.get("flavor", "")).strip().replace("|", "/")
        if not name:
            continue
        description_ru = re.sub(
            r"\s+", " ", str(item.get("description_ru", "") or "")
        ).strip().replace("|", "/")
        description_en = re.sub(
            r"\s+", " ", str(item.get("description_en", "") or "")
        ).strip().replace("|", "/")
        if neon:
            scores = [neon_rating_text(item, key) for key, _, _ in NEON_TASTE_SCALES]
        else:
            scores = [str(taste_scale_value(item, key))
                      for key in ("taste_sweetness", "taste_cooling", "taste_sourness")]
        lines.append(" | ".join([name, description_ru, description_en, *scores]))

    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add("⬅️ Back", "❌ Cancel")
    if neon:
        third_field = "aroma_intensity"
        guidance = ("Ratings range from 0 to 5 in steps of 0.5. Both 3.5 and 3,5 are accepted. "
                    "Keep the names and emojis as shown. Leave the last field blank to keep the "
                    "current aroma rating. Enter 0 to give a rating of zero.")
    else:
        third_field = "sourness"
        guidance = ("All three scales must be numbers from 0 to 5. Do not change flavor names "
                    "and do not use | inside descriptions.")
    bot.send_message(
        chat_id,
        f"<b>❓ Flavor Information · {html.escape(category)}</b>\n\n"
        "Format for every line:\n"
        f"<code>NAME | RU description | EN description | sweetness | cooling | {third_field}</code>\n\n"
        f"{guidance}",
    )
    if lines:
        chunks = []
        current = []
        current_length = 0
        for line in lines:
            line_length = (len(line.encode("utf-16-le")) // 2 if neon else len(line)) + 1
            if current and current_length + line_length > 3200:
                chunks.append("\n".join(current))
                current = []
                current_length = 0
            current.append(line)
            current_length += line_length
        if current:
            chunks.append("\n".join(current))
        for chunk in chunks:
            bot.send_message(chat_id, f"<pre>{html.escape(chunk)}</pre>")
    else:
        bot.send_message(chat_id, "(empty)")
    footer = ("Send the edited rows to save their descriptions and ratings. Use the vertical bar "
              "only between fields." if neon else
              "Send the complete edited template back. This changes descriptions only; "
              "stock and flavor names stay unchanged.")
    bot.send_message(chat_id, footer, reply_markup=kb)


def parse_flavor_info_payload(category: str, payload: str) -> tuple[list[tuple[dict, str, str, float, float, float | None]], list[str]]:
    """Проверяет массовый шаблон; при любой ошибке каталог не изменяется."""
    neon = is_neon_60k(category)
    existing = {}
    for item in menu.get(category, {}).get("flavors", []):
        name = neon_flavor_name(item) if neon else str(item.get("flavor", "")).strip()
        if name:
            key = name.casefold()
            existing[key] = None if neon and key in existing else item
    updates = []
    errors = []
    seen = set()
    for line_number, raw_line in enumerate(str(payload or "").splitlines(), start=1):
        if not raw_line.strip():
            continue
        parts = [part.strip() for part in raw_line.split("|")]
        if len(parts) != 6:
            errors.append(f"Line {line_number}: expected 6 fields separated by |")
            continue
        name, description_ru, description_en, sweet_raw, cooling_raw, third_raw = parts
        key = name.casefold()
        if key not in existing:
            errors.append(f"Line {line_number}: flavor not found: {name or '(empty)'}")
            continue
        item = existing[key]
        if item is None:
            errors.append(f"Line {line_number}: multiple catalog flavors share the displayed name: {name}")
            continue
        if key in seen:
            errors.append(f"Line {line_number}: duplicate flavor: {name}")
            continue
        seen.add(key)
        if len(description_ru) > 160 or len(description_en) > 160:
            errors.append(f"Line {line_number}: description is longer than 160 characters")
            continue
        if neon:
            try:
                sweet = parse_neon_rating(sweet_raw)
                cooling = parse_neon_rating(cooling_raw)
                third = parse_neon_rating(third_raw) if third_raw else None
            except ValueError:
                errors.append(f"Line {line_number}: use 0 to 5 in steps of 0.5 (e.g. 3.5 or 3,5)")
                continue
        else:
            try:
                sweet, cooling, third = int(sweet_raw), int(cooling_raw), int(third_raw)
            except ValueError:
                errors.append(f"Line {line_number}: scales must be whole numbers from 0 to 5")
                continue
            if any(value < 0 or value > 5 for value in (sweet, cooling, third)):
                errors.append(f"Line {line_number}: scales must be from 0 to 5")
                continue
        updates.append((item, description_ru, description_en, sweet, cooling, third))
    if not updates and not errors:
        errors.append("The template is empty.")
    return updates, errors


def save_flavor_info_payload(category: str, payload: str) -> tuple[int, list[str]]:
    with menu_lock:
        if category not in menu:
            return 0, ["The selected model no longer exists."]
        updates, errors = parse_flavor_info_payload(category, payload)
        if errors:
            return 0, errors
        third_key = "taste_aroma_intensity" if is_neon_60k(category) else "taste_sourness"
        snapshot = deepcopy(menu[category])
        try:
            for item, description_ru, description_en, sweet, cooling, third in updates:
                item.update(description_ru=description_ru, description_en=description_en,
                            taste_sweetness=sweet, taste_cooling=cooling, taste_info_ready=True)
                if third is not None:
                    item[third_key] = third
            save_menu_safely()
        except Exception:
            # save_menu_safely replaces the file only once the complete JSON is ready.
            menu[category] = snapshot
            raise
        return len(updates), []


def actual_tastes_models_screen(chat_id: int, call=None) -> None:
    render_inline_screen(
        chat_id,
        "<b>🔄 Actual Tastes</b>\n\nSelect a model to edit stock:",
        admin_model_inline_keyboard("actual_tastes_model", "actual_tastes_done"),
        call,
        allow_media_edit=False,
    )


def actual_tastes_editor_keyboard(
    category: str,
    page: int,
) -> types.InlineKeyboardMarkup:
    flavors = menu.get(category, {}).get("flavors", [])
    page_count = max((len(flavors) + ACTUAL_TASTES_PAGE_SIZE - 1) // ACTUAL_TASTES_PAGE_SIZE, 1)
    page = max(0, min(page, page_count - 1))
    start = page * ACTUAL_TASTES_PAGE_SIZE
    visible = flavors[start:start + ACTUAL_TASTES_PAGE_SIZE]
    kb = types.InlineKeyboardMarkup(row_width=3)
    for offset, item in enumerate(visible, start=start + 1):
        flavor = str(item.get("flavor", "—"))
        token = product_token(category, flavor)
        display_name = flavor if len(flavor) <= 52 else flavor[:49] + "…"
        kb.row(types.InlineKeyboardButton(
            text=f"{offset}. {display_name}",
            callback_data=f"actual_tastes_noop|{token}",
        ))
        stock = max(int(item.get("stock", 0) or 0), 0)
        kb.row(
            types.InlineKeyboardButton(
                text="➖",
                callback_data=f"actual_tastes_qty|{token}|dec|{page}",
            ),
            types.InlineKeyboardButton(
                text=f"{stock} pcs",
                callback_data=f"actual_tastes_noop|{token}",
            ),
            types.InlineKeyboardButton(
                text="➕",
                callback_data=f"actual_tastes_qty|{token}|inc|{page}",
            ),
        )
    if page_count > 1:
        navigation = []
        category_id = category_token(category)
        if page > 0:
            navigation.append(types.InlineKeyboardButton(
                text="◀️",
                callback_data=f"actual_tastes_page|{category_id}|{page - 1}",
            ))
        navigation.append(types.InlineKeyboardButton(
            text=f"{page + 1}/{page_count}",
            callback_data="actual_tastes_noop",
        ))
        if page + 1 < page_count:
            navigation.append(types.InlineKeyboardButton(
                text="▶️",
                callback_data=f"actual_tastes_page|{category_id}|{page + 1}",
            ))
        kb.row(*navigation)
    kb.row(
        types.InlineKeyboardButton(
            text="⬅️ Models",
            callback_data="actual_tastes_models",
        ),
        types.InlineKeyboardButton(
            text="✅ Done",
            callback_data="actual_tastes_done",
        ),
    )
    return kb


def show_actual_tastes_editor(
    chat_id: int,
    category: str,
    page: int = 0,
    call=None,
) -> None:
    flavors = menu.get(category, {}).get("flavors", [])
    total_stock = sum(max(int(item.get("stock", 0) or 0), 0) for item in flavors)
    text = (
        f"<b>🔄 {html.escape(category)}</b>\n\n"
        f"Stored flavors: <b>{len(flavors)}</b>\n"
        f"Total stock: <b>{total_stock} pcs</b>\n\n"
        "Use ➖ / ➕. Every click is saved immediately. Stock 0 hides the flavor from customers."
    )
    if not flavors:
        text += "\n\nFirst save this model's list through 📋 Full Flavor List."
    render_inline_screen(
        chat_id,
        text,
        actual_tastes_editor_keyboard(category, page),
        call,
        allow_media_edit=False,
    )


def reject_stock_admin_callback(call) -> bool:
    if not is_owner(call.from_user.id):
        bot.answer_callback_query(call.id, "No access.", show_alert=True)
        return True
    if call.message.chat.type != "private":
        bot.answer_callback_query(call.id, "Open /change in private chat.", show_alert=True)
        return True
    return False


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("full_flavor_model|")
)
def handle_full_flavor_model(call):
    if reject_stock_admin_callback(call):
        return
    token = call.data.split("|", 1)[1]
    category = resolve_category(token)
    if not category:
        return bot.answer_callback_query(call.id, "Model not found.", show_alert=True)
    chat_id = call.from_user.id
    data = user_data[chat_id]
    data["edit_cat"] = category
    data["edit_phase"] = "replace_category_flavor_list"
    bot.answer_callback_query(call.id)
    disable_inline_keyboard(call)
    send_full_flavor_list_prompt(chat_id, category)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "full_flavor_done")
def handle_full_flavor_done(call):
    if reject_stock_admin_callback(call):
        return
    chat_id = call.from_user.id
    user_data[chat_id]["edit_phase"] = "choose_action"
    user_data[chat_id].pop("edit_cat", None)
    bot.answer_callback_query(call.id)
    disable_inline_keyboard(call)
    bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("flavor_info_model|")
)
def handle_flavor_info_model(call):
    if reject_stock_admin_callback(call):
        return
    token = call.data.split("|", 1)[1]
    category = resolve_category(token)
    if not category:
        return bot.answer_callback_query(call.id, "Model not found.", show_alert=True)
    chat_id = call.from_user.id
    init_user(chat_id)
    data = user_data[chat_id]
    data["edit_cat"] = category
    data["edit_phase"] = "replace_flavor_info"
    bot.answer_callback_query(call.id)
    disable_inline_keyboard(call)
    send_flavor_info_prompt(chat_id, category)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "flavor_info_done")
def handle_flavor_info_done(call):
    if reject_stock_admin_callback(call):
        return
    chat_id = call.from_user.id
    init_user(chat_id)
    user_data[chat_id]["edit_phase"] = "choose_action"
    user_data[chat_id].pop("edit_cat", None)
    bot.answer_callback_query(call.id)
    disable_inline_keyboard(call)
    bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("actual_tastes_model|")
)
def handle_actual_tastes_model(call):
    if reject_stock_admin_callback(call):
        return
    token = call.data.split("|", 1)[1]
    category = resolve_category(token)
    if not category:
        return bot.answer_callback_query(call.id, "Model not found.", show_alert=True)
    bot.answer_callback_query(call.id)
    show_actual_tastes_editor(call.from_user.id, category, 0, call)


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("actual_tastes_page|")
)
def handle_actual_tastes_page(call):
    if reject_stock_admin_callback(call):
        return
    try:
        _prefix, token, page_text = call.data.split("|", 2)
        page = max(int(page_text), 0)
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Invalid page.", show_alert=True)
    category = resolve_category(token)
    if not category:
        return bot.answer_callback_query(call.id, "Model not found.", show_alert=True)
    bot.answer_callback_query(call.id)
    show_actual_tastes_editor(call.from_user.id, category, page, call)


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("actual_tastes_qty|")
)
def handle_actual_tastes_quantity(call):
    if reject_stock_admin_callback(call):
        return
    try:
        _prefix, token, action, page_text = call.data.split("|", 3)
        page = max(int(page_text), 0)
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Invalid stock action.", show_alert=True)
    if action not in {"inc", "dec"}:
        return bot.answer_callback_query(call.id, "Invalid stock action.", show_alert=True)
    with menu_lock:
        resolved = resolve_product(token)
        if not resolved:
            return bot.answer_callback_query(call.id, "Flavor not found.", show_alert=True)
        category, item = resolved
        current_stock = max(int(item.get("stock", 0) or 0), 0)
        new_stock = current_stock + 1 if action == "inc" else max(current_stock - 1, 0)
        item["stock"] = new_stock
        save_menu_safely()
    bot.answer_callback_query(call.id, f"{item.get('flavor', 'Flavor')}: {new_stock} pcs")
    show_actual_tastes_editor(call.from_user.id, category, page, call)


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("actual_tastes_noop")
)
def handle_actual_tastes_noop(call):
    if reject_stock_admin_callback(call):
        return
    bot.answer_callback_query(call.id)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "actual_tastes_models")
def handle_actual_tastes_models(call):
    if reject_stock_admin_callback(call):
        return
    bot.answer_callback_query(call.id)
    actual_tastes_models_screen(call.from_user.id, call)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "actual_tastes_done")
def handle_actual_tastes_done(call):
    if reject_stock_admin_callback(call):
        return
    chat_id = call.from_user.id
    user_data[chat_id]["edit_phase"] = "choose_action"
    user_data[chat_id].pop("edit_cat", None)
    bot.answer_callback_query(call.id, "Saved")
    disable_inline_keyboard(call)
    bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())

class PreorderError(Exception):
    def __init__(self, ru, en):
        super().__init__(ru)
        self.ru, self.en = ru, en


class PreorderCartError(PreorderError):
    """The selection must be reviewed before requesting contact again."""


@contextmanager
def preorder_db(*, write=False):
    db = get_db_connection()
    db.row_factory = sqlite3.Row
    try:
        with db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def open_shipment(db):
    return db.execute("SELECT id FROM preorder_shipments WHERE received_at IS NULL").fetchone()["id"]


def require_open_shipment(db, shipment_id):
    if open_shipment(db) != shipment_id:
        raise PreorderError("Эту поставку уже приняли. Откройте меню заново.",
                            "This shipment has already arrived. Reopen the menu.")


def preorder_model_name(lot, catalog=None):
    catalog = menu if catalog is None else catalog
    for name, model in catalog.items():
        if model.get("preorder_model_id") == lot["model_key"]:
            return name
    if lot["category"] in catalog:
        return lot["category"]
    return next((name for name in catalog if name.casefold() == lot["category"].casefold()),
                lot["category"])


def preorder_model_key(db, shipment_id, category):
    model_key = menu[category].get("preorder_model_id")
    if model_key:
        return model_key
    # The catalog entry may have been deleted and added again under the same name.
    for lot in db.execute("SELECT DISTINCT model_key, category FROM preorder_lots WHERE shipment_id=?",
                          (shipment_id,)):
        if preorder_model_name(lot) == category:
            return lot["model_key"]
    return None


def preorder_catalog_model(lot):
    category = preorder_model_name(lot)
    model = menu.get(category)
    if model is None:
        model = json.loads(lot["model_json"])
    return category, model


def preorder_catalog_flavor(lot, model):
    for item in model.get("flavors", []):
        if str(item.get("flavor", "")).strip().casefold() == lot["flavor_key"]:
            return item
    return json.loads(lot["flavor_json"])


def set_preorder_quantity(shipment_id, product_id, quantity=None, *, step=None, callback_id=None):
    """Read or adjust the incoming quantity under the same transaction as reservations."""
    if step is None:
        if quantity is None or quantity < 0:
            raise PreorderError("Введите целое число от нуля.", "Enter a non-negative whole number.")
    elif quantity is not None or step not in (-1, 0, 1):
        raise ValueError("Specify an absolute quantity or a single step")
    with menu_lock, preorder_db(write=True) as db:
        require_open_shipment(db, shipment_id)
        product = resolve_product(product_id)
        if not product:
            raise PreorderError("Вкус удалён из каталога.", "This flavor was removed from the catalog.")
        category, item = product
        flavor = item["flavor"]
        flavor_key = flavor.strip().casefold()
        model = menu[category]
        model_key = preorder_model_key(db, shipment_id, category) or uuid.uuid4().hex[:16]
        lot = db.execute("SELECT incoming, held FROM preorder_inventory "
                         "WHERE shipment_id=? AND model_key=? AND flavor_key=?",
                         (shipment_id, model_key, flavor_key)).fetchone()
        current = lot["incoming"] if lot else 0
        held = lot["held"] if lot else 0
        if step == 0:
            return category, current, held
        if step is not None:
            if callback_id is not None:
                inserted = db.execute("INSERT OR IGNORE INTO preorder_quantity_clicks VALUES (?,?)",
                                      (shipment_id, callback_id)).rowcount
                if not inserted:
                    return category, current, held
            quantity = max(0, current + step)
        if quantity > 2**63 - 1:
            raise PreorderError("Достигнут предел количества.", "Quantity limit reached.")
        if quantity < held:
            raise PreorderError(f"Уже забронировано {held} шт. Это минимальное количество в поставке.",
                                f"{held} units are reserved. This is the minimum shipment quantity.")
        if not lot and not quantity:
            return category, 0, held
        if model.get("preorder_model_id") != model_key:
            # The ID stays on the model when /change renames it.
            model["preorder_model_id"] = model_key
            try:
                save_menu_safely()
            except Exception:
                model.pop("preorder_model_id", None)
                raise
        model_info = {key: value for key, value in model.items() if key != "flavors"}
        db.execute("""
            INSERT INTO preorder_lots(shipment_id, model_key, category, flavor, flavor_key,
                                      model_json, flavor_json, incoming) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(shipment_id, model_key, flavor_key) DO UPDATE SET
                category=excluded.category, flavor=excluded.flavor, model_json=excluded.model_json,
                flavor_json=excluded.flavor_json, incoming=excluded.incoming
        """, (shipment_id, model_key, category, flavor, flavor_key, json.dumps(model_info, ensure_ascii=False),
              json.dumps(item, ensure_ascii=False), quantity))
        return category, quantity, held


def available_preorder_lot(db, lot_id):
    lot = db.execute("""
        SELECT i.* FROM preorder_inventory i JOIN preorder_shipments s ON s.id=i.shipment_id
        WHERE i.id=? AND s.received_at IS NULL AND i.incoming > i.held
    """, (lot_id,)).fetchone()
    if not lot:
        raise PreorderError("Эта позиция уже недоступна для брони. Откройте «Предзаказ».",
                            "This item is no longer available. Reopen Preorder.")
    return lot


def preorder_contact_value(raw):
    raw = str(raw or "").strip()
    if re.fullmatch(r"\+?[0-9(][0-9(). -]*[0-9]", raw):
        digits = re.sub(r"[^0-9]", "", raw)
        if 7 <= len(digits) <= 15:
            return ("+" if raw.startswith("+") else "") + digits
    if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{0,31}|[A-Za-z][A-Za-z0-9_]{4,31}", raw):
        return "@" + raw.lstrip("@")
    raise PreorderError("Отправьте номер телефона или Telegram-ник, например @username.",
                        "Send your phone number or Telegram username, for example @username.")


def preorder_quote(db, lot_id, quantity, price_tag):
    lot = available_preorder_lot(db, lot_id)
    free = lot["incoming"] - lot["held"]
    if not 0 < quantity <= free:
        raise PreorderError(f"Свободно {free} шт. Выберите количество заново.",
                            f"{free} units available. Choose your quantity again.")
    category, model = preorder_catalog_model(lot)
    price = model.get("price", 0)
    if _stable_token(str(price))[:8] != price_tag:
        raise PreorderError("Цена изменилась. Проверьте бронь ещё раз.",
                            "The price has changed. Review the reservation again.")
    return lot, category, model


def preorder_cart_rows(db, chat_id):
    lots = db.execute("""SELECT l.*, c.quantity AS wanted, c.edit_key, s.received_at FROM preorder_cart_items c
        JOIN preorder_inventory l ON l.id=c.lot_id JOIN preorder_shipments s ON s.id=l.shipment_id
        WHERE c.chat_id=? ORDER BY l.id""", (chat_id,))
    rows = []
    for lot in lots:
        category, model = preorder_catalog_model(lot)
        rows.append(dict(lot_id=lot["id"], quantity=lot["wanted"], edit_key=lot["edit_key"],
                         unit_price=model.get("price", 0), category=category,
                         name=catalog_flavor_name(category, preorder_catalog_flavor(lot, model)),
                         free=0 if lot["received_at"] else lot["incoming"] - lot["held"]))
    return rows


def preorder_cart_key(rows):
    # A fresh edit key also distinguishes a repeat purchase of an identical selection.
    return "cart-" + _stable_token(*(f"{r['lot_id']}:{r['quantity']}:{r['unit_price']}:{r['edit_key']}" for r in rows))


def checked_preorder_cart(db, chat_id, key):
    rows = preorder_cart_rows(db, chat_id)
    if not rows or preorder_cart_key(rows) != key:
        raise PreorderCartError("Состав или цена изменились. Проверьте корзину предзаказа.",
                                "The selection or price changed. Review your preorder cart.")
    for row in rows:
        if row["quantity"] > row["free"]:
            raise PreorderCartError(f"{row['name']} — свободно {row['free']} шт. Измените корзину.",
                                    f"{row['name']} — {row['free']} available. Update your cart.")
    return rows


def set_preorder_cart_item(db, chat_id, lot_id, quantity, price_tag):
    preorder_quote(db, lot_id, quantity, price_tag)
    db.execute("""INSERT INTO preorder_cart_items(chat_id,lot_id,quantity,edit_key) VALUES (?,?,?,?)
        ON CONFLICT(chat_id,lot_id) DO UPDATE SET quantity=excluded.quantity,edit_key=excluded.edit_key
        WHERE preorder_cart_items.quantity<>excluded.quantity""", (chat_id, lot_id, quantity, uuid.uuid4().hex[:12]))


def change_preorder_cart_item(chat_id, lot_id, edit_key, action, callback_id):
    with preorder_db(write=True) as db:
        item = db.execute("""SELECT c.quantity, l.incoming-l.held AS free, l.shipment_id
            FROM preorder_cart_items c JOIN preorder_inventory l ON c.lot_id=l.id
            JOIN preorder_shipments s ON s.id=l.shipment_id AND s.received_at IS NULL
            WHERE c.chat_id=? AND c.lot_id=? AND c.edit_key=?""", (chat_id, lot_id, edit_key)).fetchone()
        if not item:
            raise PreorderCartError("Эта позиция уже изменилась.", "This cart item has changed.")
        qty = item["quantity"]
        if action == "cqty":
            return tr(chat_id, f"В корзине: {qty} шт.", f"In your cart: {qty} pcs")
        first_click = db.execute("INSERT OR IGNORE INTO preorder_quantity_clicks VALUES (?,?)",
                                 (item["shipment_id"], callback_id)).rowcount
        if not first_click:
            return
        if action == "cinc" and qty >= item["free"]:
            return tr(chat_id, f"Доступно для брони: {item['free']} шт.", f"Available to reserve: {item['free']} pcs")
        if action == "cremove" or (action == "cdec" and qty == 1):
            db.execute("DELETE FROM preorder_cart_items WHERE chat_id=? AND lot_id=?", (chat_id, lot_id))
        else:
            qty += 1 if action == "cinc" else -1
            db.execute("UPDATE preorder_cart_items SET quantity=? WHERE chat_id=? AND lot_id=?", (qty, chat_id, lot_id))


def clear_preorder_cart_screen(chat_id, key, page, call, confirm):
    with menu_lock, preorder_db(write=True) as db:
        items = preorder_cart_rows(db, chat_id)
        if not items or preorder_cart_key(items) != key:
            raise PreorderCartError("Корзина изменилась. Проверьте её ещё раз.", "Your cart changed. Please review it.")
        if confirm:
            db.execute("DELETE FROM preorder_cart_items WHERE chat_id=?", (chat_id,))
    if confirm:
        return preorder_cart_screen(chat_id, call)
    count = sum(i["quantity"] for i in items)
    amount = accepted_price_text(chat_id, sum(i["quantity"] * i["unit_price"] for i in items), count)
    kb = types.InlineKeyboardMarkup()
    kb.row(preorder_button(tr(chat_id, "Да, очистить", "Yes, clear it"), f"po:wipe:{key}:{page}"),
           preorder_button(tr(chat_id, "Отмена", "Cancel"), f"po:cart:{page}"))
    text = tr(chat_id, f"<b>Очистить корзину предзаказа?</b>\n\nБудут удалены все {count} шт. на сумму <b>{amount}</b>.",
              f"<b>Clear your preorder cart?</b>\n\nAll {count} items totaling <b>{amount}</b> will be removed.")
    render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)


def clear_preorder_draft(chat_id, request_key=None, prompt_id=None):
    with preorder_db() as db:
        if request_key is None:
            draft = db.execute("SELECT request_key,prompt_message_id FROM preorder_contact_drafts WHERE chat_id=?",
                               (chat_id,)).fetchone()
            if not draft:
                return
            request_key, prompt_id = draft
        if prompt_id is None:
            db.execute("DELETE FROM preorder_contact_drafts WHERE chat_id=? AND request_key=?", (chat_id, request_key))
        else:
            db.execute("DELETE FROM preorder_contact_drafts WHERE chat_id=? AND request_key=? AND prompt_message_id=?",
                       (chat_id, request_key, prompt_id))


def create_preorder(chat_id, lot_id, quantity, request_key, price_tag, contact=None, *,
                    from_prompt=None, contact_message_id=None):
    with menu_lock, preorder_db(write=True) as db:
        previous = db.execute("""SELECT id FROM preorder_reservations
            WHERE chat_id=? AND (request_key=? OR contact_message_id=?)""",
                              (chat_id, request_key, contact_message_id)).fetchone()
        if previous:
            return previous["id"], False
        contact = preorder_contact_value(contact)
        if from_prompt is not None:
            draft = db.execute("""SELECT 1 FROM preorder_contact_drafts
                WHERE chat_id=? AND request_key=? AND lot_id=? AND quantity=? AND price_tag=?
                AND prompt_message_id=?""", (chat_id, request_key, lot_id, quantity, price_tag, from_prompt)).fetchone()
            if not draft:
                raise PreorderError("Открыта другая карточка. Используйте последнее приглашение.",
                                    "Use the latest contact prompt.")
        cart_checkout = request_key.startswith("cart-")
        if cart_checkout:
            items = checked_preorder_cart(db, chat_id, request_key)
        else:
            _, _, model = preorder_quote(db, lot_id, quantity, price_tag)
            items = [dict(lot_id=lot_id, quantity=quantity, unit_price=model.get("price", 0))]
        first = items[0]
        row = db.execute("""
            INSERT INTO preorder_reservations(lot_id, chat_id, quantity, unit_price, request_key,
                                              status, created_at, contact, contact_message_id)
            VALUES (?,?,?,?,?,'reserved',?,?,?)
        """, (first["lot_id"], chat_id, first["quantity"], first["unit_price"], request_key,
              utc_now_iso(), contact, contact_message_id))
        db.executemany("INSERT INTO preorder_extra_items(reservation_id,lot_id,quantity,unit_price) VALUES (?,?,?,?)",
                       [(row.lastrowid, i["lot_id"], i["quantity"], i["unit_price"]) for i in items[1:]])
        db.execute("INSERT INTO preorder_group_cards(reservation_id, group_id) VALUES (?,?)", (row.lastrowid, GROUP_CHAT_ID))
        if cart_checkout:
            db.execute("DELETE FROM preorder_cart_items WHERE chat_id=?", (chat_id,))
        db.execute("DELETE FROM preorder_contact_drafts WHERE chat_id=? AND request_key=?", (chat_id, request_key))
        return row.lastrowid, True


def receive_preorder_shipment(shipment_id):
    with preorder_db(write=True) as db:
        require_open_shipment(db, shipment_id)
        lots = db.execute("SELECT * FROM preorder_inventory WHERE shipment_id=? AND incoming>0",
                          (shipment_id,)).fetchall()
        if not lots:
            raise PreorderError("В поставке пока нет товаров.", "This shipment is empty.")
        customers = [r[0] for r in db.execute("""
            SELECT DISTINCT r.chat_id FROM preorder_reservations r JOIN preorder_lots l ON l.id=r.lot_id
            WHERE l.shipment_id=? AND r.status='reserved'
        """, (shipment_id,))]
        total = sum(lot["incoming"] for lot in lots)
        held = sum(lot["held"] for lot in lots)
        db.executemany("INSERT INTO preorder_stock_events(lot_id, quantity) VALUES (?,?)",
                       [(lot["id"], lot["incoming"] - lot["held"]) for lot in lots
                        if lot["incoming"] > lot["held"]])
        db.execute("""UPDATE preorder_reservations SET status='ready' WHERE status='reserved'
                      AND lot_id IN (SELECT id FROM preorder_lots WHERE shipment_id=?)""", (shipment_id,))
        db.execute("UPDATE preorder_shipments SET received_at=? WHERE id=?", (utc_now_iso(), shipment_id))
        db.execute("DELETE FROM preorder_quantity_clicks WHERE shipment_id=?", (shipment_id,))
        db.execute("DELETE FROM preorder_cart_items WHERE lot_id IN (SELECT id FROM preorder_lots WHERE shipment_id=?)",
                   (shipment_id,))
        db.execute("INSERT INTO preorder_shipments(received_at) VALUES (NULL)")
        return total, held, customers


def preorder_reservation(db, reservation_id, viewer_id, admin):
    row = db.execute("""
        SELECT r.*, l.category, l.model_key, l.flavor, l.flavor_json, u.username, u.first_name, u.last_name, u.last_contact,
               CASE WHEN u.chat_id IS NOT NULL THEN COALESCE(u.points,0) END AS account_points
          FROM preorder_reservations r JOIN preorder_lots l ON l.id=r.lot_id
          LEFT JOIN users u ON u.chat_id=r.chat_id WHERE r.id=?
    """, (reservation_id,)).fetchone()
    if not row or (admin and not is_owner(viewer_id)) or (not admin and row["chat_id"] != viewer_id):
        raise PreorderError("Бронь не найдена.", "Reservation not found.")
    reservation = dict(row)
    reservation["items"] = db.execute("""SELECT i.lot_id,i.quantity,i.unit_price,l.category,l.model_key,l.flavor_json
        FROM preorder_reservation_lines i JOIN preorder_lots l ON l.id=i.lot_id
        WHERE i.reservation_id=? ORDER BY i.lot_id""", (reservation_id,)).fetchall()
    return reservation


def update_preorder_reservation(reservation_id, actor_id, admin, status):
    with preorder_db(write=True) as db:
        row = preorder_reservation(db, reservation_id, actor_id, admin)
        if status == "collected":
            if not admin or row["status"] != "ready":
                raise PreorderError("Выдать можно только прибывшую бронь.", "Only arrived items can be collected.")
        elif status != "cancelled" or row["status"] not in ("reserved", "ready"):
            raise PreorderError("Эта бронь уже закрыта.", "This reservation is already closed.")
        if status == "cancelled" and row["status"] == "ready":
            db.executemany("INSERT INTO preorder_stock_events(lot_id, quantity) VALUES (?,?)",
                           [(i["lot_id"], i["quantity"]) for i in row["items"]])
        db.execute("UPDATE preorder_reservations SET status=? WHERE id=?", (status, reservation_id))
        if status == "cancelled":
            db.execute("""INSERT INTO preorder_group_cards(reservation_id, group_id, cancelled_by)
                VALUES (?,?,?) ON CONFLICT(reservation_id) DO UPDATE SET cancelled_by=excluded.cancelled_by,
                next_attempt_at=CASE WHEN lease_token IS NULL THEN 0 ELSE next_attempt_at END""",
                       (reservation_id, GROUP_CHAT_ID, "owner" if admin else "customer"))
        return row


def credit_preorder_event(catalog, event):
    category = preorder_model_name(event, catalog)
    if category not in catalog:
        catalog[category] = {**json.loads(event["model_json"]), "flavors": []}
    flavors = catalog[category].setdefault("flavors", [])
    item = next((f for f in flavors if f["flavor"].strip().casefold() == event["flavor_key"]), None)
    if item is None:
        item = json.loads(event["flavor_json"])
        item["stock"] = 0
        item.pop("preorder_stock_event", None)
        flavors.append(item)
    if int(item.get("preorder_stock_event", 0)) < event["event_id"]:
        item["stock"] = int(item.get("stock", 0) or 0) + event["quantity"]
        # This marker and stock reach disk in the same atomic replacement.
        item["preorder_stock_event"] = event["event_id"]


def apply_preorder_stock():
    """Replay committed receipts/cancellations exactly once into the existing JSON stock."""
    with menu_lock, preorder_db() as db:
        if not db.execute("SELECT 1 FROM preorder_stock_events LIMIT 1").fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        events = db.execute("""
            SELECT e.id AS event_id, e.quantity, l.* FROM preorder_stock_events e
            JOIN preorder_lots l ON l.id=e.lot_id ORDER BY e.id
        """).fetchall()
        if not events:
            return
        catalog = deepcopy(menu)
        for event in events:
            credit_preorder_event(catalog, event)
        save_menu_safely(catalog)
        for event in events:
            credit_preorder_event(menu, event)
        db.execute("DELETE FROM preorder_stock_events WHERE id<=?", (events[-1]["event_id"],))


PREORDER_EDIT = "📝 Редактировать предзаказ"
PREORDER_ANNOUNCE = "📢 Поставка выехала"
PREORDER_RECEIVE = "📦 Доставка прибыла"


def preorder_button(text, data):
    return types.InlineKeyboardButton(text=text, callback_data=data)


def preorder_page(kb, buttons, page, route, controls=None):
    size = ACTUAL_TASTES_PAGE_SIZE
    last = max(0, (len(buttons) - 1) // size)
    page = max(0, min(page, last))
    start = page * size
    for index in range(start, min(start + size, len(buttons))):
        kb.row(buttons[index])
        if controls is not None:
            kb.row(*controls[index])
    preorder_page_arrows(kb, page, last, route)


def preorder_page_arrows(kb, page, last, route):
    arrows = []
    if page:
        arrows.append(preorder_button("◀", f"{route}:{page - 1}"))
    if page < last:
        arrows.append(preorder_button("▶", f"{route}:{page + 1}"))
    if arrows:
        kb.row(*arrows)


def preorder_list_button(chat_id):
    return preorder_button(tr(chat_id, "📋 Мои брони", "📋 My reservations"), "po:list:0")


def preorder_cart_button(chat_id, count):
    return preorder_button(tr(chat_id, f"🛒 Корзина предзаказа · {count} шт.", f"🛒 Preorder cart · {count} pcs"),
                           "po:cart:0")


def add_preorder_cart_button(kb, chat_id):
    with preorder_db() as db:
        count = db.execute("SELECT SUM(quantity) FROM preorder_cart_items WHERE chat_id=?", (chat_id,)).fetchone()[0]
    if count:
        kb.row(preorder_cart_button(chat_id, count))


PREORDER_ITEMS_PER_PAGE = 6


def preorder_item_page(items, page):
    last = max(0, (len(items) - 1) // PREORDER_ITEMS_PER_PAGE)
    page = min(max(page, 0), last)
    start = page * PREORDER_ITEMS_PER_PAGE
    return items[start:start + PREORDER_ITEMS_PER_PAGE], page, last


def preorder_line_text(item):
    amount = format_money(item["quantity"] * item["unit_price"])
    return (f"{html.escape(item['category'][:100])}\n"
            f"{html.escape(item['name'][:120])} × {item['quantity']} · {amount}₺")


def preorder_total_text(chat_id, items):
    amount = format_money(sum(i["quantity"] * i["unit_price"] for i in items))
    return tr(chat_id, f"Сумма: <b>{amount}₺</b>", f"Total: <b>{amount}₺</b>")


preorder_cart_view_locks = tuple(threading.Lock() for _ in range(32))


def preorder_cart_screen(chat_id, call=None, page=0, notice=None):
    # Read after acquiring the view lock so late Telegram edits show current quantities.
    with preorder_cart_view_locks[chat_id % len(preorder_cart_view_locks)]:
        with menu_lock, preorder_db() as db:
            items = preorder_cart_rows(db, chat_id)
        render_cart_contents(chat_id, items, call, preorder=True, page=page, notice=notice)


def preorder_available(db, shipment):
    return db.execute(
        "SELECT 1 FROM preorder_inventory i JOIN preorder_shipments s ON s.id=i.shipment_id "
        "WHERE s.id=? AND s.received_at IS NULL AND i.incoming>i.held LIMIT 1", (shipment,),
    ).fetchone() is not None


def preorder_announce_button(shipment):
    return preorder_button(PREORDER_ANNOUNCE, f"pa:announce:{shipment}")


def preorder_models_screen(chat_id, admin=False, page=0, call=None, expected=None, notice=None):
    kb = types.InlineKeyboardMarkup()
    with menu_lock, preorder_db() as db:
        shipment = open_shipment(db)
        if expected is not None:
            require_open_shipment(db, expected)
        if admin:
            can_announce = preorder_available(db, shipment)
            counts = {}
            for lot in db.execute("SELECT * FROM preorder_lots WHERE shipment_id=? AND incoming>0", (shipment,)):
                name = preorder_model_name(lot)
                counts[name] = counts.get(name, 0) + lot["incoming"]
            buttons = [preorder_button(f"{name[:48]} · {counts.get(name, 0)} шт.",
                                       f"pa:f:{shipment}:{category_token(name)}:0") for name in menu]
            text = "<b>📝 Какие модели в пути?</b>\n\nВыберите модель. Кнопками ➖ и ➕ укажите количество каждого вкуса."
            if not buttons:
                text += "\n\nСначала добавьте модель через /change."
            route = f"pa:models:{shipment}"
        else:
            models = {}
            for lot in db.execute("SELECT * FROM preorder_inventory WHERE shipment_id=? AND incoming>held ORDER BY id",
                                  (shipment,)):
                name, model = preorder_catalog_model(lot)
                prices = models.setdefault((lot["model_key"], name), [])
                prices.append(model.get("price", 0))
            buttons = []
            for (key, name), prices in models.items():
                low, high = min(prices), max(prices)
                price = format_money(low) if low == high else f"{format_money(low)}–{format_money(high)}"
                buttons.append(preorder_button(f"{name} · {price}₺", f"po:f:{shipment}:{key}:0"))
            text = tr(chat_id,
                      "<b>📦 Предзаказ</b>\n\nЗдесь вы можете посмотреть, какие модели и вкусы ожидаются "
                      "в следующей поставке, и заранее забронировать свой любимый вкус.",
                      "<b>📦 Preorder</b>\n\nSee which models and flavors are coming in the next shipment "
                      "and reserve your favorite flavor in advance.")
            if not buttons:
                text += tr(chat_id, "\n\nСейчас нет товаров, доступных для брони.",
                           "\n\nThere are no items available to reserve right now.")
            if notice:
                text = html.escape(notice) + "\n\n" + text
            route = f"po:models:{shipment}"
    preorder_page(kb, buttons, page, route)
    if admin:
        if can_announce:
            kb.row(preorder_announce_button(shipment))
        kb.row(preorder_button("⬅️ В /change", "pa:exit"))
    else:
        add_preorder_cart_button(kb, chat_id)
        kb.row(preorder_list_button(chat_id))
        kb.row(preorder_button(tr(chat_id, "⬅️ Главное меню", "⬅️ Main menu"), "go_back_to_categories"))
    render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)


def preorder_flavors_screen(chat_id, admin, shipment, token, page=0, call=None):
    kb = types.InlineKeyboardMarkup()
    controls = None
    with menu_lock, preorder_db() as db:
        require_open_shipment(db, shipment)
        if admin:
            category = resolve_category(token)
            if category is None:
                raise PreorderError("Модель удалена из каталога.", "The model was removed from the catalog.")
            model_key = preorder_model_key(db, shipment, category)
            lots = {row["flavor_key"]: row for row in db.execute(
                "SELECT * FROM preorder_inventory WHERE shipment_id=? AND model_key=?", (shipment, model_key))}
            can_announce = any(lot["incoming"] > lot["held"] for lot in lots.values())
            buttons = []
            controls = []
            for index, item in enumerate(menu[category].get("flavors", [])):
                name = item["flavor"]
                row = lots.get(name.strip().casefold())
                count = row["incoming"] if row else 0
                held = row["held"] if row else 0
                target = f"{shipment}:{product_token(category, name)}:{index // ACTUAL_TASTES_PAGE_SIZE}"
                info = f"pa:edit:{target}"
                suffix = f" · бронь {held}" if held else ""
                buttons.append(preorder_button(f"{index + 1}. {name[:48]}{suffix}", info))
                controls.append((preorder_button("➖", f"pa:dec:{target}"),
                                 preorder_button(f"{count} шт.", info),
                                 preorder_button("➕", f"pa:inc:{target}")))
            text = (f"<b>{html.escape(category)}</b>\n\n➖ и ➕ меняют количество в пути на одну штуку. "
                    "Каждое нажатие сохраняется сразу. При нуле вкус скрыт из предзаказа.")
            if not buttons:
                text += "\n\nДобавьте вкусы через 📋 Full Flavor List."
            prefix = "pa"
        else:
            rows = db.execute("SELECT * FROM preorder_inventory WHERE shipment_id=? AND model_key=? "
                              "AND incoming>held ORDER BY id", (shipment, token)).fetchall()
            buttons = []
            prices = []
            photo = ""
            for index, lot in enumerate(rows):
                category, model = preorder_catalog_model(lot)
                item = preorder_catalog_flavor(lot, model)
                price = model.get("price", 0)
                prices.append(price)
                if not photo:
                    photo = model.get("photo_url", "")
                free = lot["incoming"] - lot["held"]
                label = catalog_flavor_label(chat_id, category, item, free)
                page_for_lot = index // ACTUAL_TASTES_PAGE_SIZE
                buttons.append(preorder_button(label, f"po:pick:{lot['id']}:{page_for_lot}"))
            prefix = "po"
    if not admin:
        if not buttons:
            return preorder_models_screen(chat_id, call=call)
        text = catalog_category_caption(chat_id, category, min(prices), max(prices))
        text += "\n\n" + tr(chat_id, "Выберите вкус. Рядом указано, сколько штук свободно для брони.",
                            "Choose a flavor. Each button shows how many units you can reserve.")
    preorder_page(kb, buttons, page, f"{prefix}:f:{shipment}:{token}", controls)
    if admin and can_announce:
        kb.row(preorder_announce_button(shipment))
    if not admin:
        add_preorder_cart_button(kb, chat_id)
    kb.row(preorder_button(tr(chat_id, "⬅️ К моделям", "⬅️ Models"), f"{prefix}:home"))
    if admin:
        render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)
    else:
        render_catalog_photo(chat_id, text, kb, photo, call)


preorder_editor_refresh_lock = threading.Lock()


def preorder_quantity_button(call, parts):
    chat_id = call.from_user.id
    try:
        shipment, token, page = int(parts[2]), parts[3], int(parts[4])
        # Old pa:edit buttons reopen this flavor's page with the new controls.
        step = {"inc": 1, "dec": -1, "edit": 0}[parts[1]]
        category, incoming, held = set_preorder_quantity(
            shipment, token, step=step, callback_id=call.id,
        )
    except PreorderError as exc:
        return bot.answer_callback_query(call.id, exc.ru, show_alert=True)
    except (IndexError, ValueError, OverflowError):
        return bot.answer_callback_query(call.id, "Кнопка устарела. Откройте предзаказ заново.", show_alert=True)
    except (OSError, sqlite3.Error) as exc:
        print(f"Preorder quantity update failed: {exc}", flush=True)
        return bot.answer_callback_query(call.id, "Не удалось сохранить количество. Попробуйте ещё раз.", show_alert=True)
    bot.answer_callback_query(call.id, f"В пути: {incoming} шт. · Бронь: {held} шт.")
    # Re-read stock inside the render lock so a slower click cannot redraw an earlier count.
    with preorder_editor_refresh_lock:
        try:
            preorder_flavors_screen(chat_id, True, shipment, category_token(category), page, call)
        except PreorderError:
            preorder_models_screen(chat_id, True, call=call)


def product_quantity_row(kb, quantity, available, route):
    if available <= 1:
        return
    # A nonempty blank label keeps the number centred when an end button is unavailable.
    blank = "\u2800"
    kb.row(preorder_button("➖", route.format(quantity - 1)) if quantity > 1 else preorder_button(blank, "qty:idle"),
           preorder_button(str(quantity), "qty:idle"),
           preorder_button("➕", route.format(quantity + 1)) if quantity < available else preorder_button(blank, "qty:idle"))


@bot.callback_query_handler(func=lambda c: c.data == "qty:idle")
def acknowledge_quantity_label(call):
    bot.answer_callback_query(call.id)


def preorder_quantity_screen(chat_id, lot_id, quantity, request_key, call, page=0):
    with menu_lock, preorder_db() as db:
        lot = available_preorder_lot(db, lot_id)
        category, model = preorder_catalog_model(lot)
        item = dict(preorder_catalog_flavor(lot, model))
        price = model.get("price", 0)
        photo = item.get("photo_url") or model.get("photo_url")
        count, saved = db.execute("""SELECT COALESCE(SUM(quantity),0),
            COALESCE(MAX(CASE WHEN lot_id=? THEN quantity END),0) FROM preorder_cart_items WHERE chat_id=?""",
                                  (lot_id, chat_id)).fetchone()
    free = lot["incoming"] - lot["held"]
    kb = types.InlineKeyboardMarkup()
    quantity = min(max((saved or 1) if quantity is None else quantity, 1), free)
    lines = catalog_flavor_details(chat_id, category, item)
    unit = accepted_price_text(chat_id, price, 1)
    lines.extend([tr(chat_id, f"Цена за штуку: <b>{unit}</b>", f"Unit price: <b>{unit}</b>"),
                  tr(chat_id, f"Свободно для брони: {free} шт.", f"Available to reserve: {free} pcs")])
    if quantity > 1:
        lines.append(tr(chat_id, f"Сумма: <b>{format_money(price * quantity)}₺</b>",
                        f"Total: <b>{format_money(price * quantity)}₺</b>"))
    product_quantity_row(kb, quantity, free, f"po:q:{lot_id}:{{}}:{request_key}:{page}")
    tag = _stable_token(str(price))[:8]
    label = (tr(chat_id, "✅ Сохранить количество", "✅ Save quantity") if saved
             else tr(chat_id, "➕ Добавить в бронь", "➕ Add to reservation"))
    kb.row(preorder_button(label, f"po:add:{lot_id}:{quantity}:{tag}"))
    if count:
        kb.row(preorder_cart_button(chat_id, count))
    else:
        kb.row(preorder_button(tr(chat_id, "✅ Забронировать сейчас", "✅ Reserve now"),
                               f"po:book:{lot_id}:{quantity}:{request_key}:{tag}"))
    kb.row(preorder_button(tr(chat_id, "⬅️ К вкусам", "⬅️ Flavors"),
                           f"po:f:{lot['shipment_id']}:{lot['model_key']}:{page}"))
    render_catalog_photo(chat_id, "\n".join(lines), kb, photo, call)


PREORDER_STATUSES = {
    "reserved": ("В пути", "In transit"),
    "ready": ("Поставка прибыла", "Arrived"),
    "collected": ("Выдана", "Collected"),
    "cancelled": ("Отменена", "Cancelled"),
}


def preorder_reservations_screen(chat_id, page, call):
    kb = types.InlineKeyboardMarkup()
    with preorder_db() as db:
        rows = db.execute("""SELECT r.id,r.status,l.flavor,COUNT(*) AS flavors,SUM(i.quantity) AS quantity
            FROM preorder_reservations r JOIN preorder_lots l ON r.lot_id=l.id
            JOIN preorder_reservation_lines i ON i.reservation_id=r.id
            WHERE r.status IN ('reserved','ready') AND r.chat_id=? GROUP BY r.id ORDER BY r.id DESC""",
                          (chat_id,)).fetchall()
    buttons = []
    for row in rows:
        status = tr(chat_id, *PREORDER_STATUSES[row["status"]])
        label = (row["flavor"][:32] if row["flavors"] == 1 else
                 tr(chat_id, f"Вкусов: {row['flavors']}", f"Flavors: {row['flavors']}"))
        buttons.append(preorder_button(f"#{row['id']} · {label} · {row['quantity']} {tr(chat_id,'шт.','pcs')} · {status}",
                                       f"po:r:{row['id']}"))
    text = tr(chat_id, "📋 Мои брони", "📋 My reservations")
    if not rows:
        text += "\n\n" + tr(chat_id, "Активных броней пока нет.", "There are no active reservations.")
    preorder_page(kb, buttons, page, "po:list")
    kb.row(preorder_button(tr(chat_id, "⬅️ Предзаказ", "⬅️ Preorder"), "po:home"))
    render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)


def preorder_card(chat_id, row, admin, page=0):
    status = tr(chat_id, *PREORDER_STATUSES[row["status"]])
    title = tr(chat_id, "Бронь", "Reservation")
    visible, page, last = preorder_item_page(row["items"], page)
    lines = [f"📦 <b>{title} №{row['id']}</b> · {status}"]
    if last:
        lines.append(tr(chat_id, f"Позиции · стр. {page + 1}/{last + 1}", f"Items · page {page + 1}/{last + 1}"))
    with menu_lock:
        for item in visible:
            category = preorder_model_name(item)
            flavor = catalog_flavor_name(category, json.loads(item["flavor_json"]))
            lines.append(preorder_line_text(dict(item, category=category, name=flavor)))
    lines.append(preorder_total_text(chat_id, row["items"]))
    text = "\n\n".join(lines)
    if admin:
        name = " ".join(x for x in (row["first_name"], row["last_name"]) if x) or str(row["chat_id"])
        text += f'\n\nПокупатель: <a href="tg://user?id={row["chat_id"]}">{html.escape(name)}</a>'
        if row["username"]:
            text += " @" + html.escape(row["username"])
        if row["account_points"] is not None:
            text += f"\n🎁 Баланс покупателя: <b>{int(row['account_points'])}</b> баллов"
    if row["contact"]:
        text += "\n" + tr(chat_id, "Контакт: ", "Contact: ") + html.escape(row["contact"])
    elif admin and row["last_contact"]:
        text += "\nПоследний контакт в профиле: " + html.escape(row["last_contact"][:250])
    return text


def preorder_card_screen(chat_id, admin, reservation_id, call, confirm=None, page=0):
    with preorder_db() as db:
        row = preorder_reservation(db, reservation_id, chat_id, admin)
    route = "pa" if admin else "po"
    kb = types.InlineKeyboardMarkup()
    _, page, last = preorder_item_page(row["items"], page)
    text = preorder_card(chat_id, row, admin, page)
    if confirm and row["status"] in ("reserved", "ready"):
        if confirm == "cancel":
            text += "\n\n" + tr(chat_id, "Отменить эту бронь?", "Cancel this reservation?")
            label = tr(chat_id, "Да, отменить бронь", "Yes, cancel reservation")
        else:
            text += "\n\nТовар передан покупателю?"
            label = "✅ Да, товар выдан"
        kb.row(preorder_button(label, f"{route}:{confirm}:{reservation_id}"))
        kb.row(preorder_button(tr(chat_id, "⬅️ Назад", "⬅️ Back"), f"{route}:r:{reservation_id}"))
    else:
        preorder_page_arrows(kb, page, last, f"{route}:r:{reservation_id}")
        if admin and row["status"] == "ready":
            kb.row(preorder_button("✅ Отметить выданной", f"pa:askgive:{reservation_id}"))
        if row["status"] in ("reserved", "ready"):
            kb.row(preorder_button(tr(chat_id, "Отменить бронь", "Cancel reservation"),
                                   f"{route}:askcancel:{reservation_id}"))
        if not admin:
            kb.row(preorder_list_button(chat_id))
        kb.row(preorder_button(tr(chat_id, "⬅️ Предзаказ", "⬅️ Preorder"), route + ":home"))
    render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)


PREORDER_ANNOUNCEMENT = {
    "ru": (
        "🚚 <b>Поставка выехала!</b>\n\n"
        "Загляните в раздел «Предзаказ», чтобы посмотреть, какие модели и вкусы в пути, "
        "и заранее забронировать любимый вкус.",
        "📦 Открыть предзаказ",
    ),
    "en": (
        "🚚 <b>Our next shipment is on its way!</b>\n\n"
        "Open Preorder to see which models and flavors are coming and reserve your favorite flavor in advance.",
        "📦 Open preorder",
    ),
}
preorder_broadcast_running = threading.Event()


def send_preorder_announcement(call, shipment):
    chat_id = call.from_user.id

    def deliver(recipient, language):
        lang = user_data.get(recipient, {}).get("lang") or language
        text, label = PREORDER_ANNOUNCEMENT.get(lang, PREORDER_ANNOUNCEMENT["ru"])
        kb = types.InlineKeyboardMarkup()
        kb.row(preorder_button(label, f"po:models:{shipment}:0"))
        bot.send_message(recipient, text, parse_mode="HTML", reply_markup=kb)

    try:
        try:
            sent, failed, skipped = broadcast_to_users(
                deliver, still_available=lambda db: preorder_available(db, shipment),
            )
            if sent:
                set_bot_setting("last_preorder_announcement", str(shipment))
            status = "⏹ Рассылка остановлена" if skipped else "✅ Рассылка завершена"
            result = f"<b>{status}</b>\n\nОтправлено — {sent}\nОшибок — {failed}"
            if skipped:
                result += f"\nПропущено — {skipped}\n\nПоставка принята или все вкусы уже забронированы."
        except Exception:
            logging.exception("Preorder announcement interrupted for shipment %s", shipment)
            result = "Рассылка прервалась. Часть пользователей могла получить сообщение."
        kb = types.InlineKeyboardMarkup()
        kb.row(preorder_button("⬅️ К моделям", "pa:home"))
        render_inline_screen(chat_id, result, kb, call, allow_media_edit=False)
    finally:
        preorder_broadcast_running.clear()


def preorder_announcement_action(call, parts):
    """Only a fresh confirmation from the owner's private preview may start a broadcast."""
    chat_id = call.from_user.id
    data = user_data[chat_id]
    sending = parts[1] == "sendnews"
    expired = "Откройте предпросмотр рассылки заново."
    if len(parts) != (4 if sending else 3) or not re.fullmatch(r"[1-9][0-9]{0,17}", parts[2]):
        return bot.answer_callback_query(call.id, expired, show_alert=True)
    shipment = int(parts[2])
    with broadcast_lock:
        if preorder_broadcast_running.is_set():
            return bot.answer_callback_query(call.id, "Рассылка уже идёт.", show_alert=True)
        if data.get("edit_phase") != "choose_action" or (sending and data.get("preorder_preview") != call.data):
            return bot.answer_callback_query(call.id, expired, show_alert=True)
        data.pop("preorder_preview", None)
        with preorder_db() as db:
            if not preorder_available(db, shipment):
                return bot.answer_callback_query(call.id, "В этой поставке нет доступных для брони вкусов.",
                                                 show_alert=True)
            count = db.execute(f"SELECT COUNT(*) FROM ({BROADCAST_RECIPIENTS})").fetchone()[0]
        if not count:
            return bot.answer_callback_query(call.id, "Нет доступных получателей.", show_alert=True)
        if sending:
            preorder_broadcast_running.set()
        else:
            confirm = f"pa:sendnews:{shipment}:{uuid.uuid4().hex[:16]}"
            data["preorder_preview"] = confirm

    if not sending:
        bot.answer_callback_query(call.id)
        text, label = PREORDER_ANNOUNCEMENT.get(data.get("lang"), PREORDER_ANNOUNCEMENT["ru"])
        repeat = get_bot_setting("last_preorder_announcement") == str(shipment)
        warning = "\n⚠️ Об этой поставке уже сообщали." if repeat else ""
        preview = (f"<b>📢 Предпросмотр рассылки</b>\nПолучателей — {count}{warning}\n\n"
                   f"{text}\n\nКнопка «{label}» откроет предзаказ.")
        kb = types.InlineKeyboardMarkup()
        kb.row(preorder_button("✅ Отправить всем повторно" if repeat else "✅ Отправить всем", confirm))
        kb.row(preorder_button("❌ Отмена", "pa:home"))
        return render_inline_screen(chat_id, preview, kb, call, allow_media_edit=False)

    try:
        bot.answer_callback_query(call.id)
        render_inline_screen(chat_id, "⏳ Отправляю уведомления о поставке…", None, call, allow_media_edit=False)
        threading.Thread(target=send_preorder_announcement, args=(call, shipment),
                         name="preorder-announcement", daemon=True).start()
    except Exception:
        preorder_broadcast_running.clear()
        logging.exception("Could not start announcement for shipment %s", shipment)
        bot.send_message(chat_id, "Не удалось начать рассылку. Откройте предзаказ заново.")


def preorder_receipt_screen(chat_id, call=None):
    kb = types.InlineKeyboardMarkup()
    with preorder_db() as db:
        shipment = open_shipment(db)
        total, held = db.execute("SELECT COALESCE(SUM(incoming),0), COALESCE(SUM(held),0) "
                                 "FROM preorder_inventory WHERE shipment_id=?", (shipment,)).fetchone()
    if total:
        text = (f"<b>📦 Принять поставку?</b>\n\nВсего: {total} шт.\n"
                f"По броням: {held} шт.\nВ свободную продажу: {total - held} шт.")
        kb.row(preorder_button("✅ Принять поставку", f"pa:receive:{shipment}"))
    else:
        text = "В поставке пока нет товаров. Выберите модели и добавьте вкусы."
    kb.row(preorder_button("📝 К моделям в пути", "pa:home"))
    kb.row(preorder_button("⬅️ В /change", "pa:exit"))
    render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)


def preorder_notice(chat_id, text, button):
    kb = types.InlineKeyboardMarkup()
    kb.row(button)
    try:
        bot.send_message(chat_id, text, reply_markup=kb)
    except Exception as exc:
        print(f"Preorder notification to {chat_id} failed: {exc}", flush=True)


PREORDER_CANCEL_NOTICE_SECONDS = 10


def preorder_group_keyboard(reservation_id, status, confirm=None, page=0, last=0):
    kb = types.InlineKeyboardMarkup()
    suffix = f":{page}" if page else ""
    if status not in ("reserved", "ready"):
        preorder_page_arrows(kb, page, last, f"pg:page:{reservation_id}")
        if status == "collected":
            kb.row(*point_buttons("reservation", reservation_id))
        return kb if kb.keyboard else None
    if confirm:
        label = "Да, отменить бронь" if confirm == "cancel" else "✅ Да, товар выдан"
        kb.row(preorder_button(label, f"pg:{confirm}:{reservation_id}"),
               preorder_button("Назад", f"pg:back:{reservation_id}{suffix}"))
    else:
        preorder_page_arrows(kb, page, last, f"pg:page:{reservation_id}")
        kb.row(preorder_button("Отменить бронь", f"pg:askcancel:{reservation_id}{suffix}"))
        if status == "ready":
            kb.row(preorder_button("✅ Отметить выданной", f"pg:askgive:{reservation_id}{suffix}"))
        kb.row(*point_buttons("reservation", reservation_id))
    return kb


def preorder_delete_group_message(group_id, message_id, replacement=None):
    try:
        bot.delete_message(group_id, message_id)
        return
    except Exception as exc:
        reason = str(exc).lower()
        if "message to delete not found" in reason:
            return
        if replacement is None or not any(s in reason for s in (
                "can't be deleted", "cannot be deleted", "not enough rights to delete")):
            raise
    # If Telegram refuses deletion, remove the buyer's details and active buttons.
    try:
        bot.edit_message_text(replacement, chat_id=group_id, message_id=message_id, reply_markup=None)
    except Exception as exc:
        if not any(s in str(exc).lower() for s in ("message is not modified", "message to edit not found")):
            raise


# Compare the balance actually displayed with the current account. A change during an
# in-flight Telegram edit leaves the card eligible for the next worker pass.
PREORDER_CARD_CHANGED = """(g.rendered_status IS NOT r.status OR
    (r.status != 'cancelled' AND g.rendered_points IS NOT
        (SELECT COALESCE(u.points,0) FROM users u WHERE u.chat_id=r.chat_id)))"""


def preorder_group_card_tick(reservation_id):
    token = uuid.uuid4().hex
    with preorder_db(write=True) as db:
        job = db.execute(f"""SELECT g.* FROM preorder_group_cards g JOIN preorder_reservations r
            ON r.id=g.reservation_id WHERE g.reservation_id=? AND {PREORDER_CARD_CHANGED}
            AND g.next_attempt_at<=?""", (reservation_id, time.time())).fetchone()
        if not job:
            return
        row = preorder_reservation(db, reservation_id, ADMIN_ID, True)
        db.execute("UPDATE preorder_group_cards SET lease_token=?,next_attempt_at=? WHERE reservation_id=?",
                   (token, time.time() + 120, reservation_id))
    displayed_points = job["rendered_points"]
    group_id, original = job["group_id"], job["message_id"]
    notice, deadline = job["cancel_message_id"], job["cancel_delete_at"]
    rendered, next_attempt = job["rendered_status"], 0
    status = row["status"]
    try:
        if status != "cancelled":
            text = preorder_card(group_id, row, True)
            _, page, last = preorder_item_page(row["items"], 0)
            keyboard = preorder_group_keyboard(reservation_id, status, page=page, last=last)
            if original:
                try:
                    bot.edit_message_text(text, chat_id=group_id, message_id=original,
                                          parse_mode="HTML", reply_markup=keyboard)
                except Exception as exc:
                    if "message to edit not found" in str(exc).lower():
                        original = None
                    elif "message is not modified" not in str(exc).lower():
                        raise
            if not original:
                sent = bot.send_message(group_id, text, parse_mode="HTML", reply_markup=keyboard)
                original = sent.message_id
            rendered = status
            displayed_points = row["account_points"]
        else:
            if not notice:
                actor = "Администратор отменил" if job["cancelled_by"] == "owner" else "Покупатель отменил"
                sent = bot.send_message(group_id, f"❌ {actor} бронь №{reservation_id}.")
                notice, deadline = sent.message_id, time.time() + PREORDER_CANCEL_NOTICE_SECONDS
                # Persist the notice before trying to delete the original card.
                with preorder_db(write=True) as db:
                    updated = db.execute("""UPDATE preorder_group_cards SET cancel_message_id=?,cancel_delete_at=?
                        WHERE reservation_id=? AND lease_token=?""", (notice, deadline, reservation_id, token))
                    if not updated.rowcount:
                        return
            if original:
                preorder_delete_group_message(group_id, original, f"Бронь №{reservation_id} отменена.")
                original = None
            if time.time() < deadline:
                next_attempt = deadline
            else:
                preorder_delete_group_message(group_id, notice, "Бронь отменена.")
                notice, deadline, rendered = None, None, "cancelled"
    except Exception as exc:
        response = getattr(exc, "result_json", None) or {}
        delay = (response.get("parameters") or {}).get("retry_after", 15)
        next_attempt = time.time() + max(1, int(delay))
        print(f"Preorder group card {reservation_id}: {type(exc).__name__}; retry pending", flush=True)
    finally:
        with preorder_db(write=True) as db:
            db.execute("""UPDATE preorder_group_cards SET message_id=?,cancel_message_id=?,cancel_delete_at=?,
                rendered_status=?,rendered_points=?,next_attempt_at=?,lease_token=NULL
                WHERE reservation_id=? AND lease_token=?""",
                       (original, notice, deadline, rendered, displayed_points, next_attempt, reservation_id, token))


def sync_preorder_group_cards(reservation_id=None):
    try:
        if reservation_id is not None:
            preorder_group_card_tick(reservation_id)
            return
        with preorder_db() as db:
            pending = db.execute(f"""SELECT g.reservation_id FROM preorder_group_cards g JOIN preorder_reservations r
                ON r.id=g.reservation_id WHERE {PREORDER_CARD_CHANGED} AND g.next_attempt_at<=?
                ORDER BY g.next_attempt_at, g.reservation_id LIMIT 20""", (time.time(),)).fetchall()
        for job in pending:
            preorder_group_card_tick(job["reservation_id"])
    except sqlite3.Error as exc:
        print(f"Preorder group messages pending: {type(exc).__name__}", flush=True)


def finish_preorder_receipt(chat_id, shipment, call):
    total, held, customers = receive_preorder_shipment(shipment)
    synced = sync_preorder_stock()
    kb = types.InlineKeyboardMarkup()
    kb.row(preorder_button("⬅️ В /change", "pa:exit"))
    text = (f"✅ Поставка принята: {total} шт.\nПо броням: {held} шт.\n"
            f"Для свободной продажи: {total - held} шт.")
    if not synced:
        text += "\nОбновление каталога ожидает повторной записи."
    render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)
    for customer in customers:
        preorder_notice(customer, tr(customer, "📦 Поставка по вашей брони прибыла.",
                                     "📦 Your reserved shipment has arrived."), preorder_list_button(customer))


def sync_preorder_stock():
    try:
        apply_preorder_stock()
        return True
    except (OSError, sqlite3.Error) as exc:
        print(f"Preorder stock update pending: {exc}", flush=True)
        return False


def preorder_booking_action(chat_id, parts, call):
    cart_checkout = parts[1] == "checkout"
    if cart_checkout:
        request_key = parts[2]
        if not re.fullmatch(r"cart-[a-f0-9]{16}", request_key):
            raise ValueError("invalid cart key")
    else:
        lot_id, quantity, request_key, price_tag = int(parts[2]), int(parts[3]), parts[4], parts[5]
        if not re.fullmatch(r"[a-f0-9]{12}", request_key):
            raise ValueError("invalid reservation key")
    # A negative timestamp marks a send in progress. A retry can recover an interrupted send.
    pending = -time.time_ns()
    with menu_lock, preorder_db(write=True) as db:
        previous = db.execute("SELECT id FROM preorder_reservations WHERE chat_id=? AND request_key=?",
                              (chat_id, request_key)).fetchone()
        if not previous:
            if cart_checkout:
                items = checked_preorder_cart(db, chat_id, request_key)
                first = items[0]
                lot_id, quantity = first["lot_id"], first["quantity"]
                price_tag = _stable_token(str(first["unit_price"]))[:8]
            else:
                if db.execute("SELECT 1 FROM preorder_cart_items WHERE chat_id=? LIMIT 1", (chat_id,)).fetchone():
                    raise PreorderCartError("В корзине уже есть позиции. Для этого вкуса выберите «Добавить в бронь».",
                                            "Your cart already has items. Use “Add to reservation” for this flavor.")
                lot, category, model = preorder_quote(db, lot_id, quantity, price_tag)
                flavor = catalog_flavor_name(category, preorder_catalog_flavor(lot, model))
                items = [dict(category=category, name=flavor, quantity=quantity, unit_price=model.get("price", 0))]
            prompted = db.execute("""SELECT 1 FROM preorder_contact_drafts WHERE chat_id=? AND lot_id=? AND quantity=?
                AND request_key=? AND price_tag=? AND (prompt_message_id>0 OR prompt_message_id<=?)""",
                                  (chat_id, lot_id, quantity, request_key, price_tag, pending + 60_000_000_000)).fetchone()
            if prompted:
                return
            db.execute("""INSERT INTO preorder_contact_drafts(chat_id,lot_id,quantity,request_key,price_tag,prompt_message_id)
                VALUES (?,?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET lot_id=excluded.lot_id,quantity=excluded.quantity,
                request_key=excluded.request_key,price_tag=excluded.price_tag,prompt_message_id=excluded.prompt_message_id""",
                       (chat_id, lot_id, quantity, request_key, price_tag, pending))
    if previous:
        return
    visible, _, last = preorder_item_page(items, 0)
    lines = [preorder_line_text(item) for item in visible]
    if last:
        lines.append(tr(chat_id, f"Всего позиций в корзине: {len(items)}.", f"Items in the cart: {len(items)}."))
    if cart_checkout:
        lines.append(preorder_total_text(chat_id, items))
    lines.append(tr(chat_id, "Чтобы подтвердить бронь, отправьте номер телефона или ваш ник в Telegram, например @username.",
                    "To confirm your reservation, send your phone number or Telegram username, for example @username."))
    text = "\n\n".join(lines)
    kb = types.InlineKeyboardMarkup()
    if cart_checkout:
        kb.row(preorder_button(tr(chat_id, "⬅️ В корзину предзаказа", "⬅️ Back to preorder cart"), "po:cart:0"))
    else:
        kb.row(preorder_button(tr(chat_id, "⬅️ К выбору количества", "⬅️ Back to quantity"),
                               f"po:q:{lot_id}:{quantity}:{request_key}"))
    try:
        sent = bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        clear_preorder_draft(chat_id, request_key, pending)
        raise
    with preorder_db(write=True) as db:
        db.execute("""UPDATE preorder_contact_drafts SET prompt_message_id=?
            WHERE chat_id=? AND request_key=? AND prompt_message_id=?""", (sent.message_id, chat_id, request_key, pending))
    disable_inline_keyboard(call)


@bot.message_handler(func=lambda m: m.chat.type == "private", content_types=["text", "contact"])
def handle_preorder_contact(message):
    chat_id = message.chat.id
    with preorder_db() as db:
        if db.execute("SELECT 1 FROM preorder_reservations WHERE chat_id=? AND contact_message_id=?",
                      (chat_id, message.message_id)).fetchone():
            return
        draft = db.execute("SELECT * FROM preorder_contact_drafts WHERE chat_id=?", (chat_id,)).fetchone()
    if not draft:
        return ContinueHandling()
    prompt_id, request_key = draft["prompt_message_id"], draft["request_key"]
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        clear_preorder_draft(chat_id, request_key, prompt_id)
        return ContinueHandling()
    reply = getattr(message, "reply_to_message", None)
    if not prompt_id or prompt_id < 0 or message.message_id <= prompt_id or (reply and reply.message_id != prompt_id):
        return bot.send_message(chat_id, tr(chat_id, "Отправьте контакт в ответ на последнее приглашение к брони.",
                                             "Send your contact in response to the latest reservation prompt."))
    if message.content_type == "contact":
        shared = message.contact
        if shared.user_id and shared.user_id != chat_id:
            return bot.send_message(chat_id, tr(chat_id, "Поделитесь своим контактом или напишите ваш Telegram-ник.",
                                                "Share your own contact or enter your Telegram username."))
        raw = shared.phone_number
    try:
        contact = preorder_contact_value(raw)
    except PreorderError as exc:
        return bot.send_message(chat_id, tr(chat_id, exc.ru, exc.en))
    try:
        reservation_id, created = create_preorder(chat_id, draft["lot_id"], draft["quantity"], request_key,
                                                 draft["price_tag"], contact, from_prompt=prompt_id,
                                                 contact_message_id=message.message_id)
    except PreorderError as exc:
        clear_preorder_draft(chat_id, request_key, prompt_id)
        if request_key.startswith("cart-"):
            return preorder_cart_screen(chat_id, notice=tr(chat_id, exc.ru, exc.en))
        return preorder_models_screen(chat_id, notice=tr(chat_id, exc.ru, exc.en))
    if not created:
        return
    sync_preorder_group_cards(reservation_id)
    preorder_card_screen(chat_id, False, reservation_id, None)
    try:
        bot.delete_message(chat_id, prompt_id)
    except Exception:
        pass


def change_preorder_status(chat_id, admin, reservation_id, action):
    status = "collected" if action == "give" else "cancelled"
    row = update_preorder_reservation(reservation_id, chat_id, admin, status)
    if status == "cancelled" and row["status"] == "ready":
        sync_preorder_stock()
    sync_preorder_group_cards(reservation_id)
    if admin:
        recipient, route = row["chat_id"], "po"
    else:
        recipient, route = ADMIN_ID, "pa"
    status_text = tr(recipient, *PREORDER_STATUSES[status])
    preorder_notice(recipient, tr(recipient, f"Бронь №{reservation_id} · {status_text}",
                                  f"Reservation #{reservation_id} · {status_text}"),
                    preorder_button(tr(recipient, "Открыть бронь", "View reservation"), f"{route}:r:{reservation_id}"))


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("pg:"))
def handle_preorder_group_callback(call):
    group = getattr(getattr(call, "message", None), "chat", None)
    if not is_owner(call.from_user.id) or not group or group.type not in ("group", "supergroup") or group.id != GROUP_CHAT_ID:
        return bot.answer_callback_query(call.id, "Кнопка доступна владельцу в админской группе.", show_alert=True)
    try:
        parts = call.data.split(":")
        action, reservation_id = parts[1], int(parts[2])
        requested_page = int(parts[3]) if len(parts) > 3 else 0
        with preorder_db() as db:
            linked = db.execute("""SELECT r.status FROM preorder_group_cards g JOIN preorder_reservations r
                ON r.id=g.reservation_id WHERE r.id=? AND g.group_id=? AND g.message_id=?""",
                                (reservation_id, group.id, call.message.message_id)).fetchone()
            if not linked or linked["status"] == "cancelled" or (linked["status"] == "collected" and action != "page"):
                raise PreorderError("Эта карточка уже закрыта.", "This reservation is closed.")
            row = preorder_reservation(db, reservation_id, call.from_user.id, True)
        if action in ("askcancel", "askgive", "back", "page"):
            if action == "askgive" and linked["status"] != "ready":
                raise PreorderError("Поставка ещё в пути.", "The shipment is in transit.")
            confirm = action[3:] if action.startswith("ask") else None
            _, page, last = preorder_item_page(row["items"], requested_page)
            keyboard = preorder_group_keyboard(reservation_id, row["status"], confirm, page, last)
            try:
                if action == "page":
                    bot.edit_message_text(preorder_card(group.id, row, True, page), chat_id=group.id,
                                          message_id=call.message.message_id, parse_mode="HTML", reply_markup=keyboard)
                else:
                    bot.edit_message_reply_markup(chat_id=group.id, message_id=call.message.message_id, reply_markup=keyboard)
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
        elif action in ("cancel", "give"):
            bot.answer_callback_query(call.id)
            try:
                change_preorder_status(call.from_user.id, True, reservation_id, action)
            except PreorderError:
                # A second confirmation can arrive after another actor has closed the same reservation.
                pass
            return
        else:
            raise ValueError("invalid action")
    except (IndexError, ValueError, PreorderError) as exc:
        return bot.answer_callback_query(call.id, exc.ru if isinstance(exc, PreorderError) else "Кнопка устарела.",
                                         show_alert=True)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith(("po:", "pa:")))
def handle_preorder_callback(call):
    chat_id = call.from_user.id
    parts = call.data.split(":")
    admin = parts[0] == "pa"
    if admin and reject_stock_admin_callback(call):
        return
    if call.message.chat.type != "private" or call.message.chat.id != chat_id:
        return bot.answer_callback_query(call.id, "Open the bot in private chat.", show_alert=True)
    init_user(chat_id)
    action = parts[1]
    if admin:
        if action in ("announce", "sendnews"):
            return preorder_announcement_action(call, parts)
        user_data[chat_id]["edit_phase"] = "choose_action"
        with broadcast_lock:
            user_data[chat_id].pop("preorder_preview", None)
        if action in ("inc", "dec", "edit"):
            return preorder_quantity_button(call, parts)
    try:
        if not admin and action in ("cqty", "cinc", "cdec", "cremove"):
            try:
                lot_id, page = int(parts[2]), int(parts[4])
                feedback = change_preorder_cart_item(chat_id, lot_id, parts[3], action, call.id)
            except (ValueError, IndexError, OverflowError, PreorderCartError):
                bot.answer_callback_query(call.id, tr(chat_id, "Корзина изменилась.", "Your cart changed."))
                return preorder_cart_screen(chat_id, call)
            bot.answer_callback_query(call.id, feedback)
            if action != "cqty":
                preorder_cart_screen(chat_id, call, page)
            return
        bot.answer_callback_query(call.id)
        if action == "home":
            preorder_models_screen(chat_id, admin, call=call)
        elif action == "models":
            preorder_models_screen(chat_id, admin, int(parts[3]), call, expected=int(parts[2]))
        elif action == "f":
            preorder_flavors_screen(chat_id, admin, int(parts[2]), parts[3], int(parts[4]), call)
        elif admin and action == "exit":
            disable_inline_keyboard(call)
            bot.send_message(chat_id, "Меню /change", reply_markup=edit_action_keyboard())
        elif admin and action == "receive":
            finish_preorder_receipt(chat_id, int(parts[2]), call)
        elif not admin and action in ("pick", "info"):  # Older messages used po:info for the same flavor.
            preorder_quantity_screen(chat_id, int(parts[2]), None, uuid.uuid4().hex[:12], call,
                                     int(parts[3]) if len(parts) > 3 else 0)
        elif not admin and action == "q":
            preorder_quantity_screen(chat_id, int(parts[2]), int(parts[3]), parts[4], call,
                                     int(parts[5]) if len(parts) > 5 else 0)
        elif not admin and action == "cart":
            preorder_cart_screen(chat_id, call, int(parts[2]))
        elif not admin and action in ("clear", "wipe"):
            clear_preorder_cart_screen(chat_id, parts[2], int(parts[3]), call, confirm=action == "wipe")
        elif not admin and action == "add":
            with menu_lock, preorder_db(write=True) as db:
                set_preorder_cart_item(db, chat_id, int(parts[2]), int(parts[3]), parts[4])
            preorder_cart_screen(chat_id, call)
        elif not admin and action == "remove":
            with preorder_db(write=True) as db:
                db.execute("DELETE FROM preorder_cart_items WHERE chat_id=? AND lot_id=? AND edit_key=?",
                           (chat_id, int(parts[2]), parts[3]))
            preorder_cart_screen(chat_id, call, int(parts[4]))
        elif not admin and action in ("book", "checkout"):
            preorder_booking_action(chat_id, parts, call)
        elif action == "list" and admin:
            preorder_models_screen(chat_id, True, call=call)
        elif action == "list":
            preorder_reservations_screen(chat_id, int(parts[2]), call)
        elif action == "r":
            preorder_card_screen(chat_id, admin, int(parts[2]), call, page=int(parts[3]) if len(parts) > 3 else 0)
        elif action == "askcancel" or (admin and action == "askgive"):
            preorder_card_screen(chat_id, admin, int(parts[2]), call, confirm=action[3:])
        elif action == "cancel" or (admin and action == "give"):
            change_preorder_status(chat_id, admin, int(parts[2]), action)
            preorder_card_screen(chat_id, admin, int(parts[2]), call)
        else:
            raise ValueError("unknown preorder action")
    except (PreorderError, ValueError, IndexError) as exc:
        text = (tr(chat_id, exc.ru, exc.en) if isinstance(exc, PreorderError)
                else tr(chat_id, "Кнопка устарела.", "This button has expired."))
        if isinstance(exc, PreorderCartError) or action == "add":
            if action in ("book", "checkout"):
                clear_preorder_draft(chat_id, parts[2] if action == "checkout" else parts[4])
            return preorder_cart_screen(chat_id, call, notice=text)
        kb = types.InlineKeyboardMarkup()
        kb.row(preorder_button(tr(chat_id, "⬅️ Предзаказ", "⬅️ Preorder"), parts[0] + ":home"))
        render_inline_screen(chat_id, text, kb, call, allow_media_edit=False)


# ------------------------------------------------------------------------
#   14. Хендлер /start – регистрация, реферальная система, выбор языка
# ------------------------------------------------------------------------
@ensure_user
@bot.message_handler(commands=['start'])
def cmd_start(message):
    # Пользовательское меню существует только в личном чате. В группах бот
    # полностью игнорирует /start, чтобы не засорять рабочую переписку.
    if message.chat.type != "private":
        return

    chat_id = message.chat.id
    init_user(chat_id)

    if is_owner(chat_id):
        dismiss_private_point_prompt(chat_id)
    # /start возвращает в меню, но не уничтожает уже собранную корзину.
    lang = user_data[chat_id].get("lang")
    existing_cart = list(user_data[chat_id].get("cart", []))
    user_data[chat_id] = {
        "lang": lang,
        "cart": existing_cart,
        "current_category": None,
        "wait_for_points": False,
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
        "wait_for_promo": False,
        "address": "",
        "contact": "",
        "comment": "",
        "pending_discount": 0,
        "pending_points_spent": 0,
        "promo_code": "",
        "promo_discount": 0,
        "temp_total_try": 0,
        "temp_user_points": 0,
        "edit_phase": None,
        "edit_cat": None,
        "edit_flavor": None,
        "edit_index": None,
        "edit_cart_phase": None,
        "awaiting_review_flavor": None,
        "awaiting_review_rating": False,
        "awaiting_review_comment": False,
        "temp_review_flavor": None,
        "temp_review_rating": 0
    }

    # --- регистрация пользователя / обработка referral ---
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT referral_code, referred_by, language FROM users WHERE chat_id = ?",
        (chat_id,),
    )
    row = cur.fetchone()
    is_new_user = row is None
    username, first_name, last_name = telegram_profile_values(message.from_user)
    now = utc_now_iso()

    if is_new_user:
        referred_by = None
        text = message.text or ""

        # если зашёл по ссылке ref
        if "ref=" in text:
            code = text.split("ref=")[1]
            cur.execute("SELECT chat_id FROM users WHERE referral_code = ?", (code,))
            r = cur.fetchone()
            if r:
                referred_by = r[0]

        # генерируем уникальный код
        new_code = generate_ref_code()
        while True:
            cur.execute("SELECT chat_id FROM users WHERE referral_code = ?", (new_code,))
            if cur.fetchone() is None:
                break
            new_code = generate_ref_code()

        cur.execute(
            """
            INSERT INTO users (
                chat_id, points, referral_code, referred_by,
                username, first_name, last_name,
                registered_at, last_seen_at, is_active, status_updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                chat_id, 0, new_code, referred_by,
                username, first_name, last_name,
                now, now, now,
            ),
        )
        conn.commit()

        referral_code = new_code
    else:
        referral_code = row[0]  # уже существующий
        cur.execute(
            """
            UPDATE users
               SET username = ?,
                   first_name = ?,
                   last_name = ?,
                   last_seen_at = ?,
                   is_active = 1,
                   inactive_reason = NULL,
                   status_updated_at = ?
             WHERE chat_id = ?
            """,
            (username, first_name, last_name, now, now, chat_id),
        )
        conn.commit()
        if row[2] in ("ru", "en"):
            user_data[chat_id]["lang"] = row[2]

    cur.close()
    conn.close()

    # --- если язык еще не выбран — показать выбор языка ---
    if user_data[chat_id]["lang"] is None:
        bot.send_message(
            chat_id,
            t(chat_id, "choose_language"),
            reply_markup=get_inline_language_buttons(chat_id)
        )
        return

    # У известного пользователя убираем reply-клавиатуру предыдущего шага.
    # До первого выбора языка её ещё нет, поэтому лишнее русское сообщение
    # перед двуязычным экраном больше не появляется.
    bot.send_message(
        chat_id,
        tr(chat_id, "🔙 Вернулись в главное меню", "🔙 Back to the main menu"),
        reply_markup=types.ReplyKeyboardRemove(),
    )

    # Реферальная карточка показывается один раз при регистрации, а не при
    # каждом возврате через /start.
    if is_new_user:
        send_referral_info(chat_id, referral_code)

    # --- главное меню ---
    show_main_menu(chat_id)

# ------------------------------------------------------------------------
#   15. Callback: выбор языка
# ------------------------------------------------------------------------
@bot.message_handler(commands=['language', 'lang'])
def cmd_language(message):
    chat_id = message.chat.id
    init_user(chat_id)
    user_data[chat_id]["changing_language"] = True
    user_data[chat_id]["language_return"] = "menu"
    bot.send_message(
        chat_id,
        "🌐 Выберите язык / Choose your language:",
        reply_markup=get_inline_language_buttons(
            chat_id,
            include_back=True,
            back_callback="go_back_to_categories",
        ),
    )


@bot.callback_query_handler(func=lambda call: call.data == "change_language")
def handle_change_language(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    user_data[chat_id]["changing_language"] = True
    return_to = user_data[chat_id].get("language_return") or "menu"
    user_data[chat_id]["language_return"] = return_to
    bot.answer_callback_query(call.id)
    bot.send_message(
        chat_id,
        "🌐 Выберите язык / Choose your language:",
        reply_markup=get_inline_language_buttons(
            chat_id,
            include_back=True,
            back_callback="profile" if return_to == "profile" else "go_back_to_categories",
        ),
    )


@ensure_user
@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("set_lang|"))
def handle_set_lang(call):
    chat_id = call.from_user.id
    _, lang_code = call.data.split("|", 1)
    if lang_code not in ("ru", "en"):
        return bot.answer_callback_query(call.id, "Invalid language", show_alert=True)

    init_user(chat_id)
    previous_language = user_data[chat_id].get("lang")
    was_changing = user_data[chat_id].pop("changing_language", False)
    return_to = user_data[chat_id].pop("language_return", "menu")
    user_data[chat_id]["lang"] = lang_code
    save_user_language(chat_id, lang_code)

    initial_selection = previous_language not in ("ru", "en") and not was_changing

    bot.answer_callback_query(call.id, t(chat_id, "lang_set"))
    try:
        bot.edit_message_reply_markup(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=None,
        )
    except Exception:
        pass

    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute("SELECT referral_code FROM users WHERE chat_id = ?", (chat_id,))
    row = cursor_local.fetchone()
    cursor_local.close()
    conn_local.close()

    if initial_selection and row:
        send_referral_info(chat_id, row[0])

    # При первой настройке главное меню отправляется последним сообщением,
    # чтобы оно не оказалось выше реферальной карточки и не потерялось.
    if return_to == "profile" and previous_language in ("ru", "en"):
        show_profile(chat_id, call)
    elif initial_selection:
        show_main_menu(chat_id)
    else:
        show_main_menu(chat_id, call)


# ------------------------------------------------------------------------
#   16. Callback: выбор категории (показываем вкусы)
# ------------------------------------------------------------------------
@ensure_user
@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("category|"))
def handle_category(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    _, token = call.data.split("|", 1)
    cat = resolve_category(token)

    if not cat:
        bot.answer_callback_query(call.id, t(chat_id, "error_invalid"), show_alert=True)
        show_main_menu(chat_id, call)
        return

    bot.answer_callback_query(call.id)
    show_category_screen(chat_id, cat, call)

# ------------------------------------------------------------------------
#   17. Callback: «Назад к моделям»
# ------------------------------------------------------------------------
@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "go_back_to_categories")
def handle_go_back_to_categories(call):
    chat_id = call.from_user.id
    bot.answer_callback_query(call.id)
    data = user_data.get(chat_id, {})
    data.update({
        "wait_for_points": False,
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
        "edit_cart_phase": None,
        "pending_discount": 0,
        "pending_points_spent": 0,
    })
    clear_promo_state(data)
    reset_checkout_destination(data)
    data.pop("return_to_review_after_contact", None)
    data.pop("return_to_review_after_comment", None)
    data.pop("changing_language", None)
    data.pop("language_return", None)
    show_main_menu(chat_id, call)


# ------------------------------------------------------------------------
#   18. Callback: выбор вкуса
# ------------------------------------------------------------------------
def taste_scale_value(item: dict, key: str) -> int:
    """Возвращает безопасное значение шкалы вкуса от 0 до 5."""
    try:
        return max(0, min(int(item.get(key, 0) or 0), 5))
    except (TypeError, ValueError):
        return 0


def catalog_flavor_details(chat_id, cat, item):
    flavor = item["flavor"]
    neon = is_neon_60k(cat)
    language = user_data[chat_id]["lang"]
    if neon and not language:
        language = "ru"
    desc = str(item.get(f"description_{language}", "") or "").strip()
    if not desc:
        fallback_key = "description_en" if language == "ru" else "description_ru"
        desc = str(item.get(fallback_key, "") or "").strip()
    info_ready = bool(item.get("taste_info_ready")) or bool(desc)
    lines = [
        f"<b>{html.escape(neon_flavor_name(item) if neon else str(flavor))}</b>",
        html.escape(str(cat)),
        "",
    ]
    if desc:
        lines.extend([html.escape(desc), ""])
    if neon and (info_ready or neon_rating_text(item, "taste_aroma_intensity")):
        lines.extend(neon_rating_lines(item, language))
        lines.append("")
    elif not neon and info_ready:
        sweet = taste_scale_dots(taste_scale_value(item, "taste_sweetness"))
        cooling = taste_scale_dots(taste_scale_value(item, "taste_cooling"))
        sour = taste_scale_dots(taste_scale_value(item, "taste_sourness"))
        lines.extend([
            tr(chat_id, f"🍬 Сладость: {sweet}", f"🍬 Sweetness: {sweet}"),
            tr(chat_id, f"🧊 Холодок: {cooling}", f"🧊 Cooling: {cooling}"),
            tr(chat_id, f"🍋 Кислинка: {sour}", f"🍋 Sourness: {sour}"),
            "",
        ])
    return lines


@ensure_user
@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith(("product|", "flavor_info|", "pickqty|")))
def handle_flavor(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    parts = call.data.split("|")
    try:
        token = parts[1]
        quantity = int(parts[2]) if parts[0] == "pickqty" else 1
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, t(chat_id, "error_invalid"), show_alert=True)
    resolved = resolve_product(token)
    if not resolved or int(resolved[1].get("stock", 0)) <= 0:
        bot.answer_callback_query(call.id, t(chat_id, "error_out_of_stock" if resolved else "error_invalid"), show_alert=True)
        return recover_catalog_screen(chat_id, call)
    bot.answer_callback_query(call.id)
    render_stock_product(chat_id, token, *resolved, quantity, call)


def save_stock_cart_change(chat_id, new_cart):
    data = user_data[chat_id]
    previous = data["cart"]
    data["cart"] = new_cart
    try:
        save_user_cart(chat_id)
    except Exception:
        data["cart"] = previous
        raise
    data.update({"pending_discount": 0, "pending_points_spent": 0, "wait_for_points": False,
                 "wait_for_address": False, "wait_for_contact": False, "wait_for_comment": False})
    reset_checkout_destination(data)
    clear_promo_state(data)


def stock_selection_price(chat_id, category, flavor):
    return next((i["price"] for i in user_data[chat_id].get("cart", [])
                 if i["category"] == category and i["flavor"] == flavor), menu[category]["price"])


def render_stock_product(chat_id, token, cat, item, quantity, call):
    stock = int(item.get("stock", 0))
    in_cart = cart_quantity(chat_id, cat, item["flavor"])
    available = max(0, stock - in_cart)
    quantity = min(max(1, quantity), available)
    price = stock_selection_price(chat_id, cat, item["flavor"])
    price_all = accepted_price_text(chat_id, price, 1)
    lines = catalog_flavor_details(chat_id, cat, item)
    lines.extend([tr(chat_id, f"Цена: <b>{price_all}</b>", f"Price: <b>{price_all}</b>"),
                  tr(chat_id, f"В наличии: {stock} шт.", f"In stock: {stock} pcs")])
    if in_cart:
        lines.append(tr(chat_id, f"В корзине: {in_cart} шт.", f"In cart: {in_cart} pcs"))
    if quantity > 1:
        lines.append(tr(chat_id, f"Сумма: <b>{format_money(price * quantity)}₺</b>",
                        f"Total: <b>{format_money(price * quantity)}₺</b>"))
    kb = types.InlineKeyboardMarkup(row_width=1)
    product_quantity_row(kb, quantity, available, f"pickqty|{token}|{{}}")
    if available:
        kb.row(preorder_button(f"➕ {t(chat_id, 'add_to_cart')}", f"buy|{token}|{quantity}|{in_cart}"))
    kb.row(preorder_button(nav_text(chat_id, "flavors"), f"category|{category_token(cat)}"))
    count, total = cart_totals(chat_id)
    if count:
        kb.row(preorder_button(tr(chat_id, f"🛒 Корзина · {count} шт. · {format_money(total)}₺",
                                  f"🛒 Cart · {count} pcs · {format_money(total)}₺"), "view_cart"))
    render_catalog_photo(chat_id, "\n".join(lines), kb, item.get("photo_url") or menu[cat].get("photo_url"), call)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "back_to_flavors")
def handle_back_to_flavors(call):
    chat_id = call.from_user.id
    bot.answer_callback_query(call.id)
    cat = user_data.get(chat_id, {}).get("current_category")
    if not cat or cat not in menu:
        bot.send_message(
            chat_id,
            t(chat_id, "choose_category"),
            reply_markup=get_inline_main_menu(chat_id),
        )
        return
    show_category_screen(chat_id, cat, call)

# ------------------------------------------------------------------------
#   19. Callback: добавить в корзину (без изменения stock)
# ------------------------------------------------------------------------
@ensure_user
@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith(("cart_add|", "buy|")))
def handle_add_to_cart(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    parts = call.data.split("|")
    try:
        token = parts[1]
        quantity, expected = (int(parts[2]), int(parts[3])) if parts[0] == "buy" else (1, None)
        if quantity < 1 or quantity > 2**63 - 1:
            raise ValueError
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, t(chat_id, "error_invalid"), show_alert=True)
    with menu_lock:
        resolved = resolve_product(token)
        if not resolved:
            bot.answer_callback_query(call.id, t(chat_id, "error_invalid"), show_alert=True)
            return recover_catalog_screen(chat_id, call)
        cat, item = resolved
        stock = int(item.get("stock", 0))
        current_qty = cart_quantity(chat_id, cat, item["flavor"])
        available = max(0, stock - current_qty)
        if (expected is not None and expected != current_qty) or quantity > available:
            issue = tr(chat_id, f"Корзина или остаток изменились. Можно добавить: {available} шт.",
                        f"Your cart or stock changed. You can add {available} pcs.")
        else:
            issue = None
            price = stock_selection_price(chat_id, cat, item["flavor"])
            added = [{"category": cat, "flavor": item["flavor"], "price": price} for _ in range(quantity)]
            try:
                save_stock_cart_change(chat_id, user_data[chat_id]["cart"] + added)
            except sqlite3.Error:
                return bot.answer_callback_query(call.id, tr(chat_id, "Не удалось сохранить корзину. Попробуйте ещё раз.",
                                                              "Couldn't save your cart. Please try again."), show_alert=True)
    if issue:
        bot.answer_callback_query(call.id, issue, show_alert=True)
        if not stock:
            return recover_catalog_screen(chat_id, call)
        return render_stock_product(chat_id, token, cat, item, quantity, call)
    bot.answer_callback_query(call.id)
    count, total = cart_totals(chat_id)
    total_all = accepted_price_text(chat_id, total, count)
    text = tr(
        chat_id,
        f"<b>✅ Добавлено в корзину</b>\n\n"
        f"{html.escape(cat)}\n{html.escape(str(item['flavor']))}\n\n"
        f"В корзине: {count} шт. на <b>{total_all}</b>",
        f"<b>✅ Added to cart</b>\n\n"
        f"{html.escape(cat)}\n{html.escape(str(item['flavor']))}\n\n"
        f"Cart: {count} pcs totaling <b>{total_all}</b>",
    )
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "➕ Добавить ещё из этой модели", "➕ Add another from this model"),
        callback_data=f"category|{category_token(cat)}",
    ))
    kb.add(types.InlineKeyboardButton(
        text=tr(
            chat_id,
            f"🛒 Открыть корзину · {count} шт. · {format_money(total)}₺",
            f"🛒 Open cart · {count} pcs · {format_money(total)}₺",
        ),
        callback_data="view_cart",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "models"),
        callback_data="go_back_to_categories",
    ))
    render_inline_screen(chat_id, text, kb, call)


@bot.callback_query_handler(
    func=lambda c: c.data and (
        c.data.startswith("flavor|") or c.data.startswith("add_to_cart|")
    )
)
def handle_stale_product_button(call):
    init_user(call.from_user.id)
    bot.answer_callback_query(
        call.id,
        tr(
            call.from_user.id,
            "Эта кнопка устарела. Откройте товар заново.",
            "This button is outdated. Please open the product again.",
        ),
        show_alert=True,
    )
    recover_catalog_screen(call.from_user.id, call)


# ------------------------------------------------------------------------
#   20. Корзина: стабильные ID, + / −, удаление и подтверждение очистки
# ------------------------------------------------------------------------
def get_grouped_cart(chat_id: int) -> list[tuple[tuple[str, str, int | float], int]]:
    grouped = {}
    for item in user_data.get(chat_id, {}).get("cart", []):
        key = (item["category"], item["flavor"], item["price"])
        grouped[key] = grouped.get(key, 0) + 1
    return list(grouped.items())


def find_cart_group(chat_id: int, token: str):
    for (category, flavor, price), qty in get_grouped_cart(chat_id):
        if product_token(category, flavor) == token:
            return category, flavor, price, qty
    return None


def send_cart(chat_id: int, call=None) -> None:
    items = [dict(category=category, name=flavor, unit_price=price, quantity=qty)
             for (category, flavor, price), qty in get_grouped_cart(chat_id)]
    render_cart_contents(chat_id, items, call)


def render_cart_contents(chat_id, items, call, *, preorder=False, page=0, notice=None):
    kb = types.InlineKeyboardMarkup(row_width=4)
    if preorder:
        title = tr(chat_id, "<b>🛒 Корзина предзаказа</b>", "<b>🛒 Preorder cart</b>")
        browse = "po:home"
    else:
        title = tr(chat_id, "<b>🛒 Ваша корзина</b>", "<b>🛒 Your cart</b>")
        browse = "go_back_to_categories"
    lines = [title, ""]
    if notice:
        lines.extend([html.escape(notice), ""])
    if not items:
        lines.append(tr(chat_id, "Корзина пока пуста.", "Your cart is empty."))
        kb.row(preorder_button(tr(chat_id, "➕ Перейти к товарам", "➕ Browse products"), browse))
        if not preorder:
            kb.row(preorder_button(tr(chat_id, "👤 Профиль", "👤 Profile"), "profile"))
        return render_inline_screen(chat_id, "\n".join(lines), kb, call, allow_media_edit=False)

    visible, page, last = preorder_item_page(items, page) if preorder else (items, 0, 0)
    for index, item in enumerate(visible, page * PREORDER_ITEMS_PER_PAGE + 1):
        category, flavor = item["category"], item["name"]
        qty, price = item["quantity"], item["unit_price"]
        display_category = str(category)[:100] if preorder else str(category)
        display_flavor = str(flavor)[:120] if preorder else str(flavor)
        lines.extend([f"<b>{index}. {html.escape(display_category)}</b>", f"   {html.escape(display_flavor)}",
                      f"   {format_money(price)}₺ × {qty} = <b>{format_money(float(price) * qty)}₺</b>"])
        if preorder:
            action = f"po:c{{}}:{item['lot_id']}:{item['edit_key']}:{page}"
            if qty > item["free"]:
                lines.append(tr(chat_id, f"Свободно сейчас: {item['free']} шт.", f"Available now: {item['free']} pcs"))
        else:
            action = f"cart_{{}}|{product_token(category, flavor)}"
        lines.append("")
        label = f"{index}. {flavor}"
        kb.row(preorder_button(label if len(label) <= 48 else label[:45] + "…", action.format("qty")))
        kb.row(preorder_button("➖", action.format("dec")),
               preorder_button(tr(chat_id, f"{qty} шт.", f"{qty} pcs"), action.format("qty")),
               preorder_button("➕", action.format("inc")), preorder_button("🗑", action.format("remove")))
    if last:
        preorder_page_arrows(kb, page, last, "po:cart")

    qty = sum(i["quantity"] for i in items)
    total = sum(float(i["unit_price"]) * i["quantity"] for i in items)
    total_all = accepted_price_text(chat_id, total, qty)
    amount_label = tr(chat_id, "Сумма брони", "Reservation total") if preorder else tr(chat_id, "К оплате", "Amount due")
    lines.extend([tr(chat_id, f"Всего: {qty} шт.", f"Items: {qty} pcs"), f"<b>{amount_label}: {total_all}</b>"])
    cart_key = preorder_cart_key(items) if preorder else None
    if preorder and any(i["quantity"] > i["free"] for i in items):
        lines.append(tr(chat_id, "Измените количество или уберите недоступный вкус.",
                        "Adjust the quantity or remove the unavailable flavor."))
    else:
        kb.row(preorder_button(tr(chat_id, f"✅ Оформить · {format_money(total)}₺", f"✅ Checkout · {format_money(total)}₺"),
                               f"po:checkout:{cart_key}" if preorder else "finish_order"))
    kb.row(preorder_button(tr(chat_id, "➕ Продолжить покупки", "➕ Continue shopping"), browse))
    kb.row(preorder_button(tr(chat_id, "🗑 Очистить корзину", "🗑 Clear cart"),
                           f"po:clear:{cart_key}:{page}" if preorder else "clear_cart"))
    render_inline_screen(chat_id, "\n".join(lines), kb, call, allow_media_edit=False)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "view_cart")
def handle_view_cart(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)
    send_cart(chat_id, call)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "back_to_cart")
def handle_back_to_cart(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)
    data = user_data[chat_id]
    data.update({
        "wait_for_points": False,
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
        "pending_discount": 0,
        "pending_points_spent": 0,
    })
    clear_promo_state(data)
    reset_checkout_destination(data)
    data.pop("return_to_review_after_contact", None)
    data.pop("return_to_review_after_comment", None)
    send_cart(chat_id, call)


@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith(
        ("cart_inc|", "cart_dec|", "cart_remove|", "cart_qty|")
    )
)
def handle_cart_action(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    action, token = call.data.split("|", 1)
    with menu_lock:
        group = find_cart_group(chat_id, token)
        if group is None:
            feedback = tr(chat_id, "Эта позиция уже изменилась.", "This cart item has changed.")
        else:
            category, flavor, price, qty = group
            cart = user_data[chat_id]["cart"]
            if action == "cart_qty":
                return bot.answer_callback_query(call.id, tr(chat_id, f"В корзине: {qty} шт.", f"In cart: {qty} pcs"))
            if action == "cart_inc":
                resolved = resolve_product(token)
                stock = int(resolved[1].get("stock", 0)) if resolved else 0
                if cart_quantity(chat_id, category, flavor) >= stock:
                    return bot.answer_callback_query(call.id, tr(chat_id, f"Доступно только {stock} шт.",
                                                                   f"Only {stock} pcs are available."), show_alert=True)
                new_cart = cart + [dict(category=category, flavor=flavor, price=price)]
                feedback = tr(chat_id, "Добавлено", "Added")
            elif action == "cart_dec":
                index = next(i for i, item in enumerate(cart) if item["category"] == category and item["flavor"] == flavor)
                new_cart = cart[:index] + cart[index + 1:]
                feedback = tr(chat_id, "Количество уменьшено", "Quantity decreased")
            else:
                new_cart = [item for item in cart if (item["category"], item["flavor"]) != (category, flavor)]
                feedback = tr(chat_id, "Позиция удалена", "Item removed")
            save_stock_cart_change(chat_id, new_cart)
    bot.answer_callback_query(call.id, feedback, show_alert=group is None)
    send_cart(chat_id, call)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "clear_cart")
def handle_clear_cart(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)
    count, total = cart_totals(chat_id)
    if not count:
        send_cart(chat_id, call)
        return

    total_all = accepted_price_text(chat_id, total, count)
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(
            text=tr(chat_id, "Да, очистить", "Yes, clear it"),
            callback_data="clear_cart_confirm",
        ),
        types.InlineKeyboardButton(
            text=tr(chat_id, "Отмена", "Cancel"),
            callback_data="clear_cart_cancel",
        ),
    )
    render_inline_screen(
        chat_id,
        tr(
            chat_id,
            f"<b>Очистить корзину?</b>\n\nБудут удалены все {count} шт. на сумму <b>{total_all}</b>.",
            f"<b>Clear your cart?</b>\n\nAll {count} items totaling <b>{total_all}</b> will be removed.",
        ),
        kb,
        call,
        allow_media_edit=False,
    )


@bot.callback_query_handler(func=lambda call: call.data == "clear_cart_confirm")
def handle_clear_cart_confirm(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    with menu_lock:
        save_stock_cart_change(chat_id, [])
    bot.answer_callback_query(call.id, tr(chat_id, "Корзина очищена", "Cart cleared"))
    send_cart(chat_id, call)


@bot.callback_query_handler(func=lambda call: call.data == "clear_cart_cancel")
def handle_clear_cart_cancel(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)
    send_cart(chat_id, call)


@bot.callback_query_handler(
    func=lambda call: call.data and (
        call.data.startswith("remove_item|") or call.data.startswith("edit_item|")
    )
)
def handle_stale_cart_button(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(
        call.id,
        tr(
            chat_id,
            "Эта кнопка корзины устарела. Откройте корзину снова.",
            "This cart button is outdated. Please open your cart again.",
        ),
        show_alert=True,
    )
    send_cart(chat_id, call)


def checkout_conversion_text(chat_id: int, total_after: int | float, qty: int) -> str:
    rates = fetch_rates()
    if not all(rates.get(code, 0) for code in ("RUB", "USD", "EUR", "UAH")):
        return tr(
            chat_id,
            " (≈ ₽—, €—, $—, ₴—; курсы временно недоступны)",
            " (≈ ₽—, €—, $—, ₴—; rates temporarily unavailable)",
        )
    rub = round(total_after * rates["RUB"] + 500 * qty, 2)
    usd = round(total_after * rates["USD"] + 2 * qty, 2)
    eur = round(total_after * rates["EUR"] + 2 * qty, 2)
    uah = round(total_after * rates["UAH"] + 350 * qty, 2)
    return (
        f" (≈ {format_money(rub)}₽, "
        f"€{format_money(eur)}, "
        f"${format_money(usd)}, "
        f"₴{format_money(uah)})"
    )


def accepted_price_text(chat_id: int, total_try: int | float, qty: int) -> str:
    """Цена в лирах и во всех валютах, которые принимает магазин."""
    return (
        f"{format_money(total_try)}₺"
        f"{checkout_conversion_text(chat_id, total_try, max(int(qty), 0))}"
    )


def current_checkout_amount(chat_id: int) -> tuple[int | float, int]:
    """Текущая сумма к оплате с учётом промокода и выбранных баллов."""
    data = user_data.get(chat_id, {})
    cart = data.get("cart", [])
    total_before = sum(float(item.get("price", 0) or 0) for item in cart)
    promo_code = normalize_promo_code(data.get("promo_code", ""))
    promo_discount = (
        min(max(int(data.get("promo_discount", 0) or 0), 0), int(total_before))
        if promo_code else 0
    )
    available_after_promo = max(int(total_before) - promo_discount, 0)
    points_spent = min(
        max(int(data.get("pending_points_spent", 0) or 0), 0),
        available_after_promo,
    )
    return max(total_before - promo_discount - points_spent, 0), len(cart)


def current_checkout_price_text(chat_id: int) -> str:
    """Готовая однострочная цена текущего заказа во всех валютах."""
    total_after, qty = current_checkout_amount(chat_id)
    return accepted_price_text(chat_id, total_after, qty)


def stored_order_price_text(chat_id: int, order_id: int) -> str:
    """Однострочная цена уже сохранённого заказа во всех валютах."""
    row = payment_order_target(order_id)
    if not row:
        return ""
    try:
        items = json.loads(row[2] or "[]")
        qty = max(len(items), 1)
    except (json.JSONDecodeError, TypeError):
        qty = 1
    return accepted_price_text(chat_id, float(row[1] or 0), qty)


def checkout_search_enabled():
    return CHECKOUT_PLACES_ENABLED and bool(GOOGLE_MAPS_API_KEY)


def checkout_pin(address):
    """Only a usable, unambiguous destination pin, never a viewport or a Maps homepage."""
    value = str(address or "").strip()
    if not value or len(value) > 512 or value.startswith("/") or value.count("://") > 1:
        return None
    if "://" in value:
        if not re.fullmatch(
            r"(?:[^\n<>]+\n)?(?:🌍\s*)?https?://(?:maps\.google\.com/|(?:www\.)?google\.com/maps(?:/|\?))[^\s<>]+",
            value, re.I,
        ):
            return None
    elif "." not in value:
        # Two integers such as '12,30' can be a time or a price.
        return None
    point = delivery_address_coordinates(value)
    return point if point and point != (0.0, 0.0) else None


def checkout_pin_text(lat, lon, venue=None):
    point = delivery_coordinates(lat, lon)
    if not point or point == (0.0, 0.0):
        return ""
    lat, lon = point
    pin = f"🌍 https://maps.google.com/?q={lat},{lon}"
    if venue:
        label = " ".join(f"{venue.title}, {venue.address}".split())[:340]
        if label and "://" not in label and not label.startswith("/"):
            pin = label + "\n" + pin
    return pin if checkout_pin(pin) else ""


def checkout_address_query(value):
    """Filter commands, placeholders and personal contacts before any place search."""
    raw = str(value or "").strip()
    if len(raw) > 300 or "\x00" in raw:
        return ""
    text = " ".join(raw.split())
    if not 3 <= len(text) <= 300 or any(ch in text for ch in ("@", "<", ">", "\\", "\u200b", "\ufeff")):
        return ""
    if re.search(r"(?:^|\s)/\S|://|(?:^|\s)(?:www\.|t\.me/|maps\.|goo\.gl/)|\b[\w-]+\.[a-z]{2,}\b", _address_spacing(text), re.I):
        return ""
    if re.search(r"(?:\+?\d[ -]?){9,}", text) or re.fullmatch(r"[\W\d_]+", text):
        return ""
    letters = "".join(c for c in text.casefold() if c.isalpha())
    if len(letters) < 3 or len(set(letters)) < 2 or letters in {
        "тест", "нет", "незнаю", "вкомментарии", "вкомментариях", "смкомментарий", "адрес",
        "безкомментария", "выбратьточкунакарте", "поделитьсягеопозицией", "ввестиадрес",
        "test", "none", "null", "help", "address", "nocomment", "seecomment",
        "sharelocation", "chooseonmap", "enteraddress", "поканезнаюгдебуду", "idontknowwhereillbeyet",
    }:
        return ""
    return text


def reset_checkout_destination(data):
    data.pop("address_candidate", None)
    data.pop("choosing_saved_delivery", None)
    data.pop("return_to_review_after_address", None)
    data.update(address="", address_place_id=None, confirmed_place=None, manual_address=None,
                delivery_deferred=False, delivery_used_saved=False)


# Internal reasons only. They are never added to the saved address or user receipt.
ADDRESS_ISSUES = {
    "not_found": "Адрес не найден в Google Maps.",
    "uncertain": "Точный адрес не найден в Google Maps.",
    "unavailable": "Не удалось проверить адрес в Google Maps.",
    "customer": "Клиент оставил свой адрес без подтверждения точки.",
}


def manual_address_issue(data):
    entry = data.get("manual_address")
    if (isinstance(entry, tuple) and len(entry) == 2 and entry[0] == data.get("address")
            and entry[1] in ADDRESS_ISSUES):
        return entry[1]
    return None


def verified_checkout_address(data):
    """A valid checkout may have a pin, a confirmed place, manual text or explicit deferral."""
    if data.get("wait_for_address"):
        return None
    address = str(data.get("address") or "").strip()
    place_id = data.get("address_place_id")
    if data.get("manual_address") is not None:
        if (manual_address_issue(data) and not data.get("delivery_deferred")
                and not place_id and not data.get("confirmed_place")
                and checkout_address_query(address) and not checkout_pin(address)):
            return address, None
        return None
    if data.get("delivery_deferred") is True:
        return (None, None) if not (address or place_id or data.get("confirmed_place")) else None
    if not place_id and delivery_in_zone(checkout_pin(address)):
        return address, None
    # The checked coordinates stay in this checkout, bound to the confirmed result.
    confirmed = data.get("confirmed_place")
    if (place_id and address and isinstance(confirmed, tuple) and len(confirmed) == 3
            and confirmed[:2] == (address, place_id) and checkout_address_query(address) == address
            and delivery_in_zone(confirmed[2])):
        return address, place_id
    return None


def prompt_checkout_address(chat_id, *, call=None, reason="", editing=False):
    data = user_data[chat_id]
    if editing:
        data.pop("address_candidate", None)
        data.pop("choosing_saved_delivery", None)
        data["return_to_review_after_address"] = True
    else:
        reset_checkout_destination(data)
    data.update(wait_for_address=True, wait_for_contact=False, wait_for_comment=False,
                wait_for_promo=False, wait_for_points=False)
    if call:
        disable_inline_keyboard(call)
    title = tr(chat_id, "<b>1/3 · Доставка</b>", "<b>1/3 · Delivery</b>")
    instructions = tr(
        chat_id,
        "Отправьте геопозицию или напишите адрес: район, улицу, дом и квартиру. "
        "Можно указать название отеля или ЖК.",
        "Send a map pin or type the district, street, building and apartment. "
        "You can also enter a hotel or residence name.",
    )
    if checkout_search_enabled():
        instructions += tr(
            chat_id,
            "\n\nЕсли появится точка Google Maps, проверьте её. "
            "Если место не то, нажмите «Оставить мой адрес».",
            "\n\nIf a Google Maps result appears, check it. "
            "If it's wrong, tap “Keep my address”.",
        )
    instructions += tr(chat_id, "\n\nВремя, подъезд и этаж можно добавить в комментарии.",
                       "\n\nYou can add the delivery time, entrance and floor in the comment.")
    text = "\n\n".join(part for part in (title, reason, instructions) if part)
    bot.send_message(chat_id, text, reply_markup=address_keyboard(chat_id, "review" if editing else "cart"))


def checkout_address_required(chat_id, call=None):
    data = user_data[chat_id]
    editing = bool(data.get("return_to_review_after_address"))
    prompt_checkout_address(
        chat_id, call=call, editing=editing,
        reason=tr(chat_id, "📍 Укажите место или нажмите «Пока не знаю, где буду».",
                  "📍 Send a location or tap “I don’t know where I’ll be yet”."),
    )


def checkout_place_url(address, place_id):
    return "https://www.google.com/maps/search/?" + urlencode({
        "api": 1, "query": delivery_search_query(address)[:160], "query_place_id": place_id,
    })


def delivery_precise_place(query):
    place = delivery_lookup_place(query, checkout=True)
    return place, delivery_place_point(place)


def lookup_checkout_address(chat_id, query, *, saved_contact=None, saved_place_id=None, original=None):
    """Search once. Unresolved text remains the customer's own, never a guessed pin."""
    data = user_data[chat_id]
    raw = str(original if original is not None else query).strip()
    if (not data.get("wait_for_address") or not data.get("cart") or data.get("order_processing")):
        return
    if not query or checkout_address_query(raw) != query or checkout_pin(raw):
        return checkout_address_required(chat_id)
    token = uuid.uuid4().hex[:16]
    data["address_candidate"] = {"token": token}
    now = time.monotonic()
    recent = [stamp for stamp in data.get("address_search_times", []) if now - stamp < 60]
    error = None
    if not checkout_search_enabled() or len(recent) >= 6:
        error = "search_skipped"
    else:
        data["address_search_times"] = recent + [now]
        try:
            place, point = delivery_precise_place(query)
        except DeliveryRoutesError as exc:
            error = exc.code
    # Ignore old HTTP replies after edits, navigation or a newer pin.
    if (user_data.get(chat_id) is not data or not data.get("wait_for_address")
            or not data.get("cart") or data.get("order_processing")
            or data.get("address_candidate", {}).get("token") != token):
        return
    if error:
        if error == "outside_zone":
            return prompt_checkout_address(chat_id, reason=delivery_zone_error(chat_id),
                                           editing=bool(data.get("return_to_review_after_address")))
        issue = {"places_not_found": "not_found", "places_mismatch": "uncertain"}.get(error, "unavailable")
        if issue == "unavailable" and error != "search_skipped":
            print(f"Checkout address lookup: {error}", flush=True)
        return accept_checkout_address(chat_id, raw, manual_issue=issue, saved_contact=saved_contact)
    if saved_place_id == place["id"]:
        return accept_checkout_address(chat_id, query, place_id=place["id"], place_point=point,
                                       saved_contact=saved_contact)
    display = place.get("displayName") or {}
    name = display.get("text") if isinstance(display, dict) else ""
    formatted = place["formattedAddress"]
    data["address_candidate"] = {"token": token, "query": query, "raw": raw,
                                 "place_id": place["id"], "contact": saved_contact, "point": point}
    title = tr(chat_id, "📍 Доставить сюда?", "📍 Deliver here?")
    details = [str(name or "").strip(), formatted.strip()]
    description = "\n".join(html.escape(line[:400]) for line in dict.fromkeys(details) if line)
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        types.InlineKeyboardButton(tr(chat_id, "🗺 Открыть в Google Maps", "🗺 Open in Google Maps"),
                                   url=checkout_place_url(query, place["id"])),
        types.InlineKeyboardButton(tr(chat_id, "✅ Доставить сюда", "✅ Deliver here"),
                                   callback_data=f"addr:ok:{token}"),
        types.InlineKeyboardButton(tr(chat_id, "📝 Оставить мой адрес", "📝 Keep my address"),
                                   callback_data=f"addr:text:{token}"),
        types.InlineKeyboardButton(tr(chat_id, "✏️ Изменить адрес", "✏️ Change address"),
                                   callback_data=f"addr:edit:{token}"),
    )
    bot.send_message(chat_id, f"<b>{title}</b>\n\n{description}\n\nGoogle Maps", reply_markup=kb)


@bot.callback_query_handler(func=lambda call: (call.data or "").startswith("addr:"))
def handle_checkout_place(call):
    chat_id = call.from_user.id
    data = user_data.get(chat_id, {})
    candidate = data.get("address_candidate", {})
    valid = (call.message and call.message.chat.id == chat_id and data.get("wait_for_address")
             and data.get("cart") and candidate.get("place_id")
             and not data.get("order_processing")
             and call.data in ("addr:ok:" + candidate["token"], "addr:edit:" + candidate["token"],
                               "addr:text:" + candidate["token"]))
    if not valid or data.pop("address_candidate", None) is not candidate:
        return bot.answer_callback_query(call.id, tr(chat_id, "Этот выбор устарел.", "This selection has expired."))
    bot.answer_callback_query(call.id)
    disable_inline_keyboard(call)
    if call.data.startswith("addr:edit:"):
        return prompt_checkout_address(chat_id, editing=bool(data.get("return_to_review_after_address")))
    if call.data.startswith("addr:text:"):
        return accept_checkout_address(chat_id, candidate["raw"], manual_issue="customer",
                                       saved_contact=candidate["contact"])
    accept_checkout_address(chat_id, candidate["query"], place_id=candidate["place_id"],
                            place_point=candidate["point"], saved_contact=candidate["contact"])


ADDRESS_PAGE_SIZE = 5


def _saved_destination(address, place_id):
    """Check stored data locally; an old place ID by itself is never proof of a location."""
    address = str(address or "").strip()
    point = checkout_pin(address)
    if point:
        return (address, None) if delivery_in_zone(point) else None
    if checkout_address_query(address):
        return address, place_id
    return None


def _destination_key(address):
    point = checkout_pin(address)
    if point:
        return point
    # Keep building and unit numbers, unlike the query sent to Maps.
    text = " ".join(address.lstrip("📍📌 ").split()).casefold()
    return unicodedata.normalize("NFC", text.replace("i\u0307", "i"))


def saved_delivery_options(chat_id):
    """Latest delivery first. Do not copy addresses or contacts into another table."""
    history = []
    seen = set()
    with preorder_db() as db:
        profile = db.execute(
            "SELECT last_address, last_contact, last_place_id FROM users WHERE chat_id = ?", (chat_id,),
        ).fetchone()
        rows = db.execute(
            """SELECT order_id, delivery_address, delivery_place_id, delivery_address_issue
                 FROM orders
                WHERE chat_id = ? AND COALESCE(delivery_deferred, 0) = 0
                  AND delivery_address IS NOT NULL
                  AND (order_status = 'delivered'
                       OR (order_status = 'active' AND NULLIF(delivered_at, '') IS NOT NULL))
                ORDER BY delivered_at DESC, order_id DESC""",
            (chat_id,),
        )
        for row in rows:
            saved = _saved_destination(row["delivery_address"],
                                       None if row["delivery_address_issue"] else row["delivery_place_id"])
            if not saved:
                continue
            key = _destination_key(saved[0])
            if key not in seen:
                seen.add(key)
                history.append((row["order_id"], *saved))

    contact = str(profile["last_contact"] or "").strip() if profile else ""
    last = history[0] if history else None
    # Some older profiles predate the address columns in orders.
    if not last and profile:
        saved = _saved_destination(profile["last_address"], profile["last_place_id"])
        if saved:
            last = (None, *saved)
    return last, contact, history


def _saved_address_label(chat_id, address):
    """Full HTML label for the message and a short, single-line button caption."""
    point = checkout_pin(address)
    if point:
        label = address.partition("\n")[0] if "\n" in address else ""
        name = " ".join(label.split()) or tr(chat_id, "Точка на карте", "Map pin")
        coords = f"{point[0]:.5f}, {point[1]:.5f}"
        url = google_maps_url(f"{point[0]},{point[1]}")
        full = f'<a href="{html.escape(url, quote=True)}">{html.escape(name)} · {coords}</a>'
        short = name if label else coords
    else:
        short = " ".join(address.lstrip("📍📌 ").split())
        full = html.escape(short)
    return full, short if len(short) <= 32 else short[:30].rstrip() + "…"


def show_saved_delivery(chat_id, call=None, *, page=None):
    """One private, replaceable screen. Only offer actions for the visible page."""
    data = user_data[chat_id]
    last, contact, history = saved_delivery_options(chat_id)
    if not last:
        prompt_checkout_address(chat_id, call=call)
        return False

    kb = types.InlineKeyboardMarkup(row_width=1)
    token = uuid.uuid4().hex[:16]
    choices = {}

    def button(text, action, value=None):
        # The callback contains no address, phone number or raw order identifier.
        key = f"saved:{token}:{len(choices)}"
        choices[key] = (action, value)
        return types.InlineKeyboardButton(text, callback_data=key)

    lines = [tr(chat_id, "<b>1/3 · Доставка</b>", "<b>1/3 · Delivery</b>"), ""]
    if page is None:
        lines.extend([tr(chat_id, "Последний адрес:", "Last address:"),
                      "📍 " + _saved_address_label(chat_id, last[1])[0]])
        kb.add(button(tr(chat_id, "✅ Использовать последний адрес", "✅ Use last address"), "last", last))
        kb.add(button(tr(chat_id, "📋 Посмотреть предыдущие адреса", "📋 View previous addresses"), "page", 0))
    else:
        pages = max(1, (len(history) + ADDRESS_PAGE_SIZE - 1) // ADDRESS_PAGE_SIZE)
        page = min(page, pages - 1)
        start = page * ADDRESS_PAGE_SIZE
        heading = tr(chat_id, "<b>Предыдущие адреса</b>", "<b>Previous addresses</b>")
        lines.append(heading + (f" · {page + 1}/{pages}" if pages > 1 else ""))
        if not history:
            lines.append(tr(chat_id, "Здесь появятся адреса доставленных заказов.",
                            "Addresses from completed deliveries will appear here."))
        for number, entry in enumerate(history[start:start + ADDRESS_PAGE_SIZE], start + 1):
            full, short = _saved_address_label(chat_id, entry[1])
            lines.append(f"\n<b>{number}.</b> {full}")
            kb.add(button(f"{number}. {short}", "pick", entry))
        arrows = []
        if page:
            arrows.append(button(tr(chat_id, "‹ Предыдущие", "‹ Previous"), "page", page - 1))
        if page + 1 < pages:
            arrows.append(button(tr(chat_id, "Следующие ›", "Next ›"), "page", page + 1))
        if arrows:
            kb.row(*arrows)

    if contact:
        lines.append("\n📱 " + tr(chat_id, "Контакт: ", "Contact: ") + html.escape(contact[:100]))
    kb.add(button(tr(chat_id, "✏️ Ввести новые данные", "✏️ Enter new details"), "new"))
    if page is not None:
        kb.add(button(tr(chat_id, "⬅️ Назад к доставке", "⬅️ Back to delivery"), "page"))
    else:
        kb.add(types.InlineKeyboardButton(nav_text(chat_id, "cart"), callback_data="back_to_cart"))
        kb.add(types.InlineKeyboardButton(nav_text(chat_id, "menu"), callback_data="go_back_to_categories"))
    data["choosing_saved_delivery"] = choices
    render_inline_screen(chat_id, "\n".join(lines), kb, call, allow_media_edit=False)
    return True


def ask_saved_or_new_delivery_data(
    chat_id: int,
    total_try: int,
    points_to_spend: int = 0,
    call=None,
) -> bool:
    if call and (not call.message or call.message.chat.id != chat_id
                 or getattr(call.message.chat, "type", "private") != "private"):
        return False
    data = user_data[chat_id]
    reset_checkout_destination(data)
    data.update(contact="", comment="", wait_for_points=False, wait_for_address=False,
                wait_for_contact=False, wait_for_comment=False, checkout_total_try=total_try)
    return show_saved_delivery(chat_id, call)


# ------------------------------------------------------------------------
#   24. Начало checkout и выбор баллов на финальном экране
# ------------------------------------------------------------------------
def checkout_points_state(chat_id: int) -> tuple[int, int, int]:
    """Возвращает баланс, максимум для списания и сумму товаров."""
    data = user_data.get(chat_id, {})
    total_try = int(sum(float(item.get("price", 0)) for item in data.get("cart", [])))
    promo_discount = (
        min(int(data.get("promo_discount", 0) or 0), total_try)
        if normalize_promo_code(data.get("promo_code", ""))
        else 0
    )
    connection = get_db_connection()
    cursor = connection.cursor()
    cursor.execute("SELECT points FROM users WHERE chat_id = ?", (chat_id,))
    row = cursor.fetchone()
    cursor.close()
    connection.close()
    user_points = int(row[0]) if row else 0
    max_points = min(user_points, max(total_try - promo_discount, 0))
    return user_points, max_points, total_try


def show_points_choice(chat_id: int, call=None) -> None:
    user_points, max_points, total_try = checkout_points_state(chat_id)
    data = user_data[chat_id]
    selected_points = min(
        int(data.get("pending_points_spent", 0) or 0),
        max_points,
    )
    data.update({
        "wait_for_points": False,
        "temp_total_try": total_try,
        "temp_user_points": user_points,
        "pending_discount": selected_points,
        "pending_points_spent": selected_points,
    })
    price_all = current_checkout_price_text(chat_id)
    selected_line = tr(
        chat_id,
        f"\nСейчас выбрано: <b>{selected_points}</b> баллов.",
        f"\nCurrently selected: <b>{selected_points}</b> points.",
    ) if selected_points else ""
    text = tr(
        chat_id,
        "<b>🎁 Баллы для заказа</b>\n\n"
        f"К оплате сейчас: <b>{price_all}</b>\n\n"
        f"Баланс: {user_points}\n"
        f"Можно списать до <b>{max_points}</b> баллов."
        f"{selected_line}",
        "<b>🎁 Points for this order</b>\n\n"
        f"Amount due now: <b>{price_all}</b>\n\n"
        f"Balance: {user_points}\n"
        f"You can use up to <b>{max_points}</b> points."
        f"{selected_line}",
    )
    render_inline_screen(
        chat_id,
        text,
        points_choice_keyboard(chat_id, max_points),
        call,
        allow_media_edit=False,
    )


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "finish_order")
def handle_finish_order(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)

    data = user_data.get(chat_id, {})
    cart = data.get("cart", [])
    if not cart:
        send_cart(chat_id, call)
        return

    clear_promo_state(data)

    total_try = sum(i['price'] for i in cart)
    data["pending_discount"] = 0
    data["pending_points_spent"] = 0
    data["temp_total_try"] = total_try
    user_data[chat_id] = data

    ask_saved_or_new_delivery_data(chat_id, total_try, 0, call)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "edit_points")
def handle_edit_points(call):
    chat_id = call.from_user.id
    user_points, max_points, _ = checkout_points_state(chat_id)
    if user_points <= 0:
        bot.answer_callback_query(
            call.id,
            tr(chat_id, "На балансе пока нет баллов.", "You do not have any points yet."),
            show_alert=True,
        )
        return
    if max_points <= 0:
        bot.answer_callback_query(
            call.id,
            tr(
                chat_id,
                "Сумма к оплате уже равна 0₺ — баллы не нужны.",
                "The amount due is already 0₺, so no points are needed.",
            ),
            show_alert=True,
        )
        return
    bot.answer_callback_query(call.id)
    show_points_choice(chat_id, call)


@bot.callback_query_handler(func=lambda call: call.data == "points_all")
def handle_points_all(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    data = user_data[chat_id]
    _, max_points, _ = checkout_points_state(chat_id)
    data["pending_discount"] = max_points
    data["pending_points_spent"] = max_points
    if data.get("promo_code"):
        data["points_before_promo"] = max_points
    data["wait_for_points"] = False
    bot.answer_callback_query(call.id, tr(chat_id, "Баллы применены", "Points applied"))
    show_order_review(chat_id, call)


@bot.callback_query_handler(func=lambda call: call.data == "points_custom")
def handle_points_custom(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    data = user_data[chat_id]
    data["wait_for_points"] = True
    user_points, max_points, total_try = checkout_points_state(chat_id)
    data["temp_user_points"] = user_points
    data["temp_total_try"] = total_try
    price_all = current_checkout_price_text(chat_id)
    bot.answer_callback_query(call.id)
    disable_inline_keyboard(call)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            f"<b>🎁 Баллы для заказа</b>\n\nК оплате сейчас: <b>{price_all}</b>\n\n"
            f"Введите число от 0 до {max_points}:",
            f"<b>🎁 Points for this order</b>\n\nAmount due now: <b>{price_all}</b>\n\n"
            f"Enter a number from 0 to {max_points}:",
        ),
        parse_mode="HTML",
        reply_markup=text_entry_back_keyboard(chat_id, "review"),
    )


def show_comment_choice(chat_id: int, call=None) -> None:
    data = user_data[chat_id]
    data.update({
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
    })
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "✏️ Добавить комментарий", "✏️ Add a comment"),
        callback_data="comment_add",
    ))
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "Без комментария", "No comment"),
        callback_data="comment_skip",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "contact"),
        callback_data="back_to_contact",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    render_inline_screen(
        chat_id,
        tr(
            chat_id,
            "<b>2/3 · Комментарий</b>\n\nХотите что-нибудь добавить к заказу?",
            "<b>2/3 · Comment</b>\n\nWould you like to add a note to your order?",
        ),
        kb,
        call,
        allow_media_edit=False,
    )


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("later:"))
def handle_expired_saved_delivery_later(call):
    # Legacy buttons from v62 must never bypass the new-address step.
    return bot.answer_callback_query(call.id, tr(
        call.from_user.id, "Откройте оформление и нажмите «Ввести новые данные».",
        "Open checkout and choose “Enter new details”.",
    ))


def _expired_delivery_choice(call):
    return bot.answer_callback_query(call.id, tr(
        call.from_user.id, "Этот выбор устарел. Откройте доставку заново.",
        "This selection has expired. Open delivery again.",
    ))


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("saved:")
                            or c.data in ("use_last_data", "enter_new_data"))
def handle_saved_delivery(call):
    chat_id = call.from_user.id
    data = user_data.get(chat_id, {})
    choices = data.get("choosing_saved_delivery")
    if (not call.message or call.message.chat.id != chat_id
            or getattr(call.message.chat, "type", "private") != "private"
            or not data.get("cart") or data.get("order_processing")
            or not isinstance(choices, dict) or call.data not in choices):
        return _expired_delivery_choice(call)
    action, item = choices[call.data]
    if data.pop("choosing_saved_delivery", None) is not choices:
        return _expired_delivery_choice(call)
    bot.answer_callback_query(call.id)
    if action == "page":
        return show_saved_delivery(chat_id, call, page=item)
    if action == "new":
        return handle_new_checkout_address(chat_id, call)

    # Re-read the customer's own records. Page indexes must never select a
    # different address if deliveries have been added or removed in the meantime.
    last, contact, history = saved_delivery_options(chat_id)
    if (action == "last" and item != last) or (action == "pick" and item not in history):
        return show_saved_delivery(chat_id, call)
    _, address, place_id = item
    reset_checkout_destination(data)
    data.update(wait_for_contact=False, wait_for_comment=False, wait_for_address=True,
                contact="", comment="")
    if checkout_pin(address):
        if not contact:
            disable_inline_keyboard(call)
        return accept_checkout_address(chat_id, address, saved_contact=contact, call=call)
    disable_inline_keyboard(call)
    return lookup_checkout_address(chat_id, checkout_address_query(address), original=address,
                                   saved_contact=contact, saved_place_id=place_id)


def handle_new_checkout_address(chat_id, call):
    user_data[chat_id]["contact"] = ""
    prompt_checkout_address(chat_id, call=call)


@bot.callback_query_handler(func=lambda call: call.data == "back_to_delivery")
def handle_back_to_delivery(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)
    data = user_data[chat_id]
    ask_saved_or_new_delivery_data(
        chat_id,
        int(data.get("temp_total_try", 0) or sum(item["price"] for item in data.get("cart", []))),
        int(data.get("pending_points_spent", 0) or 0),
        call,
    )


@bot.callback_query_handler(func=lambda call: call.data == "comment_add")
def handle_comment_add(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)
    user_data[chat_id]["wait_for_comment"] = True
    disable_inline_keyboard(call)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            "<b>2/3 · Комментарий</b>\n\nНапишите комментарий одним сообщением:",
            "<b>2/3 · Comment</b>\n\nSend your comment in one message:",
        ),
        parse_mode="HTML",
        reply_markup=text_entry_back_keyboard(
            chat_id,
            "contact",
            include_no_comment=True,
        ),
    )


@bot.callback_query_handler(func=lambda call: call.data == "comment_skip")
def handle_comment_skip(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)
    data = user_data[chat_id]
    data["comment"] = "—"
    data["wait_for_comment"] = False
    show_order_review(chat_id, call)

# ------------------------------------------------------------------------
#   25. Handler: ввод количества баллов для списания
# ------------------------------------------------------------------------
@ensure_user
@bot.message_handler(
    func=lambda m: user_data.get(m.chat.id, {}).get("wait_for_points"),
    content_types=['text']
)
def handle_points_input(message):
    chat_id = message.chat.id
    data = user_data.get(chat_id, {})
    text = message.text.strip()
    user_points, max_points, total_try = checkout_points_state(chat_id)
    data["temp_user_points"] = user_points
    data["temp_total_try"] = total_try

    if text == nav_text(chat_id, "menu"):
        leave_checkout_to_main(chat_id)
        return

    if is_navigation_text(chat_id, text, "review"):
        data["wait_for_points"] = False
        bot.send_message(
            chat_id,
            tr(chat_id, "Возвращаемся к заказу.", "Back to your order."),
            reply_markup=types.ReplyKeyboardRemove(),
        )
        show_order_review(chat_id)
        return

    # --- проверяем корректность ввода ---
    if not text.isdigit():
        bot.send_message(
            chat_id,
            t(chat_id, "invalid_points").format(max_points=max_points),
            reply_markup=text_entry_back_keyboard(chat_id, "review"),
        )
        return

    points_to_spend = int(text)

    if points_to_spend < 0 or points_to_spend > max_points:
        bot.send_message(
            chat_id,
            t(chat_id, "invalid_points").format(max_points=max_points),
            reply_markup=text_entry_back_keyboard(chat_id, "review"),
        )
        return

    # --- сохраняем скидку и ждём адрес; баллы НЕ списываем здесь ---
    data["pending_discount"] = points_to_spend
    data["pending_points_spent"] = points_to_spend
    if data.get("promo_code"):
        data["points_before_promo"] = points_to_spend
    data["wait_for_points"] = False

    user_data[chat_id] = data
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            f"✅ Будет использовано {points_to_spend} баллов.",
            f"✅ {points_to_spend} points will be used.",
        ),
        reply_markup=types.ReplyKeyboardRemove(),
    )
    show_order_review(chat_id)

# ------------------------------------------------------------------------
#   26. Handler: ввод адреса
# ------------------------------------------------------------------------
@ensure_user
@bot.message_handler(
    func=lambda m: user_data.get(m.chat.id, {}).get("wait_for_address"),
    content_types=['text', 'location', 'venue']
)
def handle_address_input(message):
    chat_id = message.chat.id
    data = user_data[chat_id]
    data.pop("address_candidate", None)
    text = (message.text or "").strip()

    if text == nav_text(chat_id, "menu"):
        leave_checkout_to_main(chat_id)
        return

    # --- Кнопка Назад ---
    back_destination = "review" if data.get("return_to_review_after_address") else "cart"
    if is_navigation_text(chat_id, text, back_destination):
        if data.pop("return_to_review_after_address", False):
            data['wait_for_address'] = False
            user_data[chat_id] = data
            bot.send_message(
                chat_id,
                tr(chat_id, "Возвращаемся к заказу.", "Back to your order."),
                reply_markup=types.ReplyKeyboardRemove(),
            )
            show_order_review(chat_id)
            return
        data['wait_for_address'] = False
        reset_checkout_destination(data)
        data['current_category'] = None

        bot.send_message(
            chat_id,
            tr(chat_id, "Возвращаемся в корзину.", "Back to your cart."),
            reply_markup=types.ReplyKeyboardRemove()
        )
        send_cart(chat_id)
        return

    if text == delivery_later_label(chat_id) and data.get("cart") and message.from_user.id == chat_id:
        return accept_checkout_address(chat_id, "", deferred=True)

    # --- Выбор на карте ---
    if text == t(chat_id, "choose_on_map"):
        bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Чтобы выбрать точку:\n📎 → Геопозиция → «Выбрать на карте» → метка → Отправить",
                "To choose a point:\n📎 → Location → Choose on map → place the pin → Send",
            ),
            reply_markup=address_keyboard(chat_id, back_destination)
        )
        return

    editing = back_destination == "review"
    if text == t(chat_id, "enter_address_text"):
        return prompt_checkout_address(chat_id, editing=editing)
    if message.content_type == "venue" and message.venue:
        v = message.venue
        address = checkout_pin_text(v.location.latitude, v.location.longitude, venue=v)
    elif message.content_type == "location" and message.location:
        address = checkout_pin_text(message.location.latitude, message.location.longitude)
    else:
        point = checkout_pin(text)
        address = checkout_pin_text(*point) if point else ""
        if not address:
            query = checkout_address_query(text)
            if query:
                return lookup_checkout_address(chat_id, query, original=text)
    if not address:
        reason = tr(chat_id, "Не удалось определить место доставки.", "Couldn't identify the delivery location.")
        if text.startswith("/"):
            reason = tr(chat_id, "Команду нельзя использовать как адрес.", "A command isn't a delivery address.")
        elif "://" in text:
            reason = tr(chat_id, "В ссылке не удалось определить точку доставки.",
                        "This link doesn't contain a usable delivery pin.")
        return prompt_checkout_address(chat_id, editing=editing, reason=reason)
    accept_checkout_address(chat_id, address)


def accept_checkout_address(chat_id, address, *, place_id=None, place_point=None,
                            saved_contact=None, call=None, deferred=False, manual_issue=None):
    data = user_data[chat_id]
    if manual_issue is not None:
        if (manual_issue not in ADDRESS_ISSUES or not checkout_address_query(address)
                or checkout_pin(address) or place_id or place_point or deferred):
            return checkout_address_required(chat_id, call)
    elif not deferred and not delivery_in_zone(place_point if place_id else checkout_pin(address)):
        return prompt_checkout_address(chat_id, call=call, reason=delivery_zone_error(chat_id),
                                       editing=bool(data.get("return_to_review_after_address")))
    data.pop("address_candidate", None)
    data.pop("choosing_saved_delivery", None)
    data.update(address=address, address_place_id=place_id, delivery_deferred=deferred,
                manual_address=(address, manual_issue) if manual_issue else None,
                confirmed_place=(address, place_id, place_point) if place_id else None,
                wait_for_address=False, wait_for_comment=False, delivery_used_saved=bool(saved_contact))
    if saved_contact:
        data["contact"] = saved_contact
        if checkout_contact(data):
            return show_comment_choice(chat_id, call)
    if data.pop("return_to_review_after_address", False):
        bot.send_message(chat_id, tr(chat_id, "Данные доставки обновлены.", "Delivery details updated."),
                         reply_markup=types.ReplyKeyboardRemove())
        return show_order_review(chat_id)
    data["contact"] = ""
    request_delivery_contact(chat_id)


def checkout_contact(data):
    contact = data.get("contact", "")
    if not data.get("delivery_deferred") and not manual_address_issue(data):
        return contact
    try:
        return preorder_contact_value(contact)
    except PreorderError:
        return ""


def request_delivery_contact(chat_id, call=None):
    data = user_data[chat_id]
    data.update(wait_for_contact=True, wait_for_comment=False, wait_for_address=False)
    if call:
        disable_inline_keyboard(call)
    parts = [tr(chat_id, "<b>1/3 · Доставка</b>", "<b>1/3 · Delivery</b>")]
    if data.get("delivery_deferred"):
        parts.append(delivery_later_text(chat_id))
    parts.append(tr(chat_id, "Укажите телефон или Telegram-ник для связи.",
                    "Enter your phone number or Telegram username."))
    bot.send_message(chat_id, "\n\n".join(parts), parse_mode="HTML", reply_markup=contact_keyboard(chat_id))



# Альтернативный вариант с принудительным удалением reply-клавиатуры
@ensure_user
@bot.message_handler(
    func=lambda m: user_data.get(m.chat.id, {}).get("wait_for_contact"),
    content_types=['text', 'contact']
)
def handle_contact_input(message):
    chat_id = message.chat.id
    data = user_data.get(chat_id, {})
    text = message.text or ""

    if text == nav_text(chat_id, "menu"):
        leave_checkout_to_main(chat_id)
        return

    # --- Назад ---
    back_destination = "review" if data.get("return_to_review_after_contact") else "address"
    if is_navigation_text(chat_id, text, back_destination):
        if data.pop("return_to_review_after_contact", False):
            data['wait_for_contact'] = False
            user_data[chat_id] = data
            bot.send_message(chat_id, tr(chat_id, "Возвращаемся к заказу.", "Back to your order."),
                             reply_markup=types.ReplyKeyboardRemove())
            show_order_review(chat_id)
            return
        return ask_saved_or_new_delivery_data(chat_id, data.get("checkout_total_try", 0))

    # --- Ввод ника ---
    if text == t(chat_id, "enter_nickname"):
        bot.send_message(
            chat_id,
            tr(chat_id, "Введите ваш Telegram-ник (без @):", "Enter your Telegram username (without @):"),
            reply_markup=text_entry_back_keyboard(chat_id, back_destination),
        )
        return

    # --- Ввод контакта ---
    if message.content_type == 'contact' and message.contact:
        contact = message.contact.phone_number
    elif message.content_type == 'text' and message.text:
        raw_contact = message.text.strip()
        if re.fullmatch(r"\+?[0-9()\-\s]{7,24}", raw_contact):
            contact = raw_contact
        else:
            contact = "@" + raw_contact.lstrip("@")
    else:
        bot.send_message(
            chat_id,
            t(chat_id, "enter_contact"),
            reply_markup=contact_keyboard(chat_id, back_destination),
        )
        return

    if data.get("delivery_deferred") or manual_address_issue(data):
        try:
            contact = preorder_contact_value(message.contact.phone_number if message.content_type == "contact" else text)
        except PreorderError as exc:
            return bot.send_message(chat_id, tr(chat_id, exc.ru, exc.en),
                                    reply_markup=contact_keyboard(chat_id, back_destination))
    data['contact'] = contact
    data['wait_for_contact'] = False
    if data.pop("return_to_review_after_contact", False):
        user_data[chat_id] = data
        bot.send_message(chat_id, tr(chat_id, "Контакт обновлён.", "Contact updated."),
                         reply_markup=types.ReplyKeyboardRemove())
        show_order_review(chat_id)
        return
    data['wait_for_comment'] = False
    user_data[chat_id] = data
    bot.send_message(
        chat_id,
        tr(chat_id, "Контакт сохранён.", "Contact saved."),
        reply_markup=types.ReplyKeyboardRemove()
    )
    show_comment_choice(chat_id)


def show_order_review(chat_id: int, call=None) -> None:
    """Показывает все данные заказа до его окончательной отправки."""
    data = user_data.get(chat_id, {})
    cart = data.get("cart", [])
    if not cart:
        send_cart(chat_id, call)
        return
    if not verified_checkout_address(data):
        return checkout_address_required(chat_id, call)
    if not checkout_contact(data):
        return request_delivery_contact(chat_id, call)

    data["wait_for_promo"] = False
    total_before = sum(int(item["price"]) for item in cart)
    promo_code = normalize_promo_code(data.get("promo_code", ""))
    promo_discount = min(
        int(data.get("promo_discount", 0) or 0),
        total_before,
    ) if promo_code else 0
    # Промокод имеет приоритет, поэтому при заказе на всю сумму лишние
    # выбранные баллы сохраняются на балансе пользователя.
    user_points, max_points, _ = checkout_points_state(chat_id)
    points_spent = min(int(data.get("pending_points_spent", 0) or 0), max_points)
    data["pending_points_spent"] = points_spent
    data["pending_discount"] = points_spent
    total_after = max(total_before - promo_discount - points_spent, 0)
    conversion = checkout_conversion_text(chat_id, total_after, len(cart))
    item_lines = []
    for (cat, flavor, price), qty in get_grouped_cart(chat_id):
        item_lines.append(
            f"• {html.escape(cat)} — {html.escape(flavor)} × {qty} = {price * qty}₺"
        )

    address = delivery_later_text(chat_id) if data.get("delivery_deferred") else html.escape(data["address"])
    contact = html.escape(str(data.get("contact") or "—"))
    comment = html.escape(str(data.get("comment") or "—"))
    if user_data.get(chat_id, {}).get("lang") == "en":
        points_line = f"Points: −{points_spent}\n" if points_spent else ""
        promo_line = (
            f"Promo code {html.escape(promo_code)}: −{format_money(promo_discount)}₺\n"
            if promo_code else ""
        )
        review_text = (
            "<b>3/3 · Check your order</b>\n\n"
            + "\n".join(item_lines)
            + f"\n\nSubtotal: {format_money(total_before)}₺\n"
            + points_line
            + promo_line
            + f"<b>Amount due: {format_money(total_after)}₺</b>{conversion}\n\n"
            + f"📍 Address: {address}\n📱 Contact: {contact}\n💬 Comment: {comment}"
        )
    else:
        points_line = f"Баллы: −{points_spent}\n" if points_spent else ""
        promo_line = (
            f"Промокод {html.escape(promo_code)}: −{format_money(promo_discount)}₺\n"
            if promo_code else ""
        )
        review_text = (
            "<b>3/3 · Проверьте заказ</b>\n\n"
            + "\n".join(item_lines)
            + f"\n\nТовары: {format_money(total_before)}₺\n"
            + points_line
            + promo_line
            + f"<b>К оплате: {format_money(total_after)}₺</b>{conversion}\n\n"
            + f"📍 Адрес: {address}\n📱 Контакт: {contact}\n💬 Комментарий: {comment}"
        )

    kb = types.InlineKeyboardMarkup(row_width=2)

    # Главное действие всегда стоит первым и занимает всю строку.
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "✅ Подтвердить заказ", "✅ Confirm order"),
        callback_data="confirm_order",
    ))

    # Скидки находятся рядом: баллы слева, промокод справа.
    points_button_text = (
        tr(
            chat_id,
            f"🎁 Баллы: −{points_spent}",
            f"🎁 Points: −{points_spent}",
        )
        if points_spent
        else tr(chat_id, "🎁 Списать баллы", "🎁 Use points")
    )
    if promo_code:
        short_promo = promo_code if len(promo_code) <= 14 else promo_code[:13] + "…"
        promo_button_text = tr(
            chat_id,
            f"🎟 {short_promo}: −{format_money(promo_discount)}₺",
            f"🎟 {short_promo}: −{format_money(promo_discount)}₺",
        )
        promo_callback = "promo_options"
    else:
        promo_button_text = tr(chat_id, "🎟 Промокод", "🎟 Promo code")
        promo_callback = "enter_promo"

    kb.add(
        types.InlineKeyboardButton(
            text=points_button_text,
            callback_data="edit_points",
        ),
        types.InlineKeyboardButton(
            text=promo_button_text,
            callback_data=promo_callback,
        ),
    )

    # Все четыре действия редактирования спрятаны в одном компактном меню.
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "✏️ Изменить заказ", "✏️ Edit order"),
        callback_data="edit_order_menu",
    ))
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "⬅️ К комментарию", "⬅️ Back to comment"),
        callback_data="back_to_comment",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    render_inline_screen(
        chat_id,
        review_text,
        kb,
        call,
        allow_media_edit=False,
    )


def show_order_edit_menu(chat_id: int, call=None) -> None:
    """Компактное подменю всех изменений на финальном экране."""
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "🛒 Изменить корзину", "🛒 Edit cart"),
        callback_data="back_to_cart",
    ))
    kb.add(
        types.InlineKeyboardButton(
            text=tr(chat_id, "📍 Изменить адрес", "📍 Edit address"),
            callback_data="edit_order_address",
        ),
        types.InlineKeyboardButton(
            text=tr(chat_id, "📱 Изменить контакт", "📱 Edit contact"),
            callback_data="edit_order_contact",
        ),
    )
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "💬 Изменить комментарий", "💬 Edit comment"),
        callback_data="edit_order_comment",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "review"),
        callback_data="review_order",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    render_inline_screen(
        chat_id,
        tr(
            chat_id,
            "<b>✏️ Что изменить в заказе?</b>\n\nВыберите нужный раздел:",
            "<b>✏️ What would you like to change?</b>\n\nChoose a section:",
        ),
        kb,
        call,
        allow_media_edit=False,
    )


def show_promo_options(chat_id: int, call=None) -> None:
    """Управление уже применённым промокодом без перегрузки checkout."""
    data = user_data.get(chat_id, {})
    promo_code = normalize_promo_code(data.get("promo_code", ""))
    if not promo_code:
        show_order_review(chat_id, call)
        return

    promo_discount = max(int(data.get("promo_discount", 0) or 0), 0)
    price_all = current_checkout_price_text(chat_id)
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(
            text=tr(chat_id, "✏️ Изменить", "✏️ Change"),
            callback_data="enter_promo",
        ),
        types.InlineKeyboardButton(
            text=tr(chat_id, "❌ Убрать", "❌ Remove"),
            callback_data="remove_promo",
        ),
    )
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "review"),
        callback_data="review_order",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    render_inline_screen(
        chat_id,
        tr(
            chat_id,
            f"<b>🎟 Промокод {html.escape(promo_code)}</b>\n\n"
            f"Скидка: <b>−{format_money(promo_discount)}₺</b>\n"
            f"К оплате: <b>{price_all}</b>",
            f"<b>🎟 Promo code {html.escape(promo_code)}</b>\n\n"
            f"Discount: <b>−{format_money(promo_discount)}₺</b>\n"
            f"Amount due: <b>{price_all}</b>",
        ),
        kb,
        call,
        allow_media_edit=False,
    )


def promo_input_keyboard(chat_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "review"),
        callback_data="review_order",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    return kb


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "edit_order_menu")
def handle_edit_order_menu(call):
    chat_id = call.from_user.id
    data = user_data[chat_id]
    data.update({
        "wait_for_points": False,
        "wait_for_promo": False,
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
    })
    bot.answer_callback_query(call.id)
    show_order_edit_menu(chat_id, call)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "promo_options")
def handle_promo_options(call):
    chat_id = call.from_user.id
    bot.answer_callback_query(call.id)
    show_promo_options(chat_id, call)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "enter_promo")
def handle_enter_promo(call):
    chat_id = call.from_user.id
    data = user_data[chat_id]
    if not data.get("promo_code") and "points_before_promo" not in data:
        data["points_before_promo"] = int(data.get("pending_points_spent", 0) or 0)
    data["wait_for_promo"] = True
    price_all = current_checkout_price_text(chat_id)
    data.update({
        "wait_for_points": False,
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
    })
    bot.answer_callback_query(call.id)
    disable_inline_keyboard(call)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            f"<b>К оплате сейчас: {price_all}</b>\n\n"
            "Введите промокод, чтобы получить скидку на заказ:",
            f"<b>Amount due now: {price_all}</b>\n\n"
            "Enter a promo code to receive a discount on your order:",
        ),
        reply_markup=promo_input_keyboard(chat_id),
    )


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "remove_promo")
def handle_remove_promo(call):
    chat_id = call.from_user.id
    data = user_data[chat_id]
    points_to_restore = int(
        data.get("points_before_promo", data.get("pending_points_spent", 0)) or 0
    )
    cart_total = int(sum(float(item.get("price", 0)) for item in data.get("cart", [])))
    clear_promo_state(data)
    data["pending_points_spent"] = min(points_to_restore, cart_total)
    data["pending_discount"] = data["pending_points_spent"]
    bot.answer_callback_query(
        call.id,
        tr(chat_id, "Промокод убран", "Promo code removed"),
    )
    show_order_review(chat_id, call)


@ensure_user
@bot.message_handler(
    func=lambda message: user_data.get(message.chat.id, {}).get("wait_for_promo"),
    content_types=['text'],
)
def handle_promo_input(message):
    chat_id = message.chat.id
    data = user_data[chat_id]
    text = (message.text or "").strip()
    if text == nav_text(chat_id, "menu"):
        leave_checkout_to_main(chat_id)
        return
    if is_navigation_text(chat_id, text, "review"):
        data["wait_for_promo"] = False
        bot.send_message(
            chat_id,
            tr(chat_id, "Возвращаемся к заказу.", "Back to your order."),
            reply_markup=types.ReplyKeyboardRemove(),
        )
        show_order_review(chat_id)
        return

    code = normalize_promo_code(text)
    if not is_valid_promo_code(code):
        bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Промокод может содержать 2–32 буквы, цифры, дефис или подчёркивание.",
                "A promo code may contain 2–32 letters, numbers, hyphens, or underscores.",
            ),
            reply_markup=promo_input_keyboard(chat_id),
        )
        return

    connection = get_db_connection()
    cursor = connection.cursor()
    cursor.execute(
        "SELECT promo_id, discount_amount, usage_limit, used_count, active, expires_at "
        "FROM promo_codes WHERE code = ?",
        (code,),
    )
    promo_row = cursor.fetchone()
    already_used = False
    promo_expired = False
    if promo_row:
        promo_expired = promo_is_expired(promo_row[5])
        if promo_expired and int(promo_row[4]):
            cursor.execute(
                "UPDATE promo_codes SET active = 0 WHERE promo_id = ?",
                (promo_row[0],),
            )
            connection.commit()
        cursor.execute(
            "SELECT 1 FROM promo_redemptions WHERE promo_id = ? AND chat_id = ?",
            (promo_row[0], chat_id),
        )
        already_used = cursor.fetchone() is not None
    cursor.close()
    connection.close()

    if promo_expired:
        error_text = tr(
            chat_id,
            "Срок действия этого промокода закончился.",
            "This promo code has expired.",
        )
    elif not promo_row or not int(promo_row[4]) or int(promo_row[3]) >= int(promo_row[2]):
        error_text = tr(
            chat_id,
            "Такой промокод не найден или его лимит уже закончился.",
            "This promo code was not found or has reached its usage limit.",
        )
    elif already_used:
        error_text = tr(
            chat_id,
            "Вы уже использовали этот промокод.",
            "You have already used this promo code.",
        )
    else:
        error_text = ""

    if error_text:
        bot.send_message(
            chat_id,
            error_text,
            reply_markup=promo_input_keyboard(chat_id),
        )
        return

    cart_total = sum(float(item.get("price", 0)) for item in data.get("cart", []))
    discount = min(int(promo_row[1]), int(cart_total))
    data.update({
        "wait_for_promo": False,
        "promo_code": code,
        "promo_discount": discount,
    })
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            f"✅ Промокод применён. Скидка: {format_money(discount)}₺.",
            f"✅ Promo code applied. Discount: {format_money(discount)}₺.",
        ),
        reply_markup=types.ReplyKeyboardRemove(),
    )
    show_order_review(chat_id)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "review_order")
def handle_review_order(call):
    chat_id = call.from_user.id
    bot.answer_callback_query(call.id)
    user_data[chat_id].update({
        "wait_for_points": False,
        "wait_for_promo": False,
        "wait_for_comment": False,
    })
    show_order_review(chat_id, call)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "edit_order_address")
def handle_edit_order_address(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)
    prompt_checkout_address(chat_id, call=call, editing=True)


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "edit_order_contact")
def handle_edit_order_contact(call):
    chat_id = call.from_user.id
    bot.answer_callback_query(call.id)
    data = user_data[chat_id]
    data.update({"wait_for_address": False, "wait_for_contact": True, "wait_for_comment": False})
    data["return_to_review_after_contact"] = True
    disable_inline_keyboard(call)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            "Введите контакт для связи:",
            "Enter your contact details:",
        ),
        reply_markup=contact_keyboard(chat_id, "review"),
    )


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "edit_order_comment")
def handle_edit_order_comment(call):
    chat_id = call.from_user.id
    bot.answer_callback_query(call.id)
    data = user_data[chat_id]
    data.update({"wait_for_address": False, "wait_for_contact": False, "wait_for_comment": True})
    data["return_to_review_after_comment"] = True
    disable_inline_keyboard(call)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            "Введите новый комментарий:",
            "Enter a new comment:",
        ),
        reply_markup=text_entry_back_keyboard(
            chat_id,
            "review",
            include_no_comment=True,
        ),
    )


@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "back_to_comment")
def handle_back_to_comment(call):
    chat_id = call.from_user.id
    bot.answer_callback_query(call.id)
    data = user_data[chat_id]
    data["wait_for_comment"] = False
    show_comment_choice(chat_id, call)


@ensure_user
@bot.message_handler(
    func=lambda m: user_data.get(m.chat.id, {}).get("wait_for_comment"),
    content_types=['text']
)
def handle_comment_input(message):
    chat_id = message.chat.id
    data = user_data.get(chat_id, {})
    text = message.text.strip()
    editing_review = bool(data.get("return_to_review_after_comment"))
    back_destination = "review" if editing_review else "contact"

    if text == nav_text(chat_id, "menu"):
        leave_checkout_to_main(chat_id)
        return

    if is_navigation_text(chat_id, text, back_destination):
        if data.pop("return_to_review_after_comment", False):
            data["wait_for_comment"] = False
            bot.send_message(
                chat_id,
                tr(chat_id, "Возвращаемся к заказу.", "Back to your order."),
                reply_markup=types.ReplyKeyboardRemove(),
            )
            show_order_review(chat_id)
            return
        data["wait_for_comment"] = False
        data["wait_for_contact"] = True
        bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Введите контакт для связи:",
                "Enter your contact details:",
            ),
            reply_markup=contact_keyboard(chat_id),
        )
        return

    # --- сохраняем комментарий ---
    if text == no_comment_text(chat_id):
        data["comment"] = "—"
    elif text:
        data["comment"] = text
    else:
        data["comment"] = "—"

    data["wait_for_comment"] = False
    data.pop("return_to_review_after_comment", None)
    user_data[chat_id] = data
    bot.send_message(
        chat_id,
        tr(chat_id, "💬 Комментарий сохранён.", "💬 Comment saved."),
        reply_markup=types.ReplyKeyboardRemove(),
    )
    show_order_review(chat_id)


# ------------------------------------------------------------------------
#   Callback: финальное оформление заказа (списание баллов, запись в БД)
# ------------------------------------------------------------------------
@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "confirm_order")
def finalize_order(call):
    chat_id = call.from_user.id
    data = user_data.get(chat_id, {})
    bot.answer_callback_query(call.id)

    cart = data.get("cart", [])
    if not cart:
        bot.send_message(chat_id, t(chat_id, "cart_empty"))
        return

    # --- СЧИТАЕМ ИТОГИ ---
    total_try = sum(i['price'] for i in cart)
    pending_points = int(data.get("pending_points_spent", 0) or 0)
    requested_promo_code = normalize_promo_code(data.get("promo_code", ""))
    promo_code = ""
    promo_discount = 0
    comment = data.get("comment", "") or "—"
    destination = verified_checkout_address(data)
    if not destination:
        return checkout_address_required(chat_id, call)
    address, place_id = destination
    deferred = address is None
    issue = manual_address_issue(data)
    preserve_saved = deferred or bool(issue)
    contact = checkout_contact(data)
    if not contact:
        return request_delivery_contact(chat_id, call)

    if data.get("order_processing"):
        bot.send_message(
            chat_id,
            tr(chat_id, "Заказ уже оформляется. Подождите немного.", "Your order is already being processed."),
        )
        return
    data["order_processing"] = True
    disable_inline_keyboard(call)

    # Окончательная сумма пересчитывается внутри транзакции после повторной
    # проверки промокода. Здесь задаём безопасные значения по умолчанию.
    total_after = max(total_try - pending_points, 0)

    # --- проверяем склад ---
    needed = {}
    for it in cart:
        key = (it["category"], it["flavor"])
        needed[key] = needed.get(key, 0) + 1

    pts_earned = total_after // PURCHASE_POINTS_DIVISOR
    items_json = json.dumps(cart, ensure_ascii=False)
    now = utc_now_iso()
    inviter = None
    order_id = None
    stock_changes = []
    conn_local = None

    with menu_lock:
        try:
            # Один заказ целиком проходит под блокировкой: два одновременных клика
            # не смогут продать один и тот же остаток.
            selected_stock_items = []
            for (cat0, flavor0), qty_needed in needed.items():
                item_obj = next(
                    (
                        item
                        for item in menu.get(cat0, {}).get("flavors", [])
                        if item.get("flavor") == flavor0
                    ),
                    None,
                )
                if not item_obj or int(item_obj.get("stock", 0)) < qty_needed:
                    data["order_processing"] = False
                    bot.send_message(
                        chat_id,
                        tr(
                            chat_id,
                            f"😕 К сожалению, «{flavor0}» больше не доступен в нужном количестве.",
                            f"😕 Unfortunately, “{flavor0}” is no longer available in the requested quantity.",
                        ),
                    )
                    send_cart(chat_id)
                    return
                selected_stock_items.append((item_obj, qty_needed))

            conn_local = get_db_connection()
            cursor_local = conn_local.cursor()
            cursor_local.execute("BEGIN IMMEDIATE")
            cursor_local.execute(
                "SELECT points, referred_by FROM users WHERE chat_id = ?",
                (chat_id,),
            )
            user_row = cursor_local.fetchone()
            current_points = int(user_row[0] or 0) if user_row else 0
            inviter = user_row[1] if user_row else None

            promo_id = None
            if requested_promo_code:
                cursor_local.execute(
                    "SELECT promo_id, discount_amount, usage_limit, used_count, active, expires_at "
                    "FROM promo_codes WHERE code = ?",
                    (requested_promo_code,),
                )
                promo_row = cursor_local.fetchone()
                if promo_row and promo_is_expired(promo_row[5]):
                    cursor_local.execute(
                        "UPDATE promo_codes SET active = 0 WHERE promo_id = ?",
                        (promo_row[0],),
                    )
                    raise PromoCodeError("promo_expired")
                if (
                    not promo_row
                    or not int(promo_row[4])
                    or int(promo_row[3]) >= int(promo_row[2])
                ):
                    raise PromoCodeError("promo_unavailable")
                promo_id = int(promo_row[0])
                cursor_local.execute(
                    "SELECT 1 FROM promo_redemptions WHERE promo_id = ? AND chat_id = ?",
                    (promo_id, chat_id),
                )
                if cursor_local.fetchone():
                    raise PromoCodeError("promo_already_used")
                promo_code = requested_promo_code
                promo_discount = min(int(promo_row[1]), int(total_try))

            max_points_for_order = max(int(total_try) - promo_discount, 0)
            if pending_points < 0 or pending_points > min(current_points, max_points_for_order):
                raise ValueError("invalid_points_balance")
            total_after = max(total_try - promo_discount - pending_points, 0)
            pts_earned = int(total_after) // PURCHASE_POINTS_DIVISOR

            for item_obj, qty_needed in selected_stock_items:
                old_stock = int(item_obj.get("stock", 0))
                stock_changes.append((item_obj, old_stock))
                item_obj["stock"] = old_stock - qty_needed
            save_menu_safely()

            cursor_local.execute(
                "INSERT INTO orders "
                "(chat_id, items_json, total, timestamp, points_spent, points_earned, "
                "promo_code, promo_discount, delivery_address, delivery_place_id, delivery_deferred, delivery_address_issue, points_balance_before) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    chat_id,
                    items_json,
                    total_after,
                    now,
                    pending_points,
                    pts_earned,
                    promo_code or None,
                    promo_discount,
                    address,
                    place_id,
                    int(deferred),
                    issue,
                    current_points if user_row else None,
                ),
            )
            order_id = cursor_local.lastrowid
            if promo_id is not None:
                cursor_local.execute(
                    """
                    UPDATE promo_codes
                    SET used_count = used_count + 1,
                        active = CASE
                            WHEN used_count + 1 >= usage_limit THEN 0
                            ELSE 1
                        END
                    WHERE promo_id = ?
                      AND active = 1
                      AND used_count < usage_limit
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (promo_id, now),
                )
                if cursor_local.rowcount != 1:
                    raise PromoCodeError("promo_unavailable")
                cursor_local.execute(
                    "INSERT INTO promo_redemptions "
                    "(promo_id, chat_id, order_id, discount_amount, redeemed_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (promo_id, chat_id, order_id, promo_discount, now),
                )
            cursor_local.execute(
                "UPDATE users SET points = COALESCE(points,0) - ? + ?, "
                "last_address = CASE WHEN ? THEN last_address ELSE ? END, "
                "last_place_id = CASE WHEN ? THEN last_place_id ELSE ? END, "
                "last_contact = CASE WHEN ? AND NULLIF(TRIM(last_contact), '') IS NOT NULL "
                "THEN last_contact ELSE ? END WHERE chat_id = ?",
                (pending_points, pts_earned, preserve_saved, address, preserve_saved, place_id,
                 bool(issue), contact, chat_id),
            )
            # Заказ и очистка сохранённой корзины фиксируются одной транзакцией.
            # Если Railway перезапустится сразу после commit, оформленный заказ
            # уже не появится в корзине повторно.
            cursor_local.execute(
                """
                INSERT INTO user_carts (chat_id, items_json, updated_at)
                VALUES (?, '[]', ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    items_json = excluded.items_json,
                    updated_at = excluded.updated_at
                """,
                (chat_id, now),
            )
            if inviter:
                cursor_local.execute(
                    "UPDATE users SET points = points + ? WHERE chat_id = ?",
                    (REFERRAL_BONUS_POINTS, inviter),
                )
                cursor_local.execute(
                    "UPDATE users SET referred_by = NULL WHERE chat_id = ?",
                    (chat_id,),
                )
            balance_row = cursor_local.execute("SELECT points FROM users WHERE chat_id=?", (chat_id,)).fetchone()
            balance_after = int(balance_row[0]) if balance_row else None
            cursor_local.execute("UPDATE orders SET points_balance_after=? WHERE order_id=?", (balance_after, order_id))
            conn_local.commit()
            cursor_local.close()
            conn_local.close()
            conn_local = None
        except PromoCodeError as exc:
            if conn_local is not None:
                conn_local.rollback()
                conn_local.close()
            for item_obj, old_stock in stock_changes:
                item_obj["stock"] = old_stock
            if stock_changes:
                save_menu_safely()
            data["order_processing"] = False
            points_to_restore = int(
                data.get("points_before_promo", data.get("pending_points_spent", 0)) or 0
            )
            clear_promo_state(data)
            data["pending_points_spent"] = min(points_to_restore, int(total_try))
            data["pending_discount"] = data["pending_points_spent"]
            message_text = tr(
                chat_id,
                "Промокод больше недоступен. Он не применён — проверьте сумму заказа.",
                "The promo code is no longer available. It was removed — please check your order total.",
            )
            if str(exc) == "promo_already_used":
                message_text = tr(
                    chat_id,
                    "Вы уже использовали этот промокод. Он не применён к заказу.",
                    "You have already used this promo code. It was removed from the order.",
                )
            elif str(exc) == "promo_expired":
                message_text = tr(
                    chat_id,
                    "Срок действия промокода закончился. Он не применён к заказу.",
                    "The promo code has expired. It was removed from the order.",
                )
            bot.send_message(chat_id, message_text)
            show_order_review(chat_id)
            return
        except ValueError:
            if conn_local is not None:
                conn_local.rollback()
                conn_local.close()
            for item_obj, old_stock in stock_changes:
                item_obj["stock"] = old_stock
            if stock_changes:
                save_menu_safely()
            data["order_processing"] = False
            data["pending_discount"] = 0
            data["pending_points_spent"] = 0
            bot.send_message(
                chat_id,
                tr(
                    chat_id,
                    "Баланс баллов изменился. Баллы не списаны — проверьте корзину ещё раз.",
                    "Your points balance changed. No points were spent — please review the cart again.",
                ),
            )
            send_cart(chat_id)
            return
        except Exception as exc:
            if conn_local is not None:
                conn_local.rollback()
                conn_local.close()
            for item_obj, old_stock in stock_changes:
                item_obj["stock"] = old_stock
            if stock_changes:
                try:
                    save_menu_safely()
                except Exception as restore_exc:
                    print(f"Failed to restore menu after order error: {restore_exc}")
            data["order_processing"] = False
            print(f"Order confirmation failed for {chat_id}: {exc}")
            bot.send_message(
                chat_id,
                tr(
                    chat_id,
                    "Не удалось оформить заказ. Корзина и баллы сохранены — попробуйте ещё раз.",
                    "The order could not be completed. Your cart and points are unchanged — please try again.",
                ),
                reply_markup=back_to_main_keyboard(chat_id),
            )
            return

    # Заказ уже записан. Сразу очищаем корзину, чтобы повторное нажатие на
    # старую кнопку подтверждения не создало дубликат, даже если одно из
    # служебных уведомлений Telegram временно не отправится.
    data.update({
        "cart": [],
        "current_category": None,
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
        "wait_for_promo": False,
        "pending_discount": 0,
        "pending_points_spent": 0,
        "promo_code": "",
        "promo_discount": 0,
        "comment": "",
        "order_processing": False,
    })
    reset_checkout_destination(data)
    data["contact"] = ""
    data.pop("points_before_promo", None)
    data.pop("return_to_review_after_address", None)
    data.pop("return_to_review_after_contact", None)
    data.pop("return_to_review_after_comment", None)
    user_data[chat_id] = data
    save_user_cart(chat_id)

    if inviter:
        try:
            init_user(inviter)
            bot.send_message(
                inviter,
                tr(
                    inviter,
                    f"🎉 Вам начислено {REFERRAL_BONUS_POINTS} бонусных баллов за приглашение нового клиента!",
                    f"🎉 You received {REFERRAL_BONUS_POINTS} bonus points for inviting a new customer!",
                ),
            )
        except Exception as exc:
            print(f"Referral notification failed for {inviter}: {exc}")

    # --- уведомления ---
    grouped_summary = {}
    for item in cart:
        key = (item["category"], item["flavor"], item["price"])
        grouped_summary[key] = grouped_summary.get(key, 0) + 1
    summary = "\n".join(
        f"{html.escape(str(category))}: {html.escape(str(flavor))} × {qty} — "
        f"{format_money(float(price) * qty)}₺"
        for (category, flavor, price), qty in grouped_summary.items()
    )

    conversion_suffix = checkout_conversion_text(chat_id, total_after, len(cart))

    username = getattr(call.from_user, "username", None)
    first_name = getattr(call.from_user, "first_name", None)
    customer_label = f"@{username}" if username else (first_name or str(chat_id))
    safe_customer = html.escape(str(customer_label))
    safe_address = delivery_later_text(chat_id) if deferred else html.escape(address)
    admin_address = (
        '📍 <b>Место встречи по договорённости в личке.</b> '
        f'<a href="tg://user?id={int(chat_id)}">Написать клиенту</a>'
        if deferred else f"📍 Address: {safe_address}"
    )
    if issue:
        admin_address += (
            f'\n⚠️ <b>{ADDRESS_ISSUES[issue]}</b> '
            f'<a href="tg://user?id={int(chat_id)}">Уточнить у клиента</a>'
        )
    safe_contact = html.escape(str(contact))
    safe_comment = html.escape(str(comment))
    translated_comment = html.escape(translate_to_en(str(comment)))
    safe_promo_code = html.escape(promo_code)
    promo_line_ru = (
        f"🎟 Промокод {safe_promo_code}: −{format_money(promo_discount)}₺\n"
        if promo_code else ""
    )
    promo_line_en = (
        f"🎟 Promo code {safe_promo_code}: −{format_money(promo_discount)}₺\n"
        if promo_code else ""
    )

    # The admin order is sent once, to the group. Customer receipts below stay.
    full_en = (
        f"📥 New order #{order_id} from {safe_customer}:\n\n"
        f"{summary}\n\n"
        f"{promo_line_en}"
        f"Total: {format_money(total_after)}₺{conversion_suffix}\n\n"
        f"{admin_address}\n"
        f"📱 Contact: {safe_contact}\n"
        f"💬 Comment: {translated_comment}"
    )
    full_en = order_card_points_text(full_en, dict(points_balance_before=current_points if user_row else None,
                                                   points_balance_after=balance_after, points_spent=pending_points,
                                                   points_earned=pts_earned, customer_points=balance_after))
    kb_admin = admin_order_keyboard(order_id, chat_id)

    group_order_message = None
    try:
        group_order_message = bot.send_message(
            GROUP_CHAT_ID,
            full_en,
            reply_markup=kb_admin,
        )
    except Exception as exc:
        print(f"Group order notification failed for order {order_id}: {exc}")
    if group_order_message is not None:
        conn_message = None
        cursor_message = None
        try:
            conn_message = get_db_connection()
            cursor_message = conn_message.cursor()
            cursor_message.execute(
                "UPDATE orders SET order_group_message_id = ? WHERE order_id = ?",
                (int(group_order_message.message_id), order_id),
            )
            conn_message.commit()
        except Exception as exc:
            print(f"Group message id save failed for order {order_id}: {exc}", flush=True)
        finally:
            if cursor_message is not None:
                cursor_message.close()
            if conn_message is not None:
                conn_message.close()

    # --- сообщение пользователю ---
    if user_data.get(chat_id, {}).get("lang") == "en":
        user_order_summary = (
            f"📋 Your order #{order_id}:\n\n"
            f"{summary}\n\n"
            f"{promo_line_en}"
            f"Total: {format_money(total_after)}₺{conversion_suffix}\n\n"
            f"📍 Address: {safe_address}\n"
            f"📱 Contact: {safe_contact}\n"
            f"💬 Comment: {safe_comment}"
        )
    else:
        user_order_summary = (
            f"📋 Ваш заказ №{order_id}:\n\n"
            f"{summary}\n\n"
            f"{promo_line_ru}"
            f"Итог: {format_money(total_after)}₺{conversion_suffix}\n\n"
            f"📍 Адрес: {safe_address}\n"
            f"📱 Контакт: {safe_contact}\n"
            f"💬 Комментарий: {safe_comment}"
        )
    bot.send_message(
        chat_id,
        user_order_summary,
        reply_markup=types.ReplyKeyboardRemove(),
    )
    # Send the acceptance separately, with its inline controls already attached.
    # Store this message's ID so cancellation/delivery updates address the controls.
    customer_order_message = bot.send_message(
        chat_id,
        tr(
            chat_id,
            "✅ Ваш заказ принят!\n"
            "⏳ Мы сообщим здесь, когда курьер примет ваш заказ, и укажем примерное время доставки.",
            "✅ Your order has been accepted!\n"
            "⏳ We will notify you here when the courier accepts your order and let you know the estimated delivery time.",
        ),
        reply_markup=customer_order_keyboard(chat_id, order_id),
    )
    conn_customer_message = None
    cursor_customer_message = None
    try:
        conn_customer_message = get_db_connection()
        cursor_customer_message = conn_customer_message.cursor()
        cursor_customer_message.execute(
            "UPDATE orders SET order_customer_message_id = ? WHERE order_id = ?",
            (int(customer_order_message.message_id), order_id),
        )
        conn_customer_message.commit()
    except Exception as exc:
        print(f"Customer message id save failed for order {order_id}: {exc}", flush=True)
    finally:
        if cursor_customer_message is not None:
            cursor_customer_message.close()
        if conn_customer_message is not None:
            conn_customer_message.close()


# ------------------------------------------------------------------------
#   Callback: возврат от комментария к контактным данным
# ------------------------------------------------------------------------
@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "back_to_contact")
def handle_back_to_contact(call):
    """Обработка нажатия кнопки 'Назад' в этапе комментария"""
    chat_id = call.from_user.id
    data = user_data.get(chat_id, {})

    bot.answer_callback_query(call.id)

    # Возвращаемся к предыдущему шагу (ввод контакта)
    data['wait_for_comment'] = False
    data['wait_for_contact'] = True

    # Показываем клавиатуру для ввода контакта
    kb = contact_keyboard(chat_id)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            "Введите контакт для связи:",
            "Enter your contact details:",
        ),
        reply_markup=kb
    )

    user_data[chat_id] = data

# ------------------------------------------------------------------------
#   29. /change: перевод в режим редактирования меню (только на английском)
# ------------------------------------------------------------------------
@ensure_user
@bot.message_handler(commands=['change'])
def cmd_change(message):
    chat_id = message.chat.id

    # Доступ к /change только владельцу и только в личном чате с ботом.
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        bot.send_message(chat_id, "У вас нет доступа к этой команде.")
        return

    # Инициализируем данные пользователя, если нужно
    if chat_id not in user_data:
        user_data[chat_id] = {
            "lang": "ru",
            "cart": [],
            "current_category": None,
            "wait_for_points": False,
            "wait_for_address": False,
            "wait_for_contact": False,
            "wait_for_comment": False,
            "wait_for_promo": False,
            "address": "",
            "contact": "",
            "comment": "",
            "pending_discount": 0,
            "pending_points_spent": 0,
            "promo_code": "",
            "promo_discount": 0,
            "temp_total_try": 0,
            "temp_user_points": 0,
            "edit_phase": None,
            "edit_cat": None,
            "edit_flavor": None,
            "edit_index": None,
            "edit_cart_phase": None,
            "awaiting_review_flavor": None,
            "awaiting_review_rating": False,
            "awaiting_review_comment": False,
            "temp_review_flavor": None,
            "temp_review_rating": 0
        }

    # Переходим в режим редактирования меню
    dismiss_private_point_prompt(chat_id)
    data = user_data[chat_id]
    data.pop("preorder_preview", None)
    data.update({
        "current_category": None,
        "wait_for_points": False,
        "wait_for_address": False,
        "wait_for_contact": False,
        "wait_for_comment": False,
        "wait_for_promo": False,
        "edit_phase": "choose_action",
        "edit_cat": None,
        "edit_flavor": None,
        "edit_index": None,
        "edit_cart_phase": None
    })
    bot.send_message(chat_id, "Menu editing: choose action", reply_markup=edit_action_keyboard())
    user_data[chat_id] = data
@ensure_user
@bot.message_handler(func=lambda m: m.text == "📦 New Supply")
def handle_new_supply(message):
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "У вас нет доступа.")

    # Берём всех пользователей из базы
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT chat_id FROM users")
    users = [row[0] for row in cur.fetchall()]
    cur.close()
    conn.close()

    # Шлём каждому сообщение
    for uid in users:
        try:
            init_user(uid)
            bot.send_message(
                uid,
                tr(
                    uid,
                    "🚚 Новая поставка прибыла. Проверьте меню.",
                    "🚚 A new shipment has arrived. Check the menu.",
                ),
            )
        except Exception as e:
            print(f"Не удалось отправить сообщение {uid}: {e}")

    bot.reply_to(message, "✅ Сообщение о новой поставке разослано всем пользователям.")

@bot.message_handler(commands=['stock'])
def cmd_stock(message: types.Message):
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "❌ You do not have access to this command.")
    if message.chat.id != GROUP_CHAT_ID:
        return bot.reply_to(message, "❌ This command is available only in the admin group.")

    parts = message.text.strip().split()
    if len(parts) != 2 or not parts[1].isdigit():
        return bot.reply_to(
            message,
            "Usage: /stock <total_deliveries>\nExample: /stock 42"
        )

    new_total = int(parts[1])
    conn = get_db_connection()
    cur = conn.cursor()

    # очищаем всё и вставляем новую метку
    cur.execute("DELETE FROM delivered_counts")
    cur.execute("INSERT INTO delivered_counts(currency, count) VALUES ('total', ?)", (new_total,))
    cur.execute("DELETE FROM delivered_log")

    conn.commit()
    cur.close()
    conn.close()

    # отвечаем коротко, без старого значения
    bot.reply_to(
        message,
        f"✅ Overall delivered orders count set to {new_total} pcs, and delivery log cleared."
    )


def profile_back_keyboard(chat_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "⬅️ Назад в профиль", "⬅️ Back to profile"),
        callback_data="profile",
    ))
    return kb


def show_profile(chat_id: int, call=None) -> None:
    init_user(chat_id)
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute("SELECT points FROM users WHERE chat_id = ?", (chat_id,))
    row = cursor_local.fetchone()
    points = int(row[0]) if row else 0
    cursor_local.execute("SELECT COUNT(*) FROM orders WHERE chat_id = ?", (chat_id,))
    order_count = int(cursor_local.fetchone()[0])
    cursor_local.execute(
        "SELECT AVG(rating), COUNT(*) FROM reviews "
        "WHERE order_id IS NOT NULL AND rating BETWEEN 1 AND 5"
    )
    review_row = cursor_local.fetchone() or (None, 0)
    average_rating = float(review_row[0]) if review_row[0] is not None else None
    review_count = int(review_row[1] or 0)
    cursor_local.close()
    conn_local.close()

    if review_count % 10 == 1 and review_count % 100 != 11:
        rating_count_ru = "оценка"
    elif review_count % 10 in (2, 3, 4) and review_count % 100 not in (12, 13, 14):
        rating_count_ru = "оценки"
    else:
        rating_count_ru = "оценок"
    rating_count_en = "rating" if review_count == 1 else "ratings"

    rating_ru = (
        f"⭐ Оценка магазина: <b>{average_rating:.1f}/5</b> · "
        f"{review_count} {rating_count_ru}"
        if average_rating is not None
        else "⭐ Оценка магазина: пока нет оценок"
    )
    rating_en = (
        f"⭐ Store rating: <b>{average_rating:.1f}/5</b> · "
        f"{review_count} {rating_count_en}"
        if average_rating is not None
        else "⭐ Store rating: no ratings yet"
    )

    text = tr(
        chat_id,
        "<b>👤 Профиль</b>\n\n"
        f"🎁 Баллы: <b>{points}</b>\n"
        "1 балл = 1₺ скидки\n"
        f"📦 Заказы: <b>{order_count}</b>\n"
        f"{rating_ru}",
        "<b>👤 Profile</b>\n\n"
        f"🎁 Points: <b>{points}</b>\n"
        "1 point = 1₺ discount\n"
        f"📦 Orders: <b>{order_count}</b>\n"
        f"{rating_en}",
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(
            text=tr(chat_id, "📦 Мои заказы", "📦 My orders"),
            callback_data="profile_history",
        ),
        types.InlineKeyboardButton(
            text=tr(chat_id, "⭐ Отзывы", "⭐ Reviews"),
            callback_data="profile_reviews|0",
        ),
    )
    kb.add(
        types.InlineKeyboardButton(
            text=tr(chat_id, "🎁 Пригласить друга", "🎁 Invite a friend"),
            callback_data="profile_referral",
        ),
        types.InlineKeyboardButton(
            text=tr(chat_id, "🌐 Язык", "🌐 Language"),
            callback_data="profile_language",
        ),
    )
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "ℹ️ Помощь", "ℹ️ Help"),
        callback_data="profile_help",
    ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    render_inline_screen(
        chat_id,
        text,
        kb,
        call,
        allow_media_edit=False,
    )


def show_points_info(chat_id: int, call=None) -> None:
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute("SELECT points FROM users WHERE chat_id = ?", (chat_id,))
    row = cursor_local.fetchone()
    cursor_local.close()
    conn_local.close()
    points = int(row[0]) if row else 0
    render_inline_screen(
        chat_id,
        tr(
            chat_id,
            f"<b>🎁 Бонусные баллы</b>\n\nУ вас <b>{points}</b> баллов.\n1 балл = 1₺ скидки.",
            f"<b>🎁 Bonus points</b>\n\nYou have <b>{points}</b> points.\n1 point = 1₺ discount.",
        ),
        profile_back_keyboard(chat_id),
        call,
        allow_media_edit=False,
    )


def show_referral_info(chat_id: int, call=None) -> None:
    """Показывает персональную ссылку и точные условия реферального бонуса."""
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "SELECT referral_code FROM users WHERE chat_id = ?",
        (chat_id,),
    )
    row = cursor_local.fetchone()

    referral_code = str(row[0]).strip() if row and row[0] else ""
    if not referral_code:
        referral_code = generate_ref_code()
        while True:
            cursor_local.execute(
                "SELECT 1 FROM users WHERE referral_code = ?",
                (referral_code,),
            )
            if cursor_local.fetchone() is None:
                break
            referral_code = generate_ref_code()
        cursor_local.execute(
            "UPDATE users SET referral_code = ? WHERE chat_id = ?",
            (referral_code, chat_id),
        )
        conn_local.commit()

    cursor_local.close()
    conn_local.close()

    bot_username = bot.get_me().username
    invite_link = f"https://t.me/{bot_username}?start=ref={referral_code}"
    share_text = tr(
        chat_id,
        "Заказывай через этого бота — вот моя персональная ссылка:",
        "Order through this bot — here is my personal link:",
    )
    share_url = "https://t.me/share/url?" + urlencode({
        "url": invite_link,
        "text": share_text,
    })

    text = tr(
        chat_id,
        "<b>🎁 Пригласить друга</b>\n\n"
        "Поделитесь своей персональной ссылкой с другом. "
        "Если новый пользователь перейдёт по ней и оформит свой первый заказ, "
        f"вам начислят <b>{REFERRAL_BONUS_POINTS} баллов</b>.\n\n"
        f"<b>{REFERRAL_BONUS_POINTS} баллов = {REFERRAL_BONUS_POINTS}₺ скидки.</b>\n"
        "Баллы можно использовать при оформлении следующего заказа.\n\n"
        f"Ваша ссылка:\n<code>{html.escape(invite_link)}</code>",
        "<b>🎁 Invite a friend</b>\n\n"
        "Share your personal link with a friend. If a new user opens it "
        "and places their first order, "
        f"you will receive <b>{REFERRAL_BONUS_POINTS} points</b>.\n\n"
        f"<b>{REFERRAL_BONUS_POINTS} points = {REFERRAL_BONUS_POINTS}₺ discount.</b>\n"
        "You can use the points on your next order.\n\n"
        f"Your link:\n<code>{html.escape(invite_link)}</code>",
    )

    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "📤 Поделиться ссылкой", "📤 Share link"),
        url=share_url,
    ))
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "⬅️ Назад в профиль", "⬅️ Back to profile"),
        callback_data="profile",
    ))
    render_inline_screen(
        chat_id,
        text,
        kb,
        call,
        allow_media_edit=False,
    )


def show_order_history(chat_id: int, call=None) -> None:
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "SELECT order_id, items_json, total, timestamp, promo_code, promo_discount "
        "FROM orders "
        "WHERE chat_id = ? ORDER BY timestamp DESC LIMIT 10",
        (chat_id,),
    )
    rows = cursor_local.fetchall()
    cursor_local.close()
    conn_local.close()

    if not rows:
        text = tr(
            chat_id,
            "<b>📦 Мои заказы</b>\n\nУ вас пока нет заказов.",
            "<b>📦 My orders</b>\n\nYou do not have any orders yet.",
        )
    else:
        blocks = [tr(chat_id, "<b>📦 Последние заказы</b>", "<b>📦 Recent orders</b>")]
        for order_id, items_json, total, timestamp, promo_code, promo_discount in rows:
            try:
                items = json.loads(items_json)
            except (json.JSONDecodeError, TypeError):
                items = []
            grouped = {}
            for item in items:
                flavor = str(item.get("flavor", "—"))
                grouped[flavor] = grouped.get(flavor, 0) + 1
            summary = ", ".join(
                f"{html.escape(flavor)} × {qty}" for flavor, qty in grouped.items()
            ) or "—"
            date = str(timestamp).split("T")[0]
            promo_history_line = (
                f"🎟 {html.escape(str(promo_code))}: "
                f"−{format_money(promo_discount or 0)}₺\n"
                if promo_code else ""
            )
            blocks.append(
                f"<b>#{order_id} · {html.escape(date)}</b>\n"
                f"{summary}\n"
                f"{promo_history_line}"
                f"{tr(chat_id, 'Итого', 'Total')}: {format_money(total)}₺"
            )
        text = "\n\n".join(blocks)

    render_inline_screen(
        chat_id,
        text,
        profile_back_keyboard(chat_id),
        call,
        allow_media_edit=False,
    )


def review_date_text(timestamp: str) -> str:
    """Дата отзыва по часовому поясу магазина."""
    try:
        parsed = datetime.datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        local_time = parsed.astimezone(pytz.timezone("Europe/Istanbul"))
        return local_time.strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return str(timestamp or "")[:10]


def public_reviews_keyboard(chat_id: int, page: int, page_count: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    navigation = []
    if page > 0:
        navigation.append(types.InlineKeyboardButton(
            text="◀️",
            callback_data=f"profile_reviews|{page - 1}",
        ))
    if page + 1 < page_count:
        navigation.append(types.InlineKeyboardButton(
            text="▶️",
            callback_data=f"profile_reviews|{page + 1}",
        ))
    if navigation:
        kb.row(*navigation)
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "⬅️ Назад в профиль", "⬅️ Back to profile"),
        callback_data="profile",
    ))
    return kb


def show_public_reviews(chat_id: int, page: int = 0, call=None) -> None:
    """Показывает общий рейтинг и максимум 15 последних проверенных оценок."""
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "SELECT AVG(rating), COUNT(*) FROM reviews "
        "WHERE order_id IS NOT NULL AND rating BETWEEN 1 AND 5"
    )
    summary = cursor_local.fetchone() or (None, 0)
    average_rating = float(summary[0]) if summary[0] is not None else None
    review_count = int(summary[1] or 0)
    cursor_local.execute(
        """
        SELECT r.rating, r.comment, r.comment_visible, r.timestamp,
               COALESCE(NULLIF(TRIM(u.first_name), ''), '')
          FROM reviews AS r
          LEFT JOIN users AS u ON u.chat_id = r.chat_id
         WHERE r.order_id IS NOT NULL
           AND r.rating BETWEEN 1 AND 5
         ORDER BY r.timestamp DESC, r.review_id DESC
         LIMIT ?
        """,
        (PUBLIC_REVIEW_LIMIT,),
    )
    rows = cursor_local.fetchall()
    cursor_local.execute(
        "SELECT rating, COUNT(*) FROM reviews "
        "WHERE order_id IS NOT NULL AND rating BETWEEN 1 AND 5 "
        "GROUP BY rating"
    )
    distribution = {int(rating): int(count) for rating, count in cursor_local.fetchall()}
    cursor_local.close()
    conn_local.close()

    page_count = max((len(rows) + REVIEWS_PER_PAGE - 1) // REVIEWS_PER_PAGE, 1)
    page = max(0, min(int(page), page_count - 1))
    visible = rows[page * REVIEWS_PER_PAGE:(page + 1) * REVIEWS_PER_PAGE]

    if average_rating is None:
        text = tr(
            chat_id,
            "<b>⭐ Отзывы покупателей</b>\n\nОценок пока нет.",
            "<b>⭐ Customer reviews</b>\n\nThere are no ratings yet.",
        )
    else:
        heading = tr(
            chat_id,
            f"<b>⭐ {average_rating:.1f} из 5 · {review_count} оценок</b>",
            f"<b>⭐ {average_rating:.1f} out of 5 · {review_count} ratings</b>",
        )
        scale = "\n".join(
            f"{'★' * rating}{'☆' * (5 - rating)} — {distribution.get(rating, 0)}"
            for rating in range(5, 0, -1)
        )
        blocks = [heading, scale]
        if visible:
            blocks.append(tr(chat_id, "<b>Последние отзывы</b>", "<b>Recent reviews</b>"))
        for rating, comment, comment_visible, timestamp, first_name in visible:
            display_name = str(first_name or "").strip() or tr(chat_id, "Покупатель", "Customer")
            safe_name = html.escape(display_name[:40])
            stars = "★" * int(rating) + "☆" * (5 - int(rating))
            block = f"<b>{stars} {safe_name} · {review_date_text(timestamp)}</b>"
            if comment and int(comment_visible or 0):
                compact_comment = re.sub(r"\s+", " ", str(comment)).strip()[:350]
                if compact_comment:
                    block += f"\n{html.escape(compact_comment)}"
            blocks.append(block)
        text = "\n\n".join(blocks)

    render_inline_screen(
        chat_id,
        text,
        public_reviews_keyboard(chat_id, page, page_count),
        call,
        allow_media_edit=False,
    )


def show_payment_info(chat_id: int, call=None) -> None:
    """One private message per payment method, with a copy button for each value."""
    if not is_owner(chat_id):
        return
    methods = [
        (key, labels[0], detail) for key, labels in PAYMENT_METHODS.items()
        if (detail := payment_detail(key))
    ]
    back = back_to_main_keyboard(chat_id)
    if not methods:
        return render_inline_screen(
            chat_id, "Платёжные реквизиты не настроены. Проверьте /envcheck.",
            back, call, allow_media_edit=False,
        )

    for index, (method_key, title, detail) in enumerate(methods):
        text = f"<b>{html.escape(title)}</b>\n\n{payment_detail_html(detail, method_key=method_key)}"
        keyboard = payment_copy_keyboard(chat_id, detail, method_key=method_key)
        if index == len(methods) - 1:
            if keyboard is None:
                keyboard = back
            else:
                keyboard.keyboard.extend(back.keyboard)
        render_inline_screen(
            chat_id, text, keyboard, call if index == 0 else None, allow_media_edit=False,
        )


def show_help_info(chat_id: int, call=None) -> None:
    text = tr(
        chat_id,
        "<b>ℹ️ Как сделать заказ</b>\n\n"
        "1. Выберите модель и вкус.\n"
        "2. Добавьте нужное количество в корзину.\n"
        "3. Откройте корзину и нажмите «Оформить».\n"
        "4. Укажите доставку и подтвердите заказ.\n\n"
        "Если что-то пошло не так, используйте кнопки «Назад» — корзина сохранится.",
        "<b>ℹ️ How to order</b>\n\n"
        "1. Choose a model and flavor.\n"
        "2. Add the required quantity to your cart.\n"
        "3. Open the cart and tap “Checkout”.\n"
        "4. Enter delivery details and confirm the order.\n\n"
        "If something goes wrong, use the Back buttons — your cart will be preserved.",
    )
    render_inline_screen(
        chat_id,
        text,
        profile_back_keyboard(chat_id),
        call,
        allow_media_edit=False,
    )


@bot.callback_query_handler(func=lambda call: call.data == "profile")
def handle_profile(call):
    init_user(call.from_user.id)
    bot.answer_callback_query(call.id)
    show_profile(call.from_user.id, call)


@bot.callback_query_handler(func=lambda call: call.data == "profile_points")
def handle_profile_points(call):
    init_user(call.from_user.id)
    bot.answer_callback_query(call.id)
    show_points_info(call.from_user.id, call)


@bot.callback_query_handler(func=lambda call: call.data == "profile_referral")
def handle_profile_referral(call):
    init_user(call.from_user.id)
    bot.answer_callback_query(call.id)
    show_referral_info(call.from_user.id, call)


@bot.callback_query_handler(func=lambda call: call.data == "profile_history")
def handle_profile_history(call):
    init_user(call.from_user.id)
    bot.answer_callback_query(call.id)
    show_order_history(call.from_user.id, call)


@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("profile_reviews|")
)
def handle_profile_reviews(call):
    init_user(call.from_user.id)
    try:
        page = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        page = 0
    bot.answer_callback_query(call.id)
    show_public_reviews(call.from_user.id, page, call)


@bot.callback_query_handler(func=lambda call: call.data == "profile_payment")
def handle_profile_payment(call):
    if not is_owner(call.from_user.id) or call.message.chat.id != ADMIN_ID:
        return bot.answer_callback_query(
            call.id,
            "У вас нет доступа.",
            show_alert=True,
        )
    init_user(call.from_user.id)
    bot.answer_callback_query(call.id)
    show_payment_info(call.from_user.id, call)


@bot.callback_query_handler(func=lambda call: call.data == "profile_help")
def handle_profile_help(call):
    init_user(call.from_user.id)
    bot.answer_callback_query(call.id)
    show_help_info(call.from_user.id, call)


@bot.callback_query_handler(func=lambda call: call.data == "profile_language")
def handle_profile_language(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    user_data[chat_id]["changing_language"] = True
    user_data[chat_id]["language_return"] = "profile"
    bot.answer_callback_query(call.id)
    render_inline_screen(
        chat_id,
        "<b>🌐 Выберите язык / Choose your language</b>",
        get_inline_language_buttons(
            chat_id,
            include_back=True,
            back_callback="profile",
        ),
        call,
        allow_media_edit=False,
    )


# ------------------------------------------------------------------------
#   30. Пользовательские команды
# ------------------------------------------------------------------------
@ensure_user
@bot.message_handler(commands=['points'])
def cmd_points(message):
    chat_id = message.chat.id
    if message.chat.type == "private" and is_owner(message.from_user.id) and len(message.text.split(maxsplit=1)) == 2:
        return cmd_customer_balance(message)
    init_user(chat_id)
    show_points_info(chat_id)


@ensure_user
@bot.message_handler(commands=['history'])
def cmd_history(message):
    chat_id = message.chat.id
    init_user(chat_id)
    show_order_history(chat_id)


# ------------------------------------------------------------------------
#   31. Хендлер /convert — курсы и конвертация суммы TRY
# ------------------------------------------------------------------------
@ensure_user
@bot.message_handler(commands=['convert'])
def cmd_convert(message):
    chat_id = message.chat.id
    init_user(chat_id)
    parts   = message.text.split()
    rates   = fetch_rates()
    rub     = rates.get("RUB", 0)
    usd     = rates.get("USD", 0)
    eur     = rates.get("EUR", 0)
    uah     = rates.get("UAH", 0)

    # Если хотя бы один курс не вытащился — сразу вылетаем
    if 0 in (rub, usd, eur, uah):
        return bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Курсы валют сейчас недоступны, попробуйте позже.",
                "Exchange rates are currently unavailable. Please try again later.",
            ),
            reply_markup=back_to_main_keyboard(chat_id),
        )

    # Просто показать текущие курсы
    if len(parts) == 1:
        text = tr(
            chat_id,
            "📊 Курс лиры сейчас:\n"
            f"1₺ = {rub:.2f} ₽\n"
            f"1₺ = {usd:.2f} $\n"
            f"1₺ = {uah:.2f} ₴\n\n"
            f"1₺ = {eur:.2f} €\n"
            "Для пересчёта напишите: /convert 1300",
            "📊 Current Turkish lira rates:\n"
            f"1₺ = {rub:.2f} ₽\n"
            f"1₺ = {usd:.2f} $\n"
            f"1₺ = {uah:.2f} ₴\n\n"
            f"1₺ = {eur:.2f} €\n"
            "To convert an amount, send: /convert 1300",
        )
        return bot.send_message(chat_id, text, reply_markup=back_to_main_keyboard(chat_id))

    # Если передали сумму — делаем расчёт
    if len(parts) == 2:
        try:
            amount = float(parts[1].replace(",", "."))
        except ValueError:
            return bot.send_message(
                chat_id,
                tr(
                    chat_id,
                    "Формат: /convert 1300 (или другую сумму в лирах)",
                    "Format: /convert 1300 (or another amount in TRY)",
                ),
                reply_markup=back_to_main_keyboard(chat_id),
            )

        res_rub = amount * rub
        res_usd = amount * usd
        # вот здесь мы прибавляем 2 ₼ к евро
        res_eur = amount * eur + 2
        res_uah = amount * uah

        text = (
            f"{amount:.2f}₺ = {res_rub:.2f} ₽\n"
            f"{amount:.2f}₺ = {res_usd:.2f} $\n"
            f"{amount:.2f}₺ = {res_eur:.2f} €\n"
            f"{amount:.2f}₺ = {res_uah:.2f} ₴"
        )
        return bot.send_message(chat_id, text, reply_markup=back_to_main_keyboard(chat_id))

    # Если больше аргументов — просим уточнить
    return bot.send_message(
        chat_id,
        tr(chat_id, "Использование: /convert 1300", "Usage: /convert 1300"),
        reply_markup=back_to_main_keyboard(chat_id),
    )

@ensure_user
@bot.message_handler(commands=['total'])
def cmd_total(message):
    chat_id = message.chat.id
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "У вас нет доступа.")

    lines = []
    total_pcs = 0

    for cat, cat_data in menu.items():
        cat_lines = []
        cat_total = 0

        for itm in cat_data.get("flavors", []):
            stock = int(itm.get("stock", 0))
            if stock <= 0:
                continue  # ⬅️ скрываем нулевые вкусы

            flavor = itm.get("flavor", "—")
            cat_total += stock
            total_pcs += stock
            cat_lines.append(f"  • {flavor} — {stock} pcs")

        # если в категории есть хоть что-то — показываем
        if cat_lines:
            lines.append(f"<b>{cat}</b>:")
            lines.extend(cat_lines)
            lines.append("")

    # убираем последний перенос
    if lines and lines[-1] == "":
        lines.pop()

    lines.append(f"\n<b>Total:</b> {total_pcs} pcs")

    text = "\n".join(lines) if total_pcs > 0 else "No stock available."
    bot.send_message(chat_id, text, parse_mode="HTML")


@bot.message_handler(commands=['stocknow'])
def cmd_stocknow(message: types.Message):
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "❌ You do not have access to this command.")
    if message.chat.id != GROUP_CHAT_ID:
        return bot.reply_to(message, "❌ This command is available only in the admin group.")

    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT SUM(count) FROM delivered_counts")
    total = cur.fetchone()[0] or 0
    cur.close()
    conn.close()

    bot.reply_to(message, f"✅ Total delivered: {total} pcs.")



@ensure_user
@bot.message_handler(commands=['payment'])
def cmd_payment(message):
    chat_id = message.chat.id
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        bot.send_message(chat_id, "У вас нет доступа к этой команде.")
        return
    init_user(chat_id)
    show_payment_info(chat_id)


@ensure_user
@bot.message_handler(commands=['envcheck'])
def cmd_envcheck(message):
    """Показывает владельцу версию процесса и наличие секретов без их значений."""
    chat_id = message.chat.id
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        bot.send_message(chat_id, "У вас нет доступа к этой команде.")
        return

    status_lines = []
    for _method_key, (_label_ru, _label_en, env_name) in PAYMENT_METHODS.items():
        configured = bool(os.getenv(env_name, "").strip())
        status_lines.append(f"{'✅' if configured else '❌'} <code>{env_name}</code>")

    deployment_id = os.getenv("RAILWAY_DEPLOYMENT_ID", "не определён")
    text = (
        "<b>🔎 Проверка запущенного процесса</b>\n\n"
        f"Версия: <code>{html.escape(BOT_VERSION)}</code>\n"
        f"Deployment: <code>{html.escape(deployment_id)}</code>\n\n"
        + "\n".join(status_lines)
    )
    bot.send_message(chat_id, text)


def payment_source(extra):
    # Older active cards have no suffix. A final card always uses a distinct one.
    if not extra:
        return ""
    if len(extra) != 1 or extra[0] not in ("delivery", "all", "done"):
        raise ValueError("Unexpected payment menu")
    return extra[0]


def payment_return_keyboard(order_id, customer_chat_id, method, source):
    if source == "done":
        return delivered_order_keyboard(order_id)
    if source in ("delivery", "all"):
        return delivery_method_keyboard(order_id, method, show_all=source == "all")
    return admin_order_keyboard(order_id, customer_chat_id, method)


def reject_payment_callback(call) -> bool:
    """Разрешает платёжные кнопки только владельцу в админ-группе."""
    if is_owner(call.from_user.id) and call.message.chat.id == GROUP_CHAT_ID:
        return False
    bot.answer_callback_query(
        call.id,
        "У вас нет доступа.",
        show_alert=True,
    )
    return True


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith((
    "payment_menu|", "payment_back|", "order_delivered|", "delivery_other_method|",
    "back_to_options|", "back_to_group|",
)))
@delivery_lifecycle_guard
def handle_order_menu(call):
    """Open the payment or delivery menu on the current order, including older cards."""
    if reject_payment_callback(call):
        return
    try:
        action, raw_id, *extra = call.data.split("|")
        source = payment_source(extra) if action in ("payment_menu", "payment_back") else ""
        order_id = int(raw_id)
        if not 0 < order_id <= 2**63 - 1:
            raise ValueError
    except (ValueError, TypeError):
        return bot.answer_callback_query(call.id, "Некорректный заказ.", show_alert=True)

    try:
        row = payment_order_target(order_id, group_message_id=call.message.message_id, delivered=source == "done")
        if not row:
            return bot.answer_callback_query(
                call.id, "Заказ закрыт, отменён или карточка устарела.", show_alert=True,
            )
        if action == "payment_menu":
            markup = payment_methods_keyboard(order_id, source)
        elif action == "order_delivered":
            markup = delivery_method_keyboard(order_id, row[3])
        elif action == "delivery_other_method":
            markup = delivery_method_keyboard(order_id, show_all=True)
        else:
            markup = payment_return_keyboard(order_id, int(row[0]), row[3], source)
        updated = delivery_edit_order_markup(
            call.message.chat.id, call.message.message_id, markup, delivered=source == "done",
        )
    except sqlite3.Error as exc:
        print(f"Order menu {order_id}: {type(exc).__name__}", flush=True)
        updated = False
    if not updated:
        return bot.answer_callback_query(
            call.id, "Не удалось обновить кнопки заказа. Попробуйте ещё раз.", show_alert=True,
        )
    bot.answer_callback_query(call.id)


def save_open_order_payment(order_id: int, method_key: str) -> bool:
    try:
        with preorder_db(write=True) as db:
            return db.execute(
                "UPDATE orders SET delivery_currency = ? WHERE order_id = ? "
                "AND order_status IN ('active', 'omw') AND delivered_at IS NULL",
                (method_key, order_id),
            ).rowcount == 1
    except sqlite3.Error as exc:
        print(f"Payment method save failed for order {order_id}: {type(exc).__name__}", flush=True)
        return False


@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("payment_send|")
)
@delivery_lifecycle_guard
def handle_payment_send(call):
    if reject_payment_callback(call):
        return
    try:
        _, order_id_raw, method_key, *extra = call.data.split("|")
        source = payment_source(extra)
        delivered = source == "done"
        order_id = int(order_id_raw)
        if not 0 < order_id <= 2**63 - 1:
            raise ValueError
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Некорректные данные.", show_alert=True)

    method = PAYMENT_METHODS.get(method_key)
    if not method:
        return bot.answer_callback_query(call.id, "Неизвестный способ оплаты.", show_alert=True)
    detail = payment_detail(method_key)
    if not detail:
        return bot.answer_callback_query(
            call.id,
            f"Сначала настройте {method[2]} в Railway Variables.",
            show_alert=True,
        )
    order_row = payment_order_target(order_id, group_message_id=call.message.message_id, delivered=delivered)
    if not order_row:
        return bot.answer_callback_query(call.id, "Заказ закрыт, отменён или карточка устарела.", show_alert=True)

    customer_chat_id = int(order_row[0])
    init_user(customer_chat_id)
    order_price_all = stored_order_price_text(customer_chat_id, order_id)
    method_name = tr(customer_chat_id, method[0], method[1])
    detail_html = payment_detail_html(detail, method_key=method_key)
    copy_keyboard = payment_copy_keyboard(customer_chat_id, detail, method_key=method_key)
    amount_label = (tr(customer_chat_id, "Сумма заказа", "Order total") if delivered
                    else tr(customer_chat_id, "К оплате", "Amount due"))
    message_text = tr(
        customer_chat_id,
        f"<b>💳 Реквизиты для оплаты заказа №{order_id}</b>\n\nСпособ: <b>{method_name}</b>",
        f"<b>💳 Payment details for order #{order_id}</b>\n\nMethod: <b>{method_name}</b>",
    )
    message_text += f"\n{amount_label}: <b>{order_price_all}</b>\n\n{detail_html}"
    if copy_keyboard:
        message_text += "\n\n" + tr(
            customer_chat_id,
            "Нажмите нужную кнопку 📋, чтобы скопировать реквизит.",
            "Tap a 📋 button to copy the corresponding detail.",
        )
    if not delivered:
        message_text += "\n\n" + tr(
            customer_chat_id,
            "После доставки бот предложит загрузить подтверждение оплаты. При оплате наличными чек не требуется.",
            "After delivery, the bot will offer to upload your payment confirmation. No receipt is required for cash payments.",
        )
    try:
        bot.send_message(
            customer_chat_id,
            message_text,
            reply_markup=copy_keyboard,
        )
    except Exception as exc:
        print(f"Payment details delivery failed for order {order_id}: {type(exc).__name__}", flush=True)
        return bot.answer_callback_query(
            call.id,
            "Не удалось отправить пользователю. Возможно, он заблокировал бота.",
            show_alert=True,
        )

    # Sending details after delivery must not change payment, receipt or delivery records.
    selected = order_row[3]
    if delivered:
        callback_text = f"Реквизиты отправлены покупателю: {method[0]}."
    elif save_open_order_payment(order_id, method_key):
        selected = method_key
        callback_text = f"Отправлено и сохранено: {method[0]}"
    else:
        callback_text = (
            f"{method[0]} отправлены, но способ не сохранился. "
            "При доставке выберите его вручную."
        )
    updated = delivery_edit_order_markup(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=payment_return_keyboard(order_id, customer_chat_id, selected, source),
        delivered=delivered,
    )
    if not updated:
        callback_text += " Кнопки не обновились. Нажмите «Назад», чтобы не отправлять повторно."
    bot.answer_callback_query(call.id, callback_text, show_alert=True)


def delivered_payment_keyboard(
    chat_id: int,
    order_id: int,
    proof_required: bool,
) -> types.InlineKeyboardMarkup:
    """Кнопки под сообщением о доставке."""
    kb = types.InlineKeyboardMarkup(row_width=1)
    if proof_required:
        kb.add(types.InlineKeyboardButton(
            text=tr(chat_id, "📎 Отправить чек", "📎 Upload payment proof"),
            callback_data=f"upload_proof|{order_id}",
        ))
    else:
        kb.add(types.InlineKeyboardButton(
            text=tr(chat_id, "⭐ Оценить заказ", "⭐ Rate the order"),
            callback_data=f"review_start|{order_id}",
        ))
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    return kb


def payment_proof_review_keyboard(proof_id: int) -> types.InlineKeyboardMarkup:
    """Действия владельца над присланным подтверждением оплаты."""
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(
            text="✅ Подтвердить оплату",
            callback_data=f"proof_accept|{proof_id}",
        ),
        types.InlineKeyboardButton(
            text="🔄 Попросить другой чек",
            callback_data=f"proof_retry|{proof_id}",
        ),
    )
    return kb


def send_delivered_customer_message(
    chat_id: int,
    order_id: int,
    proof_required: bool,
) -> None:
    """Сообщает о доставке и, при онлайн-оплате, предлагает прислать чек."""
    init_user(chat_id)
    if proof_required:
        user_data[chat_id]["awaiting_payment_proof_order_id"] = order_id
    else:
        user_data[chat_id].pop("awaiting_payment_proof_order_id", None)

    order_price_all = stored_order_price_text(chat_id, order_id)
    if proof_required:
        text = tr(
            chat_id,
            f"<b>✅ Ваш заказ №{order_id} доставлен!</b>\n\n"
            f"Сумма заказа: <b>{order_price_all}</b>\n\n"
            "Спасибо, что выбрали нас ❤️\n\n"
            "💳 Для выбранного способа оплаты требуется подтверждение. "
            "Отправьте фотографию чека или файл подтверждения.\n\n"
            "После проверки оплаты появится возможность оценить заказ.",
            f"<b>✅ Your order #{order_id} has been delivered!</b>\n\n"
            f"Order total: <b>{order_price_all}</b>\n\n"
            "Thank you for choosing us ❤️\n\n"
            "💳 The selected payment method requires confirmation. "
            "Send a photo or a file confirming the payment.\n\n"
            "You will be able to rate the order after the payment is verified.",
        )
    else:
        text = tr(
            chat_id,
            f"<b>✅ Ваш заказ №{order_id} доставлен!</b>\n\n"
            f"Сумма заказа: <b>{order_price_all}</b>\n\n"
            "Спасибо, что выбрали нас ❤️\n\n"
            "Подтверждение оплаты не требуется. Теперь вы можете оценить заказ.",
            f"<b>✅ Your order #{order_id} has been delivered!</b>\n\n"
            f"Order total: <b>{order_price_all}</b>\n\n"
            "Thank you for choosing us ❤️\n\n"
            "Payment confirmation is not required. You can now rate the order.",
        )
    bot.send_message(
        chat_id,
        text,
        reply_markup=delivered_payment_keyboard(chat_id, order_id, proof_required),
    )


def review_rating_keyboard(chat_id: int, order_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=5)
    kb.row(*[
        types.InlineKeyboardButton(
            text=f"{rating}⭐",
            callback_data=f"review_rate|{order_id}|{rating}",
        )
        for rating in range(1, 6)
    ])
    kb.add(types.InlineKeyboardButton(
        text=nav_text(chat_id, "menu"),
        callback_data="go_back_to_categories",
    ))
    return kb


def review_comment_choice_keyboard(chat_id: int, order_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "✍️ Добавить комментарий", "✍️ Add a comment"),
        callback_data=f"review_comment|{order_id}",
    ))
    kb.add(types.InlineKeyboardButton(
        text=tr(chat_id, "Без комментария", "No comment"),
        callback_data=f"review_skip|{order_id}",
    ))
    return kb


def review_skip_text(chat_id: int) -> str:
    return tr(chat_id, "Без комментария", "No comment")


def review_reply_keyboard(chat_id: int) -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(review_skip_text(chat_id))
    return kb


def clear_reviews_confirmation_keyboard() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(
            text="🗑 Да, удалить все",
            callback_data="clear_reviews_confirm",
        ),
        types.InlineKeyboardButton(
            text="❌ Отмена",
            callback_data="clear_reviews_cancel",
        ),
    )
    return kb


@bot.message_handler(commands=["clearreviews"])
def cmd_clear_reviews(message):
    """Запрашивает подтверждение полного удаления оценок и комментариев."""
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        return bot.reply_to(message, "У вас нет доступа к этой команде.")

    connection = get_db_connection()
    cursor = connection.cursor()
    cursor.execute("SELECT COUNT(*) FROM reviews")
    review_count = int(cursor.fetchone()[0] or 0)
    cursor.close()
    connection.close()

    if review_count == 0:
        return bot.reply_to(message, "Отзывы уже отсутствуют.")

    bot.send_message(
        message.chat.id,
        f"<b>Удалить все отзывы?</b>\n\n"
        f"Будут безвозвратно удалены оценки и комментарии: <b>{review_count}</b>.",
        reply_markup=clear_reviews_confirmation_keyboard(),
    )


def reject_clear_reviews_callback(call) -> bool:
    if is_owner(call.from_user.id) and call.message.chat.type == "private":
        return False
    bot.answer_callback_query(call.id, "У вас нет доступа.", show_alert=True)
    return True


@bot.callback_query_handler(func=lambda call: call.data == "clear_reviews_confirm")
def handle_clear_reviews_confirm(call):
    if reject_clear_reviews_callback(call):
        return

    connection = get_db_connection()
    cursor = connection.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT COUNT(*) FROM reviews")
        review_count = int(cursor.fetchone()[0] or 0)
        cursor.execute("DELETE FROM reviews")
        connection.commit()
    except sqlite3.Error as exc:
        connection.rollback()
        print(f"Clear reviews failed: {exc}", flush=True)
        return bot.answer_callback_query(
            call.id,
            "Не удалось удалить отзывы. Ошибка записана в Railway Logs.",
            show_alert=True,
        )
    finally:
        cursor.close()
        connection.close()

    bot.edit_message_text(
        f"✅ Все отзывы удалены: <b>{review_count}</b>.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=None,
    )
    bot.answer_callback_query(call.id, "Отзывы удалены")


@bot.callback_query_handler(func=lambda call: call.data == "clear_reviews_cancel")
def handle_clear_reviews_cancel(call):
    if reject_clear_reviews_callback(call):
        return
    bot.edit_message_text(
        "Очистка отзывов отменена.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=None,
    )
    bot.answer_callback_query(call.id, "Отменено")


def review_order_row(order_id: int, chat_id: int):
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "SELECT order_id, delivered_at, delivery_currency, payment_status FROM orders "
        "WHERE order_id = ? AND chat_id = ?",
        (order_id, chat_id),
    )
    row = cursor_local.fetchone()
    cursor_local.close()
    conn_local.close()
    return row


def payment_allows_review(delivery_currency, payment_status) -> bool:
    """Онлайн-заказ можно оценить только после подтверждения его оплаты."""
    method = str(delivery_currency or "").casefold()
    if method in PROOF_REQUIRED_DELIVERY_METHODS:
        return str(payment_status or "").casefold() == "confirmed"
    return True


def review_moderation_keyboard(review_id: int, visible: bool) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    if visible:
        kb.add(types.InlineKeyboardButton(
            text="🚫 Скрыть текст комментария",
            callback_data=f"review_hide|{review_id}",
        ))
    else:
        kb.add(types.InlineKeyboardButton(
            text="↩️ Показать текст комментария",
            callback_data=f"review_show|{review_id}",
        ))
    return kb


def notify_owner_about_review(review_id: int) -> None:
    """Присылает владельцу комментарий; оценка остаётся в рейтинге при скрытии текста."""
    target_chat_id = PERSONAL_CHAT_ID or ADMIN_ID
    if not target_chat_id:
        return
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        """
        SELECT r.order_id, r.rating, r.comment, r.comment_visible,
               COALESCE(NULLIF(TRIM(u.first_name), ''), 'Покупатель')
          FROM reviews AS r
          LEFT JOIN users AS u ON u.chat_id = r.chat_id
         WHERE r.review_id = ?
        """,
        (review_id,),
    )
    row = cursor_local.fetchone()
    cursor_local.close()
    conn_local.close()
    if not row or not str(row[2] or "").strip():
        return
    order_id, rating, comment, visible, first_name = row
    stars = "★" * int(rating) + "☆" * (5 - int(rating))
    text = (
        f"<b>⭐ Новый отзыв к заказу №{int(order_id)}</b>\n\n"
        f"{stars} · {html.escape(str(first_name)[:40])}\n"
        f"{html.escape(str(comment))}"
    )
    try:
        bot.send_message(
            target_chat_id,
            text,
            reply_markup=review_moderation_keyboard(review_id, bool(visible)),
        )
    except Exception as exc:
        print(f"Review notification failed for review {review_id}: {exc}", flush=True)


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("review_start|")
)
def handle_review_start(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    try:
        order_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)
    order_row = review_order_row(order_id, chat_id)
    if not order_row or not order_row[1]:
        return bot.answer_callback_query(
            call.id,
            tr(chat_id, "Этот заказ нельзя оценить.", "This order cannot be rated."),
            show_alert=True,
        )
    if not payment_allows_review(order_row[2], order_row[3]):
        return bot.answer_callback_query(
            call.id,
            tr(
                chat_id,
                "Сначала отправьте чек и дождитесь подтверждения оплаты.",
                "Please upload payment proof and wait for payment confirmation first.",
            ),
            show_alert=True,
        )
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute("SELECT 1 FROM reviews WHERE order_id = ?", (order_id,))
    already_reviewed = cursor_local.fetchone() is not None
    cursor_local.close()
    conn_local.close()
    if already_reviewed:
        return bot.answer_callback_query(
            call.id,
            tr(chat_id, "Вы уже оценили этот заказ.", "You have already rated this order."),
            show_alert=True,
        )
    bot.answer_callback_query(call.id)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            f"<b>Как вы оцените заказ №{order_id}?</b>",
            f"<b>How would you rate order #{order_id}?</b>",
        ),
        reply_markup=review_rating_keyboard(chat_id, order_id),
    )


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("review_rate|")
)
def handle_review_rating(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    try:
        _, order_raw, rating_raw = call.data.split("|", 2)
        order_id = int(order_raw)
        rating = int(rating_raw)
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)
    if rating < 1 or rating > 5:
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)

    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    try:
        cursor_local.execute("BEGIN IMMEDIATE")
        cursor_local.execute(
            "SELECT delivered_at, delivery_currency, payment_status "
            "FROM orders WHERE order_id = ? AND chat_id = ?",
            (order_id, chat_id),
        )
        order_row = cursor_local.fetchone()
        if not order_row or not order_row[0]:
            conn_local.rollback()
            return bot.answer_callback_query(
                call.id,
                tr(chat_id, "Этот заказ нельзя оценить.", "This order cannot be rated."),
                show_alert=True,
            )
        if not payment_allows_review(order_row[1], order_row[2]):
            conn_local.rollback()
            return bot.answer_callback_query(
                call.id,
                tr(
                    chat_id,
                    "Сначала отправьте чек и дождитесь подтверждения оплаты.",
                    "Please upload payment proof and wait for payment confirmation first.",
                ),
                show_alert=True,
            )
        cursor_local.execute("SELECT 1 FROM reviews WHERE order_id = ?", (order_id,))
        if cursor_local.fetchone():
            conn_local.rollback()
            return bot.answer_callback_query(
                call.id,
                tr(chat_id, "Вы уже оценили этот заказ.", "You have already rated this order."),
                show_alert=True,
            )
        cursor_local.execute(
            "INSERT INTO reviews "
            "(order_id, chat_id, rating, comment, comment_visible, timestamp) "
            "VALUES (?, ?, ?, NULL, 1, ?)",
            (order_id, chat_id, rating, utc_now_iso()),
        )
        conn_local.commit()
    except sqlite3.IntegrityError:
        conn_local.rollback()
        return bot.answer_callback_query(
            call.id,
            tr(chat_id, "Вы уже оценили этот заказ.", "You have already rated this order."),
            show_alert=True,
        )
    finally:
        cursor_local.close()
        conn_local.close()

    bot.answer_callback_query(call.id)
    render_inline_screen(
        chat_id,
        tr(
            chat_id,
            f"<b>Спасибо! Ваша оценка: {rating}/5.</b>\n\nХотите добавить комментарий?",
            f"<b>Thank you! Your rating: {rating}/5.</b>\n\nWould you like to add a comment?",
        ),
        review_comment_choice_keyboard(chat_id, order_id),
        call,
        allow_media_edit=False,
    )


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("review_comment|")
)
def handle_review_comment_prompt(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    try:
        order_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "SELECT review_id FROM reviews WHERE order_id = ? AND chat_id = ?",
        (order_id, chat_id),
    )
    review_row = cursor_local.fetchone()
    cursor_local.close()
    conn_local.close()
    if not review_row:
        return bot.answer_callback_query(call.id, "Review not found", show_alert=True)
    user_data[chat_id]["awaiting_review_order_id"] = order_id
    bot.answer_callback_query(call.id)
    disable_inline_keyboard(call)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            "Напишите короткий комментарий к заказу (до 500 символов):",
            "Write a short comment about the order (up to 500 characters):",
        ),
        reply_markup=review_reply_keyboard(chat_id),
    )


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("review_skip|")
)
def handle_review_skip(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    try:
        order_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "SELECT 1 FROM reviews WHERE order_id = ? AND chat_id = ?",
        (order_id, chat_id),
    )
    exists = cursor_local.fetchone() is not None
    cursor_local.close()
    conn_local.close()
    if not exists:
        return bot.answer_callback_query(call.id, "Review not found", show_alert=True)
    user_data[chat_id].pop("awaiting_review_order_id", None)
    bot.answer_callback_query(call.id)
    render_inline_screen(
        chat_id,
        tr(chat_id, "<b>Спасибо за вашу оценку!</b>", "<b>Thank you for your rating!</b>"),
        back_to_main_keyboard(chat_id),
        call,
        allow_media_edit=False,
    )


@ensure_user
@bot.message_handler(
    func=lambda message: bool(
        user_data.get(message.chat.id, {}).get("awaiting_review_order_id")
    ),
    content_types=['text'],
)
def handle_review_comment(message):
    chat_id = message.chat.id
    init_user(chat_id)
    data = user_data[chat_id]
    try:
        order_id = int(data.get("awaiting_review_order_id"))
    except (TypeError, ValueError):
        data.pop("awaiting_review_order_id", None)
        return
    comment = str(message.text or "").strip()
    if comment == review_skip_text(chat_id):
        comment = ""
    elif len(comment) > 500:
        bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Комментарий слишком длинный. Сократите его до 500 символов.",
                "The comment is too long. Please shorten it to 500 characters.",
            ),
            reply_markup=review_reply_keyboard(chat_id),
        )
        return

    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "UPDATE reviews SET comment = ?, comment_visible = 1 "
        "WHERE order_id = ? AND chat_id = ?",
        (comment or None, order_id, chat_id),
    )
    updated = cursor_local.rowcount == 1
    review_id = None
    if updated:
        cursor_local.execute("SELECT review_id FROM reviews WHERE order_id = ?", (order_id,))
        row = cursor_local.fetchone()
        review_id = int(row[0]) if row else None
    conn_local.commit()
    cursor_local.close()
    conn_local.close()
    data.pop("awaiting_review_order_id", None)
    if not updated:
        bot.send_message(
            chat_id,
            tr(chat_id, "Отзыв не найден.", "Review not found."),
            reply_markup=types.ReplyKeyboardRemove(),
        )
        return
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            "Спасибо! Отзыв сохранён.",
            "Thank you! Your review has been saved.",
        ),
        reply_markup=types.ReplyKeyboardRemove(),
    )
    if review_id is not None and comment:
        notify_owner_about_review(review_id)
    show_profile(chat_id)


@bot.callback_query_handler(
    func=lambda call: call.data and (
        call.data.startswith("review_hide|") or call.data.startswith("review_show|")
    )
)
def handle_review_comment_visibility(call):
    if not is_owner(call.from_user.id):
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    try:
        action, review_raw = call.data.split("|", 1)
        review_id = int(review_raw)
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)
    visible = action == "review_show"
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "UPDATE reviews SET comment_visible = ? WHERE review_id = ? AND comment IS NOT NULL",
        (1 if visible else 0, review_id),
    )
    changed = cursor_local.rowcount == 1
    conn_local.commit()
    cursor_local.close()
    conn_local.close()
    if not changed:
        return bot.answer_callback_query(call.id, "Review not found", show_alert=True)
    try:
        bot.edit_message_reply_markup(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=review_moderation_keyboard(review_id, visible),
        )
    except Exception as exc:
        print(f"Review moderation keyboard update failed for {review_id}: {exc}", flush=True)
    bot.answer_callback_query(
        call.id,
        "Комментарий показан" if visible else "Текст комментария скрыт",
    )


def pending_payment_proof_order(
    chat_id: int,
    preferred_order_id: int | None = None,
) -> tuple[int, int, str | None] | None:
    """Возвращает доставленный заказ, который ожидает подтверждение оплаты."""
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    try:
        if preferred_order_id is not None:
            cursor_local.execute(
                """
                SELECT order_id, total, delivery_currency
                  FROM orders
                 WHERE order_id = ?
                   AND chat_id = ?
                   AND payment_status = 'awaiting_proof'
                """,
                (preferred_order_id, chat_id),
            )
            row = cursor_local.fetchone()
            if row:
                return int(row[0]), int(row[1] or 0), row[2]

        cursor_local.execute(
            """
            SELECT order_id, total, delivery_currency
              FROM orders
             WHERE chat_id = ?
               AND payment_status = 'awaiting_proof'
             ORDER BY delivered_at DESC, order_id DESC
             LIMIT 1
            """,
            (chat_id,),
        )
        row = cursor_local.fetchone()
        if not row:
            return None
        return int(row[0]), int(row[1] or 0), row[2]
    finally:
        cursor_local.close()
        conn_local.close()


def has_pending_payment_proof(message) -> bool:
    """Фильтр: фото/файл пришёл от клиента с ожидающим оплату заказом."""
    if getattr(getattr(message, "chat", None), "type", None) != "private":
        return False
    chat_id = message.chat.id
    preferred = user_data.get(chat_id, {}).get("awaiting_payment_proof_order_id")
    try:
        preferred_id = int(preferred) if preferred is not None else None
    except (TypeError, ValueError):
        preferred_id = None
    try:
        return pending_payment_proof_order(chat_id, preferred_id) is not None
    except sqlite3.Error as exc:
        print(f"Payment proof lookup failed for {chat_id}: {exc}", flush=True)
        return False


def valid_payment_proof_document(message) -> bool:
    """Разрешает изображения и PDF, но не произвольные исполняемые файлы."""
    if message.content_type == "photo":
        return True
    document = getattr(message, "document", None)
    if document is None:
        return False
    mime_type = str(getattr(document, "mime_type", "") or "").casefold()
    file_name = str(getattr(document, "file_name", "") or "").casefold()
    return (
        mime_type.startswith("image/")
        or mime_type == "application/pdf"
        or file_name.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".pdf"))
    )


@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("upload_proof|")
)
def handle_upload_proof_prompt(call):
    chat_id = call.from_user.id
    if call.message.chat.type != "private":
        return bot.answer_callback_query(call.id, "Откройте личный чат с ботом.", show_alert=True)
    try:
        order_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Некорректный заказ.", show_alert=True)

    order_row = pending_payment_proof_order(chat_id, order_id)
    if not order_row or order_row[0] != order_id:
        return bot.answer_callback_query(
            call.id,
            tr(
                chat_id,
                "Для этого заказа чек уже получен или не требуется.",
                "Payment proof has already been received or is not required.",
            ),
            show_alert=True,
        )

    init_user(chat_id)
    user_data[chat_id]["awaiting_payment_proof_order_id"] = order_id
    order_price_all = stored_order_price_text(chat_id, order_id)
    bot.answer_callback_query(call.id)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            f"📎 Заказ №{order_id} · <b>{order_price_all}</b>\n\n"
            "Отправьте одним сообщением фотографию чека или PDF/изображение.",
            f"📎 Order #{order_id} · <b>{order_price_all}</b>\n\n"
            "Send one photo, PDF, or image confirming payment.",
        ),
        reply_markup=back_to_main_keyboard(chat_id),
    )


@bot.message_handler(
    content_types=["photo", "document"],
    func=has_pending_payment_proof,
)
def handle_payment_proof_upload(message):
    chat_id = message.chat.id
    init_user(chat_id)

    if not valid_payment_proof_document(message):
        return bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Пожалуйста, отправьте фотографию, изображение или PDF-файл.",
                "Please send a photo, image, or PDF file.",
            ),
            reply_markup=back_to_main_keyboard(chat_id),
        )

    preferred = user_data[chat_id].get("awaiting_payment_proof_order_id")
    try:
        preferred_id = int(preferred) if preferred is not None else None
    except (TypeError, ValueError):
        preferred_id = None
    order_row = pending_payment_proof_order(chat_id, preferred_id)
    if not order_row:
        return bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Нет доставленного заказа, ожидающего чек.",
                "There is no delivered order waiting for payment proof.",
            ),
            reply_markup=back_to_main_keyboard(chat_id),
        )

    order_id, order_total, delivery_currency = order_row
    now = utc_now_iso()
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    try:
        cursor_local.execute("BEGIN IMMEDIATE")
        cursor_local.execute(
            """
            UPDATE orders
               SET payment_status = 'proof_received'
             WHERE order_id = ?
               AND chat_id = ?
               AND payment_status = 'awaiting_proof'
            """,
            (order_id, chat_id),
        )
        if cursor_local.rowcount != 1:
            conn_local.rollback()
            return bot.send_message(
                chat_id,
                tr(chat_id, "Чек уже был отправлен.", "Payment proof was already sent."),
            )
        cursor_local.execute(
            """
            INSERT INTO payment_proofs (
                order_id, chat_id, user_message_id, message_type, status, created_at
            )
            VALUES (?, ?, ?, ?, 'uploading', ?)
            """,
            (order_id, chat_id, message.message_id, message.content_type, now),
        )
        proof_id = int(cursor_local.lastrowid)
        conn_local.commit()
    except Exception as exc:
        conn_local.rollback()
        print(f"Payment proof DB save failed for order {order_id}: {exc}", flush=True)
        return bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Не удалось сохранить чек. Пожалуйста, попробуйте ещё раз.",
                "Could not save the payment proof. Please try again.",
            ),
        )
    finally:
        cursor_local.close()
        conn_local.close()

    username, first_name, last_name = telegram_profile_values(message.from_user)
    full_name = " ".join(
        part.strip() for part in (first_name, last_name) if part and part.strip()
    )
    username_text = f"@{username.lstrip('@')}" if username else ""
    customer_name = " · ".join(part for part in (full_name, username_text) if part)
    customer_name = customer_name or "Без имени и username"
    method_text = str(delivery_currency or "online").upper()
    admin_caption = (
        "<b>🧾 Подтверждение оплаты</b>\n\n"
        f"Заказ: <b>№{order_id}</b>\n"
        f"Пользователь: {html.escape(customer_name)}\n"
        f"ID: <code>{chat_id}</code>\n"
        f"Сумма заказа: <b>{format_money(order_total)}₺</b>\n"
        f"Способ при доставке: <b>{html.escape(method_text)}</b>\n\n"
        "Статус: ⏳ Ожидает проверки"
    )

    try:
        copied_message = bot.copy_message(
            chat_id=GROUP_CHAT_ID,
            from_chat_id=chat_id,
            message_id=message.message_id,
            caption=admin_caption,
            parse_mode="HTML",
            reply_markup=payment_proof_review_keyboard(proof_id),
        )
        admin_message_id = int(copied_message.message_id)
    except Exception as exc:
        print(f"Payment proof delivery failed for order {order_id}: {exc}", flush=True)
        conn_local = get_db_connection()
        cursor_local = conn_local.cursor()
        try:
            cursor_local.execute("BEGIN IMMEDIATE")
            cursor_local.execute(
                "UPDATE payment_proofs SET status = 'delivery_failed' WHERE proof_id = ?",
                (proof_id,),
            )
            cursor_local.execute(
                "UPDATE orders SET payment_status = 'awaiting_proof' WHERE order_id = ?",
                (order_id,),
            )
            conn_local.commit()
        except sqlite3.Error as db_exc:
            conn_local.rollback()
            print(
                f"Payment proof rollback failed for order {order_id}: {db_exc}",
                flush=True,
            )
        finally:
            cursor_local.close()
            conn_local.close()
        return bot.send_message(
            chat_id,
            tr(
                chat_id,
                "Не удалось передать чек продавцу. Попробуйте отправить его ещё раз.",
                "Could not deliver the payment proof. Please send it again.",
            ),
            reply_markup=back_to_main_keyboard(chat_id),
        )

    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    try:
        cursor_local.execute(
            "UPDATE payment_proofs SET status = 'pending', admin_message_id = ? "
            "WHERE proof_id = ?",
            (admin_message_id, proof_id),
        )
        conn_local.commit()
    except sqlite3.Error as exc:
        conn_local.rollback()
        # Сам чек уже находится в админской группе. Статус uploading также
        # допускается кнопками проверки, поэтому не просим клиента дублировать файл.
        print(
            f"Payment proof final DB update failed for order {order_id}: {exc}",
            flush=True,
        )
    finally:
        cursor_local.close()
        conn_local.close()

    user_data[chat_id].pop("awaiting_payment_proof_order_id", None)
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            f"✅ Подтверждение оплаты заказа №{order_id} отправлено продавцу.",
            f"✅ Payment confirmation for order #{order_id} was sent to the seller.",
        ),
        reply_markup=back_to_main_keyboard(chat_id),
    )


def reject_payment_proof_callback(call) -> bool:
    if not is_owner(call.from_user.id):
        bot.answer_callback_query(call.id, "Нет доступа.", show_alert=True)
        return True
    if call.message.chat.id != GROUP_CHAT_ID:
        bot.answer_callback_query(
            call.id,
            "Кнопка доступна только в админ-группе.",
            show_alert=True,
        )
        return True
    return False


@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("proof_accept|")
)
def handle_payment_proof_accept(call):
    if reject_payment_proof_callback(call):
        return
    try:
        proof_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Некорректный чек.", show_alert=True)

    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute("BEGIN IMMEDIATE")
    cursor_local.execute(
        "SELECT order_id, chat_id, status FROM payment_proofs WHERE proof_id = ?",
        (proof_id,),
    )
    row = cursor_local.fetchone()
    if not row or row[2] not in {"pending", "uploading"}:
        conn_local.rollback()
        cursor_local.close()
        conn_local.close()
        return bot.answer_callback_query(
            call.id,
            "Этот чек уже обработан.",
            show_alert=True,
        )

    order_id, customer_chat_id, _status = int(row[0]), int(row[1]), row[2]
    reviewed_at = utc_now_iso()
    cursor_local.execute(
        "UPDATE payment_proofs SET status = 'confirmed', reviewed_at = ? "
        "WHERE proof_id = ?",
        (reviewed_at, proof_id),
    )
    cursor_local.execute(
        "UPDATE orders SET payment_status = 'confirmed' WHERE order_id = ?",
        (order_id,),
    )
    conn_local.commit()
    cursor_local.close()
    conn_local.close()

    caption = (call.message.caption or "").replace(
        "Статус: ⏳ Ожидает проверки",
        "Статус: ✅ Оплата подтверждена",
    )
    try:
        bot.edit_message_caption(
            caption=caption,
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=None,
        )
    except Exception as exc:
        print(f"Payment proof caption update failed for {proof_id}: {exc}", flush=True)

    notification_sent = True
    try:
        init_user(customer_chat_id)
        bot.send_message(
            customer_chat_id,
            tr(
                customer_chat_id,
                f"✅ Оплата заказа №{order_id} подтверждена. Спасибо!\n\n"
                "Теперь вы можете оценить заказ.",
                f"✅ Payment for order #{order_id} has been confirmed. Thank you!\n\n"
                "You can now rate the order.",
            ),
            reply_markup=delivered_payment_keyboard(
                customer_chat_id,
                order_id,
                proof_required=False,
            ),
        )
    except Exception as exc:
        notification_sent = False
        print(f"Payment confirmation delivery failed for order {order_id}: {exc}", flush=True)

    bot.answer_callback_query(
        call.id,
        "Оплата подтверждена" if notification_sent else "Подтверждено; клиент не получил сообщение",
        show_alert=not notification_sent,
    )


@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("proof_retry|")
)
def handle_payment_proof_retry(call):
    if reject_payment_proof_callback(call):
        return
    try:
        proof_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Некорректный чек.", show_alert=True)

    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute("BEGIN IMMEDIATE")
    cursor_local.execute(
        "SELECT order_id, chat_id, status FROM payment_proofs WHERE proof_id = ?",
        (proof_id,),
    )
    row = cursor_local.fetchone()
    if not row or row[2] not in {"pending", "uploading"}:
        conn_local.rollback()
        cursor_local.close()
        conn_local.close()
        return bot.answer_callback_query(
            call.id,
            "Этот чек уже обработан.",
            show_alert=True,
        )

    order_id, customer_chat_id, _status = int(row[0]), int(row[1]), row[2]
    reviewed_at = utc_now_iso()
    cursor_local.execute(
        "UPDATE payment_proofs SET status = 'rejected', reviewed_at = ? "
        "WHERE proof_id = ?",
        (reviewed_at, proof_id),
    )
    cursor_local.execute(
        "UPDATE orders SET payment_status = 'awaiting_proof' WHERE order_id = ?",
        (order_id,),
    )
    conn_local.commit()
    cursor_local.close()
    conn_local.close()

    caption = (call.message.caption or "").replace(
        "Статус: ⏳ Ожидает проверки",
        "Статус: 🔄 Запрошен другой чек",
    )
    try:
        bot.edit_message_caption(
            caption=caption,
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=None,
        )
    except Exception as exc:
        print(f"Payment proof retry caption failed for {proof_id}: {exc}", flush=True)

    notification_sent = True
    try:
        init_user(customer_chat_id)
        user_data[customer_chat_id]["awaiting_payment_proof_order_id"] = order_id
        bot.send_message(
            customer_chat_id,
            tr(
                customer_chat_id,
                f"🔄 Для заказа №{order_id} нужен другой чек. "
                "Отправьте новую фотографию или PDF/изображение.",
                f"🔄 Another payment proof is needed for order #{order_id}. "
                "Send a new photo, PDF, or image.",
            ),
            reply_markup=back_to_main_keyboard(customer_chat_id),
        )
    except Exception as exc:
        notification_sent = False
        print(f"Payment proof retry delivery failed for order {order_id}: {exc}", flush=True)

    bot.answer_callback_query(
        call.id,
        "Запрошен другой чек" if notification_sent else "Статус изменён; клиент не получил сообщение",
        show_alert=not notification_sent,
    )

# в самом верху вашего файла, сразу после импорта и констант:

def compose_sold_report() -> str:
    """
    Отчёт за сегодня:
    - список доставок
    - сводка по валютам
    - общая выручка, выплаты курьеру, остаток
    - остатки по категориям и общий остаток
    - общее количество проданных штук
    """
    import datetime, pytz, json
    from sqlite3 import connect

    # 1️⃣ Начало текущего дня по Москве → UTC
    moscow_tz = pytz.timezone("Europe/Moscow")
    now_msk = datetime.datetime.now(moscow_tz)
    start_msk = now_msk.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_msk.astimezone(pytz.utc).isoformat()

    # 2️⃣ Достаём сегодняшние доставки из БД
    conn = connect(DB_PATH, check_same_thread=False)
    cur = conn.cursor()
    cur.execute("""
        SELECT dl.timestamp, dl.order_id, dl.currency, dl.qty, o.items_json, o.total
        FROM delivered_log dl
        JOIN orders o ON o.order_id = dl.order_id
        WHERE dl.timestamp >= ?
        ORDER BY dl.timestamp ASC
    """, (start_utc,))
    rows = cur.fetchall()
    cur.close()
    conn.close()

    if not rows:
        total_stock = sum(
            int(itm.get("stock", 0))
            for cat in menu.values()
            for itm in cat.get("flavors", [])
            if int(itm.get("stock", 0)) > 0
        )

        return (
            "📊 Deliveries today: 0\n"
            f"📦 Stock remaining: {total_stock} pcs"
        )

    # 3️⃣ Собираем данные по доставкам
    detail_lines = []
    summary_by_currency = {}
    total_sold_today = 0
    cash_revenue = 0
    delivered_qty_exc_free = 0

    for ts, order_id, currency, qty, items_json, order_total in rows:
        ts_dt = datetime.datetime.fromisoformat(ts).replace(tzinfo=datetime.timezone.utc)
        time_str = ts_dt.astimezone(moscow_tz).strftime("%H:%M:%S")
        items = json.loads(items_json)
        items_repr = ", ".join(f"{i['flavor']} — {i['price']}₺" for i in items)

        detail_lines.append(f"{time_str} — Order #{order_id} — {currency.upper()}: {qty} pcs ({items_repr})")

        summary_by_currency[currency] = summary_by_currency.get(currency, 0) + qty
        total_sold_today += qty

        if currency.lower() != 'free':
            delivered_qty_exc_free += qty
        if currency.lower() == 'cash':
            cash_revenue += order_total

    # 4️⃣ Сводка по валютам
    summary_lines = ["Summary by currency:"]
    for cur, cnt in summary_by_currency.items():
        summary_lines.append(f"{cur.upper()}: {cnt} pcs")

    courier_pay = delivered_qty_exc_free * 200
    remaining = cash_revenue - courier_pay

    # 5️⃣ Остатки по категориям (без разбивки по вкусам)
    total_stock_left = 0
    stock_lines = ["\n📦 Current stock by category:"]
    for cat, cat_data in menu.items():
        cat_total = sum(int(itm.get("stock", 0)) for itm in cat_data.get("flavors", []))
        total_stock_left += cat_total
        stock_lines.append(f"• {cat}: {cat_total} pcs")

    # 6️⃣ Итоги
    stock_lines.append(f"\n🧾 Sold today: {total_sold_today} pcs")
    stock_lines.append(f"📦 Remaining stock total: {total_stock_left} pcs")

    # 7️⃣ Финальный текст
    report = (
        "📊 Deliveries today:\n\n"
        + "\n".join(detail_lines)
        + "\n\n" + "\n".join(summary_lines)
        + f"\n\n📊 Cash revenue: {cash_revenue}₺"
        + f"\n🏃‍♂️ Courier earnings: {courier_pay}₺"
        + f"\n💰 Remaining revenue: {remaining}₺"
        + "\n\n" + "\n".join(stock_lines)
    )
    return report



def send_daily_sold_report():
    """
    Функция, которую будет вызывать APScheduler.
    """
    if not daily_report_enabled():
        print("Daily sold report is disabled by owner", flush=True)
        return False
    text = compose_sold_report()
    # отправляем в вашу группу
    bot.send_message(GROUP_CHAT_ID, text)
    return True

@ensure_user
@bot.message_handler(commands=['sold'])
def cmd_sold(message):
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "У вас нет доступа.")
    report = compose_sold_report()
    # при ручном вызове шлём в тот же чат, откуда команда
    bot.send_message(message.chat.id, report)


@bot.message_handler(commands=['reportoff'])
def cmd_daily_report_off(message):
    """Немедленно отключает автоматический отчёт в 23:55."""
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "У вас нет доступа.")
    set_bot_setting("daily_sold_report_enabled", "0")
    bot.reply_to(
        message,
        "⛔ Автоматический отчёт в 23:55 выключен.\n"
        "Чтобы включить его снова: <code>/reporton</code>",
    )


@bot.message_handler(commands=['reporton'])
def cmd_daily_report_on(message):
    """Немедленно включает автоматический отчёт в 23:55."""
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "У вас нет доступа.")
    set_bot_setting("daily_sold_report_enabled", "1")
    bot.reply_to(
        message,
        "✅ Автоматический отчёт в 23:55 включён.\n"
        "Чтобы выключить его: <code>/reportoff</code>",
    )


@bot.message_handler(commands=['reportstatus'])
def cmd_daily_report_status(message):
    """Показывает текущее состояние без изменения настройки."""
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "У вас нет доступа.")
    status = "✅ включён" if daily_report_enabled() else "⛔ выключен"
    bot.reply_to(
        message,
        f"Автоматический отчёт в 23:55 сейчас <b>{status}</b>.",
    )


# 1) Определяем отдельный хендлер прямо рядом с /convert, /points и т.д.
@ensure_user
@bot.message_handler(commands=['stats'])
def cmd_stats(message: types.Message):
    user_id = message.from_user.id
    if not is_owner(user_id):
        return bot.reply_to(message, "У вас нет доступа.")

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM orders")
    total_orders = cursor.fetchone()[0]
    cursor.execute("SELECT SUM(total) FROM orders")
    total_revenue = cursor.fetchone()[0] or 0
    cursor.execute("SELECT items_json FROM orders")
    all_items = cursor.fetchall()
    cursor.close()
    conn.close()

    # Собираем топ-5 вкусов
    counts = {}
    for (items_json,) in all_items:
        for i in json.loads(items_json):
            counts[i["flavor"]] = counts.get(i["flavor"], 0) + 1
    top5 = sorted(counts.items(), key=lambda x: x[1], reverse=True)[:5]
    lines = [f"{fl}:{qty} шт." for fl,qty in top5] or ["Пока нет данных."]

    report = (
        f"📊 Статистика магазина:\n"
        f"Всего заказов: {total_orders}\n"
        f"Общая выручка: {total_revenue}₺\n\n"
        f"Топ-5 продаваемых вкусов:\n" +
        "\n".join(lines)
    )
    bot.send_message(message.chat.id, report)


@ensure_user
@bot.message_handler(commands=['users'])
def cmd_users(message):
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        return bot.reply_to(message, "У вас нет доступа.")

    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT
            COUNT(*),
            COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN is_active IS NULL THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN registered_at IS NULL THEN 1 ELSE 0 END), 0)
        FROM users
        """
    )
    total_users, active_users, inactive_users, unknown_users, legacy_users = cur.fetchone()

    # Начиная с этой версии регистрация имеет собственный timestamp. Раньше
    # chat_id был INTEGER PRIMARY KEY и одновременно rowid, поэтому сортировка
    # по rowid фактически сортировала номера Telegram, а не время регистрации.
    cur.execute(
        """
        SELECT chat_id, username, first_name, last_name, registered_at, is_active
          FROM users
         WHERE registered_at IS NOT NULL
         ORDER BY registered_at DESC
         LIMIT 10
        """
    )
    recent = cur.fetchall()

    cur.close()
    conn.close()

    lines = [
        "<b>👥 Пользователи бота</b>",
        "",
        f"✅ Доступны (подтверждено): <b>{active_users}</b>",
        f"🚫 Заблокировали / недоступны: <b>{inactive_users}</b>",
        f"❓ Ещё не проверены: <b>{unknown_users}</b>",
        f"📚 Всего записей в базе: <b>{total_users}</b>",
        "",
        "<b>Последние 10 регистраций:</b>",
    ]

    istanbul_tz = pytz.timezone("Europe/Istanbul")
    for position, (uid, username, first_name, last_name, registered_at, status) in enumerate(
        recent,
        start=1,
    ):
        full_name = " ".join(
            part.strip() for part in (first_name, last_name) if part and part.strip()
        )
        username_text = f"@{username.lstrip('@')}" if username else ""
        if full_name and username_text:
            identity = f"{full_name} · {username_text}"
        else:
            identity = full_name or username_text or "Без имени и username"

        try:
            registered_dt = datetime.datetime.fromisoformat(registered_at)
            if registered_dt.tzinfo is None:
                registered_dt = registered_dt.replace(tzinfo=datetime.timezone.utc)
            registered_text = registered_dt.astimezone(istanbul_tz).strftime("%d.%m.%Y %H:%M")
        except (TypeError, ValueError):
            registered_text = "дата неизвестна"

        status_icon = "✅" if status == 1 else "🚫" if status == 0 else "❓"
        lines.append(
            f"{position}. {status_icon} {html.escape(identity)}\n"
            f"   <code>{uid}</code> · {registered_text}"
        )

    if not recent:
        lines.append("Пока нет новых регистраций после обновления.")

    if legacy_users:
        lines.extend([
            "",
            f"ℹ️ У старых записей без даты: <b>{legacy_users}</b>. "
            "Их точный порядок регистрации восстановить нельзя; новые уже "
            "сохраняются с именем, username и временем.",
        ])

    if unknown_users:
        lines.extend([
            "",
            "ℹ️ Непроверенные получат точный статус при следующей рассылке "
            "или когда снова откроют бота.",
        ])

    bot.send_message(message.chat.id, "\n".join(lines), parse_mode="HTML")


@ensure_user
@bot.message_handler(commands=['help'])
def cmd_help(message: types.Message):
    if message.chat.id == GROUP_CHAT_ID:
        if not is_owner(message.from_user.id):
            return bot.reply_to(message, "У вас нет доступа.")
        help_text = (
          "/stats      — View store statistics (ADMIN only)\n"
          "/change     — Enter menu-edit mode (ADMIN only)\n"
          "/stock &lt;N&gt;  — Set overall delivered count & clear log\n"
          "/sold       — Today's deliveries report (MSK-based)\n"
          "/total      — Show stock levels for all flavors\n"
          "/help       — This help message"
        )
        bot.send_message(message.chat.id, help_text, parse_mode="HTML")
    else:
        init_user(message.chat.id)
        show_help_info(message.chat.id)


@bot.message_handler(commands=["setpostgroup"])
def cmd_set_post_group(message):
    """Назначает текущую группу местом для публичных постов магазина."""
    if not is_owner(message.from_user.id):
        return bot.reply_to(message, "У вас нет доступа.")
    if message.chat.type not in {"group", "supergroup"}:
        return bot.reply_to(
            message,
            "Эту команду нужно отправить именно в группе, куда бот будет "
            "публиковать посты.",
        )

    chat_title = str(getattr(message.chat, "title", "") or "Группа")
    set_bot_setting("public_post_chat_id", str(message.chat.id))
    set_bot_setting("public_post_chat_title", chat_title)
    bot.reply_to(
        message,
        f"✅ <b>{html.escape(chat_title)}</b> выбрана для публикаций.\n\n"
        "Теперь откройте личный чат со мной и отправьте команду "
        "<code>/post</code>.",
    )


@bot.message_handler(commands=["post"])
def cmd_create_group_post(message):
    """Запускает у владельца короткий мастер публикации."""
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        return bot.reply_to(message, "Эта команда доступна владельцу в личном чате с ботом.")

    target_chat_id = configured_post_chat_id()
    if target_chat_id is None:
        return bot.send_message(
            message.chat.id,
            "Сначала добавьте бота в нужную группу и один раз отправьте там "
            "команду <code>/setpostgroup</code>.",
        )

    stored_title = get_bot_setting("public_post_chat_title") or "выбранная группа"
    try:
        target_chat = bot.get_chat(target_chat_id)
        current_title = str(getattr(target_chat, "title", "") or stored_title)
        if current_title != stored_title:
            set_bot_setting("public_post_chat_title", current_title)
        stored_title = current_title
    except Exception as exc:
        print(f"Post group access check failed for {target_chat_id}: {exc}", flush=True)
        return bot.send_message(
            message.chat.id,
            "Не могу открыть выбранную группу. Проверьте, что бот всё ещё "
            "добавлен туда, затем снова отправьте в группе "
            "<code>/setpostgroup</code>.",
        )

    with post_drafts_lock:
        post_drafts[message.from_user.id] = {
            "status": "waiting",
            "target_chat_id": target_chat_id,
        }

    bot.send_message(
        message.chat.id,
        f"<b>📝 Новый пост</b>\n\n"
        f"Группа: <b>{html.escape(stored_title)}</b>\n\n"
        "Отправьте готовый пост одним сообщением: текст, фотографию, GIF, "
        "видео или файл. Подпись к фото/видео тоже сохранится.\n\n"
        "После этого я покажу предпросмотр с кнопкой заказа.\n"
        "Отмена: <code>/cancelpost</code>",
        reply_markup=types.ReplyKeyboardRemove(),
    )


@bot.message_handler(commands=["cancelpost"])
def cmd_cancel_group_post(message):
    """Отменяет текущий черновик публикации владельца."""
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        return
    with post_drafts_lock:
        draft = post_drafts.pop(message.from_user.id, None)
    if draft:
        preview_message_id = draft.get("preview_message_id")
        if preview_message_id:
            try:
                bot.delete_message(message.chat.id, preview_message_id)
            except Exception:
                pass
        bot.send_message(message.chat.id, "❌ Публикация отменена.")
    else:
        bot.send_message(message.chat.id, "Сейчас нет незавершённой публикации.")


def is_waiting_for_group_post(message) -> bool:
    """Отделяет контент будущего поста от остальных сообщений боту."""
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        return False
    with post_drafts_lock:
        draft = post_drafts.get(message.from_user.id)
        return bool(draft and draft.get("status") == "waiting")


@bot.message_handler(
    func=is_waiting_for_group_post,
    content_types=["text", "photo", "video", "animation", "document"],
)
def receive_group_post_draft(message):
    """Копирует будущий пост в предпросмотр, не публикуя его сразу."""
    media_group_id = getattr(message, "media_group_id", None)
    if media_group_id:
        should_explain = False
        with post_drafts_lock:
            draft = post_drafts.get(message.from_user.id)
            if draft and draft.get("rejected_media_group_id") != media_group_id:
                draft["rejected_media_group_id"] = media_group_id
                should_explain = True
        if should_explain:
            bot.send_message(
                message.chat.id,
                "Альбом из нескольких файлов нельзя прикрепить к одной кнопке "
                "целиком. Отправьте один текст, одно фото или одно видео; "
                "ожидание поста продолжается.",
            )
        return

    if message.content_type == "text" and (message.text or "").startswith("/"):
        return bot.send_message(
            message.chat.id,
            "Отправьте сам текст поста без команды или отмените создание через "
            "<code>/cancelpost</code>.",
        )

    try:
        preview = bot.copy_message(
            message.chat.id,
            message.chat.id,
            message.message_id,
            reply_markup=shop_post_keyboard(),
        )
    except Exception as exc:
        print(f"Post preview creation failed: {exc}", flush=True)
        return bot.send_message(
            message.chat.id,
            "Не удалось создать предпросмотр. Попробуйте отправить пост ещё раз.",
        )

    controls = types.InlineKeyboardMarkup(row_width=2)
    controls.add(
        types.InlineKeyboardButton("✅ Опубликовать", callback_data="post_publish")
    )
    controls.row(
        types.InlineKeyboardButton("✏️ Другой пост", callback_data="post_replace"),
        types.InlineKeyboardButton("❌ Отмена", callback_data="post_cancel"),
    )
    control_message = bot.send_message(
        message.chat.id,
        "Так пост увидят участники группы. Всё верно?",
        reply_markup=controls,
    )

    with post_drafts_lock:
        current = post_drafts.get(message.from_user.id)
        if current:
            current.update({
                "status": "ready",
                "source_chat_id": message.chat.id,
                "source_message_id": message.message_id,
                "preview_message_id": preview.message_id,
                "control_message_id": control_message.message_id,
            })


@bot.callback_query_handler(func=lambda call: call.data == "post_publish")
def publish_group_post(call):
    """Публикует подтверждённый черновик ровно один раз."""
    if not is_owner(call.from_user.id) or call.message.chat.type != "private":
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)

    with post_drafts_lock:
        draft = post_drafts.get(call.from_user.id)
        if not draft or draft.get("status") != "ready":
            return bot.answer_callback_query(
                call.id,
                "Этот черновик уже опубликован или отменён",
                show_alert=True,
            )
        draft["status"] = "publishing"
        draft_snapshot = dict(draft)

    target_chat_id = configured_post_chat_id() or draft_snapshot.get("target_chat_id")
    try:
        published = bot.copy_message(
            target_chat_id,
            draft_snapshot["source_chat_id"],
            draft_snapshot["source_message_id"],
            reply_markup=shop_post_keyboard(),
        )
    except Exception as exc:
        print(f"Post publication failed for chat {target_chat_id}: {exc}", flush=True)
        with post_drafts_lock:
            current = post_drafts.get(call.from_user.id)
            if current and current.get("status") == "publishing":
                current["status"] = "ready"
        bot.answer_callback_query(call.id, "Не удалось опубликовать", show_alert=True)
        return bot.send_message(
            call.message.chat.id,
            "Пост не отправлен. Проверьте, что бот может писать в выбранной "
            "группе, и нажмите «Опубликовать» ещё раз.",
        )

    with post_drafts_lock:
        post_drafts.pop(call.from_user.id, None)

    bot.answer_callback_query(call.id, "Пост опубликован")
    target_title = get_bot_setting("public_post_chat_title") or "группе"
    try:
        bot.edit_message_text(
            f"✅ Пост опубликован в <b>{html.escape(target_title)}</b>.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=None,
        )
    except Exception:
        bot.send_message(
            call.message.chat.id,
            f"✅ Пост опубликован в <b>{html.escape(target_title)}</b>.",
        )
    print(
        f"Public post sent to {target_chat_id}, message_id={published.message_id}",
        flush=True,
    )


@bot.callback_query_handler(func=lambda call: call.data == "post_replace")
def replace_group_post_draft(call):
    """Возвращает мастера в ожидание нового содержимого."""
    if not is_owner(call.from_user.id) or call.message.chat.type != "private":
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)

    with post_drafts_lock:
        draft = post_drafts.get(call.from_user.id)
        if not draft or draft.get("status") != "ready":
            return bot.answer_callback_query(
                call.id,
                "Черновик уже закрыт",
                show_alert=True,
            )
        preview_message_id = draft.get("preview_message_id")
        draft.clear()
        draft.update({
            "status": "waiting",
            "target_chat_id": configured_post_chat_id(),
        })

    if preview_message_id:
        try:
            bot.delete_message(call.message.chat.id, preview_message_id)
        except Exception:
            pass
    bot.answer_callback_query(call.id, "Отправьте новый пост")
    bot.edit_message_text(
        "✏️ Отправьте новый текст, фото или видео.\n"
        "Отмена: <code>/cancelpost</code>",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        parse_mode="HTML",
        reply_markup=None,
    )


@bot.callback_query_handler(func=lambda call: call.data == "post_cancel")
def cancel_group_post_callback(call):
    """Закрывает черновик с кнопки предпросмотра."""
    if not is_owner(call.from_user.id) or call.message.chat.type != "private":
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    with post_drafts_lock:
        draft = post_drafts.pop(call.from_user.id, None)
    preview_message_id = draft.get("preview_message_id") if draft else None
    if preview_message_id:
        try:
            bot.delete_message(call.message.chat.id, preview_message_id)
        except Exception:
            pass
    bot.answer_callback_query(call.id, "Публикация отменена")
    try:
        bot.edit_message_text(
            "❌ Публикация отменена.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=None,
        )
    except Exception:
        pass


# ------------------------------------------------------------------------
#   35. Универсальный хендлер (всё остальное, включая /change логику)
# ------------------------------------------------------------------------
@ensure_user
@bot.message_handler(content_types=['text', 'location', 'venue', 'contact'])
def universal_handler(message):
    chat_id = message.chat.id
    text = message.text or ""
    if chat_id not in user_data:
        init_user(chat_id)
    data = user_data[chat_id]

    if message.chat.type == "private" and is_owner(message.from_user.id):
        phase = data.get("edit_phase")
        if phase == "choose_action":
            data.pop("preorder_preview", None)
        if phase == "points_lookup":
            if text in ("⬅️ Back", "❌ Cancel"):
                data["edit_phase"] = "choose_action"
                return bot.send_message(chat_id, "Меню /change", reply_markup=edit_action_keyboard())
            return lookup_customer_points(chat_id, text)
        if phase == "choose_action" and text == "🎁 Баллы покупателя":
            return lookup_customer_points(chat_id)
        if phase in (None, "choose_action") and re.fullmatch(r"@[A-Za-z0-9_]{1,32}", text.strip()):
            return lookup_customer_points(chat_id, text)

    # ─── Режим редактирования меню (/change) ────────────────────────────────────────
    if data.get('edit_phase'):
        if not is_owner(message.from_user.id):
            data['edit_phase'] = None
            user_data[chat_id] = data
            bot.send_message(chat_id, "У вас нет доступа к админскому меню.")
            return

        phase = data['edit_phase']

        # 1) Главное меню редактирования
        if phase == 'choose_action':
            # Cancel
            # ИСПРАВЛЁННЫЙ ВАРИАНТ

            # Cancel
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data['edit_cat'] = None
                # 1) Сначала убираем любую reply-клавиатуру
                bot.send_message(chat_id,
                                 "Editing cancelled.",
                                 reply_markup=types.ReplyKeyboardRemove())
                # 2) Затем показываем inline-меню
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return

            # Back
            if text == "⬅️ Back":
                data['edit_phase'] = None
                data['edit_cat'] = None
                bot.send_message(chat_id,
                                 "Returned to main menu.",
                                 reply_markup=types.ReplyKeyboardRemove())
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                return

            if text == "➕ Add Category":
                data['edit_phase'] = 'add_category'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Enter new category name:", reply_markup=kb)
                user_data[chat_id] = data
                return

            if text == "➖ Remove Category":
                data['edit_phase'] = 'remove_category'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                for cat_key in menu:
                    kb.add(cat_key)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Select category to remove:", reply_markup=kb)
                user_data[chat_id] = data
                return

            if text == "✏️ Rename Category":
                data['edit_phase'] = 'rename_category_select'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                for cat_key in menu:
                    kb.add(cat_key)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Выберите категорию для переименования:", reply_markup=kb)
                user_data[chat_id] = data
                return

            if text == "💲 Fix Price":
                data['edit_phase'] = 'choose_fix_price_cat'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                for cat_key in menu:
                    kb.add(cat_key)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Select category to fix price for:", reply_markup=kb)
                user_data[chat_id] = data
                return

            if text in (PREORDER_EDIT, PREORDER_RECEIVE):
                if message.chat.type != "private":
                    return
                if text == PREORDER_EDIT:
                    preorder_models_screen(chat_id, True)
                else:
                    preorder_receipt_screen(chat_id)
                return

            if text == "📋 Full Flavor List":
                data['edit_phase'] = 'choose_action'
                data.pop('edit_cat', None)
                user_data[chat_id] = data
                full_flavor_models_screen(chat_id)
                return

            if text == "🔄 Actual Tastes":
                actual_tastes_models_screen(chat_id)
                return

            if text == "❓ Flavor Information":
                data['edit_phase'] = 'choose_action'
                data.pop('edit_cat', None)
                user_data[chat_id] = data
                flavor_info_models_screen(chat_id)
                return

            if text == "🖼️ Add Category Picture":
                data['edit_phase'] = 'choose_category_for_picture'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                for cat_key in menu:
                    kb.add(cat_key)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Select category to update picture for:", reply_markup=kb)
                user_data[chat_id] = data
                return

            if text == "PROMO CREATE":
                data['edit_phase'] = 'promo_create_code'
                clear_promo_creation_state(data)
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(
                    chat_id,
                    "Enter the promo code name (2–32 letters, numbers, - or _):",
                    reply_markup=kb,
                )
                user_data[chat_id] = data
                return

            if text == "MESSAGE":
                with broadcast_lock:
                    start_broadcast_draft(chat_id, data, message.message_id)
                return

            bot.send_message(chat_id, "Choose action:", reply_markup=edit_action_keyboard())
            return

        # Создание промокода: код → лимит пользователей → скидка → 1–30 дней.
        if phase == 'promo_create_code':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                clear_promo_creation_state(data)
                bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                clear_promo_creation_state(data)
                bot.send_message(chat_id, "Editing cancelled.", reply_markup=types.ReplyKeyboardRemove())
                show_main_menu(chat_id)
                user_data[chat_id] = data
                return

            promo_code = normalize_promo_code(text)
            if not is_valid_promo_code(promo_code):
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(
                    chat_id,
                    "Invalid code. Use 2–32 letters, numbers, - or _:",
                    reply_markup=kb,
                )
                return

            connection = get_db_connection()
            cursor = connection.cursor()
            cursor.execute(
                "SELECT active, used_count, usage_limit, expires_at "
                "FROM promo_codes WHERE code = ?",
                (promo_code,),
            )
            existing = cursor.fetchone()
            if existing and promo_is_expired(existing[3]) and int(existing[0]):
                cursor.execute(
                    "UPDATE promo_codes SET active = 0 WHERE code = ?",
                    (promo_code,),
                )
                connection.commit()
            cursor.close()
            connection.close()
            if (
                existing
                and int(existing[0])
                and int(existing[1]) < int(existing[2])
                and not promo_is_expired(existing[3])
            ):
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(
                    chat_id,
                    "This promo code is already active. Enter another name:",
                    reply_markup=kb,
                )
                return

            data['promo_create_code'] = promo_code
            data['edit_phase'] = 'promo_create_limit'
            kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
            kb.add("⬅️ Back", "❌ Cancel")
            bot.send_message(
                chat_id,
                "How many different users may use this promo code? Enter a positive integer:",
                reply_markup=kb,
            )
            user_data[chat_id] = data
            return

        if phase == 'promo_create_limit':
            if text == "⬅️ Back":
                data['edit_phase'] = 'promo_create_code'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Enter the promo code name:", reply_markup=kb)
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                clear_promo_creation_state(data)
                bot.send_message(chat_id, "Editing cancelled.", reply_markup=types.ReplyKeyboardRemove())
                show_main_menu(chat_id)
                user_data[chat_id] = data
                return
            if not text.isdigit() or int(text) <= 0:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Enter a positive integer, for example 10:", reply_markup=kb)
                return

            data['promo_create_limit'] = int(text)
            data['edit_phase'] = 'promo_create_discount'
            kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
            kb.add("⬅️ Back", "❌ Cancel")
            bot.send_message(
                chat_id,
                "Enter the fixed discount amount in TRY, for example 100:",
                reply_markup=kb,
            )
            user_data[chat_id] = data
            return

        if phase == 'promo_create_discount':
            if text == "⬅️ Back":
                data['edit_phase'] = 'promo_create_limit'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Enter the usage limit:", reply_markup=kb)
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                clear_promo_creation_state(data)
                bot.send_message(chat_id, "Editing cancelled.", reply_markup=types.ReplyKeyboardRemove())
                show_main_menu(chat_id)
                user_data[chat_id] = data
                return
            if not text.isdigit() or int(text) <= 0:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Enter a positive TRY amount, for example 100:", reply_markup=kb)
                return

            data['promo_create_discount'] = int(text)
            data['edit_phase'] = 'promo_create_days'
            kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
            kb.add("1", "3", "7", "14", "30")
            kb.add("⬅️ Back", "❌ Cancel")
            bot.send_message(
                chat_id,
                "How many days should the promo code remain valid? Enter a number from 1 to 30:",
                reply_markup=kb,
            )
            user_data[chat_id] = data
            return

        if phase == 'promo_create_days':
            if text == "⬅️ Back":
                data['edit_phase'] = 'promo_create_discount'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Enter the fixed discount amount in TRY:", reply_markup=kb)
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                clear_promo_creation_state(data)
                bot.send_message(chat_id, "Editing cancelled.", reply_markup=types.ReplyKeyboardRemove())
                show_main_menu(chat_id)
                user_data[chat_id] = data
                return
            if not text.isdigit() or not 1 <= int(text) <= 30:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("1", "3", "7", "14", "30")
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Enter a whole number from 1 to 30:", reply_markup=kb)
                return

            promo_code = data.get('promo_create_code')
            usage_limit = int(data.get('promo_create_limit', 0) or 0)
            discount_amount = int(data.get('promo_create_discount', 0) or 0)
            validity_days = int(text)
            if not promo_code or usage_limit <= 0 or discount_amount <= 0:
                data['edit_phase'] = 'promo_create_code'
                clear_promo_creation_state(data)
                bot.send_message(chat_id, "Promo data was lost. Enter the code again.")
                user_data[chat_id] = data
                return

            created_at_dt = datetime.datetime.now(datetime.timezone.utc)
            expires_at_dt = created_at_dt + datetime.timedelta(days=validity_days)
            created_at = created_at_dt.isoformat()
            expires_at = expires_at_dt.isoformat()
            connection = get_db_connection()
            cursor = connection.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(
                    "SELECT promo_id, active, used_count, usage_limit, expires_at "
                    "FROM promo_codes WHERE code = ?",
                    (promo_code,),
                )
                existing = cursor.fetchone()
                if (
                    existing
                    and int(existing[1])
                    and int(existing[2]) < int(existing[3])
                    and not promo_is_expired(existing[4], created_at_dt)
                ):
                    raise PromoCodeError("promo_already_active")
                if existing:
                    # История старой кампании остаётся в promo_redemptions по
                    # старому promo_id; новая кампания получает новый ID.
                    cursor.execute("DELETE FROM promo_codes WHERE promo_id = ?", (existing[0],))
                cursor.execute(
                    "INSERT INTO promo_codes "
                    "(code, discount_amount, usage_limit, used_count, active, created_at, "
                    "validity_days, expires_at) "
                    "VALUES (?, ?, ?, 0, 1, ?, ?, ?)",
                    (
                        promo_code,
                        discount_amount,
                        usage_limit,
                        created_at,
                        validity_days,
                        expires_at,
                    ),
                )
                connection.commit()
            except (PromoCodeError, sqlite3.IntegrityError):
                connection.rollback()
                data['edit_phase'] = 'promo_create_code'
                clear_promo_creation_state(data)
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(
                    chat_id,
                    "This promo code became active already. Enter another name.",
                    reply_markup=kb,
                )
                user_data[chat_id] = data
                return
            except sqlite3.Error as exc:
                connection.rollback()
                print(f"Promo creation failed for {promo_code}: {exc}", flush=True)
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("1", "3", "7", "14", "30")
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(
                    chat_id,
                    "Could not save the promo code. Please try the duration again.",
                    reply_markup=kb,
                )
                return
            finally:
                if connection:
                    try:
                        cursor.close()
                        connection.close()
                    except Exception:
                        pass

            expires_local = expires_at_dt.astimezone(pytz.timezone("Europe/Istanbul"))
            clear_promo_creation_state(data)
            data['edit_phase'] = 'choose_action'
            bot.send_message(
                chat_id,
                f"✅ Promo code {promo_code} created: {discount_amount}₺ discount, "
                f"{usage_limit} different users, valid for {validity_days} days.\n"
                f"Expires: {expires_local.strftime('%d.%m.%Y %H:%M')} (Türkiye time).",
                reply_markup=edit_action_keyboard(),
            )
            user_data[chat_id] = data
            return

        # 2) Добавить категорию
        if phase == 'add_category':
            #TODO
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data['edit_cat'] = None
                # 1) Убираем reply-клавиатуру
                bot.send_message(chat_id,
                                 "Editing cancelled.",
                                 reply_markup=types.ReplyKeyboardRemove())
                # 2) Показываем inline-меню
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return

            new_cat = text.strip()
            if not new_cat or new_cat in menu:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Invalid or existing name. Try again:", reply_markup=kb)
                return

            with menu_lock:
                menu[new_cat] = {
                    "price": 1300,
                    "flavors": [],
                }
                save_menu_safely()

            data['edit_phase'] = 'choose_action'
            bot.send_message(chat_id, f"Category '{new_cat}' added.", reply_markup=edit_action_keyboard())
            user_data[chat_id] = data
            return

        # 3) Выбор категории для загрузки картинки
        if phase == 'choose_category_for_picture':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data['edit_cat'] = None
                # 1) Убираем reply-клавиатуру
                bot.send_message(chat_id,
                                 "Editing cancelled.",
                                 reply_markup=types.ReplyKeyboardRemove())
                # 2) Показываем inline-меню
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return

            if text in menu:
                data['edit_cat'] = text
                data['edit_phase'] = 'enter_category_picture_url'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Please send RAW URL for the new category picture:", reply_markup=kb)
                user_data[chat_id] = data
                return
            else:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Select a valid category from the list:", reply_markup=kb)
                return

        # 4) Ввод URL для картинки категории
        if phase == 'enter_category_picture_url':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data['edit_cat'] = None
                # 1) Убираем reply-клавиатуру
                bot.send_message(chat_id,
                                 "Editing cancelled.",
                                 reply_markup=types.ReplyKeyboardRemove())
                # 2) Показываем inline-меню
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return

            new_url = text.strip()
            cat0 = data.get('edit_cat')
            if cat0 and new_url:
                if isinstance(menu.get(cat0), dict):
                    with menu_lock:
                        menu[cat0]['photo_url'] = new_url
                        save_menu_safely()
                    bot.send_message(chat_id, f"Picture for category '{cat0}' updated.",
                                     reply_markup=edit_action_keyboard())
                else:
                    bot.send_message(chat_id, "Error: category not found.", reply_markup=edit_action_keyboard())
            else:
                bot.send_message(chat_id, "Invalid URL. Try again or press Cancel.",
                                 reply_markup=edit_action_keyboard())

            data.pop('edit_cat', None)
            data['edit_phase'] = 'choose_action'
            user_data[chat_id] = data
            return


        # 5) Удалить категорию
        if phase == 'remove_category':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data['edit_cat'] = None
                # 1) Убираем reply-клавиатуру
                bot.send_message(chat_id,
                                 "Editing cancelled.",
                                 reply_markup=types.ReplyKeyboardRemove())
                # 2) Показываем inline-меню
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return

            if text in menu:
                with menu_lock:
                    del menu[text]
                    save_menu_safely()
                data['edit_phase'] = 'choose_action'
                bot.send_message(chat_id, f"Category '{text}' removed.", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
            else:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Select a valid category.", reply_markup=kb)
            return

        # ——————————————————————————————————————————
        if phase == 'rename_category_select':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                bot.send_message(chat_id, "Editing cancelled.", reply_markup=types.ReplyKeyboardRemove())
                bot.send_message(chat_id, t(chat_id, "choose_category"), reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return
            if text in menu:
                data['edit_cat'] = text
                data['edit_phase'] = 'rename_category_enter'
                bot.send_message(
                    chat_id,
                    f"Enter new name for category «{text}»:",
                    reply_markup=types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                    .add("⬅️ Back", "❌ Cancel")
                )
                user_data[chat_id] = data
                return
            # Если ввели несуществующую категорию
            bot.send_message(chat_id, "Select a valid category or press Cancel.")
            return
        # ——————————————————————————————————————————
        if phase == 'rename_category_enter':
            old_name = data.get('edit_cat')
            if text == "⬅️ Back":
                data['edit_phase'] = 'rename_category_select'
                # показать список категорий заново
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                for cat_key in menu:
                    kb.add(cat_key)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Select a category to rename:", reply_markup=kb)
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                bot.send_message(chat_id, "Editing cancelled.", reply_markup=types.ReplyKeyboardRemove())
                bot.send_message(chat_id, t(chat_id, "choose_category"), reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return
            new_name = text.strip()
            if not new_name or new_name in menu:
                bot.send_message(chat_id, "Invalid or already existing name. Try again:")
                return
            # Переименование
            with menu_lock:
                menu[new_name] = menu.pop(old_name)
                save_menu_safely()
            bot.send_message(chat_id, f"Category “{old_name}” renamed to “{new_name}”.",
                             reply_markup=edit_action_keyboard())
            data['edit_phase'] = 'choose_action'
            data.pop('edit_cat', None)
            user_data[chat_id] = data
            return

        # 7) Выбрать категорию для Fix Price
        if phase == 'choose_fix_price_cat':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data['edit_cat'] = None
                # 1) Убираем reply-клавиатуру
                bot.send_message(chat_id,
                                 "Editing cancelled.",
                                 reply_markup=types.ReplyKeyboardRemove())
                # 2) Показываем inline-меню
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return

            if text in menu:
                data['edit_cat'] = text
                data['edit_phase'] = 'enter_new_price'
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, f"Enter new price in ₺ for category '{text}':", reply_markup=kb)
                user_data[chat_id] = data
            else:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Choose a category from the list.", reply_markup=kb)
            return

        # 8) Ввод новой цены для категории
        if phase == 'enter_new_price':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data['edit_cat'] = None
                # 1) Убираем reply-клавиатуру
                bot.send_message(chat_id,
                                 "Editing cancelled.",
                                 reply_markup=types.ReplyKeyboardRemove())
                # 2) Показываем inline-меню
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return

            cat0 = data.get('edit_cat')
            try:
                new_price = float(text.strip())
            except:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Invalid price format. Enter a number, e.g. 1500:", reply_markup=kb)
                return

            with menu_lock:
                menu[cat0]["price"] = int(new_price)
                save_menu_safely()

            bot.send_message(chat_id, f"Price for category '{cat0}' set to {int(new_price)}₺.",
                             reply_markup=edit_action_keyboard())
            data.pop('edit_cat', None)
            data['edit_phase'] = 'choose_action'
            user_data[chat_id] = data
            return

        # Массовое редактирование описаний и шкал вкуса выбранной модели.
        if phase == 'replace_flavor_info':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                data.pop('edit_cat', None)
                bot.send_message(
                    chat_id,
                    "Select another model:",
                    reply_markup=types.ReplyKeyboardRemove(),
                )
                flavor_info_models_screen(chat_id)
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data.pop('edit_cat', None)
                bot.send_message(
                    chat_id,
                    "Editing cancelled.",
                    reply_markup=types.ReplyKeyboardRemove(),
                )
                bot.send_message(
                    chat_id,
                    t(chat_id, "choose_category"),
                    reply_markup=get_inline_main_menu(chat_id),
                )
                user_data[chat_id] = data
                return

            category = data.get('edit_cat')
            if category not in menu:
                data['edit_phase'] = 'choose_action'
                data.pop('edit_cat', None)
                bot.send_message(
                    chat_id,
                    "This model no longer exists. Select a model again:",
                    reply_markup=types.ReplyKeyboardRemove(),
                )
                flavor_info_models_screen(chat_id)
                user_data[chat_id] = data
                return

            try:
                count, errors = save_flavor_info_payload(category, text)
            except Exception as exc:
                print(f"Flavor information save failed for {category}: {exc}", flush=True)
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(chat_id, "Could not save flavor information. Please send the template again.",
                                 reply_markup=kb)
                return
            if errors:
                shown_errors = "\n".join(f"• {error}" for error in errors[:8])
                if len(errors) > 8:
                    shown_errors += f"\n• ...and {len(errors) - 8} more"
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(
                    chat_id,
                    "Nothing was saved. Correct these lines and send the full template again:\n\n"
                    f"{html.escape(shown_errors)}",
                    reply_markup=kb,
                )
                return

            data['edit_phase'] = 'choose_action'
            data.pop('edit_cat', None)
            user_data[chat_id] = data
            bot.send_message(
                chat_id,
                f"✅ Flavor information saved for {html.escape(category)}. "
                f"Updated: {count}.",
                reply_markup=edit_action_keyboard(),
            )
            return

        # Полный список одной выбранной модели: один вкус в строке.
        if phase == 'replace_category_flavor_list':
            if text == "⬅️ Back":
                data['edit_phase'] = 'choose_action'
                data.pop('edit_cat', None)
                bot.send_message(
                    chat_id,
                    "Select another model:",
                    reply_markup=types.ReplyKeyboardRemove(),
                )
                full_flavor_models_screen(chat_id)
                user_data[chat_id] = data
                return
            if text == "❌ Cancel":
                data['edit_phase'] = None
                data.pop('edit_cat', None)
                bot.send_message(chat_id,
                                 "Editing cancelled.",
                                 reply_markup=types.ReplyKeyboardRemove())
                bot.send_message(chat_id,
                                 t(chat_id, "choose_category"),
                                 reply_markup=get_inline_main_menu(chat_id))
                user_data[chat_id] = data
                return

            category = data.get('edit_cat')
            if category not in menu:
                data['edit_phase'] = 'choose_action'
                data.pop('edit_cat', None)
                bot.send_message(
                    chat_id,
                    "This model no longer exists. Select a model again:",
                    reply_markup=types.ReplyKeyboardRemove(),
                )
                full_flavor_models_screen(chat_id)
                user_data[chat_id] = data
                return

            flavor_names = parse_full_flavor_names(text)
            if not flavor_names:
                kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                kb.add("⬅️ Back", "❌ Cancel")
                bot.send_message(
                    chat_id,
                    "No valid flavors found. Send one flavor per line.",
                    reply_markup=kb,
                )
                return

            with menu_lock:
                category_snapshot = json.loads(json.dumps(menu[category], ensure_ascii=False))
                try:
                    existing_items = {
                        str(item.get("flavor", "")).strip().casefold(): item
                        for item in menu[category].get("flavors", [])
                        if str(item.get("flavor", "")).strip()
                    }
                    previous_keys = set(existing_items)
                    new_keys = {name.casefold() for name in flavor_names}
                    synchronized = []
                    for flavor_name in flavor_names:
                        existing = existing_items.get(flavor_name.casefold())
                        if existing is None:
                            flavor_item = blank_flavor_item(flavor_name)
                        else:
                            flavor_item = dict(existing)
                            flavor_item["flavor"] = flavor_name
                            try:
                                flavor_item["stock"] = max(
                                    int(flavor_item.get("stock", 0) or 0),
                                    0,
                                )
                            except (TypeError, ValueError):
                                flavor_item["stock"] = 0
                        synchronized.append(flavor_item)
                    menu[category]["flavors"] = synchronized
                    save_menu_safely()
                    preserved_count = len(previous_keys & new_keys)
                    new_count = len(new_keys - previous_keys)
                    removed_count = len(previous_keys - new_keys)
                except Exception as exc:
                    menu[category] = category_snapshot
                    try:
                        save_menu_safely()
                    except Exception as restore_exc:
                        print(
                            f"Full flavor list restore failed for {category}: {restore_exc}",
                            flush=True,
                        )
                    print(f"Full flavor list save failed for {category}: {exc}", flush=True)
                    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
                    kb.add("⬅️ Back", "❌ Cancel")
                    bot.send_message(
                        chat_id,
                        "Could not save the full flavor list. Please send it again.",
                        reply_markup=kb,
                    )
                    return

            data['edit_phase'] = 'choose_action'
            data.pop('edit_cat', None)
            user_data[chat_id] = data
            bot.send_message(
                chat_id,
                f"✅ Full flavor list saved for {html.escape(category)}.\n"
                f"Total: {len(flavor_names)} · Preserved: {preserved_count} · "
                f"New with stock 0: {new_count} · Removed: {removed_count}",
                reply_markup=edit_action_keyboard(),
            )
            return

        # Если ни одна фаза не совпала, возвращаем пользователя в меню редактирования
        data['edit_phase'] = 'choose_action'
        bot.send_message(chat_id, "Back to editing menu:", reply_markup=edit_action_keyboard())
        user_data[chat_id] = data
        return
    # ────────────────────────────────────────────────────────────────────────────────

    # Пользовательский интерфейс работает через inline-кнопки и отдельные
    # state-handlers выше. Этот fallback не дублирует checkout и не может
    # случайно создать второй заказ.
    known_navigation = {
        nav_text(chat_id, "cart"),
        nav_text(chat_id, "address"),
        nav_text(chat_id, "contact"),
        nav_text(chat_id, "points"),
        nav_text(chat_id, "review"),
        nav_text(chat_id, "menu"),
        t(chat_id, "back"),
    }
    if text == nav_text(chat_id, "cart"):
        data.update({
            "wait_for_points": False,
            "wait_for_address": False,
            "wait_for_contact": False,
            "wait_for_comment": False,
            "wait_for_promo": False,
            "pending_discount": 0,
            "pending_points_spent": 0,
        })
        clear_promo_state(data)
        reset_checkout_destination(data)
        bot.send_message(
            chat_id,
            tr(chat_id, "Возвращаемся в корзину.", "Back to your cart."),
            reply_markup=types.ReplyKeyboardRemove(),
        )
        send_cart(chat_id)
        return

    if text in known_navigation:
        data.update({
            "current_category": None,
            "wait_for_points": False,
            "wait_for_address": False,
            "wait_for_contact": False,
            "wait_for_comment": False,
            "wait_for_promo": False,
            "pending_discount": 0,
            "pending_points_spent": 0,
        })
        clear_promo_state(data)
        reset_checkout_destination(data)
        bot.send_message(
            chat_id,
            tr(chat_id, "Возвращаемся в меню.", "Back to the menu."),
            reply_markup=types.ReplyKeyboardRemove(),
        )
        show_main_menu(chat_id)
        return

    show_main_menu(chat_id)

@ensure_user
@bot.callback_query_handler(func=lambda call: call.data == "no_points")
def callback_no_points(call):
    chat_id = call.from_user.id
    init_user(chat_id)
    bot.answer_callback_query(call.id)

    data = user_data.get(chat_id, {})
    # выключаем режим ввода баллов
    data["wait_for_points"] = False
    data["pending_discount"] = 0
    data["pending_points_spent"] = 0
    if data.get("promo_code"):
        data["points_before_promo"] = 0

    user_data[chat_id] = data
    show_order_review(chat_id, call)


class CustomerCancelError(Exception):
    """Ожидаемый отказ в самостоятельной отмене заказа."""


def parse_utc_timestamp(value: str) -> datetime.datetime | None:
    try:
        parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.astimezone(datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def customer_cancel_rejection(order_id: int, chat_id: int) -> str | None:
    """Возвращает причину запрета либо None, не меняя заказ."""
    conn_local = get_db_connection()
    cursor_local = conn_local.cursor()
    cursor_local.execute(
        "SELECT chat_id, timestamp, order_status FROM orders WHERE order_id = ?",
        (order_id,),
    )
    row = cursor_local.fetchone()
    cursor_local.close()
    conn_local.close()
    if not row or int(row[0]) != int(chat_id):
        return "not_found"
    status = str(row[2] or "active")
    if status == "omw":
        return "courier_left"
    if status != "active":
        return "not_active"
    created_at = parse_utc_timestamp(row[1])
    if created_at is None:
        return "expired"
    deadline = created_at + datetime.timedelta(minutes=CUSTOMER_CANCEL_WINDOW_MINUTES)
    if datetime.datetime.now(datetime.timezone.utc) > deadline:
        return "expired"
    return None


def customer_cancel_error_text(chat_id: int, reason: str) -> str:
    if reason == "courier_left":
        return tr(
            chat_id,
            "Курьер уже выехал, поэтому заказ нельзя отменить в боте.",
            "The courier is already on the way, so the order can no longer be cancelled in the bot.",
        )
    if reason == "expired":
        return tr(
            chat_id,
            f"Прошло больше {CUSTOMER_CANCEL_WINDOW_MINUTES} минут. Автоматическая отмена уже недоступна.",
            f"More than {CUSTOMER_CANCEL_WINDOW_MINUTES} minutes have passed. Automatic cancellation is no longer available.",
        )
    if reason == "not_active":
        return tr(
            chat_id,
            "Этот заказ уже нельзя отменить.",
            "This order can no longer be cancelled.",
        )
    return tr(
        chat_id,
        "Заказ уже отменён или не найден.",
        "The order has already been cancelled or was not found.",
    )


@delivery_lifecycle_guard
def cancel_order_by_customer(order_id: int, expected_chat_id: int) -> dict:
    """Атомарно отменяет активный заказ и восстанавливает склад, баллы и промокод."""
    conn_local = None
    cursor_local = None
    menu_snapshot = None
    stock_warnings = []
    with menu_lock:
        try:
            conn_local = get_db_connection()
            cursor_local = conn_local.cursor()
            cursor_local.execute("BEGIN IMMEDIATE")
            cursor_local.execute(
                "SELECT chat_id, items_json, points_spent, points_earned, "
                "timestamp, order_status, order_group_message_id "
                "FROM orders WHERE order_id = ?",
                (order_id,),
            )
            row = cursor_local.fetchone()
            if not row or int(row[0]) != int(expected_chat_id):
                raise CustomerCancelError("not_found")
            (
                user_chat_id,
                items_json,
                pts_spent,
                pts_earned,
                created_raw,
                order_status,
                group_message_id,
            ) = row
            status = str(order_status or "active")
            if status == "omw":
                raise CustomerCancelError("courier_left")
            if status != "active":
                raise CustomerCancelError("not_active")
            created_at = parse_utc_timestamp(created_raw)
            if created_at is None or datetime.datetime.now(datetime.timezone.utc) > (
                created_at + datetime.timedelta(minutes=CUSTOMER_CANCEL_WINDOW_MINUTES)
            ):
                raise CustomerCancelError("expired")

            items = json.loads(items_json or "[]")
            if not isinstance(items, list):
                raise ValueError("items_json is not a list")
            cursor_local.execute(
                "SELECT promo_id FROM promo_redemptions WHERE order_id = ?",
                (order_id,),
            )
            promo_redemption = cursor_local.fetchone()
            promo_restored = False
            pts_spent = int(pts_spent or 0)
            pts_earned = int(pts_earned or 0)

            menu_snapshot = json.loads(json.dumps(menu, ensure_ascii=False))
            for item in items:
                if not isinstance(item, dict):
                    stock_warnings.append("некорректная позиция")
                    continue
                category = item.get("category")
                flavor = item.get("flavor")
                category_data = menu.get(category)
                if not category_data or not isinstance(category_data.get("flavors"), list):
                    stock_warnings.append(f"категория {category!r} не найдена")
                    continue
                if not flavor:
                    stock_warnings.append(f"в позиции {category!r} нет вкуса")
                    continue
                try:
                    quantity = max(int(item.get("quantity", item.get("qty", 1)) or 1), 1)
                except (TypeError, ValueError):
                    quantity = 1
                found_item = next(
                    (
                        menu_item
                        for menu_item in category_data["flavors"]
                        if menu_item.get("flavor") == flavor
                    ),
                    None,
                )
                if found_item is not None:
                    found_item["stock"] = int(found_item.get("stock", 0) or 0) + quantity
                else:
                    restored_item = blank_flavor_item(str(flavor))
                    restored_item["stock"] = quantity
                    restored_item["emoji"] = item.get("emoji", "")
                    category_data["flavors"].append(restored_item)

            save_menu_safely()
            if pts_spent:
                cursor_local.execute(
                    "UPDATE users SET points = points + ? WHERE chat_id = ?",
                    (pts_spent, user_chat_id),
                )
            if pts_earned:
                cursor_local.execute(
                    "UPDATE users SET points = points - ? WHERE chat_id = ?",
                    (pts_earned, user_chat_id),
                )
            if promo_redemption:
                promo_id = int(promo_redemption[0])
                cursor_local.execute(
                    "DELETE FROM promo_redemptions WHERE order_id = ?",
                    (order_id,),
                )
                cursor_local.execute(
                    "UPDATE promo_codes "
                    "SET used_count = CASE WHEN used_count > 0 THEN used_count - 1 ELSE 0 END, "
                    "active = CASE "
                    "WHEN expires_at IS NOT NULL AND expires_at <= ? THEN 0 "
                    "WHEN (CASE WHEN used_count > 0 THEN used_count - 1 ELSE 0 END) >= usage_limit THEN 0 "
                    "ELSE 1 END WHERE promo_id = ?",
                    (utc_now_iso(), promo_id),
                )
                promo_restored = cursor_local.rowcount == 1
            delivery_queue_cancelled_order_card(cursor_local, order_id, group_message_id)
            cursor_local.execute("DELETE FROM orders WHERE order_id = ?", (order_id,))
            if cursor_local.rowcount != 1:
                raise RuntimeError("order deletion did not affect exactly one row")
            conn_local.commit()
            return {
                "chat_id": int(user_chat_id),
                "points_spent": pts_spent,
                "points_earned": pts_earned,
                "promo_restored": promo_restored,
                "group_message_id": int(group_message_id) if group_message_id else None,
                "stock_warnings": stock_warnings,
            }
        except Exception:
            if conn_local is not None:
                try:
                    conn_local.rollback()
                except Exception:
                    pass
            if menu_snapshot is not None:
                menu.clear()
                menu.update(menu_snapshot)
                try:
                    save_menu_safely()
                except Exception as restore_exc:
                    print(
                        f"Customer cancel {order_id}: menu rollback failed: {restore_exc}",
                        flush=True,
                    )
            raise
        finally:
            if cursor_local is not None:
                cursor_local.close()
            if conn_local is not None:
                conn_local.close()


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("customer_cancel_request|")
)
def handle_customer_cancel_request(call):
    chat_id = call.from_user.id
    try:
        order_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)
    rejection = customer_cancel_rejection(order_id, chat_id)
    if rejection:
        try:
            bot.edit_message_reply_markup(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=back_to_main_keyboard(chat_id),
            )
        except Exception:
            pass
        return bot.answer_callback_query(
            call.id,
            customer_cancel_error_text(chat_id, rejection),
            show_alert=True,
        )
    bot.answer_callback_query(call.id)
    bot.edit_message_reply_markup(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=customer_order_keyboard(chat_id, order_id, confirm_cancel=True),
    )


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("customer_cancel_back|")
)
def handle_customer_cancel_back(call):
    chat_id = call.from_user.id
    try:
        order_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)
    bot.answer_callback_query(call.id)
    bot.edit_message_reply_markup(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=customer_order_keyboard(chat_id, order_id),
    )


@ensure_user
@bot.callback_query_handler(
    func=lambda call: call.data and call.data.startswith("customer_cancel_confirm|")
)
def handle_customer_cancel_confirm(call):
    chat_id = call.from_user.id
    try:
        order_id = int(call.data.split("|", 1)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)
    try:
        result = cancel_order_by_customer(order_id, chat_id)
    except CustomerCancelError as exc:
        try:
            bot.edit_message_reply_markup(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=back_to_main_keyboard(chat_id),
            )
        except Exception:
            pass
        return bot.answer_callback_query(
            call.id,
            customer_cancel_error_text(chat_id, str(exc)),
            show_alert=True,
        )
    except Exception as exc:
        print(
            f"Customer cancel order {order_id} failed: {type(exc).__name__}: {exc}",
            flush=True,
        )
        return bot.answer_callback_query(
            call.id,
            tr(
                chat_id,
                "Не удалось отменить заказ. Попробуйте ещё раз.",
                "The order could not be cancelled. Please try again.",
            ),
            show_alert=True,
        )

    delivery_group_cleanup_tick(cancelled_order_id=order_id)
    try:
        bot.edit_message_reply_markup(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=None,
        )
    except Exception:
        pass
    points_line = ""
    if result["points_spent"]:
        points_line = tr(
            chat_id,
            f"\nВозвращено баллов: {result['points_spent']}.",
            f"\nPoints returned: {result['points_spent']}.",
        )
    promo_line = ""
    if result["promo_restored"]:
        promo_line = tr(
            chat_id,
            "\nИспользование промокода восстановлено.",
            "\nThe promo-code use has been restored.",
        )
    bot.send_message(
        chat_id,
        tr(
            chat_id,
            f"<b>❌ Заказ №{order_id} отменён.</b>",
            f"<b>❌ Order #{order_id} has been cancelled.</b>",
        ) + points_line + promo_line,
        reply_markup=back_to_main_keyboard(chat_id),
    )
    try:
        delivery_group_send(order_id, f"❌ Order #{order_id} was cancelled by the customer.", 'cancellation_notice')
    except Exception as exc:
        print(f"Customer cancellation group notice failed for order {order_id}: {exc}", flush=True)
    if result.get("stock_warnings"):
        print(
            f"Customer cancel order {order_id} stock warnings: "
            f"{'; '.join(result['stock_warnings'])}",
            flush=True,
        )
    bot.answer_callback_query(call.id, tr(chat_id, "Заказ отменён", "Order cancelled"))



@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("cancel_order|"))
@delivery_lifecycle_guard
def handle_cancel_order(call):
    user_id = call.from_user.id
    if not is_owner(user_id):
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    if call.message.chat.id != GROUP_CHAT_ID:
        return bot.answer_callback_query(
            call.id,
            "Кнопка доступна только в админ-группе",
            show_alert=True,
        )

    try:
        order_id = int(call.data.split("|", 2)[1])
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)

    conn = None
    menu_snapshot = None
    stock_warnings = []
    with menu_lock:
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                "SELECT chat_id, items_json, points_spent, points_earned, "
                "order_customer_message_id, order_group_message_id "
                "FROM orders WHERE order_id = ?",
                (order_id,),
            )
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return bot.answer_callback_query(
                    call.id,
                    "Заказ уже отменён или не найден",
                    show_alert=True,
                )

            user_chat_id, items_json, pts_spent, pts_earned, customer_message_id, group_message_id = row
            group_message_id = int(group_message_id or call.message.message_id)
            items = json.loads(items_json or "[]")
            if not isinstance(items, list):
                raise ValueError("items_json is not a list")

            cursor.execute(
                "SELECT promo_id FROM promo_redemptions WHERE order_id = ?",
                (order_id,),
            )
            promo_redemption = cursor.fetchone()
            promo_restored = False
            pts_spent = int(pts_spent or 0)
            pts_earned = int(pts_earned or 0)

            # Снимок позволяет вернуть каталог в исходное состояние при любой ошибке.
            menu_snapshot = json.loads(json.dumps(menu, ensure_ascii=False))
            for item in items:
                if not isinstance(item, dict):
                    stock_warnings.append("некорректная позиция")
                    continue
                category = item.get("category")
                flavor = item.get("flavor")
                category_data = menu.get(category)
                if not category_data or not isinstance(category_data.get("flavors"), list):
                    stock_warnings.append(f"категория {category!r} не найдена")
                    continue
                if not flavor:
                    stock_warnings.append(f"в позиции {category!r} нет вкуса")
                    continue
                try:
                    quantity = max(int(item.get("quantity", item.get("qty", 1)) or 1), 1)
                except (TypeError, ValueError):
                    quantity = 1

                found_item = next(
                    (
                        menu_item
                        for menu_item in category_data["flavors"]
                        if menu_item.get("flavor") == flavor
                    ),
                    None,
                )
                if found_item is not None:
                    found_item["stock"] = int(found_item.get("stock", 0) or 0) + quantity
                else:
                    restored_item = blank_flavor_item(str(flavor))
                    restored_item["stock"] = quantity
                    restored_item["emoji"] = item.get("emoji", "")
                    category_data["flavors"].append(restored_item)

            save_menu_safely()

            if pts_spent:
                cursor.execute(
                    "UPDATE users SET points = points + ? WHERE chat_id = ?",
                    (pts_spent, user_chat_id),
                )
            if pts_earned:
                cursor.execute(
                    "UPDATE users SET points = points - ? WHERE chat_id = ?",
                    (pts_earned, user_chat_id),
                )

            if promo_redemption:
                promo_id = int(promo_redemption[0])
                cursor.execute(
                    "DELETE FROM promo_redemptions WHERE order_id = ?",
                    (order_id,),
                )
                cursor.execute(
                    "UPDATE promo_codes "
                    "SET used_count = CASE WHEN used_count > 0 THEN used_count - 1 ELSE 0 END, "
                    "active = CASE "
                    "WHEN expires_at IS NOT NULL AND expires_at <= ? THEN 0 "
                    "WHEN (CASE WHEN used_count > 0 THEN used_count - 1 ELSE 0 END) >= usage_limit THEN 0 "
                    "ELSE 1 END "
                    "WHERE promo_id = ?",
                    (utc_now_iso(), promo_id),
                )
                promo_restored = cursor.rowcount == 1

            delivery_queue_cancelled_order_card(
                cursor, order_id, group_message_id,
                getattr(call.message, 'date', None) if group_message_id == call.message.message_id else None,
            )
            cursor.execute("DELETE FROM orders WHERE order_id = ?", (order_id,))
            if cursor.rowcount != 1:
                raise RuntimeError("order deletion did not affect exactly one row")
            conn.commit()
        except Exception as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if menu_snapshot is not None:
                menu.clear()
                menu.update(menu_snapshot)
                try:
                    save_menu_safely()
                except Exception as restore_exc:
                    print(
                        f"Cancel order {order_id}: menu rollback failed: {restore_exc}",
                        flush=True,
                    )
            print(
                f"Cancel order {order_id} failed: {type(exc).__name__}: {exc}",
                flush=True,
            )
            try:
                bot.answer_callback_query(
                    call.id,
                    "Не удалось отменить заказ. Ошибка записана в Railway Logs.",
                    show_alert=True,
                )
            except Exception:
                pass
            return
        finally:
            if conn is not None:
                conn.close()

    delivery_group_cleanup_tick(cancelled_order_id=order_id)
    if stock_warnings:
        print(
            f"Cancel order {order_id} stock warnings: {'; '.join(stock_warnings)}",
            flush=True,
        )

    try:
        init_user(user_chat_id)
        user_language = user_data.get(user_chat_id, {}).get("lang")
    except Exception as exc:
        print(f"Cancel order {order_id}: language lookup failed: {exc}", flush=True)
        user_language = "ru"

    if user_language == "en":
        msg = f"Your order #{order_id} has been cancelled."
        if pts_spent:
            msg += f" {pts_spent} spent points were returned."
        if pts_earned:
            msg += f" {pts_earned} earned points were removed."
        if promo_restored:
            msg += " The promo-code use was restored."
    else:
        msg = f"Ваш заказ #{order_id} отменён."
        if pts_spent:
            msg += f" Возвращено {pts_spent} списанных баллов."
        if pts_earned:
            msg += f" Списано {pts_earned} начисленных баллов."
        if promo_restored:
            msg += " Использование промокода восстановлено."

    notification_sent = True
    try:
        bot.send_message(user_chat_id, msg, reply_markup=back_to_main_keyboard(user_chat_id))
    except Exception as exc:
        notification_sent = False
        print(
            f"Cancel order {order_id}: customer notification failed: {exc}",
            flush=True,
        )

    if customer_message_id:
        try:
            bot.edit_message_reply_markup(
                chat_id=user_chat_id,
                message_id=int(customer_message_id),
                reply_markup=None,
            )
        except Exception as exc:
            print(
                f"Cancel order {order_id}: customer keyboard cleanup failed: {exc}",
                flush=True,
            )

    callback_text = "Заказ отменён"
    if not notification_sent:
        callback_text += "; пользователь не получил уведомление"
    try:
        bot.answer_callback_query(call.id, callback_text, show_alert=not notification_sent)
    except Exception as exc:
        print(f"Cancel order {order_id}: callback answer failed: {exc}", flush=True)


DELIVERY_METHODS = (
    "cash", "rub", "dollar", "euro", "uah", "iban", "crypto", "free",
)


def delivery_method_keyboard(
    order_id: int,
    preferred_method: str | None = None,
    show_all: bool = False,
) -> types.InlineKeyboardMarkup:
    """Подтверждает сохранённый способ или показывает полный список."""
    preferred = str(preferred_method or "").casefold()
    kb = types.InlineKeyboardMarkup(row_width=3)
    if preferred in DELIVERY_METHODS and not show_all:
        kb.add(types.InlineKeyboardButton(
            text=f"✅ Confirm delivery · {preferred.upper()}",
            callback_data=f"deliver_currency|{order_id}|{preferred}",
        ))
        kb.add(types.InlineKeyboardButton(
            text="🔄 Other payment method",
            callback_data=f"delivery_other_method|{order_id}",
        ))
    else:
        kb.add(*[
            types.InlineKeyboardButton(
                text=method.upper(),
                callback_data=f"deliver_currency|{order_id}|{method}",
            )
            for method in DELIVERY_METHODS
        ])
    kb.add(payment_menu_button(order_id, "all" if show_all else "delivery"))
    kb.add(types.InlineKeyboardButton(
        text="⏪ Back",
        callback_data=f"back_to_group|{order_id}",
    ))
    kb.row(*point_buttons("order", order_id))
    return kb


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("deliver_currency|"))
@delivery_lifecycle_guard
def handle_deliver_currency(call: types.CallbackQuery):

    if not is_owner(call.from_user.id):
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    if call.message.chat.id != GROUP_CHAT_ID:
        return bot.answer_callback_query(call.id, "Нажали не в том чате", show_alert=True)

    try:
        _, oid, currency = call.data.split("|", 2)
        order_id = int(oid)
    except (ValueError, IndexError):
        return bot.answer_callback_query(call.id, "Data error", show_alert=True)

    currency = currency.casefold()
    if currency not in DELIVERY_METHODS:
        return bot.answer_callback_query(call.id, "Unknown payment method", show_alert=True)

    proof_required = currency in PROOF_REQUIRED_DELIVERY_METHODS
    if proof_required:
        payment_status = "awaiting_proof"
    elif currency == "cash":
        payment_status = "cash"
    else:
        payment_status = "not_required"

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        # Счётчик, журнал доставки и состояние заказа фиксируются одной
        # транзакцией. Повторное нажатие не увеличит статистику второй раз.
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "SELECT 1 FROM delivered_log WHERE order_id = ? LIMIT 1",
            (order_id,),
        )
        if cur.fetchone():
            conn.rollback()
            return bot.answer_callback_query(
                call.id,
                "This order has already been marked delivered.",
                show_alert=True,
            )

        cur.execute(
            "SELECT chat_id, items_json, total, order_customer_message_id "
            "FROM orders WHERE order_id = ? AND order_status IN ('active', 'omw') "
            "AND delivered_at IS NULL AND (order_group_message_id IS NULL OR order_group_message_id = ?)",
            (order_id, call.message.message_id),
        )
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return bot.answer_callback_query(call.id, "Order not found", show_alert=True)

        customer_chat_id = int(row[0])
        items = json.loads(row[1] or "[]")
        customer_order_message_id = int(row[3]) if row[3] else None
        if not isinstance(items, list):
            raise ValueError("items_json is not a list")
        qty = len(items)
        now = utc_now_iso()

        cur.execute(
            """
            INSERT INTO delivered_counts(currency, count)
            VALUES (?, ?)
            ON CONFLICT(currency) DO UPDATE
            SET count = delivered_counts.count + excluded.count
            """,
            (currency, qty),
        )
        cur.execute(
            "INSERT INTO delivered_log(order_id, currency, qty, timestamp) "
            "VALUES (?, ?, ?, ?)",
            (order_id, currency, qty, now),
        )
        cur.execute(
            """
            UPDATE orders
               SET delivery_currency = ?,
                   delivered_at = ?,
                   payment_status = ?,
                   order_status = 'delivered'
             WHERE order_id = ?
            """,
            (currency, now, payment_status, order_id),
        )
        cur.execute("SELECT SUM(count) FROM delivered_counts")
        overall_total = cur.fetchone()[0] or 0
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print(f"Deliver order {order_id} failed: {type(exc).__name__}: {exc}", flush=True)
        return bot.answer_callback_query(
            call.id,
            "Не удалось отметить заказ доставленным. Ошибка записана в Railway Logs.",
            show_alert=True,
        )
    finally:
        cur.close()
        conn.close()

    if customer_order_message_id:
        try:
            bot.edit_message_reply_markup(
                chat_id=customer_chat_id,
                message_id=customer_order_message_id,
                reply_markup=back_to_main_keyboard(customer_chat_id),
            )
        except Exception as exc:
            print(
                f"Delivered customer cancel button cleanup failed for order {order_id}: {exc}",
                flush=True,
            )

    # Обновляем текст и убираем старые статусы
    text = getattr(call.message, 'html_text', None) or html.escape(call.message.text or "")
    text = text.replace("🚗 In Delivery", "")
    text = text.replace("❌ Cancelled", "")
    text = text.replace("✅ Delivered", "")
    text = delivery_completed_card_text(order_id, text)

    new_text = (
        f"{text.strip()}\n\n"
        f"<b>Already delivered:</b>\n"
        f"PAYED IN {currency.upper()}: {qty} pcs\n\n"
        f"<b>Total:</b> {overall_total} pcs\n\n"
        f"✅ Delivered"
    )

    # Persist final edits even when delivery was completed without OMW.
    delivery_remember_admin_card(order_id, call.message)
    delivery_finalize_admin_card(order_id, new_text)
    admin_message_updated = True
    try:
        # После доставки остаётся ручное начисление баллов.
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=new_text,
            parse_mode="HTML",
            reply_markup=delivered_order_keyboard(order_id),
        )
        delivery_finalize_admin_card(order_id, new_text, confirmed=True)
    except Exception as exc:
        admin_message_updated = False
        print(f"Delivered order card update failed for {order_id}: {exc}", flush=True)

    customer_notified = True
    try:
        send_delivered_customer_message(
            customer_chat_id,
            order_id,
            proof_required,
        )
    except Exception as exc:
        customer_notified = False
        print(f"Delivered customer notification failed for order {order_id}: {exc}", flush=True)

    callback_text = "Order delivered"
    if not customer_notified:
        callback_text += "; customer was not notified"
    if not admin_message_updated:
        callback_text += "; card was not updated"
    bot.answer_callback_query(
        call.id,
        callback_text,
        show_alert=not customer_notified or not admin_message_updated,
    )


@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("courier_on_way|"))
@delivery_lifecycle_guard
def handle_courier_on_way(call):
    if not is_delivery_operator(call.from_user.id):
        return bot.answer_callback_query(call.id, "Нет доступа", show_alert=True)
    if call.message.chat.id != GROUP_CHAT_ID:
        return bot.answer_callback_query(call.id, "Нажали не в том чате", show_alert=True)
    try:
        _, order_value, customer_value = call.data.split("|", 2)
        order_id, user_chat_id = int(order_value), int(customer_value)
    except (TypeError, ValueError):
        return bot.answer_callback_query(call.id, "Data error ❌", show_alert=True)

    conn = get_db_connection()
    customer_order_message_id = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT order_status, delivery_address, order_customer_message_id, delivery_place_id, delivery_deferred, delivery_address_issue "
            "FROM orders WHERE order_id = ? AND chat_id = ?", (order_id, user_chat_id),
        ).fetchone()
        if not order or str(order[0]) not in ("active", "omw"):
            conn.rollback()
            return bot.answer_callback_query(call.id, "Заказ не найден или уже завершён", show_alert=True)
        customer_order_message_id = int(order[2]) if order[2] else None
        conn.execute("UPDATE orders SET order_status = 'omw' WHERE order_id = ?", (order_id,))
        coords = delivery_address_coordinates(order[1])
        if order[4]:
            source, coords = "deferred", None
        elif order[5]:
            source, coords = "manual_text", None
        elif coords and delivery_in_zone(coords):
            source = "customer_pin"
        elif not coords and checkout_address_query(order[1]):
            source = "confirmed_places" if order[3] else "address"
        else:
            source, coords = "needs_point", None
        needs_point = source in ("deferred", "needs_point", "manual_text")
        now = time.time()
        conn.execute(
            "INSERT OR IGNORE INTO delivery_tracking "
            "(order_id, customer_chat_id, group_order_message_id, destination_address, "
            "destination_source, destination_lat, destination_lon, destination_confirmed, destination_place_id, "
            "state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order_id, user_chat_id, call.message.message_id, order[1] if source == "manual_text" or not needs_point else None,
             source, coords[0] if coords else None, coords[1] if coords else None, int(coords is not None),
             order[3] if not (coords or needs_point) else None,
             "await_destination" if needs_point else "await_location", now, now),
        )
        state = conn.execute("SELECT state FROM delivery_tracking WHERE order_id = ?", (order_id,)).fetchone()[0]
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print(f"OMW state update {order_id}: {type(exc).__name__}", flush=True)
        return bot.answer_callback_query(call.id, "Не удалось обновить заказ. Попробуйте ещё раз.", show_alert=True)
    finally:
        conn.close()

    delivery_remember_admin_card(order_id, call.message)
    if state in ("arrived", "stopped"):
        bot.answer_callback_query(call.id, "Отслеживание уже завершено", show_alert=True)
        delivery_admin_cards_tick(order_id=order_id)
        return
    bot.answer_callback_query(call.id, "Сначала укажите точку клиента." if state == "await_destination"
                              else "Подтвердите место клиента." if state == "confirm_destination"
                              else "Отправьте Live Location ответом на запрос бота 🚗")
    if customer_order_message_id:
        try:
            bot.edit_message_reply_markup(
                chat_id=user_chat_id, message_id=customer_order_message_id,
                reply_markup=back_to_main_keyboard(user_chat_id),
            )
        except Exception as exc:
            print(f"OMW customer keyboard {order_id}: {type(exc).__name__}", flush=True)
    # The first customer message now contains Google ETA and is sent only
    # after the courier location and delivery destination are known.
    try:
        if state == "await_destination":
            delivery_request_destination(order_id, refresh_existing=True)
        elif state == "confirm_destination":
            delivery_show_candidate(order_id)
        else:
            delivery_request_courier(order_id)
    except Exception as exc:
        print(f"OMW courier prompt {order_id}: {type(exc).__name__}", flush=True)
        delivery_admin_notice(order_id, "courier_prompt", "Не удалось запросить геопозицию. Нажмите OMW ещё раз.")
    delivery_admin_cards_tick(order_id=order_id)

# ------------------------------------------------------------------------
#   36. Запуск бота
# ------------------------------------------------------------------------
if __name__ == "__main__":
    apply_preorder_stock()
    delivery_recover_notifications()
    delivery_restore_destination_controls()
    # 1) Определяем московскую зону
    moscow_tz = pytz.timezone("Europe/Moscow")

    # 2) Создаём BackgroundScheduler с московской TZ
    scheduler = BackgroundScheduler(timezone=moscow_tz)

    # 3) Добавляем задачу ежедневно в 23:55 МСК
    scheduler.add_job(
        send_daily_sold_report,
        trigger='cron',
        hour=23,
        minute=55,
        timezone=moscow_tz    # <- убеждаемся, что триггер знает, что это МСК
    )

    scheduler.add_job(
        delivery_tracking_tick, trigger="interval", seconds=5,
        id="delivery_tracking", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        delivery_group_cleanup_tick, trigger="interval", seconds=10,
        id="delivery_group_cleanup", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        delivery_admin_cards_tick, trigger="interval", seconds=5,
        id="delivery_admin_cards", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        sync_preorder_stock, trigger="interval", seconds=30,
        id="preorder_stock", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        sync_preorder_group_cards, trigger="interval", seconds=2,
        id="preorder_group_cards", max_instances=1, coalesce=True,
    )
    scheduler.start()

    # 4) Для отладки посмотрим, когда следующая отработка
    for job in scheduler.get_jobs():
        print("Next run (UTC):", job.next_run_time)

    # 5) Запускаем бота
    bot.delete_webhook()
    bot.infinity_polling(
        timeout=10,
        long_polling_timeout=5,
        allowed_updates=["message", "edited_message", "callback_query", "my_chat_member"],
    )
