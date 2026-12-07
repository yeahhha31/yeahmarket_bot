from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import call, patch

from bot import handlers
from bot.config import settings
from bot.constants import *
from bot.state import BotState, make_order_state, read_order_state


class HandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = BotState()
        self.messages: list[tuple[tuple, dict]] = []
        self.send_patch = patch("bot.handlers.send_message", side_effect=lambda *args, **kwargs: self.messages.append((args, kwargs)) or {"message_id": 1})
        self.send_patch.start()
        checkout_send = patch("bot.checkout.send_message", side_effect=lambda *args, **kwargs: self.messages.append((args, kwargs)) or {"message_id": 1})
        checkout_send.start()
        self.addCleanup(checkout_send.stop)
        checkout_save = patch("bot.checkout.save")
        checkout_save.start()
        self.addCleanup(checkout_save.stop)
        self.addCleanup(self.send_patch.stop)
        title_patch = patch("bot.handlers.sync_topic_title")
        title_patch.start()
        self.addCleanup(title_patch.stop)
        self.request_patch = patch("bot.handlers.request", return_value={"message_id": 99})
        self.request = self.request_patch.start()
        self.addCleanup(self.request_patch.stop)

    def last_text(self) -> str:
        return self.messages[-1][0][1]

    def test_start_and_cancel_reset_expected_order_state(self) -> None:
        self.state.states[1] = "platform"
        self.state.delivery_preferences[1] = BUTTON_AIR_DELIVERY
        self.state.order_carts[1] = [{"price": "1"}]
        handlers.handle_text(1, "/start ignored", self.state)
        self.assertNotIn(1, self.state.states)
        self.assertNotIn(1, self.state.delivery_preferences)
        self.assertEqual(self.state.order_carts[1], [{"price": "1"}])
        self.assertIn("Добро пожаловать", self.last_text())
        self.request.assert_not_called()

        self.state.states[1] = "question"
        handlers.handle_text(1, "/cancel", self.state)
        self.assertNotIn(1, self.state.states)
        self.assertIn("отменено", self.last_text())

    def test_main_navigation_and_other_menu_back(self) -> None:
        handlers.handle_text(1, BUTTON_OTHER_MENU, self.state)
        self.assertEqual(self.state.states[1], "other_menu")
        handlers.handle_text(1, BUTTON_BACK, self.state)
        self.assertNotIn(1, self.state.states)
        self.assertIn("меню", self.last_text())

    def test_question_and_tracking_submit_or_escape_text(self) -> None:
        self.state.states[1] = "question"
        with patch("bot.handlers.submit_question") as submit:
            handlers.handle_text(1, "When <delivery>?", self.state)
        submit.assert_called_once_with(self.state, 1, "When <delivery>?")
        self.assertNotIn(1, self.state.states)

        self.state.states[1] = "tracking"
        handlers.handle_text(1, "<TRACK>", self.state)
        self.assertIn("&lt;TRACK&gt;", self.last_text())

    def test_calculator_chinese_foreign_and_custom_currency_flows(self) -> None:
        handlers.handle_text(1, BUTTON_CALCULATOR, self.state)
        handlers.handle_text(1, "Poizon", self.state)
        self.assertEqual(self.state.states[1], "calculator_amount:CNY")
        handlers.handle_text(1, "100", self.state)
        self.assertNotIn(1, self.state.states)
        self.assertIn("55 BYN", self.last_text())

        handlers.handle_text(1, BUTTON_CALCULATOR, self.state)
        handlers.handle_text(1, "eBAY", self.state)
        handlers.handle_text(1, BUTTON_USD, self.state)
        handlers.handle_text(1, "19.9", self.state)
        self.assertIn("20 USD", self.last_text())

        self.state.states[1] = "calculator_custom_currency"
        handlers.handle_text(1, "btc", self.state)
        self.assertEqual(self.state.states[1], "calculator_amount:BTC")

    def test_calculator_rejects_invalid_platform_currency_and_amount(self) -> None:
        self.state.states[1] = "calculator_platform"
        handlers.handle_text(1, "unknown", self.state)
        self.assertEqual(self.state.states[1], "calculator_platform")
        self.assertIn("кнопкой", self.last_text())
        self.state.states[1] = "calculator_custom_currency"
        handlers.handle_text(1, "1$", self.state)
        self.assertIn("буквами", self.last_text())
        self.state.states[1] = "calculator_amount:CNY"
        handlers.handle_text(1, "0", self.state)
        self.assertEqual(self.state.states[1], "calculator_amount:CNY")
        self.assertIn("положительное", self.last_text())

    def test_begin_currency_selects_foreign_currency_or_chinese_delivery(self) -> None:
        handlers.begin_currency(self.state.states, 1, "Amazon")
        self.assertEqual(self.state.states[1], "currency:Amazon")
        handlers.begin_currency(self.state.states, 1, "Taobao")
        self.assertEqual(self.state.states[1], "delivery:Taobao|CNY")

    def test_full_chinese_order_flow_from_menu_to_confirmation(self) -> None:
        with patch("bot.handlers.product_photo_prompt") as photo_prompt, patch("bot.handlers.check_product_link", return_value=(True, "")):
            handlers.handle_text(1, BUTTON_ORDER, self.state)
            handlers.handle_text(1, "Poizon", self.state)
            handlers.handle_text(1, BUTTON_AIR_DELIVERY, self.state)
            photo_prompt.assert_called_once_with(1)
            handlers.handle_photo(1, 22, self.state)
            handlers.handle_text(1, "https://example.test/item", self.state)
            handlers.handle_text(1, "2", self.state)
            handlers.handle_text(1, "42", self.state)
            handlers.handle_text(1, "12.50", self.state)

        data = read_order_state(self.state.states[1], "order_confirmation")
        self.assertEqual(data, {"platform": "Poizon", "currency": "CNY", "delivery": BUTTON_AIR_DELIVERY, "link": "https://example.test/item", "photo_message_id": "22", "quantity": "2", "size": "42", "price": "12.50"})
        self.assertIn("14 BYN", self.last_text())

    def test_delivery_prompt_has_prices_and_time_estimates(self) -> None:
        handlers.handle_text(1, BUTTON_ORDER, self.state)
        handlers.handle_text(1, "Poizon", self.state)
        for delivery in ("Авто — $8/кг, примерно 20 дней", "Авиа — $35/кг, примерно неделя"):
            self.assertIn(delivery, self.last_text())
        self.assertIn([BUTTON_AUTO_DELIVERY], self.messages[-1][1]["reply_markup"]["keyboard"])

        handlers.handle_text(1, BUTTON_BACK, self.state)
        self.assertEqual(self.state.states[1], "platform")
        handlers.handle_text(1, "Taobao", self.state)
        self.assertIn("$8/кг", self.last_text())

    def test_foreign_order_skips_delivery(self) -> None:
        with patch("bot.handlers.product_photo_prompt") as photo_prompt:
            handlers.handle_text(1, BUTTON_ORDER, self.state)
            handlers.handle_text(1, "Amazon", self.state)
            handlers.handle_text(1, BUTTON_EUR, self.state)

        self.assertEqual(self.state.states[1], "order_photo:Amazon|EUR|Не указана")
        photo_prompt.assert_called_once_with(1)

    def test_invalid_link_quantity_and_price_keep_current_stage(self) -> None:
        self.state.states[1] = "order_link:Poizon|CNY|Air"
        with patch("bot.handlers.check_product_link", return_value=(False, "bad link")):
            handlers.handle_text(1, "https://bad.test", self.state)
        self.assertEqual(self.state.states[1], "order_link:Poizon|CNY|Air")
        self.assertIn("bad link", self.last_text())

        self.state.states[1] = 'order_quantity:{"currency": "CNY"}'
        handlers.handle_text(1, "0", self.state)
        self.assertIn("положительное", self.last_text())
        self.state.states[1] = 'order_price:{"currency": "CNY"}'
        handlers.handle_text(1, "-1", self.state)
        self.assertIn("положительную", self.last_text())

    def test_add_edit_and_confirm_order_actions(self) -> None:
        self.state.states[1] = 'order_confirmation:{"platform":"Poizon","currency":"CNY","delivery":"Air","link":"https://e.test","quantity":"1","size":"M","price":"10"}'
        handlers.handle_text(1, BUTTON_ADD_PRODUCT, self.state)
        self.assertEqual(len(self.state.order_carts[1]), 1)
        self.assertEqual(self.state.states[1], "platform")

        self.state.states[1] = 'order_confirmation:{"platform":"Poizon","currency":"CNY","delivery":"Air","link":"https://e.test","quantity":"1","size":"M","price":"10"}'
        handlers.handle_text(1, BUTTON_EDIT_ORDER, self.state)
        self.assertEqual(self.state.states[1], "platform")
        self.assertNotIn(1, self.state.order_carts)

        self.state.states[1] = 'order_confirmation:{"platform":"Poizon","currency":"CNY","delivery":"Air","link":"https://e.test","quantity":"1","size":"M","price":"10"}'
        with patch("bot.handlers.submit_order") as submit:
            handlers.handle_text(1, BUTTON_CONFIRM_ORDER, self.state)
        submit.assert_called_once()
        self.assertTrue(self.state.states[1].startswith("order_confirmed:"))
        self.assertIn("Общая стоимость", self.last_text())
        order_id = next(iter(self.state.payment_orders))
        self.assertEqual(self.messages[-1][1]["reply_markup"]["keyboard"], [
            [handlers.checkout.PAY_PREFIX + order_id], [handlers.checkout.HOME],
        ])

    def test_order_retry_preserves_cart_until_submission_succeeds(self) -> None:
        first = {"currency": "USD", "price": "10", "quantity": "1"}
        last = {"currency": "USD", "price": "20", "quantity": "2"}
        confirmation = make_order_state("order_confirmation", last)
        self.state.states[1] = confirmation
        self.state.order_carts[1] = [first]
        with patch("bot.handlers.submit_order", side_effect=[RuntimeError("Telegram unavailable"), 70]) as submit, patch("bot.handlers.log.exception"):
            handlers.handle_text(1, BUTTON_CONFIRM_ORDER, self.state)
            self.assertEqual(self.state.order_carts[1], [first])
            self.assertEqual(self.state.states[1], confirmation)
            handlers.handle_text(1, BUTTON_CONFIRM_ORDER, self.state)
        self.assertEqual(submit.call_args_list, [call(self.state, 1, [first, last])] * 2)
        self.assertNotIn(1, self.state.order_carts)
        self.assertIn("50 USD", self.last_text())

    def test_successful_order_stays_confirmed_if_customer_reply_fails(self) -> None:
        item = {"currency": "USD", "price": "10", "quantity": "1"}
        self.state.states[1] = make_order_state("order_confirmation", item)
        with patch("bot.handlers.submit_order") as submit, patch("bot.handlers.send_message", side_effect=RuntimeError("Telegram unavailable")) as send:
            with self.assertRaises(RuntimeError):
                handlers.handle_text(1, BUTTON_CONFIRM_ORDER, self.state)
        submit.assert_called_once()
        send.assert_called_once()
        self.assertTrue(self.state.states[1].startswith("order_confirmed:"))

    def test_menu_buttons_after_order_are_handled_without_forwarding(self) -> None:
        self.state.forum_threads[1] = 70
        buttons = [row[0] for keyboard in (handlers.main_keyboard(), handlers.other_keyboard()) for row in keyboard["keyboard"]]
        for button in buttons:
            with self.subTest(button=button):
                self.state.states[1] = make_order_state("order_confirmed", {})
                self.state.support_sessions.clear()
                with patch("bot.handlers.relay_customer") as relay, patch("bot.handlers.submit_question"), patch("bot.handlers.save_support_sessions"):
                    handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 5, "text": button}}, self.state)
                relay.assert_not_called()
                self.assertEqual(self.messages[-1][0][0], 1)
                if button == BUTTON_ORDER:
                    self.assertEqual(self.state.states[1], "platform")
                if button == BUTTON_CALCULATOR:
                    self.assertEqual(self.state.states[1], "calculator_platform")

        self.state.states[1] = make_order_state("order_confirmed", {})
        message = {"chat": {"id": 1}, "message_id": 6, "text": "Можно уточнить заказ?"}
        with patch("bot.handlers.relay_customer") as relay:
            handlers.handle_update({"message": message}, self.state)
        relay.assert_called_once_with(message, 70, self.state)

    def test_support_setup_can_be_retried_after_forum_error(self) -> None:
        open_support = {"message": {"chat": {"id": 1}, "message_id": 5, "text": BUTTON_QUESTION}}
        with patch("bot.handlers.submit_question", side_effect=[RuntimeError("Telegram unavailable"), None]) as submit, patch("bot.handlers.save_support_sessions") as save, patch("bot.handlers.log.exception"):
            handlers.handle_update(open_support, self.state)
            self.assertNotIn(1, self.state.support_sessions)
            self.assertIn("Не удалось подключиться", self.last_text())
            save.assert_not_called()

            self.state.forum_threads[1] = 70
            handlers.handle_update(open_support, self.state)

        self.assertEqual(submit.call_count, 2)
        save.assert_called_once_with(self.state)
        self.assertIn(1, self.state.support_sessions)
        self.assertEqual(self.state.states[1], "support")
        self.assertIn("Вы подключены", self.last_text())

    def test_order_summaries_calculate_each_currency_and_escape_values(self) -> None:
        cny = {"link": "https://e.test/?a=1&b=2", "quantity": "2", "size": "M<", "currency": "CNY", "price": "10"}
        usd = {"link": "https://u.test", "quantity": "1", "size": "L", "currency": "USD", "price": "7.5"}

        self.assertIn("11 BYN", handlers.order_summary_text([cny]))
        total = handlers.order_total_text([cny, usd])
        self.assertTrue(handlers.order_summary_text([cny, usd]).endswith(total))

        two_prices = [dict(cny, price="100", quantity="1"), dict(cny, price="30", quantity="1")]
        self.assertTrue(handlers.order_summary_text(two_prices).endswith("<b>130 CNY</b>\n<b>72 BYN</b>"))
        self.assertIn("20.0 CNY", total)
        self.assertIn("8 USD", total)
        self.assertIn("11 BYN", total)

    def test_photo_only_advances_from_expected_stage(self) -> None:
        handlers.handle_photo(1, 12, self.state)
        self.assertIn("после выбора", self.last_text())
        self.state.states[1] = "order_photo:Poizon|CNY|Air"
        handlers.handle_photo(1, 12, self.state)
        self.assertEqual(self.state.order_photo_messages[1], 12)
        self.assertEqual(self.state.states[1], "order_link:Poizon|CNY|Air")

    def test_handle_update_routes_forum_messages_only(self) -> None:
        self.state.thread_users[70] = 1
        with patch("bot.handlers.relay_manager") as relay_manager:
            handlers.handle_update({"message": {"chat": {"id": -1003904305474}, "message_thread_id": 70, "message_id": 5, "from": {"username": "manager"}, "text": "hello"}}, self.state)
        relay_manager.assert_called_once()

        self.state.forum_threads[2] = 71
        with patch("bot.handlers.relay_customer") as relay:
            handlers.handle_update({"message": {"chat": {"id": 2}, "message_id": 6, "from": {"first_name": "Buyer"}, "text": "hello"}}, self.state)
        relay.assert_called_once()

    def test_handle_update_handles_document_image_and_manager_delete_command(self) -> None:
        with patch("bot.handlers.handle_photo") as photo:
            handlers.handle_update({"message": {"chat": {"id": 2}, "message_id": 6, "from": {}, "document": {"mime_type": "image/png"}}}, self.state)
        photo.assert_called_once_with(2, 6, self.state)

        self.state.thread_users[70] = 2
        manager_settings = replace(settings, manager_username="yeahhha31")
        with patch("bot.handlers.settings", manager_settings), patch("bot.handlers.delete_forum_message_and_copy") as delete:
            handlers.handle_update({"message": {"chat": {"id": -1003904305474}, "message_thread_id": 70, "message_id": 6, "reply_to_message": {"message_id": 5}, "from": {"username": "yeahhha31"}, "text": "/delete@bot"}}, self.state)
        delete.assert_called_once()

    def test_delivery_is_reused_when_adding_products_on_different_platforms(self) -> None:
        for delivery in (BUTTON_AIR_DELIVERY, BUTTON_AUTO_DELIVERY):
            with self.subTest(delivery=delivery), patch("bot.handlers.product_photo_prompt") as photo:
                self.state = BotState()
                handlers.handle_text(1, BUTTON_ORDER, self.state)
                handlers.handle_text(1, "Poizon", self.state)
                self.assertEqual(self.state.states[1], "delivery:Poizon|CNY")
                handlers.handle_text(1, delivery, self.state)
                self.state.states[1] = make_order_state("order_confirmation", {"price": "10", "delivery": delivery})
                handlers.handle_text(1, BUTTON_ADD_PRODUCT, self.state)
                photo.reset_mock()
                handlers.handle_text(1, "Taobao", self.state)
                self.assertEqual(self.state.states[1], f"order_photo:Taobao|CNY|{delivery}")
                photo.assert_called_once_with(1)

                # A foreign item still follows its existing currency selection.
                self.state.states[1] = "platform"
                handlers.handle_text(1, "Amazon", self.state)
                self.assertEqual(self.state.states[1], "currency:Amazon")
                handlers.handle_text(1, BUTTON_USD, self.state)
                self.assertEqual(self.state.states[1], "order_photo:Amazon|USD|Не указана")

                handlers.handle_text(1, "/start", self.state)
                handlers.handle_text(1, BUTTON_ORDER, self.state)
                handlers.handle_text(1, "Poizon", self.state)
                self.assertEqual(self.state.states[1], f"order_photo:Poizon|CNY|{delivery}")

    def test_unexpected_photo_at_quantity_repeats_prompt_and_continues_order(self) -> None:
        item = {"platform": "Poizon", "currency": "CNY", "delivery": BUTTON_AUTO_DELIVERY, "link": "https://example.test/item", "photo_message_id": "22"}
        original = make_order_state("order_quantity", item)
        self.state.states[1] = original
        self.state.order_photo_messages[1] = 22
        self.state.delivery_preferences[1] = BUTTON_AUTO_DELIVERY
        handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 23, "photo": [{"file_id": "unexpected"}]}}, self.state)
        self.assertEqual(self.state.states[1], original)
        self.assertEqual(self.state.order_photo_messages[1], 22)
        self.assertIn("количество", self.last_text())
        self.assertNotIn("keyboard", self.messages[-1][1].get("reply_markup") or {})
        handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 24, "text": "1"}}, self.state)
        data = read_order_state(self.state.states[1], "order_size")
        self.assertEqual(data, dict(item, quantity="1"))
        handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 25, "text": "M"}}, self.state)
        handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 26, "text": "100"}}, self.state)
        self.assertEqual(read_order_state(self.state.states[1], "order_confirmation"), dict(item, quantity="1", size="M", price="100"))

    def test_wrong_media_preserves_each_order_step_and_repeats_expected_prompt(self) -> None:
        item = {"platform": "Poizon", "currency": "CNY", "delivery": BUTTON_AUTO_DELIVERY, "link": "https://example.test/item", "quantity": "2", "size": "M", "price": "100"}
        stages = {
            "platform": "платформу",
            "custom_platform": "площадки",
            "currency:Amazon": "валюту",
            "delivery:Poizon|CNY": "доставки",
            "order_link:Poizon|CNY|Air": "ссылку",
            make_order_state("order_quantity", item): "количество",
            make_order_state("order_size", item): "размер",
            make_order_state("order_price", item): "CNY",
            make_order_state("order_confirmation", item): "Проверьте",
        }
        for original, prompt in stages.items():
            for media in ({"photo": [{"file_id": "wrong"}]}, {"document": {"mime_type": "application/pdf", "file_id": "wrong"}}, {"voice": {"file_id": "wrong"}}, {"sticker": {"file_id": "wrong"}}):
                with self.subTest(stage=original, media=media):
                    self.state.states[1] = original
                    handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 12, **media}}, self.state)
                    self.assertEqual(self.state.states[1], original)
                    self.assertIn(prompt, self.last_text())

    def test_text_or_document_instead_of_product_photo_repeats_photo_step(self) -> None:
        original = "order_photo:Poizon|CNY|Air"
        self.state.states[1] = original
        with patch("bot.handlers.product_photo_prompt") as prompt:
            handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 11, "text": "1"}}, self.state)
            handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 12, "document": {"mime_type": "application/pdf"}}}, self.state)
        self.assertEqual(prompt.call_count, 2)
        self.assertEqual(self.state.states[1], original)
        handlers.handle_update({"message": {"chat": {"id": 1}, "message_id": 13, "document": {"mime_type": "image/jpeg"}}}, self.state)
        self.assertEqual(self.state.states[1], "order_link:Poizon|CNY|Air")
