from __future__ import annotations

import re
from html import escape

from .checkout import is_payment_manager
from .config import settings
from .persistence import save
from .state import BotState
from .telegram_api import request, send_message

CALLBACK_PREFIX = "track:"
PROMPT_PREFIX = "Ответьте на это сообщение трек-номером для заказа "


def order_tracking_button(order_id: str) -> dict:
    return {"inline_keyboard": [[{"text": "📦 Добавить трек-номер", "callback_data": CALLBACK_PREFIX + order_id}]]}


def handle_callback(callback: dict, state: BotState) -> bool:
    data = callback.get("data") or ""
    if not data.startswith(CALLBACK_PREFIX):
        return False

    order_id = data.removeprefix(CALLBACK_PREFIX)
    order = state.payment_orders.get(order_id)
    message = callback.get("message") or {}
    thread_id = message.get("message_thread_id")
    customer = state.thread_users.get(thread_id)
    answer = {"callback_query_id": callback["id"], "show_alert": True}
    if not is_payment_manager(callback.get("from") or {}):
        answer["text"] = "Добавить трек-номер может только менеджер."
    elif (
        str((message.get("chat") or {}).get("id")) != settings.forum_chat_id
        or customer is None
        or state.forum_threads.get(customer) != thread_id
        or not order
        or order["customer"] != customer
        or order["status"] == "sending"
    ):
        answer["text"] = "Заказ в этой теме недоступен."
    else:
        sent = send_message(
            settings.forum_chat_id,
            f"{PROMPT_PREFIX}<b>{order_id}</b>.",
            message_thread_id=thread_id,
            reply_markup={"force_reply": True, "input_field_placeholder": "Введите трек-номер"},
        )
        order["tracking_prompt_id"] = sent["message_id"]
        save(state)
        answer.update(text="Ответьте на сообщение бота трек-номером.", show_alert=False)
    request("answerCallbackQuery", answer)
    return True


def handle_reply(message: dict, customer: int, state: BotState) -> bool:
    reply = message.get("reply_to_message") or {}
    if not reply.get("from", {}).get("is_bot") or not (reply.get("text") or "").startswith(PROMPT_PREFIX):
        return False
    if not is_payment_manager(message.get("from") or {}):
        return True

    thread_id = message["message_thread_id"]
    order_id = reply["text"].removeprefix(PROMPT_PREFIX).removesuffix(".")
    order = state.payment_orders.get(order_id)
    if not order or order["customer"] != customer or order.get("tracking_prompt_id") != reply["message_id"]:
        response = "Этот запрос уже закрыт. Нажмите «📦 Добавить трек-номер» под заявкой."
    else:
        tracking_number = (message.get("text") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./_-]{0,127}", tracking_number):
            response = "Ответьте на исходный запрос одним трек-номером без пробелов."
        else:
            order["tracking_number"] = tracking_number
            order.pop("tracking_prompt_id")
            save(state)
            response = f"✅ Трек-номер <code>{escape(tracking_number)}</code> сохранён для заказа <b>{order_id}</b>. Клиент видит его в профиле."
    send_message(settings.forum_chat_id, response, message_thread_id=thread_id)
    return True
