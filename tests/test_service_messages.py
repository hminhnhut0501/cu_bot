import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import Mock


def _ensure_stub_deps():
    if "telebot" not in sys.modules:
        telebot_mod = types.ModuleType("telebot")
        util_mod = types.ModuleType("telebot.util")
        util_mod.content_type_service = [
            "new_chat_members",
            "left_chat_member",
            "new_chat_title",
            "new_chat_photo",
            "delete_chat_photo",
        ]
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

from modules.moderation import ModerationModule, SERVICE_CONTENT_TYPES  # noqa: E402


class ServiceMessageAutoDeleteTests(unittest.TestCase):
    def _make_module(self, *, group_allowed=False, bot_member=None, delete_system_messages=True):
        module = ModerationModule.__new__(ModerationModule)
        module._bot_user_id = 999
        module._admin_cache = {}
        module._bot_delete_cache = {}
        module.settings = SimpleNamespace(bot_key="main", owner_ids=set(), allowed_chat_ids=set())
        module.store = SimpleNamespace(
            bot_active=lambda: True,
            rows=lambda table: [{"group_id": "-100111", "enabled": True}] if table == "groups" else [],
            enabled_rows=lambda table: [],
            value=lambda key, default=None: default,
        )
        module.bot = SimpleNamespace(
            get_me=Mock(return_value=SimpleNamespace(id=999)),
            get_chat_member=Mock(return_value=bot_member or SimpleNamespace(status="administrator", can_delete_messages=True)),
            delete_message=Mock(),
        )
        module.group_allowed = Mock(return_value=group_allowed)
        module.setting_bool = Mock(side_effect=lambda chat_id, key, default=False: (
            delete_system_messages if key == "delete_system_messages" else default
        ))
        module.setting_int = Mock(return_value=0)
        module.safe_delete = Mock(return_value=True)
        module.delete_later = Mock()
        module.handle_new_members = Mock()
        return module

    def _service_message(self, content_type, chat_id=-100999, chat_type="supergroup"):
        msg = SimpleNamespace(
            message_id=42,
            content_type=content_type,
            chat=SimpleNamespace(id=chat_id, type=chat_type, title="Any Group"),
            new_chat_members=[SimpleNamespace(id=123, is_bot=False)] if content_type == "new_chat_members" else None,
            left_chat_member=SimpleNamespace(id=123, is_bot=False) if content_type == "left_chat_member" else None,
        )
        return msg

    def test_unregistered_group_with_admin_deletes_all_system_messages(self):
        for content_type in (
            "new_chat_members",
            "left_chat_member",
            "new_chat_title",
            "new_chat_photo",
            "delete_chat_photo",
            "pinned_message",
        ):
            with self.subTest(content_type=content_type):
                self.assertIn(content_type, SERVICE_CONTENT_TYPES)
                module = self._make_module(
                    group_allowed=False,
                    bot_member=SimpleNamespace(status="administrator", can_delete_messages=True),
                )
                module.handle_service_message(self._service_message(content_type))
                module.safe_delete.assert_called_once()
                module.handle_new_members.assert_not_called()

    def test_unregistered_group_without_admin_does_not_delete(self):
        for bot_member in (
            SimpleNamespace(status="member"),
            SimpleNamespace(status="administrator", can_delete_messages=False),
            SimpleNamespace(status="restricted", can_delete_messages=False),
        ):
            with self.subTest(bot_member=bot_member):
                module = self._make_module(group_allowed=False, bot_member=bot_member)
                module.handle_service_message(self._service_message("new_chat_members"))
                module.safe_delete.assert_not_called()
                module.delete_later.assert_not_called()

    def test_basic_group_admin_without_explicit_can_delete_flag_deletes(self):
        module = self._make_module(
            group_allowed=False,
            bot_member=SimpleNamespace(status="administrator"),
        )
        module.handle_service_message(self._service_message("new_chat_title", chat_type="group"))
        module.safe_delete.assert_called_once()

    def test_allowed_group_still_runs_handle_new_members(self):
        module = self._make_module(
            group_allowed=True,
            bot_member=SimpleNamespace(status="administrator", can_delete_messages=True),
        )
        msg = self._service_message("new_chat_members")
        module.handle_service_message(msg)
        module.safe_delete.assert_called_once()

    def test_promotion_without_my_chat_member_works_immediately(self):
        module = self._make_module(
            group_allowed=False,
            bot_member=SimpleNamespace(status="member"),
        )
        msg = self._service_message("new_chat_members", chat_id=-100888)
        module.handle_service_message(msg)
        module.safe_delete.assert_not_called()

        # Promoted without my_chat_member arriving
        module.bot.get_chat_member = Mock(
            return_value=SimpleNamespace(status="administrator", can_delete_messages=True)
        )
        leave_msg = self._service_message("left_chat_member", chat_id=-100888)
        module.handle_service_message(leave_msg)
        module.safe_delete.assert_called_once()
        module.handle_new_members.assert_called_once_with(msg)

    def test_my_chat_member_promotion_invalidates_delete_cache(self):
        module = self._make_module(
            group_allowed=False,
            bot_member=SimpleNamespace(status="member"),
        )
        module.sync_discovered_group = Mock()
        msg = self._service_message("new_chat_members", chat_id=-100777)

        module.handle_service_message(msg)
        module.safe_delete.assert_not_called()

        # Bot is promoted to admin
        module.bot.get_chat_member = Mock(
            return_value=SimpleNamespace(status="administrator", can_delete_messages=True)
        )
        update = SimpleNamespace(
            chat=SimpleNamespace(id=-100777, type="supergroup", title="New Group"),
            old_chat_member=SimpleNamespace(status="member", user=SimpleNamespace(id=999)),
            new_chat_member=SimpleNamespace(status="administrator", user=SimpleNamespace(id=999)),
        )
        module.handle_my_chat_member(update)

        module.handle_service_message(msg)
        module.safe_delete.assert_called_once()

    def test_promotion_without_my_chat_member_works_immediately(self):
        module = self._make_module(
            group_allowed=False,
            bot_member=SimpleNamespace(status="member"),
        )
        msg = self._service_message("new_chat_members", chat_id=-100888)
        module.handle_service_message(msg)
        module.safe_delete.assert_not_called()

        # Promoted without my_chat_member arriving
        module.bot.get_chat_member = Mock(
            return_value=SimpleNamespace(status="administrator", can_delete_messages=True)
        )
        leave_msg = self._service_message("left_chat_member", chat_id=-100888)
        module.handle_service_message(leave_msg)
        module.safe_delete.assert_called_once()

    def test_register_allows_service_handler_for_unregistered_groups(self):
        module = self._make_module(group_allowed=False)
        registered_handlers = []

        def fake_message_handler(**kwargs):
            def decorator(fn):
                registered_handlers.append((kwargs, fn))
                return fn
            return decorator

        module.bot = SimpleNamespace(
            message_handler=fake_message_handler,
            edited_message_handler=lambda **kwargs: (lambda fn: fn),
            my_chat_member_handler=lambda **kwargs: (lambda fn: fn),
            get_me=Mock(return_value=SimpleNamespace(id=999)),
            get_chat_member=Mock(return_value=SimpleNamespace(status="administrator", can_delete_messages=True)),
        )
        module.register()

        service_entry = next(
            (fn for kwargs, fn in registered_handlers if kwargs.get("content_types") == SERVICE_CONTENT_TYPES),
            None,
        )
        self.assertIsNotNone(service_entry)
        service_entry(self._service_message("new_chat_photo"))
        module.safe_delete.assert_called_once()


if __name__ == "__main__":
    unittest.main()
