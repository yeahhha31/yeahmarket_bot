from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .config import settings
from .legacy_storage import load_legacy
from .state import BotState

SCHEMA = (
    """CREATE TABLE customers (
        chat_id INTEGER PRIMARY KEY,
        thread_id INTEGER,
        topic_number INTEGER,
        topic_title TEXT,
        profile_json TEXT NOT NULL,
        support_open INTEGER NOT NULL,
        session_json TEXT NOT NULL
    )""",
    """CREATE TABLE orders (
        order_id TEXT PRIMARY KEY,
        customer_chat_id INTEGER NOT NULL REFERENCES customers(chat_id),
        status TEXT NOT NULL,
        created_at REAL,
        payment_json TEXT NOT NULL
    )""",
    "CREATE INDEX orders_customer ON orders(customer_chat_id)",
    """CREATE TABLE order_items (
        order_id TEXT NOT NULL REFERENCES orders(order_id),
        position INTEGER NOT NULL,
        item_json TEXT NOT NULL,
        currency TEXT GENERATED ALWAYS AS (json_extract(item_json, '$.currency')) VIRTUAL,
        unit_price TEXT GENERATED ALWAYS AS (json_extract(item_json, '$.price')) VIRTUAL,
        quantity INTEGER GENERATED ALWAYS AS (json_extract(item_json, '$.quantity')) VIRTUAL,
        PRIMARY KEY (order_id, position)
    )""",
    """CREATE TABLE tracking_numbers (
        customer_chat_id INTEGER NOT NULL REFERENCES customers(chat_id),
        tracking_number TEXT NOT NULL,
        added_at REAL NOT NULL,
        PRIMARY KEY (customer_chat_id, tracking_number)
    )""",
    """CREATE TABLE message_links (
        forum_message_id INTEGER PRIMARY KEY,
        customer_chat_id INTEGER NOT NULL,
        customer_message_id INTEGER
    )""",
    "CREATE TABLE metadata (key TEXT PRIMARY KEY, value INTEGER NOT NULL)",
)

CUSTOMER_SESSION_FIELDS = (
    "states",
    "order_carts",
    "order_drafts",
    "delivery_preferences",
    "order_photo_messages",
    "order_submission_messages",
    "photo_search_requests",
)


def database_path() -> Path:
    return settings.forum_threads.with_name("bot.sqlite3")


@contextmanager
def _database():
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in {0, 1, 2}:
            raise RuntimeError(f"Unsupported bot database schema version: {version}")
        if version == 0:
            for statement in SCHEMA:
                db.execute(statement)
        if version < 2:
            db.execute("ALTER TABLE orders ADD COLUMN tracking_number TEXT")
            db.execute("PRAGMA user_version = 2")
        if version == 0:
            legacy = BotState()
            counter = load_legacy(legacy, settings)
            _save_state(db, legacy)
            db.execute("INSERT INTO metadata VALUES ('topic_counter', ?)", (counter,))
        yield db


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False)


def _save_state(db: sqlite3.Connection, state: BotState) -> None:
    sessions = {field: getattr(state, field) for field in CUSTOMER_SESSION_FIELDS}
    customers = set(state.customer_profiles) | set(state.forum_threads) | set(state.tracking_numbers) | state.support_sessions
    for records in sessions.values():
        customers.update(records)
    customers.update(order["customer"] for order in state.payment_orders.values())
    customer_rows = []
    # Include existing customers so clearing a draft or ending support persists even if
    # the customer has no other record left in memory.
    customers.update(chat_id for chat_id, in db.execute("SELECT chat_id FROM customers"))
    for chat_id in customers:
        session = {field: records[chat_id] for field, records in sessions.items() if chat_id in records}
        customer_rows.append((
            chat_id, state.forum_threads.get(chat_id), state.topic_numbers.get(chat_id),
            state.topic_titles.get(chat_id), _json(state.customer_profiles.get(chat_id, {})),
            int(chat_id in state.support_sessions), _json(session),
        ))
    db.executemany("""INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET thread_id = excluded.thread_id,
            topic_number = excluded.topic_number, topic_title = excluded.topic_title,
            profile_json = excluded.profile_json, support_open = excluded.support_open,
            session_json = excluded.session_json
        WHERE customers.thread_id IS NOT excluded.thread_id
           OR customers.topic_number IS NOT excluded.topic_number
           OR customers.topic_title IS NOT excluded.topic_title
           OR customers.profile_json != excluded.profile_json
           OR customers.support_open != excluded.support_open
           OR customers.session_json != excluded.session_json""", customer_rows)
    for order_id, order in state.payment_orders.items():
        payment = {key: value for key, value in order.items()
                   if key not in {"customer", "status", "created_at", "items", "tracking_number"}}
        db.execute("""INSERT INTO orders (order_id, customer_chat_id, status, created_at, payment_json, tracking_number)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET status = excluded.status, payment_json = excluded.payment_json,
                tracking_number = excluded.tracking_number
            WHERE orders.status != excluded.status OR orders.payment_json != excluded.payment_json
                OR orders.tracking_number IS NOT excluded.tracking_number""",
            (order_id, order["customer"], order["status"], order.get("created_at"), _json(payment), order.get("tracking_number")))
        db.executemany("""INSERT INTO order_items (order_id, position, item_json) VALUES (?, ?, ?)
            ON CONFLICT(order_id, position) DO UPDATE SET item_json = excluded.item_json
            WHERE order_items.item_json != excluded.item_json""",
                       ((order_id, position, _json(item)) for position, item in enumerate(order["items"], 1)))
        db.execute("DELETE FROM order_items WHERE order_id = ? AND position > ?", (order_id, len(order["items"])))
    db.executemany("INSERT OR IGNORE INTO tracking_numbers VALUES (?, ?, ?)",
                   ((customer, tracking, added_at) for customer, numbers in state.tracking_numbers.items()
                    for tracking, added_at in numbers.items()))
    deleted_links = set(row[0] for row in db.execute("SELECT forum_message_id FROM message_links")) - state.message_links.keys()
    db.executemany("DELETE FROM message_links WHERE forum_message_id = ?", ((key,) for key in deleted_links))
    db.executemany("""INSERT INTO message_links VALUES (?, ?, ?)
        ON CONFLICT(forum_message_id) DO UPDATE SET customer_chat_id = excluded.customer_chat_id,
            customer_message_id = excluded.customer_message_id
        WHERE message_links.customer_chat_id != excluded.customer_chat_id
           OR message_links.customer_message_id IS NOT excluded.customer_message_id""",
                   ((key, link["customer_chat_id"], link["customer_message_id"]) for key, link in state.message_links.items()))
    if state.last_update_id is not None:
        db.execute("INSERT OR REPLACE INTO metadata VALUES ('last_update_id', ?)", (state.last_update_id,))


def load(state: BotState) -> None:
    with _database() as db:
        for chat_id, thread, number, title, profile, support, session in db.execute("SELECT * FROM customers"):
            if thread is not None:
                state.forum_threads[chat_id] = thread
                state.thread_users[thread] = chat_id
            if number is not None:
                state.topic_numbers[chat_id] = number
            if title is not None:
                state.topic_titles[chat_id] = title
            if profile != "{}":
                state.customer_profiles[chat_id] = json.loads(profile)
            if support:
                state.support_sessions.add(chat_id)
            records = json.loads(session)
            for field in CUSTOMER_SESSION_FIELDS:
                if field in records:
                    value = records[field]
                    if field == "order_submission_messages":
                        value = {int(position): message_id for position, message_id in value.items()}
                    getattr(state, field)[chat_id] = value
        for order_id, customer, status, created_at, payment, tracking in db.execute(
            "SELECT order_id, customer_chat_id, status, created_at, payment_json, tracking_number FROM orders ORDER BY rowid"
        ):
            order = {**json.loads(payment), "customer": customer, "status": status, "created_at": created_at, "items": []}
            if tracking is not None:
                order["tracking_number"] = tracking
            state.payment_orders[order_id] = order
        for order_id, item in db.execute("SELECT order_id, item_json FROM order_items ORDER BY order_id, position"):
            state.payment_orders[order_id]["items"].append(json.loads(item))
        for customer, tracking, added_at in db.execute("SELECT * FROM tracking_numbers"):
            state.tracking_numbers.setdefault(customer, {})[tracking] = added_at
        for message_id, customer, customer_message in db.execute("SELECT * FROM message_links"):
            state.message_links[message_id] = {"customer_chat_id": customer, "customer_message_id": customer_message}
        offset = db.execute("SELECT value FROM metadata WHERE key = 'last_update_id'").fetchone()
        state.last_update_id = offset[0] if offset else None


def save(state: BotState) -> None:
    with _database() as db:
        _save_state(db, state)


def next_order_number() -> int:
    with _database() as db:
        value = db.execute("""UPDATE metadata SET value = value + 1
            WHERE key = 'topic_counter' RETURNING value""").fetchone()
        return value[0]
