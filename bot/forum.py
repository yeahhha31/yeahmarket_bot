from __future__ import annotations

from decimal import Decimal
from html import escape
from typing import Any

from .config import log, settings
from .persistence import next_order_number, save, save_message_links
from .pricing import cny_to_byn, round_cny_up, round_money_up
from .state import BotState
from .telegram_api import request, send_message


def sync_topic_title(state: BotState, chat_id: int) -> None:
    profile = state.customer_profiles.get(chat_id)
    if not profile:
        return
    if chat_id not in state.topic_numbers:
        state.topic_numbers[chat_id] = next_order_number()
        save(state)
    username = (profile.get("username") or "").strip().lstrip("@")
    name = f"@{username}" if username else " ".join(filter(None, (profile.get("first_name"), profile.get("last_name")))) or "Клиент"
    title = f"Заявка №{state.topic_numbers[chat_id]} | {name}"[:128]
    if state.topic_titles.get(chat_id) == title:
        return
    try:
        request("editForumTopic", {"chat_id": settings.forum_chat_id, "message_thread_id": state.forum_threads[chat_id], "name": title})
    except RuntimeError as exc:
        if "TOPIC_NOT_MODIFIED" not in str(exc):
            raise
    state.topic_titles[chat_id] = title
    save(state)


def get_or_create_topic(state: BotState, chat_id: int, order_data: dict[str, str]) -> int:
    if chat_id in state.forum_threads:
        sync_topic_title(state, chat_id)
        return state.forum_threads[chat_id]
    profile = state.customer_profiles.get(chat_id, {})
    username = (profile.get("username") or "").strip().lstrip("@")
    name = f"@{username}" if username else " ".join(filter(None, (profile.get("first_name"), profile.get("last_name")))) or "Клиент"
    if chat_id not in state.topic_numbers:
        state.topic_numbers[chat_id] = next_order_number()
    title = f"Заявка №{state.topic_numbers[chat_id]} | {name}"[:128]
    topic = request("createForumTopic", {"chat_id": settings.forum_chat_id, "name": title})
    thread_id = topic["message_thread_id"]
    state.forum_threads[chat_id] = thread_id
    state.thread_users[thread_id] = chat_id
    state.topic_titles[chat_id] = title
    save(state)
    return thread_id


def client_label(state: BotState, chat_id: int) -> str:
    profile = state.customer_profiles.get(chat_id, {})
    username = profile.get("username", "").strip().lstrip("@")
    if username:
        return f"@{escape(username)}"
    name = escape(" ".join(x for x in (profile.get("first_name", "Клиент"), profile.get("last_name", "")) if x) or "Клиент")
    return f'<a href="tg://user?id={chat_id}">{name}</a>'


def _link_message(state: BotState, forum_message_id: int, customer_chat_id: int, customer_message_id: int | None = None) -> None:
    state.message_links[forum_message_id] = {
        "customer_chat_id": customer_chat_id,
        "customer_message_id": customer_message_id,
    }
    save_message_links(state)
    from .checkout import save as save_checkout
    save_checkout(state)


def submit_order(state: BotState, chat_id: int, items: list[dict[str, str]]) -> int:
    order_id = next((key for key, order in state.payment_orders.items() if order['customer'] == chat_id and order['status'] == 'sending' and order['items'] == items), '')
    lines = ["📩 <b>Новая заявка</b>", "", f"Клиент: <b>{client_label(state, chat_id)}</b>", ""]
    totals: dict[str, Decimal] = {}
    for number, data in enumerate(items, 1):
        price = Decimal(data["price"])
        total = price * int(data["quantity"])
        totals[data["currency"]] = totals.get(data["currency"], Decimal("0")) + total
        displayed_total = round_cny_up(total) if data["currency"] == "CNY" else round_money_up(total)
        link = escape(data["link"], quote=True)
        lines.extend([
            f"<b>Товар {number}</b>",
            f"Платформа: <b>{escape(data['platform'])}</b>",
            f"Валюта: <b>{escape(data['currency'])}</b>",
            f"Доставка: <b>{escape(data['delivery'])}</b>",
            f"Ссылка: <a href=\"{link}\">{link}</a>",
            f"Количество: <b>{data['quantity']}</b>",
            f"Размер: <b>{escape(data['size'])}</b>",
            f"Стоимость: <b>{displayed_total} {escape(data['currency'])}</b>",
        ])
        if data["currency"] == "CNY":
            rubles = cny_to_byn(total)
            lines.append(f"Стоимость в белорусских рублях: <b>{rubles} BYN</b>")
        lines.append("")
    lines.append("<b>Общая стоимость заказа:</b>")
    for currency, total in totals.items():
        displayed_total = round_cny_up(total) if currency == "CNY" else round_money_up(total)
        lines.append(f"<b>{displayed_total} {escape(currency)}</b>")
        if currency == "CNY":
            rubles = cny_to_byn(total)
            lines.append(f"<b>{rubles} BYN</b>")
    if order_id:
        lines.extend([f"Номер заказа: {order_id}", f"Для отправки реквизитов: /реквизиты {order_id} текст_реквизитов"])
    text = "\n".join(lines).rstrip()
    thread_id = get_or_create_topic(state, chat_id, items[0])
    sent = state.order_submission_messages.setdefault(chat_id, {})
    if 0 not in sent:
        forum_text = send_message(settings.forum_chat_id, text, message_thread_id=thread_id)
        sent[0] = forum_text["message_id"]
    _link_message(state, sent[0], chat_id)

    for position, data in enumerate(items, 1):
        if not data.get("photo_message_id"):
            continue
        customer_photo_id = int(data["photo_message_id"])
        if position not in sent:
            forum_photo = request("copyMessage", {
                "chat_id": settings.forum_chat_id,
                "from_chat_id": chat_id,
                "message_id": customer_photo_id,
                "message_thread_id": thread_id,
            })
            sent[position] = forum_photo["message_id"]
        _link_message(state, sent[position], chat_id, customer_photo_id)

    state.order_submission_messages.pop(chat_id, None)
    return thread_id


def submit_question(state: BotState, chat_id: int, question: str) -> None:
    thread_id = get_or_create_topic(state, chat_id, {"platform": "Общение"})
    send_message(settings.forum_chat_id, f"❓ <b>Вопрос клиента</b>\n\n{escape(question)}", message_thread_id=thread_id)


def submit_photo_search(state: BotState, chat_id: int, message_id: int, description: str, price: str) -> None:
    thread_id = get_or_create_topic(state, chat_id, {"platform": "Поиск по фото"})
    copied = request("copyMessage", {
        "chat_id": settings.forum_chat_id,
        "from_chat_id": chat_id,
        "message_id": message_id,
        "message_thread_id": thread_id,
    })
    _link_message(state, copied["message_id"], chat_id, message_id)
    forum_text = send_message(
        settings.forum_chat_id,
        f"🔎 <b>Поиск товара по фото</b>\n👤 Клиент: {client_label(state, chat_id)}\n"
        f"📝 ТЗ: {escape(description)}\n💰 Желаемая стоимость: {escape(price)}",
        message_thread_id=thread_id,
    )
    _link_message(state, forum_text["message_id"], chat_id)


def relay_customer(message: dict[str, Any], thread_id: int, state: BotState) -> None:
    copied = request("copyMessage", {"chat_id": settings.forum_chat_id, "from_chat_id": message["chat"]["id"], "message_id": message["message_id"], "message_thread_id": thread_id})
    _link_message(state, copied["message_id"], int(message["chat"]["id"]), int(message["message_id"]))


def relay_manager(message: dict[str, Any], customer_chat_id: int, state: BotState) -> None:
    copied = request("copyMessage", {"chat_id": customer_chat_id, "from_chat_id": message["chat"]["id"], "message_id": message["message_id"]})
    _link_message(state, int(message["message_id"]), customer_chat_id, int(copied["message_id"]))


def delete_forum_message_and_copy(state: BotState, message: dict[str, Any]) -> None:
    target = message.get("reply_to_message") or {}
    target_id = target.get("message_id")
    if target_id is None:
        return
    link = state.message_links.pop(int(target_id), None)
    request("deleteMessage", {"chat_id": settings.forum_chat_id, "message_id": int(target_id)})
    if link and link.get("customer_message_id") is not None:
        try:
            request("deleteMessage", {"chat_id": link["customer_chat_id"], "message_id": link["customer_message_id"]})
        except (RuntimeError, ValueError):
            # The customer may have deleted their own message already.
            pass
    try:
        request("deleteMessage", {"chat_id": settings.forum_chat_id, "message_id": int(message["message_id"])})
    except (RuntimeError, ValueError):
        pass
    save_message_links(state)
