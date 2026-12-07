"""Import data from the JSON and counter files used before SQLite."""

import json
from .state import ORDER_STAGES



def load_checkout(state, directory) -> None:
    try:
        data = json.loads((directory / 'checkout.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    if isinstance(data.get('last_update_id'), int):
        state.last_update_id = data['last_update_id']
    for field in ('drafts', 'orders', 'carts', 'paused_drafts', 'delivery', 'photos', 'submissions'):
        if not isinstance(data.get(field, {}), dict):
            data[field] = {}
    for key, current in data.get('drafts', {}).items():
        if isinstance(current, str) and (current.split(':', 1)[0] in ORDER_STAGES or current.startswith('payment:')):
            try:
                state.states[int(key)] = current
            except ValueError:
                continue
    for key, order in data.get('orders', {}).items():
        if isinstance(order, dict) and isinstance(order.get('customer'), int) and isinstance(order.get('items'), list):
            state.payment_orders[key] = order
    for key, items in data.get('carts', {}).items():
        if isinstance(items, list):
            try:
                state.order_carts[int(key)] = items
            except ValueError:
                continue

    for field, destination in (
        ('paused_drafts', state.order_drafts), ('delivery', state.delivery_preferences),
        ('photos', state.order_photo_messages),
    ):
        for key, value in data.get(field, {}).items():
            try:
                destination[int(key)] = value
            except ValueError:
                continue
    for key, progress in data.get('submissions', {}).items():
        if isinstance(progress, dict):
            try:
                state.order_submission_messages[int(key)] = {int(position): int(message_id) for position, message_id in progress.items()}
            except (TypeError, ValueError):
                continue



def load_legacy(state, settings) -> int:
    load_checkout(state, settings.forum_threads.parent)
    try:
        saved = json.loads(settings.forum_threads.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    for customer_id, thread_id in saved.items():
        try:
            customer = int(customer_id)
            thread = int(thread_id["thread_id"] if isinstance(thread_id, dict) else thread_id)
        except (TypeError, ValueError, KeyError):
            continue
        state.forum_threads[customer] = thread
        state.thread_users[thread] = customer
        if isinstance(thread_id, dict):
            if isinstance(thread_id.get("number"), int):
                state.topic_numbers[customer] = thread_id["number"]
            if isinstance(thread_id.get("title"), str):
                state.topic_titles[customer] = thread_id["title"]
            if isinstance(thread_id.get("profile"), dict):
                state.customer_profiles[customer] = thread_id["profile"]
    try:
        sessions = json.loads(settings.support_sessions.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        sessions = []
    if isinstance(sessions, list):
        for chat_id in sessions:
            try:
                customer = int(chat_id)
                if customer in state.forum_threads:
                    state.support_sessions.add(customer)
            except (TypeError, ValueError):
                continue
    try:
        links = json.loads(settings.message_links.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        links = {}
    if not isinstance(links, dict):
        links = {}
    for forum_message_id, link in links.items():
        if isinstance(link, dict) and "customer_chat_id" in link:
            try:
                state.message_links[int(forum_message_id)] = {
                    "customer_chat_id": int(link["customer_chat_id"]),
                    "customer_message_id": int(link["customer_message_id"]) if link.get("customer_message_id") is not None else None,
                }
            except (TypeError, ValueError):
                continue

    try:
        counter = int(settings.order_counter.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        counter = 0
    return max(0, counter, *state.topic_numbers.values())
