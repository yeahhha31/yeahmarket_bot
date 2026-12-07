import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from bot import checkout, handlers, persistence
from bot.config import settings
from bot.constants import BUTTON_ADD_PRODUCT, BUTTON_CHECKOUT_CART, BUTTON_CONFIRM_ORDER
from bot.state import BotState, make_order_state


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        title_patch = patch("bot.handlers.sync_topic_title")
        title_patch.start()
        self.addCleanup(title_patch.stop)
        self.state = BotState()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        test_settings = replace(settings, manager_username='manager', forum_threads=root/'threads.json',
                                message_links=root/'links.json', support_sessions=root/'support.json',
                                order_counter=root/'counter.txt')
        for module in (checkout, persistence):
            mock = patch.object(module, 'settings', test_settings)
            mock.start()
            self.addCleanup(mock.stop)
        self.sender = patch.object(checkout, 'send_message', return_value={'message_id': 9})
        self.send = self.sender.start()
        self.addCleanup(self.sender.stop)
        self.item = dict(platform='Poizon', currency='CNY', price='100', quantity='2', size='M', link='https://example.com', delivery='Авто')
        self.order_id = checkout.register_order(self.state, 1, [self.item])
        self.order = self.state.payment_orders[self.order_id]
        self.order['status'] = 'awaiting_details'
        self.state.forum_threads[1] = 70

    def customer(self, **fields):
        return {'chat': {'id': 1}, 'message_id': 7, **fields}

    def details(self, username='manager', order_id=None):
        return {'chat': {'id': int(settings.forum_chat_id)}, 'message_id': 8, 'message_thread_id': 70, 'from': {'username': username}, 'text': f'/реквизиты {order_id or self.order_id} Банк <123>'}

    def test_details_gate_and_photo_confirmation(self):
        self.assertNotIn([checkout.PAY_PREFIX + self.order_id], checkout.keyboard(self.state, 1)['keyboard'])
        with patch.object(checkout.time, 'time', return_value=100):
            checkout.manager_payment_command(self.details(), 1, self.state)
            self.assertEqual(self.order['deadline'], 10900)
            self.assertIn([checkout.PAY_PREFIX + self.order_id], checkout.keyboard(self.state, 1)['keyboard'])
            checkout.handle_customer(self.customer(text=checkout.PAY_PREFIX + self.order_id), self.state)
            self.assertIn('109 BYN', self.send.call_args.args[1])
            checkout.handle_customer(self.customer(photo=[{'file_id': 'receipt-photo'}]), self.state)
            with patch.object(checkout, 'request', return_value={'message_id': 25}) as request:
                checkout.handle_customer(self.customer(text=checkout.CONFIRM_PREFIX + self.order_id), self.state)
                checkout.handle_customer(self.customer(text=checkout.CONFIRM_PREFIX + self.order_id), self.state)
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0], 'sendPhoto')
            self.assertEqual(request.call_args.args[1]['message_thread_id'], 70)
            self.assertEqual(self.order['status'], 'receipt_submitted')

    def test_document_and_restart_preserve_payment(self):
        checkout.manager_payment_command(self.details(), 1, self.state)
        checkout.handle_customer(self.customer(text=checkout.PAY_PREFIX + self.order_id), self.state)
        checkout.handle_customer(self.customer(document={'file_id': 'receipt-pdf'}), self.state)
        restored = BotState()
        restored.forum_threads[1] = 70
        persistence.load(restored)
        with patch.object(checkout, 'request', return_value={'message_id': 25}) as request:
            checkout.handle_customer(self.customer(text=checkout.CONFIRM_PREFIX + self.order_id), restored)
        self.assertEqual(request.call_args.args[0], 'sendDocument')
        self.assertEqual(request.call_args.args[1]['document'], 'receipt-pdf')

    def test_expiry_blocks_stale_button_and_notifies_once(self):
        with patch.object(checkout.time, 'time', return_value=100):
            checkout.manager_payment_command(self.details(), 1, self.state)
        with patch.object(checkout.time, 'time', return_value=10900):
            checkout.notify_expired(self.state)
            self.send.reset_mock()
            checkout.notify_expired(self.state)
            self.send.assert_not_called()
            checkout.handle_customer(self.customer(text=checkout.PAY_PREFIX + self.order_id), self.state)
            self.assertEqual(self.order['status'], 'expired')
            self.assertNotIn([checkout.PAY_PREFIX + self.order_id], checkout.keyboard(self.state, 1)['keyboard'])

    def test_wrong_manager_customer_and_missing_receipt_are_rejected(self):
        checkout.manager_payment_command(self.details(username='stranger'), 1, self.state)
        self.assertEqual(self.order['status'], 'awaiting_details')
        checkout.manager_payment_command(self.details(), 2, self.state)
        self.assertEqual(self.order['status'], 'awaiting_details')
        checkout.manager_payment_command(self.details(), 1, self.state)
        with patch.object(checkout, 'request') as request:
            checkout.handle_customer(self.customer(text=checkout.CONFIRM_PREFIX + self.order_id), self.state)
            checkout.handle_customer({'chat': {'id': 2}, 'text': checkout.PAY_PREFIX + self.order_id}, self.state)
        request.assert_not_called()
        self.assertEqual(self.order['status'], 'awaiting_receipt')

    def test_receipt_delivery_failure_is_retryable(self):
        checkout.manager_payment_command(self.details(), 1, self.state)
        self.order['receipt'] = {'type': 'document', 'file_id': 'receipt'}
        with patch.object(checkout, 'request', side_effect=RuntimeError('offline')):
            with self.assertRaises(RuntimeError):
                checkout.handle_customer(self.customer(text=checkout.CONFIRM_PREFIX + self.order_id), self.state)
        self.assertEqual(self.order['status'], 'awaiting_receipt')
        with patch.object(checkout, 'request', return_value={'message_id': 25}):
            checkout.handle_customer(self.customer(text=checkout.CONFIRM_PREFIX + self.order_id), self.state)
        self.assertEqual(self.order['status'], 'receipt_submitted')

    def test_profile_saves_current_item_and_cart_can_be_ordered(self):
        self.state.states[1] = make_order_state('order_confirmation', self.item)
        handlers.handle_update({'message': self.customer(text=checkout.PROFILE)}, self.state)
        handlers.handle_update({'message': self.customer(text=checkout.PROFILE)}, self.state)
        self.assertEqual(self.state.order_carts[1], [self.item])
        restored = BotState()
        persistence.load(restored)
        self.assertEqual(restored.order_carts[1], [self.item])
        handlers.handle_update({'message': self.customer(text=checkout.CART)}, self.state)
        rows = self.send.call_args.kwargs['reply_markup']['keyboard']
        self.assertIn([BUTTON_CHECKOUT_CART], rows)
        self.assertNotIn([BUTTON_CONFIRM_ORDER], rows)
        with patch.object(handlers, 'submit_order'), patch.object(handlers, 'send_message'):
            handlers.handle_update({'message': self.customer(text=BUTTON_CHECKOUT_CART)}, self.state)
        self.assertNotIn(1, self.state.order_carts)
        self.assertTrue(self.state.states[1].startswith('order_confirmed:'))

    def test_added_product_does_not_restore_as_duplicate_draft(self):
        self.state.states[1] = make_order_state('order_confirmation', self.item)
        with patch.object(handlers, 'send_message'):
            handlers.handle_text(1, BUTTON_ADD_PRODUCT, self.state)
        restored = BotState()
        persistence.load(restored)
        handlers.handle_update({'message': self.customer(text=checkout.PROFILE)}, restored)
        self.assertEqual(restored.order_carts[1], [self.item])

    def test_successful_checkout_does_not_restore_confirmation(self):
        self.state.states[1] = make_order_state('order_confirmation', self.item)
        with patch.object(handlers, 'send_message'), patch.object(handlers, 'submit_order'):
            handlers.handle_text(1, BUTTON_CONFIRM_ORDER, self.state)
        restored = BotState()
        persistence.load(restored)
        self.assertTrue(restored.states[1].startswith('order_confirmed:'))
        self.assertNotIn(1, restored.order_carts)

    def test_expiry_delivery_failure_does_not_block_other_customers(self):
        self.order.update(status='awaiting_receipt', deadline=0)
        other = dict(self.order, customer=2)
        self.state.payment_orders['other'] = other
        with patch.object(checkout, 'send_message', side_effect=[RuntimeError('blocked'), {'message_id': 3}]) as send:
            checkout.notify_expired(self.state)
        self.assertEqual(send.call_count, 2)
        self.assertTrue(other['expiry_notified'])
        self.assertFalse(self.order.get('expiry_notified', False))

    def test_resending_requisites_clears_previous_receipt_progress(self):
        self.order.update(status='expired', receipt={'type': 'photo', 'file_id': 'old'}, receipt_forwarded=True)
        checkout.manager_payment_command(self.details(), 1, self.state)
        self.assertNotIn('receipt', self.order)
        self.assertNotIn('receipt_forwarded', self.order)
        self.assertEqual(self.order['status'], 'awaiting_receipt')

    def test_manager_approval_requires_receipt_and_matching_customer(self):
        message = self.details()
        message['text'] = f'/оплачено {self.order_id}'
        checkout.manager_payment_command(message, 1, self.state)
        self.assertEqual(self.order['status'], 'awaiting_details')
        self.assertIn('после отправки чека', self.send.call_args.args[1])
        self.order['status'] = 'receipt_submitted'

        self.send.reset_mock()
        checkout.manager_payment_command({**message, 'from': {'username': 'stranger'}}, 1, self.state)
        self.send.assert_not_called()
        checkout.manager_payment_command(message, 2, self.state)
        self.assertEqual(self.order['status'], 'receipt_submitted')
        self.assertIn('не найден', self.send.call_args.args[1])

    def test_manager_can_retry_failed_notification_after_approval(self):
        self.order['status'] = 'receipt_submitted'
        message = self.details()
        message['text'] = f'/оплачено {self.order_id}'
        with patch.object(checkout.log, 'exception'):
            self.send.side_effect = [OSError('offline'), {'message_id': 50}]
            checkout.manager_payment_command(message, 1, self.state)
        self.assertEqual(self.order['status'], 'paid')
        self.assertFalse(self.order.get('payment_confirmation_notified'))
        self.send.side_effect = None
        restored = BotState()
        persistence.load(restored)
        checkout.manager_payment_command(message, 1, restored)
        self.assertTrue(restored.payment_orders[self.order_id]['payment_confirmation_notified'])

    def test_existing_payment_instructions_keep_previously_quoted_amount(self):
        items = [dict(self.item, quantity='1', price='100'), dict(self.item, quantity='1', price='30')]
        self.order.update(items=items, status='awaiting_receipt', deadline=checkout.time.time() + 3600)
        self.assertEqual(checkout.amount_text(items), '72 BYN')
        checkout.manager_payment_command(self.details(), 1, self.state)
        self.assertEqual(self.order['payment_amount'], '71 BYN')
        self.assertIn('71 BYN', self.send.call_args_list[-2].args[1])

    def test_payable_total_adds_each_displayed_amount_in_its_currency(self):
        items = [
            dict(self.item, quantity='1', price='3.7', currency='USD'),
            dict(self.item, quantity='1', price='3.8', currency='USD'),
            dict(self.item, quantity='1', price='30'),
            dict(self.item, quantity='1', price='2', currency='BYN'),
        ]
        self.assertEqual(checkout.amount_text(items), '8 USD, 19 BYN')
