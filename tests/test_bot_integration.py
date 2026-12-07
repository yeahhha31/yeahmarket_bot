import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from bot import checkout, config, forum, handlers, persistence, telegram_api, tracking
from bot.constants import *
from bot.state import BotState, read_order_state


class BotIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = replace(config.settings, token='test-token', manager_username='manager', forum_chat_id='-1001', forum_threads=self.root/'threads.json', message_links=self.root/'links.json', order_counter=self.root/'counter.txt', support_sessions=self.root/'support.json', example_product_image=self.root/'example.png')
        for module in (handlers, forum, persistence, checkout, telegram_api, tracking):
            mock = patch.object(module, 'settings', self.settings)
            mock.start()
            self.addCleanup(mock.stop)
        self.calls = []
        self.serial = 100
        mock = patch('urllib.request.urlopen', side_effect=self.api)
        mock.start()
        self.addCleanup(mock.stop)
        self.state = BotState()

    def api(self, request, **kwargs):
        self.serial += 1
        if request.get_method() == 'HEAD':
            response = io.BytesIO(b'')
            response.status = 200
            return response
        method = request.full_url.rsplit('/', 1)[1]
        payload = json.loads(request.data)
        self.calls.append((method, payload))
        if method == 'createForumTopic':
            result = {'message_thread_id': self.serial}
        elif method in {'editForumTopic', 'deleteMessage'}:
            result = True
        else:
            result = {'message_id': self.serial}
        if method == 'sendMessage':
            self.assertLessEqual(len(payload['text']), 4096)
        return io.BytesIO(json.dumps({'ok': True, 'result': result}).encode())

    def send(self, text=None, **fields):
        message = {'chat': {'id': 1}, 'from': {'username': 'buyer', 'first_name': 'Покупатель'}, 'message_id': self.serial + 1, **fields}
        if text is not None:
            message['text'] = text
        handlers.handle_update({'message': message}, self.state)

    def reload(self):
        self.state = BotState()
        persistence.load(self.state)

    def item(self, platform='Poizon', delivery=True, quantity='2', price='100'):
        self.send(platform)
        if delivery:
            self.send(BUTTON_AUTO_DELIVERY)
        self.send(photo=[{'file_id': 'product'}])
        self.send('https://example.com/product')
        self.send(quantity)
        self.send('M')
        self.send(price)

    def test_order_cart_profile_requisites_receipt_and_support_share_one_topic(self):
        self.send(BUTTON_QUESTION)
        self.send('Здравствуйте')
        thread = self.state.forum_threads[1]
        self.send(BUTTON_END_SUPPORT)
        self.send(BUTTON_ORDER)
        self.item(quantity='1')
        self.send(checkout.PROFILE)
        self.send(checkout.CART)
        self.send(BUTTON_ADD_PRODUCT)
        self.item('Taobao', delivery=False, quantity='1', price='30')
        self.send(checkout.PROFILE)
        self.reload()
        self.assertEqual(len(self.state.order_carts[1]), 2)
        self.send(checkout.CART)
        self.assertIn('72 BYN', self.calls[-4][1]['text'])
        self.send(BUTTON_CHECKOUT_CART)
        self.assertIn('72 BYN', self.calls[-1][1]['text'])
        manager_summary = next(payload['text'] for method, payload in self.calls if method == 'sendMessage' and 'Новая заявка' in payload['text'])
        self.assertIn('<b>72 BYN</b>', manager_summary)
        order_id, order = next(iter(self.state.payment_orders.items()))
        self.assertEqual(order['status'], 'awaiting_details')
        self.assertEqual(len(order['items']), 2)
        payment_button = checkout.PAY_PREFIX + order_id
        after_order = [[payment_button], [checkout.HOME]]
        self.assertEqual(self.calls[-1][1]['reply_markup']['keyboard'], after_order)
        self.reload()
        self.send(payment_button)
        self.assertIn('72 BYN', self.calls[-1][1]['text'])
        self.assertIn('Менеджер ещё не отправил реквизиты', self.calls[-1][1]['text'])
        self.assertEqual(self.calls[-1][1]['reply_markup']['keyboard'], after_order)
        self.send(checkout.HOME)
        self.assertEqual(self.calls[-1][1]['reply_markup'], handlers.main_keyboard())
        self.assertNotIn([checkout.PAY_PREFIX + order_id], checkout.keyboard(self.state, 1)['keyboard'])
        handlers.handle_update({'message': {'chat': {'id': -1001}, 'from': {'username': 'manager'}, 'message_thread_id': thread, 'message_id': 500, 'text': f'/реквизиты {order_id} Банк 1234'}}, self.state)
        self.send(checkout.PAY_PREFIX + order_id)
        self.send(document={'file_id': 'receipt.pdf', 'mime_type': 'application/pdf'})
        self.reload()
        self.send(checkout.CONFIRM_PREFIX + order_id)
        self.send(checkout.CONFIRM_PREFIX + order_id)
        self.assertEqual(self.state.payment_orders[order_id]['status'], 'receipt_submitted')
        receipt_calls = [payload for method, payload in self.calls if method == 'sendDocument']
        self.assertEqual(len(receipt_calls), 1)
        self.assertEqual(receipt_calls[0]['message_thread_id'], thread)
        self.assertIn('72 BYN', receipt_calls[0]['caption'])
        button = receipt_calls[0]['reply_markup']['inline_keyboard'][0][0]
        self.assertEqual(button, {'text': '✅ Оплата подтверждена', 'callback_data': f'paid:{order_id}'})
        callback = {
            'id': 'approve',
            'from': {'username': 'manager'},
            'data': button['callback_data'],
            'message': {
                'chat': {'id': -1001},
                'message_thread_id': thread,
                'message_id': self.state.payment_orders[order_id]['receipt_message_id'],
            },
        }
        handlers.handle_update({'callback_query': {**callback, 'from': {'username': 'buyer'}}}, self.state)
        self.assertIn('только менеджер', self.calls[-1][1]['text'])
        for wrong_message in ({'message_id': 42}, {'message_thread_id': 42}, {'chat': {'id': 42}}):
            handlers.handle_update({'callback_query': {**callback, 'message': {**callback['message'], **wrong_message}}}, self.state)
            self.assertIn('недоступна', self.calls[-1][1]['text'])
        self.assertEqual(self.state.payment_orders[order_id]['status'], 'receipt_submitted')
        self.reload()
        handlers.handle_update({'callback_query': callback}, self.state)
        self.assertEqual(self.calls[-2], ('answerCallbackQuery', {
            'callback_query_id': 'approve', 'show_alert': False, 'text': 'Оплата подтверждена.',
        }))
        self.assertEqual(self.calls[-1][0], 'editMessageReplyMarkup')
        self.assertEqual(self.calls[-1][1]['reply_markup'], {'inline_keyboard': []})
        self.reload()
        handlers.handle_update({'callback_query': {**callback, 'id': 'repeat'}}, self.state)
        self.assertEqual(self.state.payment_orders[order_id]['status'], 'paid')
        notices = [payload for method, payload in self.calls if method == 'sendMessage' and payload['chat_id'] == 1 and 'Менеджер подтвердил оплату' in payload['text']]
        self.assertEqual(len(notices), 1)
        self.send(checkout.PROFILE)
        self.assertIn('оплата подтверждена', self.calls[-1][1]['text'])
        self.assertNotIn([checkout.PAY_PREFIX + order_id], self.calls[-1][1]['reply_markup']['keyboard'])
        self.send(BUTTON_FIND_BY_PHOTO)
        self.send(photo=[{'file_id': 'search'}])
        self.send('Нужны кроссовки')
        self.send(BUTTON_AGREE_PRICE)
        self.assertEqual(self.state.forum_threads[1], thread)
        self.assertEqual(sum(method == 'createForumTopic' for method, payload in self.calls), 1)
        for method, payload in self.calls:
            if str(payload.get('chat_id')) == '-1001' and method not in {'createForumTopic', 'editMessageReplyMarkup'}:
                self.assertEqual(payload.get('message_thread_id'), thread)

    def test_profile_during_quantity_resumes_after_restart_and_keeps_delivery(self):
        self.send(BUTTON_ORDER)
        self.send('Poizon')
        self.send(BUTTON_AIR_DELIVERY)
        self.send(photo=[{'file_id': 'product'}])
        self.send('https://example.com/product')
        original = self.state.states[1]
        self.send(checkout.PROFILE)
        self.reload()
        self.send(checkout.RESUME)
        self.assertEqual(self.state.states[1], original)
        self.send('2')
        self.assertEqual(read_order_state(self.state.states[1], 'order_size')['delivery'], BUTTON_AIR_DELIVERY)

    def test_non_finite_price_does_not_corrupt_order_or_calculator(self):
        self.send(BUTTON_ORDER)
        self.send('Poizon')
        self.send(BUTTON_AIR_DELIVERY)
        self.send(photo=[{'file_id': 'product'}])
        self.send('https://example.com/product')
        self.send('1')
        self.send('M')
        for invalid in ('Infinity', 'NaN', '-1', '0'):
            self.send(invalid)
            self.assertTrue(self.state.states[1].startswith('order_price:'))
        self.send('100')
        self.send(BUTTON_CALCULATOR)
        self.send('Poizon')
        self.send('Infinity')
        self.assertEqual(self.state.states[1], 'calculator_amount:CNY')

    def test_payment_cancel_and_menu_during_support_are_not_forwarded(self):
        self.send(BUTTON_QUESTION)
        self.send(BUTTON_ORDER)
        self.assertNotIn(1, self.state.support_sessions)
        self.assertEqual(self.state.states[1], 'platform')
        self.assertFalse(any(method == 'copyMessage' for method, payload in self.calls))
        order_id = checkout.register_order(self.state, 1, [dict(platform='Poizon',currency='CNY',price='100',quantity='1',size='M',link='https://e.test',delivery='Авто')])
        order = self.state.payment_orders[order_id]
        order.update(status='awaiting_receipt', deadline=checkout.time.time()+10800)
        self.send(checkout.PAY_PREFIX + order_id)
        self.send('/cancel')
        self.assertNotIn(1, self.state.states)

    def test_partial_order_retry_after_restart_does_not_duplicate_summary(self):
        self.send(BUTTON_ORDER)
        self.item()
        original_request = forum.request
        with patch.object(forum, 'request', side_effect=lambda method, payload: (_ for _ in ()).throw(TimeoutError('network')) if method == 'copyMessage' else original_request(method, payload)), patch.object(handlers.log, 'exception'):
            self.send(BUTTON_CONFIRM_ORDER)
        self.assertTrue(self.state.states[1].startswith('order_confirmation:'))
        self.reload()
        self.send(BUTTON_CONFIRM_ORDER)
        summaries = [payload for method, payload in self.calls if method == 'sendMessage' and 'Новая заявка' in payload['text']]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(len(self.state.payment_orders), 1)
        self.assertEqual(next(iter(self.state.payment_orders.values()))['status'], 'awaiting_details')

    def test_cart_checkout_preserves_another_unfinished_item(self):
        self.send(BUTTON_ORDER)
        self.item()
        self.send(BUTTON_ADD_PRODUCT)
        self.send('Taobao')
        self.send(photo=[{'file_id': 'next-product'}])
        self.send('https://example.com/next')
        draft = self.state.states[1]
        self.send(checkout.PROFILE)
        self.send(checkout.CART)
        self.send(BUTTON_CONFIRM_ORDER)
        self.assertEqual(self.state.order_drafts[1], draft)
        self.send(checkout.RESUME)
        self.send('3')
        self.assertEqual(read_order_state(self.state.states[1], 'order_size')['quantity'], '3')

    def test_tracking_numbers_are_saved_per_customer_across_restarts(self):
        self.send(BUTTON_TRACKING)
        self.send('RR123456789BY')
        self.reload()
        first_added = self.state.tracking_numbers[1]['RR123456789BY']
        self.send(BUTTON_TRACKING)
        self.send('RR123456789BY')
        self.send(BUTTON_TRACKING)
        self.send('001234567890')
        self.reload()
        self.assertEqual(self.state.tracking_numbers[1]['RR123456789BY'], first_added)
        self.assertIn('001234567890', self.state.tracking_numbers[1])
        self.assertEqual(len(self.state.tracking_numbers[1]), 2)

    def test_manager_tracking_button_updates_only_the_selected_order(self):
        self.send(BUTTON_ORDER)
        self.item()
        self.send(BUTTON_CONFIRM_ORDER)
        order_id, order = next(iter(self.state.payment_orders.items()))
        thread = self.state.forum_threads[1]
        other_order = checkout.register_order(self.state, 1, order['items'])
        self.state.payment_orders[other_order]['status'] = 'awaiting_details'
        summary = next(payload for method, payload in self.calls if method == 'sendMessage' and 'Новая заявка' in payload['text'])
        self.assertEqual(summary['reply_markup']['inline_keyboard'][0][0]['text'], '📦 Добавить трек-номер')
        callback = {
            'id': 'tracking',
            'data': summary['reply_markup']['inline_keyboard'][0][0]['callback_data'],
            'message': {'chat': {'id': -1001}, 'message_thread_id': thread},
            'from': {'username': 'manager'},
        }

        handlers.handle_update({'callback_query': {**callback, 'from': {'username': 'buyer'}}}, self.state)
        self.assertIn('только менеджер', self.calls[-1][1]['text'])
        handlers.handle_update({'callback_query': callback}, self.state)
        prompt_id = self.state.payment_orders[order_id]['tracking_prompt_id']
        self.assertTrue(self.calls[-2][1]['reply_markup']['force_reply'])
        self.reload()

        reply = {
            'chat': {'id': -1001}, 'message_thread_id': thread,
            'reply_to_message': {'message_id': prompt_id, 'from': {'is_bot': True},
                                 'text': f'Ответьте на это сообщение трек-номером для заказа {order_id}.'},
            'from': {'username': 'manager'}, 'message_id': 800,
        }
        handlers.handle_update({'message': {**reply, 'text': 'two values'}}, self.state)
        self.assertIn('без пробелов', self.calls[-1][1]['text'])
        handlers.handle_update({'message': {**reply, 'text': '001234567890'}}, self.state)
        self.reload()
        self.assertEqual(self.state.payment_orders[order_id]['tracking_number'], '001234567890')
        self.assertNotIn('tracking_number', self.state.payment_orders[other_order])
        self.send(checkout.PROFILE)
        profile = next(payload['text'] for method, payload in reversed(self.calls)
                       if method == 'sendMessage' and payload['chat_id'] == 1 and f'Заказ <b>{order_id}</b>' in payload['text'])
        self.assertIn('Трек-номер: <code>001234567890</code>', profile)
