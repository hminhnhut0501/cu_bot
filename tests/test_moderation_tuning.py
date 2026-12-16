import sys
import types
import unittest
from time import time
from types import SimpleNamespace
from unittest.mock import Mock


def _ensure_stub_deps():
    if "telebot" not in sys.modules:
        telebot_mod = types.ModuleType("telebot")
        util_mod = types.ModuleType("telebot.util")
        util_mod.content_type_service = ["new_chat_members", "left_chat_member"]
        handler_mod = types.ModuleType("telebot.handler_backends")
        handler_mod.ContinueHandling = type("ContinueHandling", (), {})
        telebot_mod.util = util_mod
        telebot_mod.handler_backends = handler_mod
        sys.modules["telebot"] = telebot_mod
        sys.modules["telebot.util"] = util_mod
        sys.modules["telebot.handler_backends"] = handler_mod

    if "emoji" not in sys.modules:
        sys.modules["emoji"] = types.ModuleType("emoji")


_ensure_stub_deps()

from core.state import RuntimeState  # noqa: E402
from core.utils import count_zero_width_chars, normalize_text  # noqa: E402
from modules.moderation import ModerationModule  # noqa: E402


class ModerationTuningTests(unittest.TestCase):
    def _make_module(self):
        module = ModerationModule.__new__(ModerationModule)
        module._admin_cache = {}
        module._bot_delete_cache = {}
        module._media_group_cache = {}
        module.state = RuntimeState()
        module.settings = SimpleNamespace(bot_key="main", owner_ids=set(), allowed_chat_ids=set())
        module.store = SimpleNamespace(
            bot_active=lambda: True,
            rows=lambda table: [],
            enabled_rows=lambda table: [],
            value=lambda key, default=None: default,
        )
        module.delete_violation_message = Mock()
        module.apply_action = Mock()
        module.warn_user = Mock()
        module.ban_user = Mock()
        module.kick_user = Mock()
        module.restrict_user_for_spam = Mock()
        module.notify_temporary_restrict = Mock()
        return module

    def test_zero_width_allows_zwj_emoji_sequences_but_catches_bypass(self):
        self.assertEqual(count_zero_width_chars("👨‍👩‍👧‍👦👍🏽🇻🇳"), 0)
        self.assertEqual(count_zero_width_chars("\u200b\u200c\u2060\ufeff\u200b"), 5)
        self.assertEqual(normalize_text("a\u200db"), "ab")

        module = self._make_module()
        emoji_msg = SimpleNamespace(
            chat=SimpleNamespace(id=-1001),
            from_user=SimpleNamespace(id=10),
            text="👨‍👩‍👧‍👦👨‍👩‍👧‍👦",
            caption=None,
        )
        self.assertFalse(module.detect_zero_width_bypass(emoji_msg))

        bypass_msg = SimpleNamespace(
            chat=SimpleNamespace(id=-1001),
            from_user=SimpleNamespace(id=10),
            text="s\u200bc\u200ba\u200bm\u200b!\u200b",
            caption=None,
        )
        self.assertTrue(module.detect_zero_width_bypass(bypass_msg))

    def test_album_media_group_counts_as_one_message(self):
        module = self._make_module()
        for idx in range(6):
            msg = SimpleNamespace(
                chat=SimpleNamespace(id=-1002),
                from_user=SimpleNamespace(id=20),
                content_type="photo",
                media_group_id="album-123",
                message_id=idx + 1,
            )
            self.assertFalse(module.detect_content_spam(msg))
        module.delete_violation_message.assert_not_called()

        # 6 separate photos without media_group_id should trigger on the 6th (limit=5)
        for idx in range(6):
            msg = SimpleNamespace(
                chat=SimpleNamespace(id=-1002),
                from_user=SimpleNamespace(id=21),
                content_type="photo",
                media_group_id=None,
                message_id=idx + 10,
            )
            triggered = module.detect_content_spam(msg)
            self.assertEqual(triggered, idx == 5)
        module.delete_violation_message.assert_called_once()

    def test_new_member_probation_allows_media_but_blocks_links_and_forwards(self):
        module = self._make_module()
        module.state.record_member_join(-1003, 30)

        sticker_msg = SimpleNamespace(
            chat=SimpleNamespace(id=-1003),
            from_user=SimpleNamespace(id=30, is_bot=False),
            content_type="sticker",
            text=None,
            caption=None,
            forward_date=None,
            forward_from=None,
            forward_from_chat=None,
        )
        self.assertFalse(module.detect_new_member_probation_violation(sticker_msg))

        link_msg = SimpleNamespace(
            chat=SimpleNamespace(id=-1003),
            from_user=SimpleNamespace(id=30, is_bot=False),
            content_type="text",
            text="Join https://spam.example.com now",
            caption=None,
            forward_date=None,
            forward_from=None,
            forward_from_chat=None,
        )
        self.assertTrue(module.detect_new_member_probation_violation(link_msg))

    def test_duplicate_message_ignores_short_casual_replies(self):
        module = self._make_module()
        for idx in range(5):
            short_msg = SimpleNamespace(
                chat=SimpleNamespace(id=-1004),
                from_user=SimpleNamespace(id=40),
                content_type="text",
                text="ok cảm ơn",
                message_id=idx + 1,
            )
            self.assertFalse(module.detect_duplicate_message(short_msg))

        for idx in range(4):
            long_msg = SimpleNamespace(
                chat=SimpleNamespace(id=-1004),
                from_user=SimpleNamespace(id=41),
                content_type="text",
                text="Day la tin nhan spam lap lai nhieu lan",
                message_id=idx + 20,
            )
            triggered = module.detect_duplicate_message(long_msg)
            self.assertEqual(triggered, idx == 3)

    def test_apply_action_delete_does_not_silently_warn(self):
        module = self._make_module()
        module.apply_action = ModerationModule.apply_action.__get__(module, ModerationModule)
        msg = SimpleNamespace(
            chat=SimpleNamespace(id=-1005),
            from_user=SimpleNamespace(id=50),
        )
        module.apply_action(msg, "delete", "Chỉ xóa tin")
        module.warn_user.assert_not_called()
        module.ban_user.assert_not_called()


if __name__ == "__main__":
    unittest.main()
