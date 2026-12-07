from __future__ import annotations

import json
import time
import uuid
from decimal import Decimal
from html import escape

from .config import DATA_DIR, log, settings
from .constants import BUTTON_ADD_PRODUCT, BUTTON_CHECKOUT_CART
from .keyboards import KEYBOARD_BUTTONS, main_keyboard
from .pricing import cny_to_byn, order_amounts, round_money_up
from .telegram_api import request, send_message

PROFILE = '👤 Мой профиль'
CART = '🛒 Корзина'
HOME = '🏠 Главное меню'
PAY_PREFIX = '💳 Оплатить заказ '
CONFIRM_PREFIX = '✅ Подтвердить оплату '
MANAGER_CONFIRM_PREFIX = 'paid:'
TIMEOUT = 3 * 60 * 60
RESUME = '▶️ Продолжить оформление'
ORDER_STAGES = {'platform', 'custom_platform', 'currency', 'delivery', 'order_photo', 'order_link', 'order_quantity', 'order_size', 'order_price', 'order_confirmation'}


def is_order_state(current):
    return current.split(':', 1)[0] in ORDER_STAGES


def pause_order(state, customer):
    current = state.states.get(customer, '')
    if is_order_state(current):
        state.order_drafts[customer] = current
        state.states[customer] = 'profile'
        save(state)


def save(state) -> None:
    path = DATA_DIR / 'checkout.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    data = {
        'last_update_id': state.last_update_id,
        'orders': state.payment_orders,
        'carts': state.order_carts,
        'drafts': {str(customer): current for customer, current in state.states.items() if is_order_state(current) or current.startswith('payment:')},
        'paused_drafts': state.order_drafts,
        'delivery': state.delivery_preferences,
        'photos': state.order_photo_messages,
        'submissions': state.order_submission_messages,
    }
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


def load(state) -> None:
    try:
        data = json.loads((DATA_DIR / 'checkout.json').read_text(encoding='utf-8'))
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
        if isinstance(current, str) and (is_order_state(current) or current.startswith('payment:')):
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


def amount_text(items) -> str:
    return ', '.join(f'{amount} {escape(currency)}' for currency, amount in order_amounts(items, payable_only=True).items())


def payment_amount_text(order) -> str:
    if 'payment_amount' in order:
        return order['payment_amount']
    if 'deadline' not in order:
        return amount_text(order['items'])

    # Older orders with issued payment instructions retain the amount already quoted.
    items = order['items']
    totals = {}
    for item in items:
        currency = item['currency']
        value = Decimal(item['price']) * int(item['quantity'])
        totals[currency] = totals.get(currency, Decimal('0')) + value
    payable = {}
    for currency, value in totals.items():
        target = 'BYN' if currency == 'CNY' else currency
        payable[target] = payable.get(target, Decimal('0')) + (cny_to_byn(value) if currency == 'CNY' else value)
    return ', '.join(f'{round_money_up(value)} {escape(currency)}' for currency, value in payable.items())


def register_order(state, customer, items) -> str:
    # Reuse an unfinished submission when the customer retries.
    for order_id, order in state.payment_orders.items():
        if order['customer'] == customer and order['status'] == 'sending' and order['items'] == items:
            return order_id
    order_id = uuid.uuid4().hex[:12]
    state.payment_orders[order_id] = {'customer': customer, 'items': items, 'status': 'sending', 'created_at': time.time()}
    save(state)
    return order_id


def order_payment_keyboard(order_id: str) -> dict:
    return {'keyboard': [[PAY_PREFIX + order_id], [HOME]], 'resize_keyboard': True, 'is_persistent': True}


def keyboard(state, customer):
    rows = [[CART]]
    if customer in state.order_drafts:
        rows.append([RESUME])
    for order_id, order in state.payment_orders.items():
        if order['customer'] == customer and order['status'] == 'awaiting_receipt' and order['deadline'] > time.time():
            rows.append([PAY_PREFIX + order_id])
    rows.append([HOME])
    return {'keyboard': rows, 'resize_keyboard': True, 'is_persistent': True}


def expire(state) -> None:
    changed = False
    for order in state.payment_orders.values():
        if order['status'] == 'awaiting_receipt' and order['deadline'] <= time.time():
            order['status'] = 'expired'
            changed = True
    if changed:
        save(state)


def notify_expired(state):
    expire(state)
    for order in state.payment_orders.values():
        if order['status'] == 'expired' and not order.get('expiry_notified'):
            try:
                send_message(order['customer'], 'Срок подтверждения оплаты истёк. Для новых реквизитов обратитесь к менеджеру.', reply_markup=keyboard(state, order['customer']))
            except (OSError, RuntimeError):
                log.warning('Could not send payment expiry notification to %s', order['customer'])
                continue
            order['expiry_notified'] = True
            save(state)


def show_profile(state, customer):
    expire(state)
    statuses = {'sending': 'отправляется', 'awaiting_details': 'ожидает реквизитов менеджера', 'awaiting_receipt': 'ожидает чек', 'receipt_submitted': 'чек отправлен менеджеру на проверку', 'paid': 'оплата подтверждена', 'expired': 'срок подтверждения оплаты истёк'}
    lines = ['👤 <b>Мой профиль</b>']
    for order_id, order in state.payment_orders.items():
        if order['customer'] == customer:
            amount_label = 'Сумма заказа' if order['status'] == 'paid' else 'К оплате'
            lines.append(f"Заказ <b>{order_id}</b> — {statuses[order['status']]}\n{amount_label}: <b>{payment_amount_text(order)}</b>")
    if len(lines) == 1:
        lines.append('У вас пока нет оформленных заказов.')
    # Separate messages keep the profile within Telegram message length limits.
    for line in lines:
        send_message(customer, line, reply_markup=keyboard(state, customer))


def confirm_payment(state, customer, order_id, thread_id) -> None:
    order = state.payment_orders.get(order_id)
    if not order or order['customer'] != customer:
        response = 'Заказ в этой теме не найден. Используйте /оплачено номер_заказа.'
    elif order['status'] not in {'receipt_submitted', 'paid'}:
        response = 'Подтверждение оплаты доступно после отправки чека клиентом.'
    elif order.get('payment_confirmation_notified'):
        response = f'Оплата заказа <b>{order_id}</b> уже подтверждена.'
    else:
        if order['status'] == 'receipt_submitted':
            order['status'] = 'paid'
            try:
                save(state)
            except OSError:
                order['status'] = 'receipt_submitted'
                raise
        try:
            send_message(customer, f'✅ Менеджер подтвердил оплату заказа <b>{order_id}</b>.')
        except (OSError, RuntimeError):
            log.exception('Could not notify customer about confirmed payment')
            response = f'Оплата заказа <b>{order_id}</b> подтверждена. Для повторной отправки уведомления снова нажмите кнопку или используйте команду /оплачено.'
        else:
            order['payment_confirmation_notified'] = True
            save(state)
            response = f'✅ Оплата заказа <b>{order_id}</b> подтверждена. Клиент уведомлён.'
    send_message(settings.forum_chat_id, response, message_thread_id=thread_id)


def is_payment_manager(sender) -> bool:
    username = (sender.get('username') or '').lower().lstrip('@')
    return bool(settings.manager_username and username == settings.manager_username.lower())


def handle_payment_callback(callback, state) -> None:
    data = callback.get('data') or ''
    if not data.startswith(MANAGER_CONFIRM_PREFIX):
        return

    answer = {'callback_query_id': callback['id'], 'show_alert': True}
    if not is_payment_manager(callback.get('from') or {}):
        answer['text'] = 'Подтверждать оплату может только менеджер.'
        request('answerCallbackQuery', answer)
        return

    order_id = data[len(MANAGER_CONFIRM_PREFIX):]
    order = state.payment_orders.get(order_id)
    message = callback.get('message') or {}
    thread_id = message.get('message_thread_id')
    customer = state.thread_users.get(thread_id)
    if (
        str((message.get('chat') or {}).get('id')) != settings.forum_chat_id
        or customer is None
        or state.forum_threads.get(customer) != thread_id
        or not order
        or order['customer'] != customer
        or not order.get('receipt_message_id')
        or order['receipt_message_id'] != message.get('message_id')
        or order['status'] not in {'receipt_submitted', 'paid'}
    ):
        answer['text'] = 'Кнопка для этого чека недоступна.'
        request('answerCallbackQuery', answer)
        return

    try:
        if not order.get('payment_confirmation_notified'):
            confirm_payment(state, customer, order_id, thread_id)
    except (OSError, RuntimeError):
        log.exception('Could not complete payment confirmation')
    if order.get('payment_confirmation_notified'):
        request('answerCallbackQuery', {**answer, 'show_alert': False, 'text': 'Оплата подтверждена.'})
        try:
            request('editMessageReplyMarkup', {
                'chat_id': settings.forum_chat_id,
                'message_id': message['message_id'],
                'reply_markup': {'inline_keyboard': []},
            })
        except (OSError, RuntimeError) as exc:
            if 'message is not modified' not in str(exc).lower():
                log.warning('Could not remove confirmation button from receipt %s', message['message_id'])
    else:
        answer['text'] = 'Не удалось завершить действие. Попробуйте ещё раз.'
        request('answerCallbackQuery', answer)


def manager_payment_command(message, customer, state) -> bool:
    text = (message.get('text') or '').strip()
    parts = text.split(maxsplit=1)
    if not parts:
        return False
    command = parts[0].split('@', 1)[0].lower()
    if command not in {'/реквизиты', '/requisites', '/оплачено'}:
        return False
    if not is_payment_manager(message.get('from') or {}):
        return True
    arguments = parts[1] if len(parts) == 2 else ''
    thread_id = message['message_thread_id']
    if command == '/оплачено':
        confirm_payment(state, customer, arguments, thread_id)
        return True

    order_id, _, details = arguments.partition(' ')
    order = state.payment_orders.get(order_id)
    if not order or order['customer'] != customer or order['status'] not in {'awaiting_details', 'awaiting_receipt', 'expired'} or not details.strip():
        send_message(settings.forum_chat_id, 'Отправьте /реквизиты номер_заказа текст_реквизитов для ожидающего оплату заказа.', message_thread_id=thread_id)
        return True
    payment_amount = payment_amount_text(order)
    send_message(customer, f"💳 Заказ <b>{order_id}</b>\nК оплате: <b>{payment_amount}</b>\n\nРеквизиты менеджера:\n{escape(details)}\n\nОтправьте чек и подтвердите оплату в течение 3 часов.")
    order['payment_amount'] = payment_amount
    order['status'] = 'awaiting_receipt'
    order['deadline'] = time.time() + TIMEOUT
    order.pop('receipt', None)
    order.pop('expiry_notified', None)
    order.pop('receipt_forwarded', None)
    order.pop('receipt_message_id', None)
    save(state)
    send_message(customer, 'Нажмите кнопку оплаты нужного заказа.', reply_markup=keyboard(state, customer))
    return True


def handle_customer(message, state) -> bool:
    customer = message['chat']['id']
    text = (message.get('text') or '').strip()
    expire(state)
    if text == RESUME:
        draft = state.order_drafts.pop(customer, None)
        if draft:
            state.states[customer] = draft
            save(state)
            from .handlers import repeat_step_prompt
            repeat_step_prompt(customer, state)
        else:
            show_profile(state, customer)
        return True
    if text == PROFILE:
        state.states[customer] = 'profile'
        show_profile(state, customer)
        return True
    if text == HOME:
        state.states.pop(customer, None)
        send_message(customer, 'Главное меню', reply_markup=main_keyboard())
        return True
    if text == CART:
        state.states[customer] = 'profile'
        items = state.order_carts.get(customer, [])
        send_message(customer, f"🛒 В корзине товаров: {len(items)}" + (f'\nСумма: {amount_text(items)}' if items else ''), reply_markup=keyboard(state, customer))
        if items:
            for index, item in enumerate(items, 1):
                send_message(customer, f"{index}. {escape(item['platform'])} · {escape(item['size'])} · {item['quantity']} шт.\n{escape(item['link'])}")
            rows = [[BUTTON_CHECKOUT_CART], [BUTTON_ADD_PRODUCT]]
            if customer in state.order_drafts:
                rows.append([RESUME])
            rows.append([PROFILE])
            send_message(customer, 'Оформить корзину или добавить товар?', reply_markup={'keyboard': rows, 'resize_keyboard': True})
            state.states[customer] = 'cart_review'
        return True
    if text.startswith(PAY_PREFIX):
        order_id = text[len(PAY_PREFIX):]
        order = state.payment_orders.get(order_id)
        if order and order['customer'] == customer and order['status'] == 'awaiting_details':
            send_message(
                customer,
                f"К оплате за заказ <b>{order_id}</b>: <b>{payment_amount_text(order)}</b>.\n"
                "Менеджер ещё не отправил реквизиты. Когда они поступят, вы сможете прикрепить чек.",
                reply_markup=order_payment_keyboard(order_id),
            )
            return True
        if not order or order['customer'] != customer or order['status'] != 'awaiting_receipt':
            send_message(customer, 'Оплата этого заказа сейчас недоступна.', reply_markup=keyboard(state, customer))
            return True
        state.states[customer] = 'payment:' + order_id
        send_message(customer, f"К оплате за заказ <b>{order_id}</b>: <b>{payment_amount_text(order)}</b>.\nПришлите фото или файл с чеком.", reply_markup={'keyboard': ([[CONFIRM_PREFIX + order_id]] if order.get('receipt') else []) + [[PROFILE]], 'resize_keyboard': True})
        return True
    if text.startswith(CONFIRM_PREFIX):
        order_id = text[len(CONFIRM_PREFIX):]
        order = state.payment_orders.get(order_id)
        if not order or order['customer'] != customer or order['status'] != 'awaiting_receipt' or not order.get('receipt'):
            send_message(customer, 'Для подтверждения нужен чек и действующий срок оплаты.', reply_markup=keyboard(state, customer))
            return True
        thread_id = state.forum_threads[customer]
        receipt = order['receipt']
        if not order.get('receipt_forwarded'):
            method = 'sendPhoto' if receipt['type'] == 'photo' else 'sendDocument'
            sent_receipt = request(method, {
                'chat_id': settings.forum_chat_id,
                'message_thread_id': thread_id,
                receipt['type']: receipt['file_id'],
                'caption': (
                    f"Чек по заказу {order_id}. К оплате: {payment_amount_text(order)}.\n"
                    "Проверьте чек перед подтверждением оплаты."
                ),
                'reply_markup': {'inline_keyboard': [[{
                    'text': '✅ Оплата подтверждена',
                    'callback_data': MANAGER_CONFIRM_PREFIX + order_id,
                }]]},
            })
            order['receipt_message_id'] = sent_receipt['message_id']
            order['receipt_forwarded'] = True
            save(state)
        order['status'] = 'receipt_submitted'
        save(state)
        state.states[customer] = 'profile'
        send_message(customer, '✅ Чек отправлен менеджеру на проверку.', reply_markup=keyboard(state, customer))
        return True
    current = state.states.get(customer, '')
    if current.startswith('payment:') and (text in KEYBOARD_BUTTONS or text.startswith('/')):
        state.states[customer] = 'profile'
        return False
    if current.startswith('payment:'):
        order_id = current.split(':', 1)[1]
        order = state.payment_orders.get(order_id)
        if not order or order['status'] != 'awaiting_receipt':
            state.states[customer] = 'profile'
            send_message(customer, 'Срок подтверждения оплаты истёк. Обратитесь к менеджеру.', reply_markup=keyboard(state, customer))
            return True
        if message.get('photo'):
            receipt = {'type': 'photo', 'file_id': message['photo'][-1]['file_id']}
        elif message.get('document'):
            receipt = {'type': 'document', 'file_id': message['document']['file_id']}
        else:
            send_message(customer, 'Пришлите фото или файл с чеком, затем подтвердите оплату.')
            return True
        order['receipt'] = receipt
        save(state)
        send_message(customer, 'Чек прикреплён. Нажмите «Подтвердить оплату».', reply_markup={'keyboard': [[CONFIRM_PREFIX + order_id], [PROFILE]], 'resize_keyboard': True})
        return True
    return False
