from __future__ import annotations

from typing import Any

from .constants import *


def main_keyboard() -> dict[str, Any]:
    return {"keyboard": [[BUTTON_ORDER], ["👤 Мой профиль"], [BUTTON_CALCULATOR], [BUTTON_FIND_BY_PHOTO], [BUTTON_QUESTION], [BUTTON_OTHER_MENU]], "resize_keyboard": True, "is_persistent": True, "input_field_placeholder": "Выберите действие"}


def support_keyboard() -> dict[str, Any]:
    return {"keyboard": [[BUTTON_END_SUPPORT]], "resize_keyboard": True, "is_persistent": True, "input_field_placeholder": "Сообщение поддержке"}


def photo_search_price_keyboard() -> dict[str, Any]:
    return {"keyboard": [[BUTTON_AGREE_PRICE]], "resize_keyboard": True, "one_time_keyboard": True, "input_field_placeholder": "Желаемая стоимость"}


def other_keyboard() -> dict[str, Any]:
    return {"keyboard": [[BUTTON_FAQ], [BUTTON_TRACKING], [BUTTON_IOS], [BUTTON_ANDROID], [BUTTON_BACK]], "resize_keyboard": True, "is_persistent": True, "input_field_placeholder": "Выберите раздел"}


def platform_keyboard() -> dict[str, Any]:
    rows = [list(PLATFORM_BUTTONS[i:i + 2]) for i in range(0, len(PLATFORM_BUTTONS), 2)]
    return {"keyboard": [[BUTTON_FIND_BY_PHOTO]] + rows + [[BUTTON_BACK]], "resize_keyboard": True, "one_time_keyboard": True, "input_field_placeholder": "Выберите платформу"}


def currency_keyboard() -> dict[str, Any]:
    return {"keyboard": [[BUTTON_USD], [BUTTON_EUR], [BUTTON_BACK]], "resize_keyboard": True, "one_time_keyboard": True, "input_field_placeholder": "Выберите валюту"}


def delivery_keyboard() -> dict[str, Any]:
    return {"keyboard": [[BUTTON_AIR_DELIVERY], [BUTTON_AUTO_DELIVERY], [BUTTON_BACK]], "resize_keyboard": True, "one_time_keyboard": True, "input_field_placeholder": "Выберите способ доставки"}


def confirmation_keyboard() -> dict[str, Any]:
    return {"keyboard": [[BUTTON_EDIT_ORDER], [BUTTON_ADD_PRODUCT], [BUTTON_CONFIRM_ORDER]], "resize_keyboard": True, "one_time_keyboard": True, "input_field_placeholder": "Проверьте данные заказа"}


# Telegram sends reply keyboard taps as ordinary text.
KEYBOARD_BUTTONS = frozenset(
    button
    for keyboard in (
        main_keyboard(), other_keyboard(), support_keyboard(), photo_search_price_keyboard(),
        platform_keyboard(), currency_keyboard(), delivery_keyboard(), confirmation_keyboard(),
    )
    for row in keyboard["keyboard"]
    for button in row
) | {BUTTON_CHECKOUT_CART}
