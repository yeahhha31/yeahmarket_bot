from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from bot import forum, persistence
from bot.config import settings
from bot.state import BotState


class PersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self.paths = {
            "forum_threads": root / "threads.json",
            "message_links": root / "links.json",
            "support_sessions": root / "support.json",
            "order_counter": root / "counter.txt",
        }
        self.test_settings = replace(settings, **self.paths)
        self.settings_patch = patch("bot.persistence.settings", self.test_settings)
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)

    def test_save_and_load_restores_thread_reverse_mapping_and_message_links(self) -> None:
        state = BotState()
        state.forum_threads = {10: 101}
        state.message_links = {501: {"customer_chat_id": 10, "customer_message_id": 77}}
        persistence.save(state)

        restored = BotState()
        persistence.load(restored)

        self.assertEqual(restored.forum_threads, {10: 101})
        self.assertEqual(restored.thread_users, {101: 10})
        self.assertEqual(restored.message_links, {501: {"customer_chat_id": 10, "customer_message_id": 77}})

    def test_load_tolerates_missing_and_invalid_json_files(self) -> None:
        self.paths["forum_threads"].write_text("not json", encoding="utf-8")
        self.paths["message_links"].write_text("[]", encoding="utf-8")
        state = BotState()

        persistence.load(state)

        self.assertEqual(state.forum_threads, {})
        self.assertEqual(state.message_links, {})

    def test_load_ignores_non_numeric_persisted_identifiers(self) -> None:
        self.paths["forum_threads"].write_text(json.dumps({"bad": "thread", "1": "2"}), encoding="utf-8")
        self.paths["message_links"].write_text(json.dumps({"bad": {"customer_chat_id": "3"}, "4": {"customer_chat_id": "bad"}}), encoding="utf-8")
        state = BotState()

        persistence.load(state)

        self.assertEqual(state.forum_threads, {1: 2})
        self.assertEqual(state.message_links, {})

    def test_load_ignores_link_without_customer_identifier(self) -> None:
        self.paths["forum_threads"].write_text("{}", encoding="utf-8")
        self.paths["message_links"].write_text(json.dumps({"1": {}, "2": {"customer_chat_id": "20", "customer_message_id": None}}), encoding="utf-8")
        state = BotState()

        persistence.load(state)

        self.assertEqual(state.message_links, {2: {"customer_chat_id": 20, "customer_message_id": None}})

    def test_load_discards_support_sessions_without_a_forum_topic(self) -> None:
        self.paths["forum_threads"].write_text('{"10": 101}', encoding="utf-8")
        self.paths["support_sessions"].write_text('[10, 11, "invalid"]', encoding="utf-8")
        state = BotState()

        persistence.load(state)

        self.assertEqual(state.support_sessions, {10})

    def test_order_counter_starts_at_one_and_increments(self) -> None:
        self.assertEqual(persistence.next_order_number(), 1)
        self.assertEqual(persistence.next_order_number(), 2)
        self.assertFalse(self.paths["order_counter"].exists())

    def test_invalid_order_counter_is_recovered(self) -> None:
        self.paths["order_counter"].write_text("broken", encoding="utf-8")
        self.assertEqual(persistence.next_order_number(), 1)

    def test_save_creates_missing_state_directory(self) -> None:
        nested = Path(self.temp_dir.name) / "missing" / "state"
        test_settings = replace(
            self.test_settings,
            forum_threads=nested / "threads.json",
            message_links=nested / "links.json",
            order_counter=nested / "counter.txt",
        )
        with patch("bot.persistence.settings", test_settings):
            state = BotState()
            persistence.save(state)
            persistence.next_order_number()

        self.assertTrue((nested / "bot.sqlite3").exists())

    def test_imports_legacy_order_items_payment_and_metadata_once(self):
        item = {"currency": "CNY", "price": "30", "quantity": "1", "platform": "Taobao"}
        order = {"customer": 10, "status": "receipt_submitted", "created_at": 123.0,
                 "items": [item], "payment_amount": "17 BYN", "receipt_message_id": 88}
        legacy = {"last_update_id": 77, "orders": {"old-order": order}, "carts": {"10": [item]}}
        checkout_file = Path(self.temp_dir.name) / "checkout.json"
        checkout_file.write_text(json.dumps(legacy), encoding="utf-8")
        self.paths["forum_threads"].write_text('{"10": {"thread_id": 101, "number": 12}}', encoding="utf-8")
        self.paths["order_counter"].write_text("9", encoding="utf-8")

        state = BotState()
        persistence.load(state)
        self.assertEqual(state.payment_orders["old-order"], order)
        self.assertEqual(state.order_carts[10], [item])
        self.assertEqual(state.thread_users, {101: 10})
        self.assertEqual(state.last_update_id, 77)
        self.assertEqual(persistence.next_order_number(), 13)
        state.payment_orders["old-order"]["status"] = "paid"
        persistence.save(state)

        self.assertEqual(json.loads(checkout_file.read_text()), legacy)
        restored = BotState()
        persistence.load(restored)
        self.assertEqual(restored.payment_orders["old-order"]["status"], "paid")
        with closing(sqlite3.connect(persistence.database_path())) as db:
            self.assertEqual(db.execute("SELECT currency, unit_price, quantity FROM order_items").fetchall(),
                             [("CNY", "30", 1)])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))


    def test_upgrade_v1_database_preserves_order_and_stores_tracking(self):
        with closing(sqlite3.connect(persistence.database_path())) as db, db:
            for statement in persistence.SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO customers VALUES (10, 101, 12, 'Topic', '{}', 0, '{}')")
            db.execute("INSERT INTO orders VALUES ('existing', 10, 'paid', 123, '{}')")
            db.execute("INSERT INTO metadata VALUES ('topic_counter', 12)")
            db.execute("PRAGMA user_version = 1")
        restored = BotState()
        persistence.load(restored)
        self.assertEqual(restored.payment_orders["existing"]["status"], "paid")
        restored.payment_orders["existing"]["tracking_number"] = "001234"
        persistence.save(restored)
        with closing(sqlite3.connect(persistence.database_path())) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT tracking_number FROM orders").fetchone(), ("001234",))


class ForumTests(unittest.TestCase):
    def test_client_label_prefers_escaped_username(self) -> None:
        state = BotState()
        state.customer_profiles[3] = {"username": " @a<b> ", "first_name": "Ignored"}

        self.assertEqual(forum.client_label(state, 3), "@a&lt;b&gt;")

    def test_client_label_falls_back_to_escaped_user_link(self) -> None:
        state = BotState()
        state.customer_profiles[3] = {"first_name": "Ann <", "last_name": "O'Brien"}

        self.assertEqual(forum.client_label(state, 3), '<a href="tg://user?id=3">Ann &lt; O&#x27;Brien</a>')

    def test_get_or_create_topic_reuses_existing_topic(self) -> None:
        state = BotState()
        state.forum_threads[7] = 70
        with patch("bot.forum.request") as request:
            self.assertEqual(forum.get_or_create_topic(state, 7, {}), 70)
        request.assert_not_called()

    def test_get_or_create_topic_persists_new_bidirectional_mapping(self) -> None:
        state = BotState()
        state.customer_profiles[7] = {"username": "buyer", "first_name": "Buyer", "last_name": "Name"}
        with patch("bot.forum.request", return_value={"message_thread_id": 70}) as request, patch("bot.forum.next_order_number", return_value=9), patch("bot.forum.save") as save:
            thread_id = forum.get_or_create_topic(state, 7, {"platform": "A&B", "category": "X"})

        self.assertEqual(thread_id, 70)
        self.assertEqual(state.forum_threads, {7: 70})
        self.assertEqual(state.thread_users, {70: 7})
        self.assertEqual(request.call_args.args[0], "createForumTopic")
        self.assertIn("Заявка №9 | @buyer", request.call_args.args[1]["name"])
        save.assert_called_once_with(state)

    def test_submit_order_formats_escapes_and_links_text_and_photo(self) -> None:
        state = BotState()
        state.customer_profiles[7] = {"username": "buyer"}
        item = {"platform": "A&B", "currency": "CNY", "delivery": "air", "link": "https://e.test/?a=1&b=2", "quantity": "2", "size": "M<", "price": "12.50", "photo_message_id": "33"}
        with patch("bot.forum.get_or_create_topic", return_value=70), patch("bot.forum.send_message", return_value={"message_id": 500}) as send, patch("bot.forum.request", return_value={"message_id": 501}) as request, patch("bot.forum.save") as save_links:
            self.assertEqual(forum.submit_order(state, 7, [item]), 70)

        text = send.call_args.args[1]
        self.assertIn("A&amp;B", text)
        self.assertNotIn("Категория", text)
        self.assertIn("25.0 CNY", text)
        self.assertIn("14 BYN", text)
        self.assertIn("a=1&amp;b=2", text)
        self.assertEqual(request.call_args.args[0], "copyMessage")
        self.assertEqual(state.message_links[500]["customer_message_id"], None)
        self.assertEqual(state.message_links[501]["customer_message_id"], 33)
        self.assertEqual(save_links.call_count, 2)

    def test_submit_order_retry_only_resends_the_missing_photo(self) -> None:
        state = BotState()
        first = {"platform": "Poizon", "currency": "CNY", "delivery": "air", "link": "https://e.test", "quantity": "1", "size": "M", "price": "10", "photo_message_id": "33"}
        items = [first, dict(first, photo_message_id="34")]
        photo_results = [{"message_id": 501}, TimeoutError("Telegram unavailable"), {"message_id": 502}]
        with patch("bot.forum.get_or_create_topic", return_value=70), patch("bot.forum.send_message", return_value={"message_id": 500}) as send, patch("bot.forum.request", side_effect=photo_results) as request, patch("bot.forum.save"):
            with self.assertRaises(TimeoutError):
                forum.submit_order(state, 7, items)
            self.assertEqual(forum.submit_order(state, 7, items), 70)

        send.assert_called_once()
        self.assertEqual([entry.args[1]["message_id"] for entry in request.call_args_list], [33, 34, 34])
        self.assertEqual(state.message_links[501]["customer_message_id"], 33)
        self.assertEqual(state.message_links[502]["customer_message_id"], 34)
        self.assertNotIn(7, state.order_submission_messages)

    def test_submit_question_escapes_text_and_uses_customer_topic(self) -> None:
        state = BotState()
        with patch("bot.forum.get_or_create_topic", return_value=70), patch("bot.forum.send_message") as send:
            forum.submit_question(state, 7, "<hello>")

        self.assertIn("&lt;hello&gt;", send.call_args.args[1])
        self.assertEqual(send.call_args.kwargs["message_thread_id"], 70)

    def test_relay_customer_and_manager_record_synchronized_links(self) -> None:
        state = BotState()
        with patch("bot.forum.request", return_value={"message_id": 12}) as request, patch("bot.forum.save") as save:
            forum.relay_customer({"chat": {"id": 7}, "message_id": 8}, 70, state)
            forum.relay_manager({"chat": {"id": -1}, "message_id": 9}, 7, state)

        self.assertEqual(state.message_links[12], {"customer_chat_id": 7, "customer_message_id": 8})
        self.assertEqual(state.message_links[9], {"customer_chat_id": 7, "customer_message_id": 12})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(save.call_count, 2)

    def test_delete_forum_message_deletes_customer_copy_and_command(self) -> None:
        state = BotState()
        state.message_links[50] = {"customer_chat_id": 7, "customer_message_id": 8}
        with patch("bot.forum.request") as request, patch("bot.forum.save") as save:
            forum.delete_forum_message_and_copy(state, {"message_id": 51, "reply_to_message": {"message_id": 50}})

        self.assertEqual(state.message_links, {})
        self.assertEqual(request.call_count, 3)
        request.assert_any_call("deleteMessage", {"chat_id": settings.forum_chat_id, "message_id": 50})
        request.assert_any_call("deleteMessage", {"chat_id": 7, "message_id": 8})
        save.assert_called_once_with(state)

    def test_customer_has_one_topic_across_support_orders_photo_search_and_restart(self) -> None:
        state = BotState()
        state.customer_profiles[7] = {"username": "buyer", "first_name": "Buyer"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = replace(settings, forum_threads=root/'topics.json', order_counter=root/'counter.txt', message_links=root/'links.json', support_sessions=root/'support.json')
            with patch('bot.persistence.settings', paths), patch('bot.forum.request', return_value={"message_thread_id": 70}) as request:
                self.assertEqual(forum.get_or_create_topic(state, 7, {'platform': 'Общение'}), 70)
                self.assertEqual(forum.get_or_create_topic(state, 7, {'platform': 'Poizon'}), 70)
                restored = BotState()
                persistence.load(restored)
                self.assertEqual(forum.get_or_create_topic(restored, 7, {'platform': 'Поиск по фото'}), 70)
                request.assert_called_once()
                self.assertEqual(request.call_args.args[1]['name'], 'Заявка №1 | @buyer')
                self.assertEqual(restored.topic_numbers[7], 1)

    def test_username_change_renames_same_topic_without_creating_another(self) -> None:
        state = BotState()
        state.forum_threads[7] = 70
        state.topic_numbers[7] = 5
        state.customer_profiles[7] = {'first_name': 'Анна', 'last_name': 'Тест'}
        with patch('bot.forum.save'), patch('bot.forum.request', return_value=True) as request:
            forum.get_or_create_topic(state, 7, {})
            self.assertEqual(request.call_args.args[1]['name'], 'Заявка №5 | Анна Тест')
            state.customer_profiles[7]['username'] = 'anna'
            forum.get_or_create_topic(state, 7, {})
            self.assertEqual(request.call_args.args[1]['name'], 'Заявка №5 | @anna')
        self.assertEqual([call.args[0] for call in request.call_args_list], ['editForumTopic', 'editForumTopic'])
        self.assertEqual(state.forum_threads[7], 70)
