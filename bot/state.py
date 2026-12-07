from __future__ import annotations

import json


ORDER_STAGES = {
    'platform', 'custom_platform', 'currency', 'delivery', 'order_photo',
    'order_link', 'order_quantity', 'order_size', 'order_price', 'order_confirmation',
}


def make_order_state(stage: str, data: dict[str, str]) -> str:
    return f"{stage}:{json.dumps(data, ensure_ascii=False)}"


def read_order_state(state: str, stage: str) -> dict[str, str]:
    if not state.startswith(f"{stage}:"):
        raise ValueError(f"Unexpected order state: {state}")
    return json.loads(state.split(":", 1)[1])


class BotState:
    def __init__(self) -> None:
        self.last_update_id: int | None = None
        self.tracking_numbers: dict[int, dict[str, float]] = {}
        self.payment_orders: dict[str, dict] = {}
        self.states: dict[int, str] = {}
        self.order_photo_messages: dict[int, int] = {}
        self.delivery_preferences: dict[int, str] = {}
        self.order_carts: dict[int, list[dict[str, str]]] = {}
        # Customer chat -> Telegram IDs by position (0 is the order summary).
        self.order_submission_messages: dict[int, dict[int, int]] = {}
        self.customer_profiles: dict[int, dict[str, str]] = {}
        self.topic_numbers: dict[int, int] = {}
        self.topic_titles: dict[int, str] = {}
        self.order_drafts: dict[int, str] = {}
        self.forum_threads: dict[int, int] = {}
        self.thread_users: dict[int, int] = {}
        # forum message id -> customer chat/message ids for synchronized deletion
        self.message_links: dict[int, dict[str, int | None]] = {}
        self.support_sessions: set[int] = set()
        self.photo_search_requests: dict[int, dict[str, str | int]] = {}
