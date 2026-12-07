from __future__ import annotations

import json
import time
import urllib.error
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any

from . import checkout
from .config import log, settings
from .constants import *
from .forum import sync_topic_title, client_label, delete_forum_message_and_copy, relay_customer, relay_manager, submit_order, submit_photo_search, submit_question
from .persistence import save_support_sessions
from .pricing import cny_to_byn, round_cny_up, round_money_up
from .keyboards import *
from .state import BotState, make_order_state, read_order_state
from .telegram_api import request, send_local_photo, send_message
from .validation import check_product_link


def welcome(chat_id: int) -> None:
    send_message(chat_id, WELCOME_TEXT, reply_markup=main_keyboard())


def order_summary_text(items: list[dict[str, str]]) -> str:
    lines = ["<b>Проверьте данные заявки:</b>", ""]
    for number, data in enumerate(items, 1):
        link = escape(data["link"], quote=True)
        lines.extend([
            f"<b>Товар {number}</b>",
            f"Ссылка: <a href=\"{link}\">{link}</a>",
            f"Количество: {data['quantity']}",
            f"Размер: {escape(data['size'])}",
            f"Стоимость в {escape(data['currency'])}: {round_cny_up(Decimal(data['price'])) if data['currency'] == 'CNY' else data['price']}",
        ])
        if data["currency"] == "CNY":
            rubles = cny_to_byn(Decimal(data["price"]) * Decimal(data["quantity"]))
            lines.append(f"Стоимость в белорусских рублях: {rubles} BYN")
        lines.append("")
    if items:
        lines.append(order_total_text(items))
    return "\n".join(lines).rstrip()


def order_total_text(items: list[dict[str, str]]) -> str:
    totals: dict[str, Decimal] = {}
    for data in items:
        currency = data["currency"]
        totals[currency] = totals.get(currency, Decimal("0")) + Decimal(data["price"]) * int(data["quantity"])

    lines = ["💳 <b>Общая стоимость заказа:</b>"]
    if len(totals) == 1:
        currency, total = next(iter(totals.items()))
        displayed_total = round_cny_up(total) if currency == "CNY" else round_money_up(total)
        lines.append(f"<b>{displayed_total} {escape(currency)}</b>")
        if currency == "CNY":
            rubles = cny_to_byn(total)
            lines.append(f"<b>{rubles} BYN</b>")
    else:
        lines.append("Товары в разных валютах:")
        for currency, total in totals.items():
            displayed_total = round_cny_up(total) if currency == "CNY" else round_money_up(total)
            lines.append(f"• <b>{displayed_total} {escape(currency)}</b>")
            if currency == "CNY":
                rubles = cny_to_byn(total)
                lines.append(f"  └ {rubles} BYN")
    return "\n".join(lines)


def product_photo_prompt(chat_id: int) -> None:
    waiting = request("sendMessage", {"chat_id": chat_id, "text": "⏳ Подождите, формируется сообщение..."})
    try:
        caption = "🖼 <b>Пожалуйста, вставьте фото товара, как показано на примере вне зависимости от платформы:</b>"
        if settings.example_product_image.exists():
            send_local_photo(chat_id, settings.example_product_image, caption, remove_keyboard=True)
        else:
            send_message(chat_id, caption, remove_keyboard=True)
    finally:
        try:
            request("deleteMessage", {"chat_id": chat_id, "message_id": waiting["message_id"]})
        except (urllib.error.URLError, RuntimeError, ValueError):
            log.warning("Could not delete waiting message")


def begin_currency(states: dict[int, str], chat_id: int, platform: str, delivery: str | None = None) -> None:
    if platform in FOREIGN_PLATFORMS:
        states[chat_id] = f"currency:{platform}"
        send_message(chat_id, f"Платформа <b>{platform}</b> выбрана. Укажите валюту товара:", reply_markup=currency_keyboard())
    elif delivery:
        states[chat_id] = f"order_photo:{platform}|CNY|{delivery}"
        product_photo_prompt(chat_id)
    else:
        states[chat_id] = f"delivery:{platform}|CNY"
        send_message(chat_id, f"Платформа <b>{platform}</b> выбрана. Цена указывается в юанях (CNY).\n\n{DELIVERY_PROMPT}", reply_markup=delivery_keyboard())


def repeat_step_prompt(chat_id: int, state: BotState) -> bool:
    current = state.states.get(chat_id, "")
    stage = current.split(":", 1)[0]
    if stage == "order_photo":
        product_photo_prompt(chat_id)
        return True
    if stage == "order_confirmation":
        data = read_order_state(current, stage)
        items = [*state.order_carts.get(chat_id, []), data]
        send_message(chat_id, order_summary_text(items), reply_markup=confirmation_keyboard())
        return True

    prompts = {
        "platform": ("Выберите платформу кнопкой ниже.", platform_keyboard()),
        "custom_platform": ("Напишите название площадки.", None),
        "delivery": (DELIVERY_PROMPT, delivery_keyboard()),
        "order_link": ("🔗 Пожалуйста, отправьте ссылку на товар. Пример: https://dw4.co/t/A/HnCbd4E8B", None),
        "order_quantity": ("Укажите количество товара целым положительным числом.", None),
        "order_size": ("Укажите размер товара или другой вариант.", None),
        "photo_search": ("🖼 Пришлите фото товара, который нужно найти.", None),
        "photo_search_description": ("📝 Кратко опишите, что нужно найти: модель, цвет, размер и другие важные детали.", None),
        "photo_search_price": ("💰 Напишите желаемую стоимость или нажмите «🤝 Согласовать стоимость».", photo_search_price_keyboard()),
        "calculator_platform": ("Выберите площадку кнопкой ниже.", platform_keyboard()),
        "calculator_custom_currency": ("Напишите валюту буквами, например USD или CNY.", None),
        "calculator_currency": ("Выберите валюту кнопкой ниже.", currency_keyboard()),
        "question": ("Напишите вопрос менеджеру текстом.", None),
        "tracking": ("Отправьте трек-номер посылки текстом.", None),
    }
    if stage == "order_price":
        data = read_order_state(current, stage)
        prompt = (f"Укажите положительную цену товара в валюте <b>{escape(data['currency'])}</b>.", None)
    elif stage == "calculator_amount":
        prompt = (f"Введите положительную сумму товара в валюте <b>{escape(current.split(':', 1)[1])}</b>.", None)
    elif stage == "currency":
        platform = current.split(":", 1)[1]
        prompt = ("Выберите валюту кнопкой ниже.", currency_keyboard()) if platform in FOREIGN_PLATFORMS else ("Напишите валюту буквами, например CNY, USD или EUR.", None)
    else:
        prompt = prompts.get(stage)
    if prompt is None:
        return False
    text, keyboard = prompt
    send_message(chat_id, text, reply_markup=keyboard, remove_keyboard=keyboard is None)
    return True


def handle_text(chat_id: int, text: str, state: BotState) -> None:
    text = text.strip()
    current = state.states.get(chat_id, "")
    if current == 'cart_review':
        if text in {BUTTON_CHECKOUT_CART, BUTTON_CONFIRM_ORDER} and state.order_carts.get(chat_id):
            items = state.order_carts[chat_id]
            state.states[chat_id] = make_order_state('order_confirmation', items[-1])
            state.order_carts[chat_id] = items[:-1]
            checkout.save(state)
            handle_text(chat_id, BUTTON_CONFIRM_ORDER, state)
            return
        if text == BUTTON_ADD_PRODUCT:
            state.states[chat_id] = 'platform'
            send_message(chat_id, 'Выберите платформу:', reply_markup=platform_keyboard())
            return
    if text.startswith("/start") or text == "/menu":
        state.states.pop(chat_id, None)
        state.delivery_preferences.pop(chat_id, None)
        state.order_submission_messages.pop(chat_id, None)
        checkout.save(state)
        welcome(chat_id)
        return
    if text == BUTTON_END_SUPPORT:
        if chat_id in state.support_sessions:
            state.support_sessions.remove(chat_id)
            save_support_sessions(state)
        state.states.pop(chat_id, None)
        send_message(chat_id, "Общение с поддержкой завершено.", reply_markup=main_keyboard())
        return
    if text in {"/cancel", "Отмена"}:
        state.states.pop(chat_id, None)
        state.order_submission_messages.pop(chat_id, None)
        send_message(chat_id, "Действие отменено. Выберите нужный раздел в меню.", reply_markup=main_keyboard())
        return
    if text == BUTTON_OTHER_MENU:
        state.states[chat_id] = "other_menu"
        send_message(chat_id, "Выберите нужный раздел:", reply_markup=other_keyboard())
        return
    if text == BUTTON_FIND_BY_PHOTO:
        state.states[chat_id] = "photo_search"
        send_message(chat_id, "🖼 Пришлите фото товара, который нужно найти.", reply_markup={"remove_keyboard": True})
        return
    if current == "photo_search_description":
        state.photo_search_requests.setdefault(chat_id, {})["description"] = text
        state.states[chat_id] = "photo_search_price"
        send_message(chat_id, "💰 Напишите желаемую стоимость или нажмите «🤝 Согласовать стоимость».", reply_markup=photo_search_price_keyboard())
        return
    if current == "photo_search_price":
        request_data = state.photo_search_requests.get(chat_id, {})
        price = "Согласовать стоимость" if text == BUTTON_AGREE_PRICE else text
        try:
            submit_photo_search(state, chat_id, int(request_data["photo_message_id"]), str(request_data["description"]), price)
            state.photo_search_requests.pop(chat_id, None)
            state.states.pop(chat_id, None)
            send_message(chat_id, "✅ Заявка на поиск товара отправлена менеджеру.", reply_markup=main_keyboard())
        except (urllib.error.URLError, RuntimeError, ValueError, KeyError):
            log.exception("Could not submit photo search")
            send_message(chat_id, "Не удалось отправить заявку. Попробуйте ещё раз.", reply_markup=photo_search_price_keyboard())
        return
    if current == "other_menu" and text == BUTTON_BACK:
        state.states.pop(chat_id, None)
        send_message(chat_id, "Выберите нужный раздел в меню.", reply_markup=main_keyboard())
        return

    if current.startswith("order_photo:") or current == "photo_search":
        repeat_step_prompt(chat_id, state)
        return
    if not text and repeat_step_prompt(chat_id, state):
        return

    if current == "question":
        try:
            submit_question(state, chat_id, text)
            state.states.pop(chat_id, None)
            send_message(chat_id, "✅ Вопрос отправлен менеджеру. Ответ придёт сюда.", reply_markup=main_keyboard())
        except (urllib.error.URLError, RuntimeError, ValueError):
            log.exception("Could not send question")
            send_message(chat_id, "Ошибка. Попробуйте позже.")
        return
    if current == "tracking":
        state.states.pop(chat_id, None)
        send_message(chat_id, f"Номер <b>{escape(text)}</b> записан. Проверить статус можно у перевозчика или менеджера.", reply_markup=main_keyboard())
        return
    if current == "calculator_platform":
        if text == BUTTON_BACK:
            state.states.pop(chat_id, None); send_message(chat_id, "Выберите нужный раздел.", reply_markup=main_keyboard()); return
        if text == BUTTON_CUSTOM_PLATFORM:
            state.states[chat_id] = "calculator_custom_currency"
            send_message(chat_id, "Напишите валюту для расчёта, например: <b>USD</b>, <b>EUR</b> или <b>CNY</b>."); return
        if text not in PLATFORM_BUTTONS:
            send_message(chat_id, "Выберите площадку кнопкой ниже.", reply_markup=platform_keyboard()); return
        if text in FOREIGN_PLATFORMS:
            state.states[chat_id] = f"calculator_currency:{text}"
            send_message(chat_id, f"Площадка <b>{text}</b> выбрана. Выберите валюту:", reply_markup=currency_keyboard()); return
        state.states[chat_id] = "calculator_amount:CNY"
        send_message(chat_id, "Цена на китайской площадке указывается в юанях (CNY). Введите сумму товара."); return
    if current.startswith("calculator_currency:"):
        if text == BUTTON_BACK:
            state.states[chat_id] = "calculator_platform"; send_message(chat_id, "Выберите площадку:", reply_markup=platform_keyboard()); return
        currency = "USD" if text == BUTTON_USD else "EUR" if text == BUTTON_EUR else ""
        if not currency:
            send_message(chat_id, "Выберите валюту кнопкой ниже.", reply_markup=currency_keyboard()); return
        state.states[chat_id] = f"calculator_amount:{currency}"
        send_message(chat_id, f"Введите сумму товара в валюте <b>{currency}</b>."); return
    if current == "calculator_custom_currency":
        currency = text.upper()
        if not currency.isalpha() or len(currency) > 10:
            send_message(chat_id, "Напишите валюту буквами, например: <b>USD</b> или <b>CNY</b>."); return
        state.states[chat_id] = f"calculator_amount:{currency}"; send_message(chat_id, f"Введите сумму товара в валюте <b>{currency}</b>."); return
    if current.startswith("calculator_amount:"):
        currency = current.split(":", 1)[1]
        try:
            amount = Decimal(text.replace(",", ".").replace("₽", ""))
            if not amount.is_finite() or amount <= 0: raise InvalidOperation
        except InvalidOperation:
            send_message(chat_id, f"Введите положительное число в валюте <b>{currency}</b>, например: <b>299</b>."); return
        state.states.pop(chat_id, None)
        if currency == "CNY":
            result = f"Ориентировочная стоимость: <b>{cny_to_byn(amount)} BYN</b>."
        else:
            result = f"Стоимость товара: <b>{round_money_up(amount)} {currency}</b>."
        send_message(chat_id, result, reply_markup=main_keyboard()); return

    if current == "platform":
        if text == BUTTON_BACK:
            state.states.pop(chat_id, None); send_message(chat_id, "Выберите нужный раздел.", reply_markup=main_keyboard()); return
        if text == BUTTON_CUSTOM_PLATFORM:
            state.states[chat_id] = "custom_platform"; send_message(chat_id, "Напишите название площадки."); return
        if text in PLATFORM_BUTTONS: begin_currency(state.states, chat_id, text, state.delivery_preferences.get(chat_id))
        else: send_message(chat_id, "Выберите платформу кнопкой ниже.", reply_markup=platform_keyboard())
        return
    if current == "custom_platform":
        state.states[chat_id] = f"currency:{text}"; send_message(chat_id, "Напишите валюту, в которой будет производиться выкуп товара, например: <b>USD</b>, <b>EUR</b> или <b>CNY</b>."); return
    if current.startswith("currency:"):
        platform = current.split(":", 1)[1]
        if text == BUTTON_BACK:
            state.states[chat_id] = "platform"; send_message(chat_id, "Выберите платформу:", reply_markup=platform_keyboard()); return
        if platform in FOREIGN_PLATFORMS:
            currency = "USD" if text == BUTTON_USD else "EUR" if text == BUTTON_EUR else ""
            if not currency: send_message(chat_id, "Выберите валюту кнопкой ниже.", reply_markup=currency_keyboard()); return
        else:
            currency = text.upper()
            if not currency.isalpha() or len(currency) > 10: send_message(chat_id, "Напишите валюту буквами, например: <b>CNY</b>."); return
        if platform in CHINESE_PLATFORMS:
            state.states[chat_id] = f"delivery:{platform}|{currency}"
            if chat_id in state.delivery_preferences:
                state.states[chat_id] = f"order_photo:{platform}|{currency}|{state.delivery_preferences[chat_id]}"
                product_photo_prompt(chat_id)
            else:
                send_message(chat_id, DELIVERY_PROMPT, reply_markup=delivery_keyboard())
        else:
            state.states[chat_id] = f"order_photo:{platform}|{currency}|Не указана"
            product_photo_prompt(chat_id)
        return
    if current.startswith("delivery:"):
        platform, currency = current.split(":", 1)[1].split("|", 1)
        if text == BUTTON_BACK:
            state.states[chat_id] = "platform"
            send_message(chat_id, "Выберите платформу:", reply_markup=platform_keyboard())
            return
        if text in {BUTTON_AIR_DELIVERY, BUTTON_AUTO_DELIVERY}:
            state.delivery_preferences[chat_id] = text
            state.states[chat_id] = f"order_photo:{platform}|{currency}|{text}"; product_photo_prompt(chat_id); return
        send_message(chat_id, DELIVERY_PROMPT, reply_markup=delivery_keyboard()); return
    if current.startswith("order_link:"):
        parts = current.split(":", 1)[1].split("|", 2)
        if len(parts) == 2: platform, delivery = parts; currency = "CNY"
        elif len(parts) == 3: platform, currency, delivery = parts
        else: state.states.pop(chat_id, None); send_message(chat_id, "Ошибка. Попробуйте начать оформление заново."); return
        send_message(chat_id, "⏳ Проверяю ссылку на товар...")
        valid, error = check_product_link(text)
        if not valid: send_message(chat_id, f"❌ {error}\n\nОтправьте рабочую ссылку ещё раз."); return
        data = {"platform": platform, "currency": currency, "delivery": delivery, "link": text}
        if chat_id in state.order_photo_messages: data["photo_message_id"] = str(state.order_photo_messages[chat_id])
        state.states[chat_id] = make_order_state("order_quantity", data); send_message(chat_id, "Ссылка получена. Укажите количество товара целым числом."); return
    if current.startswith("order_quantity:"):
        try: quantity = int(text); assert quantity > 0
        except (ValueError, AssertionError): send_message(chat_id, "Введите положительное количество целым числом."); return
        data = read_order_state(current, "order_quantity"); data["quantity"] = str(quantity); state.states[chat_id] = make_order_state("order_size", data); send_message(chat_id, "Укажите размер товара или другой вариант."); return
    if current.startswith("order_size:"):
        data = read_order_state(current, "order_size"); data["size"] = text; state.states[chat_id] = make_order_state("order_price", data); send_message(chat_id, f"Укажите цену товара в валюте <b>{data['currency']}</b>."); return
    if current.startswith("order_price:"):
        try: price = Decimal(text.replace(",", ".").replace("¥", "").replace("￥", "")); assert price.is_finite() and price > 0
        except (InvalidOperation, AssertionError): send_message(chat_id, "Введите положительную цену."); return
        data = read_order_state(current, "order_price"); data["price"] = str(price); state.states[chat_id] = make_order_state("order_confirmation", data)
        items = [*state.order_carts.get(chat_id, []), data]
        checkout.save(state)
        send_message(chat_id, order_summary_text(items), reply_markup=confirmation_keyboard()); return
    if current.startswith("order_confirmation:"):
        data = read_order_state(current, "order_confirmation")
        if text == BUTTON_EDIT_ORDER:
            state.delivery_preferences.pop(chat_id, None)
            state.order_carts.pop(chat_id, None)
            state.order_submission_messages.pop(chat_id, None)
            state.states[chat_id] = "platform"
            checkout.save(state)
            send_message(chat_id, "Начнём оформление заново. Выберите платформу:", reply_markup=platform_keyboard()); return
        if text == BUTTON_ADD_PRODUCT:
            state.order_submission_messages.pop(chat_id, None)
            state.order_carts.setdefault(chat_id, []).append(data)
            state.states[chat_id] = "platform"
            checkout.save(state)
            send_message(chat_id, "Добавим новый товар. Выберите платформу:", reply_markup=platform_keyboard())
            return
        if text == BUTTON_CONFIRM_ORDER:
            items = [*state.order_carts.get(chat_id, []), data]
            order_id = checkout.register_order(state, chat_id, items)
            try:
                submit_order(state, chat_id, items)
            except (OSError, RuntimeError, ValueError):
                log.exception("Could not submit order")
                send_message(chat_id, "Ошибка. Попробуйте позже.", reply_markup=confirmation_keyboard())
                return

            state.payment_orders[order_id]['status'] = 'awaiting_details'
            state.order_carts.pop(chat_id, None)
            state.states[chat_id] = make_order_state("order_confirmed", data)
            checkout.save(state)
            send_message(
                chat_id,
                f"✅ Заявка отправлена менеджеру.\n\n{order_total_text(items)}",
                reply_markup=checkout.order_payment_keyboard(order_id),
            )
            return
        send_message(chat_id, "Выберите «📝 Изменить» или «✅ Верно».", reply_markup=confirmation_keyboard()); return

    if text == BUTTON_ORDER:
        saved_delivery = next((item['delivery'] for item in state.order_carts.get(chat_id, []) if item.get('delivery') in {BUTTON_AIR_DELIVERY, BUTTON_AUTO_DELIVERY}), None)
        if saved_delivery:
            state.delivery_preferences[chat_id] = saved_delivery
        else:
            state.delivery_preferences.pop(chat_id, None)
        state.order_submission_messages.pop(chat_id, None)
        state.states[chat_id] = "platform"; send_message(chat_id, "Выберите платформу:", reply_markup=platform_keyboard())
    elif text == BUTTON_CALCULATOR: state.states[chat_id] = "calculator_platform"; send_message(chat_id, "Выберите площадку для расчёта:", reply_markup=platform_keyboard())
    elif text == BUTTON_QUESTION:
        try:
            submit_question(state, chat_id, "Клиент подключился к поддержке и ожидает ответа.")
            state.support_sessions.add(chat_id)
            save_support_sessions(state)
        except (OSError, RuntimeError, ValueError):
            state.support_sessions.discard(chat_id)
            log.exception("Could not start support")
            send_message(chat_id, "Не удалось подключиться к поддержке. Попробуйте ещё раз.", reply_markup=main_keyboard())
            return

        state.states[chat_id] = "support"
        send_message(chat_id, "Вы подключены к поддержке. Напишите сообщение; чтобы завершить общение, нажмите кнопку ниже.", reply_markup=support_keyboard())
    elif text == BUTTON_FAQ: send_message(chat_id, "<b>Частые вопросы</b>\n\n• Срок выкупа: обычно 1–2 рабочих дня.\n• Доставка: рассчитывается отдельно по весу и направлению.\n• Оплата: только внутри этого бота.\n• Для расчёта отправьте ссылку на товар менеджеру.")
    elif text == BUTTON_TRACKING: state.states[chat_id] = "tracking"; send_message(chat_id, "Отправьте трек-номер посылки.")
    elif text == BUTTON_BARAHOLKA: send_message(chat_id, f"Барахолка: <a href=\"{settings.baraholka_url}\">открыть раздел</a>" if settings.baraholka_url else "Раздел пока настраивается.")
    elif text == BUTTON_IOS: send_message(chat_id, IOS_INSTALL_TEXT)
    elif text == BUTTON_ANDROID: send_message(chat_id, ANDROID_INSTALL_TEXT)
    else: send_message(chat_id, "Выберите действие в меню.", reply_markup=main_keyboard())


def handle_photo(chat_id: int, message_id: int, state: BotState) -> None:
    current = state.states.get(chat_id, "")
    if current == "photo_search":
        state.photo_search_requests[chat_id] = {"photo_message_id": message_id}
        state.states[chat_id] = "photo_search_description"
        send_message(chat_id, "📝 Кратко опишите, что нужно найти: модель, цвет, размер и другие важные детали.")
        return
    if not current.startswith("order_photo:"):
        if not repeat_step_prompt(chat_id, state):
            send_message(chat_id, "Отправьте фото после выбора доставки.", reply_markup=main_keyboard())
        return
    state.order_photo_messages[chat_id] = message_id
    state.states[chat_id] = f"order_link:{current.split(':', 1)[1]}"
    send_message(chat_id, "🔗 <b>Пожалуйста, отправьте ссылку на товар в нужном формате. Пример: https://dw4.co/t/A/HnCbd4E8B</b>")


def handle_update(update: dict[str, Any], state: BotState) -> None:
    try:
        _handle_update(update, state)
    finally:
        checkout.save(state)


def _handle_update(update: dict[str, Any], state: BotState) -> None:
    if callback := update.get("callback_query"):
        checkout.handle_payment_callback(callback, state)
        return
    message = update.get("message")
    if not message or not message.get("chat"): return
    chat_id = message["chat"]["id"]; sender = message.get("from") or {}
    state.customer_profiles[chat_id] = {"username": sender.get("username", ""), "first_name": sender.get("first_name", "Клиент"), "last_name": sender.get("last_name", "")}
    if chat_id in state.forum_threads:
        try:
            sync_topic_title(state, chat_id)
        except (OSError, RuntimeError):
            log.exception("Could not update customer topic title")
    if str(chat_id) == settings.forum_chat_id:
        customer = state.thread_users.get(message.get("message_thread_id"))
        command = (message.get("text") or "").strip().lower().split("@", 1)[0]
        is_manager = sender.get("username", "").lower().lstrip("@") == settings.manager_username.lower()
        if customer is not None and command in {"/удалить", "/delete"} and is_manager and message.get("reply_to_message"):
            try:
                delete_forum_message_and_copy(state, message)
            except (urllib.error.URLError, RuntimeError, ValueError):
                log.exception("Could not delete synchronized message")
            return
        if customer is not None and not sender.get("is_bot"):
            if checkout.manager_payment_command(message, customer, state):
                return
            relay_manager(message, customer, state)
        return
    if not sender.get('is_bot'):
        text = (message.get('text') or '').strip()
        current = state.states.get(chat_id, '')
        navigation = {button for keyboard in (main_keyboard(), other_keyboard()) for row in keyboard['keyboard'] for button in row} - {BUTTON_BACK}
        if text in navigation or text in {checkout.PROFILE, checkout.CART, checkout.HOME}:
            if text == BUTTON_ORDER and chat_id in state.order_drafts:
                state.states[chat_id] = state.order_drafts.pop(chat_id)
                repeat_step_prompt(chat_id, state)
                return
            if text == BUTTON_ORDER and checkout.is_order_state(current):
                repeat_step_prompt(chat_id, state)
                return
            if text in {checkout.PROFILE, checkout.CART, checkout.HOME} and current.startswith('order_confirmation:'):
                state.order_carts.setdefault(chat_id, []).append(read_order_state(current, 'order_confirmation'))
                state.order_drafts.pop(chat_id, None)
                state.states[chat_id] = 'profile'
                checkout.save(state)
            else:
                checkout.pause_order(state, chat_id)
            if chat_id in state.support_sessions:
                state.support_sessions.discard(chat_id)
                save_support_sessions(state)
            if text in navigation and text != checkout.PROFILE:
                state.states.pop(chat_id, None)
        try:
            if checkout.handle_customer(message, state):
                return
        except (OSError, RuntimeError):
            log.exception("Could not complete profile or payment action")
            send_message(chat_id, "Не удалось выполнить действие. Повторите нажатие кнопки — данные сохранены.")
            return
    if chat_id in state.support_sessions and not sender.get("is_bot"):
        if message.get("text") == BUTTON_END_SUPPORT or (message.get("text") or "").startswith("/"):
            state.support_sessions.discard(chat_id)
            save_support_sessions(state)
            handle_text(chat_id, message["text"], state)
        else:
            thread_id = state.forum_threads.get(chat_id)
            if thread_id is not None:
                relay_customer(message, thread_id, state)
        return
    if chat_id in state.forum_threads and not sender.get("is_bot"):
        current = state.states.get(chat_id, "")
        text = (message.get("text") or "").strip()
        if (current in {"", "profile"} or current.startswith("order_confirmed:")) and text not in KEYBOARD_BUTTONS and not text.startswith("/"):
            relay_customer(message, state.forum_threads[chat_id], state)
            return
    if message.get("photo"): handle_photo(chat_id, message["message_id"], state)
    elif message.get("document") and ((message["document"].get("mime_type") or "").startswith("image/") or (message["document"].get("file_name") or "").lower().endswith((".jpg", ".jpeg", ".png", ".webp"))): handle_photo(chat_id, message["message_id"], state)
    elif message.get("text"): handle_text(chat_id, message["text"], state)
    else:
        repeat_step_prompt(chat_id, state)
