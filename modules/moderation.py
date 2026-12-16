import logging
import json
import queue
import random
import re
import threading
from datetime import datetime, timedelta
from html import escape
from functools import wraps
from time import time
from urllib.parse import urlparse

import telebot
import emoji
from telebot.util import content_type_service

from core.utils import as_bool, as_int, count_zero_width_chars, normalize_id, normalize_text
from modules.base import BotModule

try:
    from telebot.handler_backends import ContinueHandling
except ImportError:  # pragma: no cover - compatibility with old TeleBot builds
    ContinueHandling = None


LOGGER = logging.getLogger(__name__)

SERVICE_CONTENT_TYPES = sorted(set(content_type_service + [
    "new_chat_members",
    "left_chat_member",
    "new_chat_title",
    "new_chat_photo",
    "delete_chat_photo",
    "group_chat_created",
    "supergroup_chat_created",
    "channel_chat_created",
    "migrate_to_chat_id",
    "migrate_from_chat_id",
    "pinned_message",
    "message_auto_delete_timer_changed",
    "forum_topic_created",
    "forum_topic_closed",
    "forum_topic_reopened",
    "forum_topic_edited",
    "general_forum_topic_hidden",
    "general_forum_topic_unhidden",
    "write_access_allowed",
    "user_shared",
    "users_shared",
    "chat_shared",
    "video_chat_scheduled",
    "video_chat_started",
    "video_chat_ended",
    "video_chat_participants_invited",
    "boost_added",
    "chat_background_set",
]))

MESSAGE_CONTENT_TYPES = [
    "text",
    "audio",
    "document",
    "photo",
    "sticker",
    "video",
    "video_note",
    "voice",
    "location",
    "contact",
    "animation",
    "dice",
    "poll",
    "venue",
    "story",
]


class ModerationModule(BotModule):
    MODULE_SETTING_KEYS = {
        "emoji_spam_enabled",
        "emoji_spam_max_count",
        "moderation_enabled",
        "delete_system_messages",
        "delete_forwarded_messages",
        "allow_forward_messages",
        "allow_automatic_forwards",
        "delete_inline_keyboard_messages",
        "delete_messages_from_bots",
        "remove_unknown_bots",
        "exempt_admins",
        "spam_max_messages",
        "spam_window_seconds",
        "spam_action",
        "spam_restrict_seconds",
        "forward_action",
        "forward_allowed_sources",
        "forward_allowed_content_types",
        "forward_spam_max_messages",
        "forward_spam_window_seconds",
        "inline_keyboard_action",
        "ban_after_warnings",
        "ban_seconds",
        "warning_text",
        "forward_warning_reason",
        "forward_warning_text",
        "spam_restrict_text",
        "warning_notice_delete_seconds",
        "forward_warning_delete_seconds",
        "spam_notice_delete_seconds",
        "violation_delete_retry_seconds",
        "forward_violation_restrict_after",
        "forward_violation_ban_after",
        "duplicate_message_enabled",
        "duplicate_message_max_count",
        "duplicate_message_window_seconds",
        "duplicate_message_action",
        "duplicate_message_reason",
        "scan_bio_links",
        "bio_link_delete_message",
        "bio_link_restrict_seconds",
        "bio_scan_cache_seconds",
        "bio_link_warning_text",
        "bio_link_notice_delete_seconds",
        "media_spam_max_messages",
        "media_spam_window_seconds",
        "media_spam_action",
        "scan_hidden_links",
        "scan_text_link",
        "scan_text_mention",
        "allow_in_group_mentions",
        "hidden_link_action",
        "text_link_action",
        "text_mention_action",
        "hidden_link_reason",
        "hidden_link_delete_notice_seconds",
        "block_anonymous_channels",
        "anonymous_channel_action",
        "new_member_probation_seconds",
        "new_member_restrict_media",
        "anti_raid_enabled",
        "anti_raid_threshold",
        "anti_raid_window_seconds",
        "anti_raid_action",
        "block_zero_width_space",
        "zero_width_threshold",
    }

    name = "moderation"
    priority = 0
    ADMIN_CACHE_TTL_SECONDS = 300
    BIO_LINK_PATTERN = re.compile(r"(?i)(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s]+")
    URL_PATTERN = re.compile(r"(?i)\b(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^\s]*)?")
    KNOWN_COMMANDS = {
        "start", "help", "menu",
        "policy", "rules", "quydinh", "noiquy",
        "warn", "canhbao", "ban", "cam", "unban", "bocam",
        "checkbio", "scanbio", "kiemtrabio",
        "debuggroup", "groupdebug", "kiemtragroup",
        "reload", "refresh",
        "shareunlock", "moikhoashare", "shareprogress", "tiendoshare",
        "giveaway", "taogiveaway", "giveaways", "giveawaylist",
        "join", "thamgia", "draw", "quayso", "closegiveaway", "donggiveaway",
        "dexuat", "nominate", "idol", "idols", "vote", "binhchon",
        "topidol", "bxh", "leaderboard", "moduacare", "openseason",
        "chotcare", "closeseason",
        "check", "kiemtra", "tra", "report", "baocao",
        "addscam", "themscam", "scamconfirm", "scamreject", "scamdup", "scamneed",
    }

    def __init__(self, app):
        super().__init__(app)
        self._member_cache = {}
        self._username_cache = {}
        self._admin_cache = {}
        self._bot_delete_cache = {}
        self._media_group_cache = {}
        self._cache_lock = threading.Lock()
        self._bot_user_id = None
        self._audit_queue = queue.Queue(maxsize=500)

    def _ensure_caches(self):
        if not hasattr(self, "_cache_lock"):
            self._cache_lock = threading.Lock()
        if not hasattr(self, "_admin_cache"):
            self._admin_cache = {}
        if not hasattr(self, "_bot_delete_cache"):
            self._bot_delete_cache = {}
        if not hasattr(self, "_media_group_cache"):
            self._media_group_cache = {}
        if not hasattr(self, "_member_cache"):
            self._member_cache = {}
        if not hasattr(self, "_username_cache"):
            self._username_cache = {}

    def start(self):
        if hasattr(self, "app") and self.app and hasattr(self, "_audit_queue"):
            self.app.run_background("moderation-audit-writer", self._audit_worker)

    def _audit_worker(self):
        while True:
            payload = self._audit_queue.get()
            try:
                self.store.insert("audit_logs", payload)
            except Exception as exc:
                LOGGER.debug("Async audit insert failed: %s", exc)
            finally:
                self._audit_queue.task_done()

    def is_enabled(self):
        return self.module_enabled("moderation", True)

    def module_enabled(self, module_key, default=True):
        for row in self.store.rows("module_settings"):
            if (row.get("module_key") or "").strip() == module_key:
                return as_bool(row.get("enabled"), default)
        return default

    def register(self):
        # Older TeleBot versions retain rich_message in JSON but set content_type=None.
        for register in (self.bot.message_handler, self.bot.edited_message_handler):
            register(func=lambda message: self.rich_payload(message) is not None,
                     content_types=[None, "rich_message", *MESSAGE_CONTENT_TYPES])(
                self.active(self.handle_rich_message)
            )
        self.bot.message_handler(content_types=SERVICE_CONTENT_TYPES)(
            self.active(self.handle_service_message, check_group=False)
        )
        self.bot.my_chat_member_handler()(self.active(self.handle_my_chat_member, check_group=False))
        self.bot.message_handler(commands=["policy", "rules", "quydinh", "noiquy"])(self.active(self.handle_policy))
        self.bot.message_handler(commands=["warn", "canhbao"])(self.active(self.admin_only(self.handle_warn_command)))
        self.bot.message_handler(commands=["ban", "cam"])(self.active(self.admin_only(self.handle_ban_command)))
        self.bot.message_handler(commands=["unban", "bocam"])(self.active(self.admin_only(self.handle_unban_command)))
        self.bot.message_handler(commands=["checkbio", "scanbio", "kiemtrabio"])(self.active(self.admin_only(self.handle_check_bio_command)))
        self.bot.message_handler(commands=["debuggroup", "groupdebug", "kiemtragroup"])(self.active(self.admin_only(self.handle_debug_group_command)))
        self.bot.message_handler(commands=["reload", "refresh"])(self.active(self.admin_only(self.handle_reload_command)))
        self.bot.message_handler(
            func=lambda message: normalize_text(getattr(message, "text", "")) in {"quy dinh", "noi quy"},
            content_types=["text"],
        )(self.active(self.handle_policy_text))
        self.bot.message_handler(
            func=lambda message: not self.is_command_message(message),
            content_types=MESSAGE_CONTENT_TYPES,
        )(self.active(self.handle_group_message))
        self.bot.edited_message_handler(content_types=MESSAGE_CONTENT_TYPES)(
            self.active(self.handle_edited_group_message)
        )

    def handle_edited_group_message(self, message):
        # Recheck buttons, zero-width, keywords and links on edits
        if not self.moderation_enabled(message.chat.id):
            return
        if self.is_automatic_forward_allowed(message) or self.is_anonymous_admin_message(message):
            return
        user = getattr(message, "from_user", None)
        if user and self.admin_exempt(message.chat.id, user.id):
            return
        if self.detect_anonymous_channel(message):
            return
        if self.detect_zero_width_bypass(message):
            return
        if not self.detect_emoji_spam(message):
            if not self.detect_inline_keyboard(message):
                if not self.detect_hidden_links_and_mentions(message):
                    if not self.detect_blacklisted_link(message):
                        self.detect_forbidden_keyword(message)

    @staticmethod
    def rich_payload(message):
        raw = getattr(message, "json", None)
        if isinstance(raw, dict) and "rich_message" in raw:
            return raw["rich_message"]
        value = getattr(message, "rich_message", None)
        return value.to_dict() if hasattr(value, "to_dict") else value

    @staticmethod
    def rich_has_buttons(payload):
        pending = [payload]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                if node.get("type") == "button" and node.get("button"):
                    return True
                if node.get("type") == "buttons" and node.get("buttons"):
                    return True
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
        return False

    def handle_rich_message(self, message):
        if not self.rich_has_buttons(self.rich_payload(message)):
            return self.continue_handling()
        chat_id = message.chat.id
        if getattr(message.chat, "type", "") not in {"group", "supergroup"}:
            return self.continue_handling()
        if not self.moderation_enabled(chat_id) or not self.setting_bool(chat_id, "delete_inline_keyboard_messages", True):
            return self.continue_handling()
        if self.is_anonymous_admin_message(message) or self.is_automatic_forward_allowed(message):
            return self.continue_handling()
        user = getattr(message, "from_user", None)
        sender = getattr(message, "sender_chat", None)
        # Do not mistake Telegram's synthetic sender user for the channel owner.
        if not sender and user and self.is_admin(chat_id, user.id):
            return self.continue_handling()
        self.delete_violation_message(message, "rich_message_buttons", reason_label="Spam nút trong Rich Message")
        if sender:
            try:
                self.bot.ban_chat_sender_chat(chat_id, sender.id)
                self.audit(chat_id, "ban_sender_chat", details=self.audit_details(
                    sender_chat_id=sender.id, trigger="rich_message_buttons"))
            except Exception as exc:
                LOGGER.warning("Cannot ban rich-message sender chat %s in %s: %s", sender.id, chat_id, exc)
        elif user:
            self.ban_user(chat_id, user.id, reason="Spam nút trong Rich Message",
                          trigger="rich_message_buttons", permanent=True)
        else:
            LOGGER.warning("Rich-message spam deleted but sender unavailable in chat %s", chat_id)

    def admin_only(self, handler):
        @wraps(handler)
        def wrapped(message):
            if self.is_admin(message.chat.id, message.from_user.id):
                return handler(message)
            self.safe_reply(message, "Lệnh này chỉ dành cho quản trị viên.")
            return None

        return wrapped

    def handle_service_message(self, message):
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        if chat_id is None:
            return self.continue_handling()

        chat_type = str(getattr(chat, "type", "") or "").strip().lower()
        LOGGER.info(
            "Service message received: chat_id=%s message_id=%s content_type=%s",
            chat_id,
            message.message_id,
            message.content_type,
        )
        if chat_type in {"group", "supergroup"}:
            delete_service_message = (
                self.setting_bool(chat_id, "delete_system_messages", True)
                or self.is_bot_membership_service_message(message)
            )
            if not delete_service_message:
                LOGGER.info(
                    "Skip deleting service message: chat_id=%s message_id=%s content_type=%s (delete_system_messages=false)",
                    chat_id,
                    message.message_id,
                    message.content_type,
                )
            elif not self.bot_can_delete_messages(chat_id):
                LOGGER.info(
                    "Skip deleting service message: chat_id=%s message_id=%s content_type=%s (bot lacks admin delete permission)",
                    chat_id,
                    message.message_id,
                    message.content_type,
                )
            else:
                deleted = self.safe_delete(message, f"service:{message.content_type}")
                if not deleted:
                    retry_seconds = self.setting_int(chat_id, "violation_delete_retry_seconds", 2)
                    if retry_seconds > 0:
                        self.delete_later(
                            chat_id,
                            message.message_id,
                            retry_seconds,
                            f"service:{message.content_type}:retry",
                        )

        if message.content_type == "new_chat_members" and self.group_allowed(chat_id):
            self.handle_new_members(message)
        return self.continue_handling()

    @staticmethod
    def continue_handling():
        return ContinueHandling() if ContinueHandling is not None else None

    def is_bot_membership_service_message(self, message):
        if message.content_type == "new_chat_members":
            return any(getattr(user, "is_bot", False) for user in message.new_chat_members or [])
        if message.content_type == "left_chat_member":
            left_member = getattr(message, "left_chat_member", None)
            return bool(getattr(left_member, "is_bot", False))
        return False

    def handle_my_chat_member(self, update):
        chat = getattr(update, "chat", None)
        new_member = getattr(update, "new_chat_member", None)
        old_member = getattr(update, "old_chat_member", None)
        if not chat or not new_member:
            return

        bot_user = self.bot.get_me()
        member_user = getattr(new_member, "user", None)
        if not member_user or getattr(member_user, "id", None) != getattr(bot_user, "id", None):
            return

        chat_type = getattr(chat, "type", "")
        if chat_type not in {"group", "supergroup", "channel"}:
            return

        self._ensure_caches()
        with self._cache_lock:
            self._bot_delete_cache.pop(str(chat.id), None)

        status = (getattr(new_member, "status", "") or "").strip().lower()
        old_status = (getattr(old_member, "status", "") or "").strip().lower()
        if status not in {"member", "administrator", "restricted"} and old_status in {"left", "kicked"}:
            return

        self.sync_discovered_group(chat, status=status, old_status=old_status)

    def sync_discovered_group(self, chat, status="", old_status=""):
        group_id = str(getattr(chat, "id", "") or "").strip()
        if not group_id:
            return

        group_name = (
            getattr(chat, "title", None)
            or getattr(chat, "username", None)
            or getattr(chat, "first_name", None)
            or group_id
        )
        note = f"Auto-discovered from my_chat_member ({old_status or 'unknown'} -> {status or 'unknown'})."

        try:
            existing = None
            for row in self.store.rows("groups"):
                row_group_id = normalize_id(row.get("group_id") or row.get("chat_id"))
                row_bot_key = (row.get("bot_key") or "").strip()
                if row_group_id == normalize_id(group_id) and (not row_bot_key or row_bot_key == self.settings.bot_key):
                    existing = row
                    break

            auto_leave = getattr(self.settings, "auto_leave_unauthorized_groups", False) or as_bool(
                self.store.value("auto_leave_unauthorized_groups", "false"),
                False,
            )

            if existing:
                if not as_bool(existing.get("enabled"), True):
                    if auto_leave and status in {"member", "administrator", "restricted"}:
                        try:
                            self.bot.leave_chat(chat.id)
                            LOGGER.info("Left disabled group %s (%s) for bot_key=%s.", group_id, group_name, self.settings.bot_key)
                        except Exception as exc:
                            LOGGER.warning("Cannot leave disabled group %s: %s", group_id, exc)
                    return
                updates = {}
                if group_name and group_name != existing.get("group_name"):
                    updates["group_name"] = group_name
                if note and note != existing.get("notes"):
                    updates["notes"] = note
                if updates:
                    self.store.update("groups", existing["id"], updates)
            else:
                if auto_leave and status in {"member", "administrator", "restricted"}:
                    try:
                        self.bot.leave_chat(chat.id)
                        LOGGER.info("Left unauthorized group %s (%s) for bot_key=%s.", group_id, group_name, self.settings.bot_key)
                    except Exception as exc:
                        LOGGER.warning("Cannot leave unauthorized group %s: %s", group_id, exc)
                    return
                if not getattr(self.settings, "auto_register_discovered_groups", False):
                    LOGGER.info(
                        "Ignored discovered group %s (%s) for bot_key=%s because auto_register_discovered_groups is disabled.",
                        group_id,
                        group_name,
                        self.settings.bot_key,
                    )
                    return
                payload = {
                    "bot_key": self.settings.bot_key,
                    "group_id": group_id,
                    "group_name": group_name,
                    "notes": note,
                    "enabled": True,
                }
                self.store.insert("groups", payload)
        except Exception as exc:
            LOGGER.info("Cannot sync discovered group %s: %s", group_id, exc)

    def handle_new_members(self, message):
        for user in message.new_chat_members or []:
            if getattr(user, "is_bot", False) and not self.bot_allowed(message.chat.id, user):
                if self.setting_bool(message.chat.id, "remove_unknown_bots", True):
                    try:
                        self.bot.ban_chat_member(message.chat.id, user.id)
                        LOGGER.info("Removed unknown bot %s from chat %s", user.id, message.chat.id)
                    except Exception as exc:
                        LOGGER.info("Cannot remove bot %s from %s: %s", user.id, message.chat.id, exc)
                continue
            if self.admin_exempt(message.chat.id, getattr(user, "id", None)):
                continue

            # Record join time for New Member Probation
            if hasattr(user, "id"):
                self.state.record_member_join(message.chat.id, user.id)

            # Check Anti-Raid / Join Burst
            if self.setting_bool(message.chat.id, "anti_raid_enabled", True):
                threshold = self.setting_int(message.chat.id, "anti_raid_threshold", 5)
                window = self.setting_int(message.chat.id, "anti_raid_window_seconds", 30)
                join_count = self.state.add_chat_join(message.chat.id, window)
                if join_count >= threshold:
                    LOGGER.warning("Anti-Raid triggered in chat %s: %s joins in %ss", message.chat.id, join_count, window)
                    self.handle_raid_detected(message.chat.id, user)
                    continue

            self.start_verification(message.chat.id, user)
            self.detect_bio_link(message.chat.id, user)

    def handle_policy(self, message):
        self.send_policy(message.chat.id, message.message_id)

    def handle_policy_text(self, message):
        self.send_policy(message.chat.id, message.message_id)

    def handle_reload_command(self, message):
        if hasattr(self.store, "clear_cache"):
            self.store.clear_cache()
        else:
            self.store._cache.clear()
        self._ensure_caches()
        with self._cache_lock:
            self._admin_cache.clear()
            self._member_cache.clear()
            self._username_cache.clear()
        self.safe_reply(message, "Đã tải lại cấu hình và làm mới bộ nhớ đệm.")

    def handle_warn_command(self, message):
        target_id = self.target_user_id(message)
        if not target_id:
            self.safe_reply(message, "Hãy reply thành viên cần cảnh báo hoặc ghi /warn <user_id>.")
            return
        target_user = getattr(getattr(message, "reply_to_message", None), "from_user", None)
        count = self.warn_user(
            message.chat.id,
            target_id,
            reason=self.command_reason(message),
            user=target_user,
            actor_user_id=getattr(message.from_user, "id", ""),
            trigger="admin_command",
        )
        self.safe_reply(message, f"Đã cảnh báo user {target_id}. Tổng cảnh báo: {count}.")

    def handle_ban_command(self, message):
        target_id = self.target_user_id(message)
        if not target_id:
            self.safe_reply(message, "Hãy reply thành viên cần cấm hoặc ghi /ban <user_id>.")
            return
        self.ban_user(
            message.chat.id,
            target_id,
            reason=self.command_reason(message) or "Admin command",
            actor_user_id=getattr(message.from_user, "id", ""),
            trigger="admin_command",
        )
        self.safe_reply(message, f"Đã cấm user {target_id}.")

    def is_user_banned_or_handled(self, chat_id, user_id):
        if not user_id:
            return False
        key = (int(chat_id), int(user_id))
        now = time()
        last_banned = getattr(self, "_recently_banned_users", {}).get(key)
        # Drop only in-flight messages queued within 15 seconds of the ban event
        if last_banned and (now - last_banned < 15):
            return True
        if last_banned and (now - last_banned >= 15):
            self._recently_banned_users.pop(key, None)
        return False

    def mark_user_banned(self, chat_id, user_id):
        key = (int(chat_id), int(user_id))
        if not hasattr(self, "_recently_banned_users"):
            self._recently_banned_users = {}
        self._recently_banned_users[key] = time()

    def clear_user_banned(self, chat_id, user_id):
        key = (int(chat_id), int(user_id))
        if hasattr(self, "_recently_banned_users"):
            self._recently_banned_users.pop(key, None)

    def handle_unban_command(self, message):
        target_id = self.target_user_id(message)
        if not target_id:
            self.safe_reply(message, "Hãy ghi /unban <user_id>.")
            return
        try:
            self.bot.unban_chat_member(message.chat.id, target_id, only_if_banned=True)
            self.clear_user_banned(message.chat.id, target_id)
            self.state.reset_warnings(message.chat.id, target_id)
            self.record_member_moderation_state(
                message.chat.id,
                target_id,
                "normal",
                reason="Admin command",
                actor_user_id=getattr(message.from_user, "id", ""),
                trigger="admin_command",
            )
            self.audit(
                message.chat.id,
                "unban",
                target_user_id=target_id,
                actor_user_id=getattr(message.from_user, "id", ""),
                details=self.audit_details(reason="Admin command", trigger="admin_command", member_status="normal"),
            )
            self.safe_reply(message, f"Đã bỏ cấm user {target_id}.")
        except Exception as exc:
            self.safe_reply(message, f"Không thể bỏ cấm: {exc}")

    def handle_check_bio_command(self, message):
        target_id = self.target_user_id(message)
        if not target_id:
            self.safe_reply(message, "Hãy reply thành viên cần quét bio hoặc ghi /checkbio <user_id>.")
            return

        user = getattr(getattr(message, "reply_to_message", None), "from_user", None)
        if not user or user.id != target_id:
            user = type("BioTarget", (), {"id": target_id, "is_bot": False, "first_name": str(target_id)})()

        has_link = self.detect_bio_link(message.chat.id, user, force=True, notify=True)
        if has_link:
            self.safe_reply(message, f"User {target_id} vẫn có link Telegram trong bio, đã bị cấm chat.")
            return

        self.restore_chat_permissions(message.chat.id, target_id)
        self.safe_reply(message, f"Bio user {target_id} đã sạch, đã mở chat lại.")

    def handle_debug_group_command(self, message):
        bot_user = self.bot.get_me()
        try:
            bot_member = self.bot.get_chat_member(message.chat.id, bot_user.id)
        except Exception as exc:
            self.safe_reply(message, f"Không đọc được quyền bot trong group này: {exc}")
            return

        lines = [
            "Debug group:",
            f"chat_id: {message.chat.id}",
            f"bot_id: {bot_user.id}",
            f"bot_status: {getattr(bot_member, 'status', '-')}",
            f"can_delete_messages: {getattr(bot_member, 'can_delete_messages', '-')}",
            f"can_restrict_members: {getattr(bot_member, 'can_restrict_members', '-')}",
            f"moderation_enabled: {self.setting_bool(message.chat.id, 'moderation_enabled', True)}",
            f"delete_system_messages: {self.setting_bool(message.chat.id, 'delete_system_messages', True)}",
            f"delete_messages_from_bots: {self.setting_bool(message.chat.id, 'delete_messages_from_bots', True)}",
            f"spam_max_messages: {self.setting_int(message.chat.id, 'spam_max_messages', 6)}",
            f"spam_window_seconds: {self.setting_int(message.chat.id, 'spam_window_seconds', 12)}",
            f"delete_forwarded_messages: {self.setting_bool(message.chat.id, 'delete_forwarded_messages', True)}",
            f"delete_inline_keyboard_messages: {self.setting_bool(message.chat.id, 'delete_inline_keyboard_messages', True)}",
            f"scan_bio_links: {self.setting_bool(message.chat.id, 'scan_bio_links', True)}",
            f"bio_link_delete_message: {self.setting_bool(message.chat.id, 'bio_link_delete_message', True)}",
        ]
        self.safe_reply(message, "\n".join(lines))

    def handle_group_message(self, message):
        from_user = getattr(message, "from_user", None)
        if not self.moderation_enabled(message.chat.id):
            return
        if from_user and self.is_user_banned_or_handled(message.chat.id, from_user.id):
            self.safe_delete(message, "already_banned_leftover")
            return
        if self.is_automatic_forward_allowed(message):
            self.mark_member_activity(message)
            return
        if self.is_anonymous_admin_message(message):
            self.state.mark_activity(message.chat.id)
            return
        if self.detect_anonymous_channel(message):
            return
        if from_user and self.admin_exempt(message.chat.id, from_user.id):
            self.mark_member_activity(message)
            return
        if self.detect_emoji_spam(message):
            return
        if self.detect_inline_keyboard(message):
            return
        if self.detect_zero_width_bypass(message):
            return
        if from_user and self.detect_new_member_probation_violation(message):
            return
        if from_user and self.handle_verification_answer(message):
            return
        if not from_user:
            self.state.mark_activity(message.chat.id)
            if self.detect_forward(message):
                return
            return
        via_bot = getattr(message, "via_bot", None)
        if via_bot and getattr(via_bot, "is_bot", False):
            if self.setting_bool(message.chat.id, "delete_messages_from_bots", True) and not self.bot_allowed(message.chat.id, via_bot):
                self.safe_delete(message, "bot_message")
            return
        if getattr(message.from_user, "is_bot", False):
            if self.setting_bool(message.chat.id, "delete_messages_from_bots", True) and not self.bot_allowed(message.chat.id, message.from_user):
                self.safe_delete(message, "bot_message")
            return

        self.mark_member_activity(message)

        if self.detect_bio_link(message.chat.id, message.from_user):
            if self.setting_bool(message.chat.id, "bio_link_delete_message", True):
                bio = self.get_user_bio(message.from_user.id)
                self.delete_violation_message(
                    message,
                    "bio_link",
                    reason_label="Bio có link Telegram",
                    bio_link=self.extract_bio_link(bio),
                    bio_text=self.truncate_text(bio, 500),
                )
            return
        if self.detect_duplicate_message(message):
            return
        if self.detect_spam(message):
            return
        if self.detect_content_spam(message):
            return
        if self.detect_hidden_links_and_mentions(message):
            return
        if self.detect_blacklisted_link(message):
            return
        if self.detect_forbidden_keyword(message):
            return
        if self.detect_forward(message):
            return

    def mark_member_activity(self, message):
        user = getattr(message, "from_user", None)
        if not user:
            self.state.mark_activity(message.chat.id)
            return
        display_name = " ".join(
            part for part in (
                getattr(user, "first_name", ""),
                getattr(user, "last_name", ""),
            )
            if part
        ).strip()
        self.state.mark_activity(
            message.chat.id,
            getattr(user, "id", None),
            username=getattr(user, "username", "") or "",
            display_name=display_name,
        )

    def is_command_message(self, message):
        text = (getattr(message, "text", None) or "").strip()
        if not text.startswith("/"):
            return False
        token = text.split(maxsplit=1)[0]
        cmd = token.lstrip("/").split("@", 1)[0].strip().lower()
        return cmd in self.KNOWN_COMMANDS

    def is_anonymous_admin_message(self, message):
        sender_chat = getattr(message, "sender_chat", None)
        if not sender_chat:
            return False
        # Chỉ bỏ qua khi đúng anonymous admin của chính group hiện tại.
        # Nếu sender_chat là channel/group bên ngoài thì vẫn phải đi qua luồng kiểm duyệt.
        return getattr(sender_chat, "id", None) == getattr(message.chat, "id", None)

    def admin_exempt(self, chat_id, user_id):
        if not user_id or not self.setting_bool(chat_id, "exempt_admins", True):
            return False
        return self.is_admin(chat_id, user_id)

    def detect_anonymous_channel(self, message):
        sender_chat = getattr(message, "sender_chat", None)
        if not sender_chat:
            return False
        # Anonymous admin of this exact group is allowed
        if getattr(sender_chat, "id", None) == getattr(message.chat, "id", None):
            return False
        if not self.setting_bool(message.chat.id, "block_anonymous_channels", True):
            return False

        action = self.setting(message.chat.id, "anonymous_channel_action", "ban").strip().lower()
        reason = "Chặn gửi tin dưới danh nghĩa Kênh nặc danh (Sender Chat)."
        self.delete_violation_message(
            message,
            "anonymous_channel",
            reason_label=reason,
            sender_chat_id=sender_chat.id,
            sender_chat_title=getattr(sender_chat, "title", ""),
            sender_chat_username=getattr(sender_chat, "username", ""),
            action=action,
        )
        if action == "ban":
            try:
                self.bot.ban_chat_sender_chat(message.chat.id, sender_chat.id)
                LOGGER.info("Banned sender_chat %s in chat %s", sender_chat.id, message.chat.id)
            except Exception as exc:
                LOGGER.info("Cannot ban sender_chat %s in chat %s: %s", sender_chat.id, message.chat.id, exc)
        return True

    def detect_new_member_probation_violation(self, message):
        user = getattr(message, "from_user", None)
        if not user or getattr(user, "is_bot", False):
            return False
        probation_seconds = self.setting_int(message.chat.id, "new_member_probation_seconds", 300)
        if probation_seconds <= 0:
            return False
        join_time = self.state.get_member_join_time(message.chat.id, user.id)
        if not join_time:
            return False
        now = time()
        if now - join_time > probation_seconds:
            return False

        block_media = self.setting_bool(message.chat.id, "new_member_probation_block_media", False)
        has_media = block_media and getattr(message, "content_type", "") in {
            "photo", "video", "document", "audio", "voice", "video_note", "sticker", "animation", "contact"
        }
        has_link = bool(self.URL_PATTERN.search(self.message_text(message)))
        is_forward = bool(getattr(message, "forward_date", None) or getattr(message, "forward_from", None) or getattr(message, "forward_from_chat", None))

        if has_media or has_link or is_forward:
            violation_type = "media" if has_media else "link" if has_link else "forward"
            remaining = int((probation_seconds - (now - join_time)) / 60) + 1
            reason = f"Thành viên mới trong thời gian thử thách ({remaining} phút còn lại)."
            self.delete_violation_message(
                message,
                f"new_member_probation:{violation_type}",
                reason_label=reason,
                join_time=join_time,
                probation_seconds=probation_seconds,
            )
            self.apply_action(message, "warn", reason, trigger="new_member_probation")
            return True
        return False

    def detect_zero_width_bypass(self, message):
        if not self.setting_bool(message.chat.id, "block_zero_width_space", True):
            return False
        text = self.message_text(message)
        if not text:
            return False
        threshold = self.setting_int(message.chat.id, "zero_width_threshold", 5)
        count = count_zero_width_chars(text)
        if count >= threshold:
            reason = f"Chứa {count} ký tự tàng hình / Zero-Width Space để lách luật."
            self.delete_violation_message(
                message,
                "zero_width_space_bypass",
                reason_label=reason,
                invisible_char_count=count,
            )
            self.apply_action(message, "warn", reason, trigger="zero_width_bypass")
            return True
        return False

    def handle_raid_detected(self, chat_id, user):
        action = self.setting(chat_id, "anti_raid_action", "kick").strip().lower()
        reason = "Phát hiện cuộc tấn công tham gia hàng loạt (Anti-Join Raid / Panic Mode)."
        if user and hasattr(user, "id"):
            try:
                if action == "ban":
                    self.bot.ban_chat_member(chat_id, user.id)
                else:
                    self.bot.ban_chat_member(chat_id, user.id)
                    self.bot.unban_chat_member(chat_id, user.id)
            except Exception as exc:
                LOGGER.info("Cannot %s raid user %s in %s: %s", action, user.id, chat_id, exc)
        self.audit(
            chat_id,
            "anti_raid_lockdown",
            target_user_id=str(getattr(user, "id", "")),
            details={"reason": reason, "action_taken": action},
        )

    def detect_spam(self, message):
        limit = self.setting_int(message.chat.id, "spam_max_messages", 6)
        window = self.setting_int(message.chat.id, "spam_window_seconds", 12)
        if limit <= 0 or window <= 0:
            return False
        count = self.state.add_user_message(message.chat.id, message.from_user.id, window)
        if count <= limit:
            return False
        self.delete_violation_message(message, "spam", reason_label="Spam quá ngưỡng")
        if self.is_user_banned_or_handled(message.chat.id, message.from_user.id):
            return True
        action = self.setting(message.chat.id, "spam_action", "warn")
        self.apply_action(message, action, "Gửi quá nhiều tin trong thời gian ngắn.")
        return True

    def detect_duplicate_message(self, message):
        if not self.setting_bool(message.chat.id, "duplicate_message_enabled", True):
            return False

        fingerprint = self.duplicate_fingerprint(message)
        if not fingerprint:
            return False

        limit = self.setting_int(message.chat.id, "duplicate_message_max_count", 4)
        window = self.setting_int(message.chat.id, "duplicate_message_window_seconds", 120)
        if limit <= 0 or window <= 0:
            return False

        count = self.state.add_user_duplicate_message(message.chat.id, message.from_user.id, fingerprint, window)
        if count < limit:
            return False

        self.delete_violation_message(message, "duplicate_message", reason_label="Tin nhắn trùng lặp nhiều lần")
        action = self.setting(message.chat.id, "duplicate_message_action", "delete")
        reason = self.setting(
            message.chat.id,
            "duplicate_message_reason",
            "Gửi nội dung hoặc sticker giống nhau nhiều lần.",
        )
        self.apply_action(message, action, reason)
        return True

    def duplicate_fingerprint(self, message):
        content_type = getattr(message, "content_type", "")
        if content_type == "text":
            text = normalize_text(getattr(message, "text", "") or "")
            if len(text) < 15 or len(text.split()) < 3:
                return ""
            return f"text:{text}"
        if content_type == "sticker":
            sticker = getattr(message, "sticker", None)
            unique_id = getattr(sticker, "file_unique_id", None) or getattr(sticker, "file_id", None)
            return f"sticker:{unique_id}" if unique_id else ""
        return ""

    def _seen_media_group(self, chat_id, user_id, media_group_id, window_seconds):
        if not media_group_id:
            return False
        self._ensure_caches()
        now = time()
        key = (str(chat_id), str(user_id), str(media_group_id))
        with self._cache_lock:
            expired = [k for k, exp in self._media_group_cache.items() if exp <= now]
            for k in expired:
                self._media_group_cache.pop(k, None)
            if key in self._media_group_cache:
                return True
            self._media_group_cache[key] = now + max(10, int(window_seconds))
            return False

    def detect_content_spam(self, message):
        content_type = getattr(message, "content_type", "")
        if content_type not in {"sticker", "animation", "photo", "video", "video_note", "voice", "document"}:
            return False

        limit = self.setting_int(message.chat.id, f"{content_type}_spam_max_messages", None)
        if limit is None:
            limit = self.setting_int(message.chat.id, "media_spam_max_messages", 5)
        window = self.setting_int(message.chat.id, "media_spam_window_seconds", 10)
        if limit <= 0 or window <= 0:
            return False

        media_group_id = getattr(message, "media_group_id", None)
        if self._seen_media_group(message.chat.id, message.from_user.id, media_group_id, window):
            return False

        count = self.state.add_user_content_message(message.chat.id, message.from_user.id, content_type, window)
        if count <= limit:
            return False

        self.delete_violation_message(message, f"{content_type}_spam", reason_label=f"Gửi quá nhiều {content_type}")
        action = self.setting(message.chat.id, "media_spam_action", "warn")
        reason = f"Gửi quá nhiều {content_type} trong thời gian ngắn."
        if action == "restrict":
            self.restrict_user_for_spam(message.chat.id, message.from_user.id, reason=reason, trigger=f"{content_type}_spam")
            self.notify_temporary_restrict(message.chat.id, message.from_user, reason)
            return True

        self.apply_action(message, action, reason)
        return True

    def detect_forbidden_keyword(self, message):
        text = self.message_text(message)
        if not text:
            return False
        normalized = normalize_text(text)
        for row in self.store.enabled_rows("keywords"):
            raw_keyword = row.get("keyword") or row.get("word")
            if not raw_keyword:
                continue
            match_type = (row.get("match") or "contains").strip().lower()

            # Hỗ trợ danh sách từ khóa phân tách bằng dấu phẩy hoặc xuống dòng
            # ví dụ người dùng nhập: "ib, inbox, i.b, i_b, inb, in box"
            terms = [t.strip() for t in re.split(r"[\n,]+", str(raw_keyword)) if t.strip()]
            if match_type == "regex" and len(terms) <= 1:
                terms = [str(raw_keyword).strip()]

            matched = False
            matched_term = ""
            for term in terms:
                if not term:
                    continue
                if match_type == "regex":
                    try:
                        if re.search(term, normalized, re.IGNORECASE) or re.search(term, text, re.IGNORECASE):
                            matched = True
                            matched_term = term
                            break
                    except Exception:
                        pass
                else:
                    norm_term = normalize_text(term)
                    if not norm_term:
                        continue
                    # Đối với từ quá ngắn (<= 3 ký tự như "ib", "dm"), bắt buộc khớp theo ranh giới từ để tránh nhận diện nhầm bên trong từ khác
                    if len(norm_term) <= 3:
                        pattern = r"(?<![a-z0-9])" + re.escape(norm_term) + r"(?![a-z0-9])"
                        if re.search(pattern, normalized):
                            matched = True
                            matched_term = term
                            break
                    else:
                        if norm_term in normalized:
                            matched = True
                            matched_term = term
                            break

            if matched:
                action = row.get("action") or "warn"
                reason = row.get("reason") or "Từ khóa cấm."
                self.delete_violation_message(
                    message,
                    f"keyword:{matched_term}:before_{action}",
                    reason_label=reason,
                    matched_keyword=matched_term,
                    matched_keyword_raw=raw_keyword,
                    keyword_rule_id=row.get("id"),
                    match_type=match_type,
                    rule_action=action,
                )
                self.apply_action(message, action, reason, trigger="keyword")
                return True
        return False

    def detect_blacklisted_link(self, message):
        text = self.message_text(message)
        if not text:
            return False
        domains = self.message_domains(text)
        if not domains:
            return False
        for domain in domains:
            for row in self.store.enabled_rows("domain_blacklist"):
                blocked = (row.get("domain") or "").lower().strip()
                if blocked and (domain == blocked or domain.endswith("." + blocked)):
                    action = row.get("action") or "delete"
                    reason = row.get("notes") or "Link scam/phishing bị chặn."
                    self.delete_violation_message(
                        message,
                        f"domain:{domain}:before_{action}",
                        reason_label=reason,
                        blocked_domain=domain,
                        rule_action=action,
                    )
                    self.apply_action(message, action, reason, trigger="domain_blacklist")
                    return True
            for row in self.store.enabled_rows("link_shorteners"):
                blocked = (row.get("domain") or "").lower().strip()
                if blocked and (domain == blocked or domain.endswith("." + blocked)):
                    action = row.get("action") or "warn"
                    reason = row.get("notes") or "Không dùng link rút gọn trong nhóm."
                    self.delete_violation_message(
                        message,
                        f"shortener:{domain}:before_{action}",
                        reason_label=reason,
                        blocked_domain=domain,
                        rule_action=action,
                    )
                    self.apply_action(message, action, reason, trigger="link_shortener")
                    return True
        return False

    def detect_hidden_links_and_mentions(self, message):
        if not self.setting_bool(message.chat.id, "scan_hidden_links", True):
            return False

        entities = []
        entities.extend(getattr(message, "entities", None) or [])
        entities.extend(getattr(message, "caption_entities", None) or [])
        if not entities:
            return False

        matched = []
        current_group_usernames = self.current_scope_usernames(message.chat.id)
        known_bot_usernames = self.known_bot_usernames()
        known_group_usernames = self.known_group_usernames(message.chat.id)
        for entity in entities:
            entity_type = (getattr(entity, "type", "") or "").strip().lower()
            if entity_type not in {"text_link", "text_mention", "mention", "url"}:
                continue

            detail = {"entity_type": entity_type}
            if entity_type in {"text_link", "url"}:
                if not self.setting_bool(message.chat.id, "scan_text_link", True) and not self.setting_bool(message.chat.id, "scan_hidden_links", True):
                    continue
                url = getattr(entity, "url", "") or self.entity_text(message, entity) or ""
                if not url:
                    continue
                url_clean = url.lower().strip()
                is_internal = any(uname and uname in url_clean for uname in current_group_usernames | known_bot_usernames)
                if is_internal:
                    continue
                detail["entity_url"] = url
                detail["rule_action"] = self.setting(message.chat.id, "text_link_action", self.setting(message.chat.id, "hidden_link_action", "warn"))
                matched.append(detail)
                continue
            elif entity_type == "text_mention":
                if not self.setting_bool(message.chat.id, "scan_text_mention", True):
                    continue
                user = getattr(entity, "user", None)
                if not user:
                    continue
                # Cho phép tag thành viên có mặt trong group
                if self.setting_bool(message.chat.id, "allow_in_group_mentions", True) and self.is_chat_member(message.chat.id, getattr(user, "id", None)):
                    continue
                detail["entity_user_id"] = getattr(user, "id", "")
                detail["entity_user_username"] = getattr(user, "username", "")
                detail["entity_user_is_bot"] = getattr(user, "is_bot", False)
                detail["rule_action"] = self.setting(message.chat.id, "text_mention_action", self.setting(message.chat.id, "hidden_link_action", "warn"))
                matched.append(detail)
                continue

            mention_name = self.normalize_mention_name(self.entity_text(message, entity))
            if not mention_name:
                continue
            detail["entity_mention"] = mention_name
            # Cho phép tag thành viên có mặt trong group
            if self.setting_bool(message.chat.id, "allow_in_group_mentions", True) and self.is_username_in_group(message.chat.id, mention_name):
                continue
            detail["matched_target"] = self.resolve_mention_target(message.chat.id, mention_name)
            detail["rule_action"] = self.setting(message.chat.id, "hidden_link_action", "warn")
            matched.append(detail)

        if not matched:
            return False

        reason = self.setting(
            message.chat.id,
            "hidden_link_reason",
            "Không được gắn link ẩn hoặc spam tag kênh/group/người dùng bên ngoài.",
        )
        action = self.setting(message.chat.id, "hidden_link_action", "warn")
        self.delete_violation_message(
            message,
            "hidden_link_or_mention",
            reason_label="Link/mention ẩn hoặc tag ngoài nhóm",
            matched_entities=json.dumps(matched, ensure_ascii=False),
        )
        for item in matched:
            self.apply_action(message, item.get("rule_action") or action, reason, trigger="hidden_link_or_mention")
            break
        return True

    def message_domains(self, text):
        domains = []
        for match in self.URL_PATTERN.findall(text or ""):
            url = match if "://" in match else f"https://{match}"
            domain = (urlparse(url).hostname or "").lower().lstrip("www.")
            if domain:
                domains.append(domain)
        return domains

    def entity_text(self, message, entity):
        text = self.message_text(message) or getattr(message, "caption", "") or ""
        offset = getattr(entity, "offset", None)
        length = getattr(entity, "length", None)
        if offset is None or length is None:
            return ""
        try:
            return text[int(offset): int(offset) + int(length)]
        except Exception:
            return ""

    def normalize_mention_name(self, value):
        text = normalize_text(value or "")
        if text.startswith("@"):
            text = text[1:]
        return text.strip()

    def current_scope_usernames(self, chat_id):
        usernames = set()
        scope_chat_id = str(chat_id)
        for table in ("member_roles", "admins"):
            for row in self.store.rows(table):
                row_scope = str(row.get("chat_id") or row.get("group_id") or "").strip()
                if row_scope and row_scope != scope_chat_id:
                    continue
                username = self.normalize_mention_name(row.get("username") or row.get("target_username") or "")
                if username:
                    usernames.add(username)
        return usernames

    def known_bot_usernames(self):
        usernames = set()
        for row in self.store.rows("bots"):
            username = self.normalize_mention_name(row.get("username") or row.get("bot_username") or "")
            if username:
                usernames.add(username)
        return usernames

    def known_group_usernames(self, chat_id):
        usernames = set()
        scope_chat_id = str(chat_id)
        for row in self.store.rows("groups"):
            username = self.normalize_mention_name(row.get("group_username") or row.get("username") or "")
            if not username:
                continue
            row_scope = str(row.get("group_id") or row.get("chat_id") or "").strip()
            if row_scope and row_scope == scope_chat_id:
                continue
            usernames.add(username)
        return usernames

    def is_chat_member(self, chat_id, user_id):
        if not user_id:
            return False
        try:
            user_id = int(user_id)
            chat_id = int(chat_id)
        except Exception:
            return False

        cache_key = (chat_id, user_id)
        now = time()
        cached = self._member_cache.get(cache_key)
        if cached and (now - cached[1] < 300):
            return cached[0]

        # 1. Local state active users
        chat_active = self.state.active_users.get(chat_id, {})
        if user_id in chat_active:
            self._member_cache[cache_key] = (True, now)
            return True

        # 2. Check Telegram API
        try:
            member = self.bot.get_chat_member(chat_id, user_id)
            status = getattr(member, "status", "")
            is_in = status in {"creator", "administrator", "member", "restricted"}
            self._member_cache[cache_key] = (is_in, now)
            return is_in
        except Exception:
            self._member_cache[cache_key] = (False, now)
            return False

    def is_username_in_group(self, chat_id, username):
        norm_name = self.normalize_mention_name(username)
        if not norm_name:
            return False

        try:
            chat_id = int(chat_id)
        except Exception:
            return False

        cache_key = (chat_id, norm_name)
        now = time()
        cached = self._username_cache.get(cache_key)
        if cached and (now - cached[1] < 300):
            return cached[0]

        # 1. Current scope (admins & member roles)
        if norm_name in self.current_scope_usernames(chat_id):
            self._username_cache[cache_key] = (True, now)
            return True

        # 2. Bot usernames (mentioning bot itself is fine)
        if norm_name in self.known_bot_usernames():
            self._username_cache[cache_key] = (True, now)
            return True

        # 3. Memory tracking in state
        chat_active = self.state.active_users.get(chat_id, {})
        for uinfo in chat_active.values():
            if self.normalize_mention_name(uinfo.get("username", "")) == norm_name:
                self._username_cache[cache_key] = (True, now)
                return True

        # 4. Database analytics_member_activity for this chat
        for row in self.store.rows("analytics_member_activity"):
            if str(row.get("chat_id") or "") == str(chat_id):
                if self.normalize_mention_name(row.get("username") or "") == norm_name:
                    self._username_cache[cache_key] = (True, now)
                    return True

        # 5. Check Telegram API: resolve username
        try:
            target_chat = self.bot.get_chat(f"@{norm_name}")
            chat_type = getattr(target_chat, "type", "")
            if chat_type in {"channel", "supergroup", "group"}:
                # External channel or group -> NOT a member!
                self._username_cache[cache_key] = (False, now)
                return False
            if chat_type == "private":
                is_member = self.is_chat_member(chat_id, target_chat.id)
                self._username_cache[cache_key] = (is_member, now)
                return is_member
        except Exception:
            pass

        self._username_cache[cache_key] = (False, now)
        return False

    def resolve_mention_target(self, chat_id, mention_name):
        norm_name = self.normalize_mention_name(mention_name)
        if norm_name in self.known_bot_usernames():
            return "bot"
        if norm_name in self.known_group_usernames(chat_id):
            return "group"
        try:
            target_chat = self.bot.get_chat(f"@{norm_name}")
            t = getattr(target_chat, "type", "")
            if t == "channel":
                return "channel"
            if t in {"group", "supergroup"}:
                return "group"
        except Exception:
            pass
        return "external"

    def detect_forward(self, message):
        forwarded, forward_flags = self.forward_detection_flags(message)
        if not forwarded:
            return False
        if self.is_automatic_forward_allowed(message):
            return False

        # Chế độ: Chặn toàn bộ forward
        if self.setting_bool(message.chat.id, "delete_forwarded_messages", True) and not self.setting_bool(message.chat.id, "allow_forward_messages", False):
            self.delete_violation_message(
                message,
                "forwarded_message",
                reason_label="Tin nhắn được forward",
                **self.forward_audit_details(message, forward_flags),
            )
            reason = self.setting(message.chat.id, "forward_warning_reason", "Không được forward video/bài vào nhóm.")
            action = (self.setting(message.chat.id, "forward_action", "warn") or "warn").strip().lower()
            self.apply_action(message, action, reason, trigger="forwarded_message")
            return True

        # Chế độ: Có kiểm soát nguồn forward
        if not self.forward_source_allowed(message):
            source = self.forward_source(message)
            allowed = self.forward_allowed_sources(message)
            allowed_text = ", ".join(sorted(allowed)) if allowed else "nguồn được phép"
            self.handle_forward_violation(
                message,
                f"Nguồn forward ({source}) không được phép. Chỉ chấp nhận nguồn: {allowed_text}.",
                forward_flags,
            )
            return True

        if not self.forward_content_allowed(message):
            allowed = self.forward_allowed_content_types(message)
            allowed_text = ", ".join(sorted(allowed)) if allowed else "không giới hạn"
            self.handle_forward_violation(
                message,
                f"Chỉ cho phép forward: {allowed_text}.",
                forward_flags,
            )
            return True

        spam_limit = self.setting_int(message.chat.id, "forward_spam_max_messages", 3)
        spam_window = self.setting_int(message.chat.id, "forward_spam_window_seconds", 30)
        if spam_limit > 0 and spam_window > 0:
            count = self.state.add_user_forward_message(message.chat.id, message.from_user.id, spam_window)
            if count > spam_limit:
                self.handle_forward_violation(
                    message,
                    f"Forward quá nhanh ({count}/{spam_limit} trong {spam_window} giây).",
                    forward_flags,
                )
                return True

        return False

    def forward_from_bot(self, message):
        origin = getattr(message, "forward_origin", None)
        sender_user = getattr(origin, "sender_user", None) or getattr(message, "forward_from", None)
        sender_chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None) or getattr(message, "forward_from_chat", None)
        if getattr(message, "via_bot", None):
            return True
        if getattr(sender_user, "is_bot", False):
            return True
        if getattr(sender_chat, "type", "") == "bot":
            return True
        return False

    def forward_source(self, message):
        origin = getattr(message, "forward_origin", None)
        sender_user = getattr(origin, "sender_user", None) or getattr(message, "forward_from", None)
        sender_chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None) or getattr(message, "forward_from_chat", None)
        if getattr(message, "via_bot", None) or getattr(sender_user, "is_bot", False) or getattr(sender_chat, "type", "") == "bot":
            return "bot"
        chat_type = str(getattr(sender_chat, "type", "") or "").lower()
        if chat_type == "channel":
            return "channel_public" if getattr(sender_chat, "username", None) else "channel_private"
        if chat_type in {"group", "supergroup"}:
            return "group_public" if getattr(sender_chat, "username", None) else "group_private"
        if getattr(sender_user, "id", None):
            return "user"
        if getattr(origin, "type", "") == "hidden_user" or getattr(message, "forward_sender_name", None):
            return "hidden_user"
        return "unknown"

    def forward_allowed_sources(self, message):
        raw = self.setting(message.chat.id, "forward_allowed_sources", "").strip()
        if not raw:
            # Mặc định khi bật có kiểm soát: cho phép bot, kênh công khai, nhóm công khai
            if self.setting_bool(message.chat.id, "allow_forward_messages", False):
                return {"bot", "channel_public", "group_public"}
            return set()
        aliases = {
            "channel": "channel_private",
            "channel_private": "channel_private",
            "channel_public": "channel_public",
            "group": "group_private",
            "group_private": "group_private",
            "group_public": "group_public",
            "user": "user",
            "bot": "bot",
            "hidden_user": "hidden_user",
            "kênh": "channel_private",
            "kênh riêng": "channel_private",
            "kênh công khai": "channel_public",
            "group riêng": "group_private",
            "group công khai": "group_public",
            "nguoi_dung": "user",
        }
        normalized = set()
        for item in raw.split(","):
            key = normalize_text(item).replace(" ", "_")
            if not key:
                continue
            normalized.add(aliases.get(key, key))
        return normalized

    def forward_allowed_content_types(self, message):
        raw = self.setting(message.chat.id, "forward_allowed_content_types", "").strip()
        if not raw:
            return set()
        aliases = {
            "anh": "photo",
            "ảnh": "photo",
            "image": "photo",
            "pic": "photo",
            "hinh": "photo",
            "video": "video",
            "gif": "animation",
            "sticker": "sticker",
            "doc": "document",
            "document": "document",
            "voice": "voice",
            "audio": "audio",
            "text": "text",
            "tin": "text",
            "note": "video_note",
            "video_note": "video_note",
        }
        normalized = set()
        for item in raw.split(","):
            key = normalize_text(item).replace(" ", "_")
            if not key:
                continue
            normalized.add(aliases.get(key, key))
        return normalized

    def forward_content_allowed(self, message):
        allowed = self.forward_allowed_content_types(message)
        if not allowed:
            return True
        content_type = (getattr(message, "content_type", "") or "").strip().lower()
        if content_type == "photo" and ("photo" in allowed or "image" in allowed):
            return True
        if content_type == "video" and "video" in allowed:
            return True
        if content_type == "animation" and ("gif" in allowed or "animation" in allowed):
            return True
        if content_type == "sticker" and "sticker" in allowed:
            return True
        if content_type == "document" and "document" in allowed:
            return True
        if content_type == "voice" and "voice" in allowed:
            return True
        if content_type == "audio" and "audio" in allowed:
            return True
        if content_type == "text" and "text" in allowed:
            return True
        if content_type == "video_note" and "video_note" in allowed:
            return True
        return content_type in allowed

    def forward_source_allowed(self, message):
        allowed = self.forward_allowed_sources(message)
        if not allowed:
            return True
        source = self.forward_source(message)
        return source in allowed

    def handle_forward_violation(self, message, reason, forward_flags=None):
        forward_flags = forward_flags or []
        self.delete_violation_message(
            message,
            "forwarded_message",
            reason_label="Tin nhắn chuyển tiếp không hợp lệ",
            **self.forward_audit_details(message, forward_flags),
        )
        count = self.state.add_forward_warning(message.chat.id, message.from_user.id)
        restrict_after = self.setting_int(message.chat.id, "forward_violation_restrict_after", 3)
        ban_after = self.setting_int(message.chat.id, "forward_violation_ban_after", 4)
        chat_id = message.chat.id
        user = message.from_user
        if ban_after and count >= ban_after:
            self.ban_user(chat_id, user.id, reason=reason, trigger="forwarded_message", actor_user_id=self.actor_for_system())
            self.state.reset_forward_warnings(chat_id, user.id)
            return
        if restrict_after and count >= restrict_after:
            self.restrict_user_for_spam(chat_id, user.id, reason=reason, trigger="forwarded_message")
            self.notify_temporary_restrict(chat_id, user, reason)
            self.audit(
                chat_id,
                "forward_restrict",
                target_user_id=user.id,
                actor_user_id=self.actor_for_system(),
                details=self.audit_details(reason=reason, forward_count=count, trigger="forwarded_message"),
            )
            return

        text = self.setting(chat_id, "forward_warning_text", "{mention} bạn đang gửi nội dung chuyển tiếp từ nguồn ngoài.\nLý do: {reason}\nCảnh báo: {count}/{limit}")
        mention = self.user_mention(user)
        try:
            sent = self.bot.send_message(
                chat_id,
                text.format(
                    mention=mention,
                    user_id=user.id,
                    reason=reason,
                    count=count,
                    limit=restrict_after or "-",
                ),
            )
            delete_after = self.setting_int(chat_id, "forward_warning_delete_seconds", 180)
            if delete_after > 0:
                self.delete_later(chat_id, sent.message_id, delete_after, "forward_warning")
        except Exception as exc:
            LOGGER.info("Cannot send forward warning in %s: %s", chat_id, exc)
        self.audit(
            chat_id,
            "forward_warn",
            target_user_id=user.id,
            actor_user_id=self.actor_for_system(),
            details=self.audit_details(reason=reason, forward_count=count, trigger="forwarded_message"),
        )
        return

    def forward_detection_flags(self, message):
        flags = []
        origin = getattr(message, "forward_origin", None)
        if origin:
            flags.append("forward_origin")
        if getattr(message, "is_automatic_forward", False):
            flags.append("is_automatic_forward")
        if getattr(message, "story", None):
            flags.append("story")
        if getattr(message, "external_reply", None):
            flags.append("external_reply")
        quote = getattr(message, "quote", None)
        if quote and (
            getattr(quote, "text", None)
            or getattr(quote, "position", None) is not None
            or getattr(quote, "is_manual", None) is not None
        ):
            flags.append("quote")
        return bool(flags), flags

    def is_automatic_forward_allowed(self, message):
        return bool(getattr(message, "is_automatic_forward", False)) and self.setting_bool(message.chat.id, "allow_automatic_forwards", True)

    @staticmethod
    def count_message_emojis(message):
        count = 0
        for field, entity_field in (("text", "entities"), ("caption", "caption_entities")):
            text = getattr(message, field, None) or ""
            # Telegram entity offsets are UTF-16 code units, not Python indices.
            encoded = bytearray(text.encode("utf-16-le"))
            spans = set()
            for entity in getattr(message, entity_field, None) or []:
                if getattr(entity, "type", None) == "custom_emoji":
                    start, length = entity.offset, entity.length
                    if start >= 0 and length > 0 and (start + length) * 2 <= len(encoded):
                        spans.add((start, length))
            for start, length in spans:
                encoded[start * 2:(start + length) * 2] = b" \x00" * length
            count += len(spans) + sum(1 for _ in emoji.analyze(
                encoded.decode("utf-16-le"), join_emoji=True
            ))
        return count

    def detect_emoji_spam(self, message):
        if not self.setting_bool(message.chat.id, "emoji_spam_enabled", True):
            return False
        limit = self.setting_int(message.chat.id, "emoji_spam_max_count", 12)
        if limit < 0:
            return False
        count = self.count_message_emojis(message)
        if count <= limit:
            return False
        self.delete_violation_message(
            message, "emoji_spam", reason_label=f"Spam emoji ({count}/{limit})",
            emoji_count=count, emoji_limit=limit,
        )
        return True

    def detect_inline_keyboard(self, message):
        if not self.setting_bool(message.chat.id, "delete_inline_keyboard_messages", True):
            return False
        markup = getattr(message, "reply_markup", None)
        buttons = markup.get("inline_keyboard") if isinstance(markup, dict) else (
            getattr(markup, "keyboard", None) or getattr(markup, "inline_keyboard", None)
        )
        if not buttons or not any(buttons):
            return False
        self.delete_violation_message(message, "inline_keyboard", reason_label="Tin nhắn có nút bấm")
        user = getattr(message, "from_user", None)
        if user and not getattr(user, "is_bot", False) and not getattr(message, "sender_chat", None):
            self.apply_action(message, self.setting(message.chat.id, "inline_keyboard_action", "warn"), "Không được gửi bài có nút bấm.", trigger="inline_keyboard")
        return True

    def detect_bio_link(self, chat_id, user, force=False, notify=True):
        if not self.setting_bool(chat_id, "scan_bio_links", True):
            return False
        if getattr(user, "is_bot", False):
            return False

        ttl_seconds = self.setting_int(chat_id, "bio_scan_cache_seconds", 3600)
        if not force and ttl_seconds > 0:
            cached = self.state.cached_bio_scan(chat_id, user.id, ttl_seconds)
            if cached is not None:
                if cached:
                    self.restrict_user_chat(chat_id, user.id)
                    if notify:
                        self.notify_bio_link_violation(chat_id, user)
                return cached

        bio = self.get_user_bio(user.id)
        bio_link = self.extract_bio_link(bio)
        has_link = bool(bio_link)
        self.state.set_bio_scan(chat_id, user.id, has_link)
        if not has_link:
            return False

        self.restrict_user_chat(chat_id, user.id)
        if notify:
            self.notify_bio_link_violation(chat_id, user)
        return True

    def get_user_bio(self, user_id):
        try:
            chat = self.bot.get_chat(user_id)
            return getattr(chat, "bio", "") or ""
        except Exception as exc:
            LOGGER.debug("Cannot read bio for user %s: %s", user_id, exc)
            return ""

    def restrict_user_chat(self, chat_id, user_id):
        seconds = self.setting_int(chat_id, "bio_link_restrict_seconds", 0)
        until_date = None
        if seconds > 0:
            until_date = datetime.now() + timedelta(seconds=seconds)
        permissions = telebot.types.ChatPermissions(
            can_send_messages=False,
            can_send_audios=False,
            can_send_documents=False,
            can_send_photos=False,
            can_send_videos=False,
            can_send_video_notes=False,
            can_send_voice_notes=False,
            can_send_polls=False,
            can_send_other_messages=False,
            can_add_web_page_previews=False,
        )
        try:
            self.bot.restrict_chat_member(
                chat_id,
                user_id,
                until_date=until_date,
                permissions=permissions,
                use_independent_chat_permissions=True,
            )
        except Exception as exc:
            LOGGER.info("Cannot restrict user %s in %s for bio link: %s", user_id, chat_id, exc)

    def restore_chat_permissions(self, chat_id, user_id):
        permissions = telebot.types.ChatPermissions(
            can_send_messages=True,
            can_send_audios=True,
            can_send_documents=True,
            can_send_photos=True,
            can_send_videos=True,
            can_send_video_notes=True,
            can_send_voice_notes=True,
            can_send_polls=True,
            can_send_other_messages=True,
            can_add_web_page_previews=True,
            can_invite_users=True,
        )
        try:
            self.bot.restrict_chat_member(
                chat_id,
                user_id,
                permissions=permissions,
                use_independent_chat_permissions=True,
            )
        except Exception as exc:
            LOGGER.info("Cannot restore permissions for user %s in %s: %s", user_id, chat_id, exc)

    def notify_bio_link_violation(self, chat_id, user):
        mention = self.user_mention(user)
        text = self.setting(
            chat_id,
            "bio_link_warning_text",
            "{mention} vui lòng gỡ link Telegram trong bio rồi liên hệ admin để mở chat lại.",
        )
        try:
            sent = self.bot.send_message(chat_id, text.format(mention=mention, user_id=user.id))
            delete_after = self.setting_int(chat_id, "bio_link_notice_delete_seconds", 30)
            if delete_after > 0:
                self.delete_later(chat_id, sent.message_id, delete_after, "bio_link_notice")
        except Exception as exc:
            LOGGER.info("Cannot notify bio violation in %s: %s", chat_id, exc)

    def user_mention(self, user):
        first_name = getattr(user, "first_name", None) or ""
        last_name = getattr(user, "last_name", None) or ""
        full_name = " ".join(part for part in (first_name, last_name) if part).strip()
        name = full_name or getattr(user, "username", None) or str(user.id)
        return f'<a href="tg://user?id={user.id}">{escape(str(name))}</a>'

    def restrict_user_for_spam(self, chat_id, user_id, reason="", actor_user_id="", trigger="automatic_rule"):
        seconds = self.setting_int(chat_id, "spam_restrict_seconds", 300)
        until_date_int = int((datetime.now() + timedelta(seconds=seconds)).timestamp()) if seconds > 0 else None
        until_date_dt = datetime.now() + timedelta(seconds=seconds) if seconds > 0 else None
        permissions = telebot.types.ChatPermissions(
            can_send_messages=False,
            can_send_other_messages=False,
            can_add_web_page_previews=False,
        )
        try:
            self.bot.restrict_chat_member(
                int(chat_id),
                int(user_id),
                until_date=until_date_int,
                permissions=permissions,
                use_independent_chat_permissions=True,
            )
            self.record_member_moderation_state(
                chat_id,
                user_id,
                "muted",
                reason=reason or "Tạm cấm chat theo luật tự động",
                actor_user_id=actor_user_id or self.actor_for_system(),
                until_at=until_date_dt.isoformat() if until_date_dt else "",
                trigger=trigger,
            )
            self.audit(
                chat_id,
                "restrict",
                target_user_id=user_id,
                actor_user_id=actor_user_id or self.actor_for_system(),
                details=self.audit_details(
                    reason=reason or "Tạm cấm chat theo luật tự động",
                    seconds=seconds,
                    until_date=until_date_dt.isoformat() if until_date_dt else "",
                    trigger=trigger,
                    member_status="muted",
                ),
            )
        except Exception as exc:
            LOGGER.error("Cannot restrict spammer %s in %s: %s", user_id, chat_id, exc)

    def notify_temporary_restrict(self, chat_id, user, reason):
        seconds = self.setting_int(chat_id, "spam_restrict_seconds", 300)
        minutes = max(1, seconds // 60)
        text = self.setting(
            chat_id,
            "spam_restrict_text",
            "🔇 {mention} bị tạm cấm chat trong {minutes} phút vì: {reason}",
        )
        try:
            sent = self.bot.send_message(
                chat_id,
                text.format(
                    mention=self.user_mention(user) if user else f"User {getattr(user, 'id', '')}",
                    user_id=getattr(user, "id", ""),
                    reason=reason,
                    minutes=minutes,
                ),
                parse_mode="HTML"
            )
            delete_after = self.setting_int(chat_id, "spam_notice_delete_seconds", 20)
            if delete_after > 0:
                self.delete_later(chat_id, sent.message_id, delete_after, "spam_notice")
        except Exception as exc:
            LOGGER.info("Cannot send spam restrict notice in %s: %s", chat_id, exc)

    def delete_later(self, chat_id, message_id, delay_seconds, reason):
        def worker():
            try:
                self.bot.delete_message(chat_id, message_id)
                LOGGER.info("Deleted delayed notice: chat_id=%s message_id=%s reason=%s", chat_id, message_id, reason)
            except Exception as exc:
                LOGGER.warning("Cannot delete delayed notice: chat_id=%s message_id=%s reason=%s error=%s", chat_id, message_id, reason, exc)

        timer = threading.Timer(delay_seconds, worker)
        timer.daemon = True
        timer.start()

    def extract_bio_link(self, bio):
        match = self.BIO_LINK_PATTERN.search(bio or "")
        return match.group(0) if match else ""

    def truncate_text(self, value, limit=1200):
        text = str(value or "")
        return text if len(text) <= limit else f"{text[:limit]}..."

    def audit_scalar(self, value):
        if value in (None, ""):
            return ""
        if hasattr(value, "isoformat"):
            try:
                return value.isoformat()
            except Exception:
                return str(value)
        return value

    def actor_for_system(self):
        return "bot"

    def record_member_moderation_state(
        self,
        chat_id,
        user_id,
        status,
        reason="",
        actor_user_id="",
        until_at="",
        trigger="",
        username="",
        display_name="",
        payload=None,
    ):
        now = datetime.utcnow().isoformat() + "Z"
        data = {
            "bot_key": self.settings.bot_key,
            "chat_id": str(chat_id),
            "user_id": str(user_id),
            "username": username,
            "display_name": display_name,
            "status": status,
            "reason": reason,
            "until_at": until_at or None,
            "updated_by": str(actor_user_id or self.actor_for_system()),
            "updated_at": now,
            "last_seen_at": now,
            "payload": {
                "trigger": trigger,
                **(payload or {}),
            },
        }
        if status != "normal":
            data["created_by"] = str(actor_user_id or self.actor_for_system())
        try:
            self.store.upsert("member_moderation_state", data, "bot_key,chat_id,user_id")
        except Exception as exc:
            LOGGER.warning("Cannot record member moderation state for bot %s chat %s user %s: %s", self.settings.bot_key, chat_id, user_id, exc)

    def audit_details(self, **values):
        cleaned = {key: value for key, value in values.items() if value not in (None, "")}
        return json.dumps(cleaned, ensure_ascii=False)

    def message_audit_details(self, message, reason, **extra):
        user = getattr(message, "from_user", None)
        text = self.message_text(message) or getattr(message, "caption", "") or ""
        return self.audit_details(
            reason=extra.pop("reason_label", None) or reason,
            deleted_text=self.truncate_text(text),
            message_id=getattr(message, "message_id", ""),
            message_type=getattr(message, "content_type", ""),
            from_user_id=getattr(user, "id", ""),
            from_username=getattr(user, "username", ""),
            from_name=" ".join(
                part for part in (
                    getattr(user, "first_name", ""),
                    getattr(user, "last_name", ""),
                )
                if part
            ),
            **extra,
        )

    def forward_audit_details(self, message, forward_flags=None):
        origin = getattr(message, "forward_origin", None)
        story = getattr(message, "story", None)
        story_chat = getattr(story, "chat", None)
        external_reply = getattr(message, "external_reply", None)
        quote = getattr(message, "quote", None)
        return {
            "forward_detected": "true",
            "forward_flags": ",".join(forward_flags or []),
            "forward_origin_type": getattr(origin, "type", ""),
            "forward_origin_chat_id": getattr(getattr(origin, "chat", None), "id", ""),
            "forward_origin_chat_title": getattr(getattr(origin, "chat", None), "title", ""),
            "forward_origin_message_id": getattr(origin, "message_id", ""),
            "forward_origin_sender_user_id": getattr(getattr(origin, "sender_user", None), "id", ""),
            "forward_origin_sender_chat_id": getattr(getattr(origin, "sender_chat", None), "id", ""),
            "is_automatic_forward": getattr(message, "is_automatic_forward", ""),
            "story_id": getattr(story, "id", ""),
            "story_date": self.audit_scalar(getattr(story, "date", "")),
            "story_chat_id": getattr(story_chat, "id", ""),
            "story_chat_title": getattr(story_chat, "title", ""),
            "story_chat_username": getattr(story_chat, "username", ""),
            "external_reply_present": "true" if external_reply else "",
            "external_reply_chat_id": getattr(getattr(external_reply, "chat", None), "id", ""),
            "external_reply_chat_title": getattr(getattr(external_reply, "chat", None), "title", ""),
            "external_reply_message_id": getattr(external_reply, "message_id", ""),
            "external_reply_origin_chat_id": getattr(getattr(getattr(external_reply, "origin", None), "chat", None), "id", ""),
            "external_reply_origin_message_id": getattr(getattr(external_reply, "origin", None), "message_id", ""),
            "quote_present": "true" if quote else "",
            "quote_text": self.truncate_text(getattr(quote, "text", ""), 350),
            "quote_position": getattr(quote, "position", ""),
        }

    def delete_violation_message(self, message, reason, **details):
        deleted = self.safe_delete(message, reason, audit_details=self.message_audit_details(message, reason, **details))
        retry_seconds = self.setting_int(message.chat.id, "violation_delete_retry_seconds", 2)
        if not deleted and retry_seconds > 0:
            self.delete_later(message.chat.id, message.message_id, retry_seconds, f"{reason}:retry")

    def get_or_load_warning_count(self, chat_id, user_id):
        current = self.state.get_warning(chat_id, user_id)
        if current > 0:
            return current
        chat_str = str(chat_id)
        user_str = str(user_id)
        for row in self.store.rows("member_moderation_state"):
            if str(row.get("chat_id") or "") == chat_str and str(row.get("user_id") or "") == user_str:
                if str(row.get("status") or "").lower() in {"banned", "kicked"}:
                    return 0
                payload = row.get("payload")
                if isinstance(payload, str):
                    try:
                        payload = json.loads(payload)
                    except Exception:
                        payload = {}
                if isinstance(payload, dict):
                    saved_count = payload.get("warning_count", 0)
                    try:
                        saved_count_int = int(saved_count)
                        if saved_count_int > 0:
                            self.state.set_warning(chat_id, user_id, saved_count_int)
                            return saved_count_int
                    except (ValueError, TypeError):
                        pass
        return 0

    def apply_action(self, message, action, reason, trigger="automatic_rule"):
        action = (action or "warn").strip().lower()
        from_user = getattr(message, "from_user", None)
        if not from_user:
            return
        if action in {"delete", "remove"}:
            return
        if action == "ban":
            self.ban_user(message.chat.id, from_user.id, reason=reason, trigger=trigger)
            return
        if action in {"mute", "restrict"}:
            self.restrict_user_for_spam(message.chat.id, from_user.id, reason=reason, trigger=trigger)
            self.notify_temporary_restrict(message.chat.id, from_user, reason)
            return
        if action == "kick":
            self.kick_user(message.chat.id, from_user.id, reason=reason, trigger=trigger)
            return
        if action == "warn":
            self.warn_user(message.chat.id, from_user.id, reason, user=from_user, trigger=trigger, send_notice=True)
            return

    def warn_user(self, chat_id, user_id, reason="", user=None, actor_user_id="", trigger="automatic_rule", send_notice=True):
        if self.is_user_banned_or_handled(chat_id, user_id):
            return 0
        if self.state.get_warning(chat_id, user_id) == 0:
            self.get_or_load_warning_count(chat_id, user_id)
        count = self.state.add_warning(chat_id, user_id)
        ban_after = self.setting_int(chat_id, "ban_after_warnings", 3)
        details = self.audit_details(reason=reason, warning_count=count, warning_limit=ban_after, trigger=trigger)

        # STAGE 3: Reach or exceed ban limit -> BAN USER
        if ban_after and count >= ban_after:
            self.ban_user(
                chat_id,
                user_id,
                reason=reason or "Đạt giới hạn cảnh báo vi phạm",
                actor_user_id=actor_user_id or self.actor_for_system(),
                trigger=trigger,
                warning_count=count,
                warning_limit=ban_after,
            )
            return count

        # STAGE 2: Repeated violation (violation 2+) -> MUTE / RESTRICT USER IMMEDIATELY
        if count >= 2:
            self.restrict_user_for_spam(chat_id, user_id, reason=reason, trigger=trigger)
            seconds = self.setting_int(chat_id, "spam_restrict_seconds", 300)
            minutes = max(1, seconds // 60)
            self.record_member_moderation_state(
                chat_id,
                user_id,
                "muted",
                reason=reason or "Tái phạm quy tắc nhóm",
                actor_user_id=actor_user_id or self.actor_for_system(),
                trigger=trigger,
                payload={"warning_count": count},
            )
            if send_notice and user:
                mention = self.user_mention(user)
                mute_text = (
                    f"🔇 {mention} đã bị <b>tạm cấm chat {minutes} phút</b> do tái phạm "
                    f"({count}/{ban_after}): {reason}.\n"
                    f"⚠️ <i>Nếu tiếp tục vi phạm khi hết cấm chat, bạn sẽ bị cấm vĩnh viễn (BAN) khỏi nhóm!</i>"
                )
                try:
                    sent = self.bot.send_message(chat_id, mute_text, parse_mode="HTML")
                    delete_after = self.setting_int(chat_id, "spam_notice_delete_seconds", 30)
                    if delete_after > 0:
                        self.delete_later(chat_id, sent.message_id, delete_after, "mute_warning_notice")
                except Exception as exc:
                    LOGGER.warning("Cannot send mute notice to %s: %s", chat_id, exc)

            self.audit(
                chat_id,
                "warn_escalate_mute",
                target_user_id=user_id,
                actor_user_id=actor_user_id or self.actor_for_system(),
                details=details,
            )
            return count

        # STAGE 1: First violation -> Warning notice
        self.record_member_moderation_state(
            chat_id,
            user_id,
            "warned",
            reason=reason or "Cảnh báo vi phạm",
            actor_user_id=actor_user_id or self.actor_for_system(),
            trigger=trigger,
            payload={"warning_count": count},
        )
        if send_notice:
            text = self.setting(chat_id, "warning_text", "⚠️ Cảnh báo {mention}: {reason} ({count}/{limit}). Tái phạm sẽ bị khóa chat!")
            if reason == self.setting(chat_id, "forward_warning_reason", "Không được forward video/bài vào nhóm."):
                text = self.setting(chat_id, "forward_warning_text", text)
            mention = self.user_mention(user) if user else str(user_id)
            is_forward_warning = reason == self.setting(chat_id, "forward_warning_reason", "Không được forward video/bài vào nhóm.")
            try:
                sent = self.bot.send_message(
                    chat_id,
                    text.format(
                        mention=mention,
                        user_id=user_id,
                        reason=reason,
                        count=count,
                        limit=ban_after or "-",
                    ),
                    parse_mode="HTML",
                )
                delete_after = self.setting_int(
                    chat_id,
                    "forward_warning_delete_seconds" if is_forward_warning else "warning_notice_delete_seconds",
                    180 if is_forward_warning else 30,
                )
                if delete_after > 0:
                    self.delete_later(chat_id, sent.message_id, delete_after, "warning_notice")
            except Exception as exc:
                LOGGER.warning("Cannot send warning notice to %s: %s", chat_id, exc)

        self.audit(
            chat_id,
            "warn",
            target_user_id=user_id,
            actor_user_id=actor_user_id or self.actor_for_system(),
            details=details,
        )
        return count

    def ban_user(self, chat_id, user_id, reason="", actor_user_id="", trigger="automatic_rule", warning_count=None, warning_limit=None, permanent=False):
        if self.is_user_banned_or_handled(chat_id, user_id):
            return
        self.mark_user_banned(chat_id, user_id)
        try:
            seconds = 0 if permanent else self.setting_int(chat_id, "ban_seconds", 0)
            until_date_int = int((datetime.now() + timedelta(seconds=seconds)).timestamp()) if seconds > 0 else None
            until_date_dt = datetime.now() + timedelta(seconds=seconds) if seconds > 0 else None
            self.bot.ban_chat_member(int(chat_id), int(user_id), until_date=until_date_int)
            self.state.reset_warnings(chat_id, user_id)
            self.record_member_moderation_state(
                chat_id,
                user_id,
                "banned",
                reason=reason or "Ban theo luật tự động",
                actor_user_id=actor_user_id or self.actor_for_system(),
                until_at=until_date_dt.isoformat() if until_date_dt else "",
                trigger=trigger,
                payload={"warning_count": 0, "final_violation_count": warning_count or 0},
            )
            # Public ban notice
            try:
                ban_text = f"🚫 Đã cấm thành viên khỏi nhóm do vi phạm: {reason}"
                if warning_count and warning_limit:
                    display_count = min(warning_count, warning_limit)
                    ban_text = f"🚫 Đã cấm thành viên khỏi nhóm do vượt ngưỡng vi phạm ({display_count}/{warning_limit}): {reason}"
                sent = self.bot.send_message(chat_id, ban_text)
                delete_after = self.setting_int(chat_id, "warning_notice_delete_seconds", 30)
                if delete_after > 0:
                    self.delete_later(chat_id, sent.message_id, delete_after, "ban_notice")
            except Exception as exc:
                LOGGER.info("Cannot send ban notice in %s: %s", chat_id, exc)

            self.audit(
                chat_id,
                "ban",
                target_user_id=user_id,
                actor_user_id=actor_user_id or self.actor_for_system(),
                details=self.audit_details(
                    reason=reason or "Ban theo luật tự động",
                    seconds=seconds,
                    until_date=until_date_dt.isoformat() if until_date_dt else "permanent",
                    trigger=trigger,
                    warning_count=warning_count,
                    warning_limit=warning_limit,
                    member_status="banned",
                ),
            )
        except Exception as exc:
            LOGGER.error("Cannot ban %s in %s: %s", user_id, chat_id, exc)
            # Fallback: if ban failed due to permissions, restrict them completely
            try:
                self.restrict_user_for_spam(chat_id, user_id, reason=f"Fallback mute (Ban failed: {exc})", trigger=trigger)
            except Exception:
                pass

    def kick_user(self, chat_id, user_id, reason="", actor_user_id="", trigger="automatic_rule"):
        try:
            self.bot.ban_chat_member(int(chat_id), int(user_id))
            self.bot.unban_chat_member(int(chat_id), int(user_id), only_if_banned=True)
            self.state.reset_warnings(chat_id, user_id)
            self.record_member_moderation_state(
                chat_id,
                user_id,
                "normal",
                reason=reason or "Kick theo luật tự động",
                actor_user_id=actor_user_id or self.actor_for_system(),
                trigger=trigger,
                payload={"last_action": "kick"},
            )
            self.audit(
                chat_id,
                "kick",
                target_user_id=user_id,
                actor_user_id=actor_user_id or self.actor_for_system(),
                details=self.audit_details(reason=reason or "Kick theo luật tự động", trigger=trigger),
            )
        except Exception as exc:
            LOGGER.error("Cannot kick %s in %s: %s", user_id, chat_id, exc)

    def safe_delete(self, message, reason="unknown", audit_details=""):
        user = getattr(message, "from_user", None)
        try:
            self.bot.delete_message(message.chat.id, message.message_id)
            self.audit(
                message.chat.id,
                "delete_message",
                target_user_id=getattr(user, "id", ""),
                actor_user_id=self.actor_for_system(),
                details=audit_details or self.message_audit_details(message, reason),
            )
            LOGGER.info(
                "Deleted message: chat_id=%s message_id=%s content_type=%s reason=%s",
                message.chat.id,
                message.message_id,
                getattr(message, "content_type", "-"),
                reason,
            )
            return True
        except Exception as exc:
            LOGGER.warning(
                "Cannot delete message: chat_id=%s message_id=%s content_type=%s reason=%s error=%s",
                message.chat.id,
                message.message_id,
                getattr(message, "content_type", "-"),
                reason,
                exc,
            )
            try:
                self.audit(
                    message.chat.id,
                    "delete_message_failed",
                    target_user_id=getattr(user, "id", ""),
                    actor_user_id=self.actor_for_system(),
                    details=self.audit_details(
                        reason=reason,
                        error=str(exc),
                        message_id=getattr(message, "message_id", ""),
                        message_type=getattr(message, "content_type", ""),
                    ),
                )
            except Exception:
                pass
            return False

    def start_verification(self, chat_id, user):
        settings = self.verification_settings(chat_id)
        if not settings:
            return False
        a = random.randint(1, 9)
        b = random.randint(1, 9)
        answer = str(a + b)
        timeout = as_int(settings.get("verify_timeout_seconds"), 180)
        text = self.setting(
            chat_id,
            "captcha_text",
            "{mention} vui lòng trả lời phép tính trong {seconds}s để xác minh: {question}",
        )
        try:
            sent = self.bot.send_message(
                chat_id,
                text.format(mention=self.user_mention(user), user_id=user.id, seconds=timeout, question=f"{a} + {b} = ?"),
            )
            self.state.set_pending_verification(chat_id, user.id, {
                "answer": answer,
                "deadline": datetime.now() + timedelta(seconds=timeout),
                "notice_message_id": sent.message_id,
                "kick": as_bool(settings.get("kick_unverified"), True),
            })
            self.delete_later(chat_id, sent.message_id, timeout, "captcha_notice")
            if as_bool(settings.get("kick_unverified"), True):
                self.schedule_unverified_kick(chat_id, user.id, timeout)
            return True
        except Exception as exc:
            LOGGER.warning("Cannot start verification in %s for %s: %s", chat_id, user.id, exc)
            return False

    def handle_verification_answer(self, message):
        pending = self.state.get_pending_verification(message.chat.id, message.from_user.id)
        if not pending:
            return False
        if datetime.now() > pending["deadline"]:
            self.state.clear_pending_verification(message.chat.id, message.from_user.id)
            self.delete_violation_message(message, "captcha_expired")
            return True
        if (getattr(message, "text", "") or "").strip() == str(pending["answer"]):
            self.state.clear_pending_verification(message.chat.id, message.from_user.id)
            self.audit(message.chat.id, "verify_success", target_user_id=message.from_user.id)
            try:
                self.safe_delete(message, "captcha_answer")
            except Exception:
                pass
            return True
        self.delete_violation_message(message, "captcha_wrong_answer")
        return True

    def schedule_unverified_kick(self, chat_id, user_id, delay_seconds):
        def worker():
            pending = self.state.get_pending_verification(chat_id, user_id)
            if not pending:
                return
            self.state.clear_pending_verification(chat_id, user_id)
            self.kick_user(chat_id, user_id)

        timer = threading.Timer(delay_seconds, worker)
        timer.daemon = True
        timer.start()

    def verification_settings(self, chat_id):
        for row in self.store.enabled_rows("verification_settings"):
            row_chat = row.get("chat_id")
            if not row_chat or row_chat == str(chat_id):
                return row
        return None

    def audit(self, chat_id, action, target_user_id="", details="", actor_user_id=""):
        payload = {
            "chat_id": str(chat_id),
            "actor_user_id": str(actor_user_id or ""),
            "action": action,
            "target_user_id": str(target_user_id or ""),
            "details": details,
        }
        audit_queue = getattr(self, "_audit_queue", None)
        if audit_queue is not None and getattr(self, "app", None) is not None:
            try:
                audit_queue.put_nowait(payload)
                return
            except queue.Full:
                LOGGER.warning("Audit log queue full; dropping audit action=%s chat_id=%s", action, chat_id)
                return
        try:
            self.store.insert("audit_logs", payload)
        except Exception:
            pass

    def safe_reply(self, message, text):
        try:
            self.bot.reply_to(message, text)
        except Exception as exc:
            LOGGER.warning("Cannot reply in %s: %s", message.chat.id, exc)

    def send_policy(self, chat_id, reply_to_message_id=None):
        text = self.setting(chat_id, "policy_text", None) or self.store.value(
            "policy_text",
            "Quy định nhóm:\n1. Tôn trọng thành viên.\n2. Không spam/quảng cáo.\n3. Không gửi nội dung cấm.",
        )
        try:
            self.bot.send_message(chat_id, self.clean_text(text), reply_to_message_id=reply_to_message_id)
        except Exception as exc:
            LOGGER.warning("Cannot send policy to %s: %s", chat_id, exc)

    def clean_text(self, text):
        return str(text or "").replace("\\r\\n", "\n").replace("\\n", "\n")

    def group_enabled(self, chat_id):
        rows = self.store.enabled_rows("groups")
        if not rows:
            return True
        chat_id = str(chat_id)
        return any(normalize_id(row.get("group_id") or row.get("chat_id")) == chat_id for row in rows)

    def moderation_enabled(self, chat_id):
        return self.setting_bool(chat_id, "moderation_enabled", True)

    def group_row(self, chat_id):
        chat_id = str(chat_id)
        for row in self.store.enabled_rows("groups"):
            if normalize_id(row.get("group_id") or row.get("chat_id")) == chat_id:
                return row
        return {}

    def setting(self, chat_id, key, default=None):
        if key in self.MODULE_SETTING_KEYS:
            module_value = self.module_setting(key)
            if module_value not in (None, ""):
                return module_value
        row = self.group_row(chat_id)
        if row.get(key) not in (None, ""):
            return row.get(key)
        return self.store.value(key, default)

    def module_setting(self, key):
        for row in self.store.rows("module_settings"):
            if (row.get("module_key") or "").strip().lower() != "moderation":
                continue
            settings = row.get("settings")
            if isinstance(settings, str):
                try:
                    settings = json.loads(settings)
                except Exception:
                    settings = {}
            if isinstance(settings, dict):
                return settings.get(key)
            return None
        return None

    def setting_bool(self, chat_id, key, default=False):
        return as_bool(self.setting(chat_id, key, default), default)

    def setting_int(self, chat_id, key, default=0):
        return as_int(self.setting(chat_id, key, default), default)

    def _get_bot_user_id(self):
        bot_id = getattr(self, "_bot_user_id", None)
        if bot_id is None:
            try:
                bot_id = self.bot.get_me().id
                self._bot_user_id = bot_id
            except Exception:
                bot_id = None
        return bot_id

    @staticmethod
    def _member_can_delete_messages(member):
        if member is None:
            return False
        status = str(getattr(member, "status", "") or "").strip().lower()
        if status == "creator":
            return True
        if status == "administrator":
            can_delete = getattr(member, "can_delete_messages", None)
            return True if can_delete is None else bool(can_delete)
        return False

    def bot_can_delete_messages(self, chat_id):
        bot_id = self._get_bot_user_id()
        if bot_id is None:
            return False

        self._ensure_caches()
        cache_key = str(chat_id)
        now = time()
        with self._cache_lock:
            cached = self._bot_delete_cache.get(cache_key)
            if cached and now < cached[0]:
                return cached[1]

        try:
            member = self.bot.get_chat_member(chat_id, bot_id)
            can_delete = self._member_can_delete_messages(member)
            with self._cache_lock:
                if can_delete:
                    self._bot_delete_cache[cache_key] = (
                        time() + self.ADMIN_CACHE_TTL_SECONDS,
                        True,
                    )
                else:
                    self._bot_delete_cache.pop(cache_key, None)
            return can_delete
        except Exception as exc:
            LOGGER.info("Cannot inspect bot delete permissions in %s: %s", chat_id, exc)
            return False

    def bot_allowed(self, chat_id, user):
        bot_id = self._get_bot_user_id()
        if bot_id is not None and getattr(user, "id", None) == bot_id:
            return True
        rows = self.store.enabled_rows("bot_allowlist")
        if not rows:
            return False
        username = (getattr(user, "username", "") or "").lstrip("@").lower()
        for row in rows:
            row_chat = row.get("chat_id") or row.get("group_id")
            if row_chat and row_chat != str(chat_id):
                continue
            if row.get("bot_id") and row.get("bot_id") == str(user.id):
                return True
            if row.get("username") and row.get("username").lstrip("@").lower() == username:
                return True
        return False

    def is_admin(self, chat_id, user_id):
        if int(user_id) in self.settings.owner_ids:
            return True
        for row in self.store.enabled_rows("admins"):
            row_chat = row.get("chat_id") or row.get("group_id")
            if row_chat and row_chat != str(chat_id):
                continue
            if row.get("user_id") == str(user_id):
                return True

        self._ensure_caches()
        cache_key = (str(chat_id), str(user_id))
        now = time()
        with self._cache_lock:
            cached = self._admin_cache.get(cache_key)
            if cached and now < cached[0]:
                return cached[1]

        try:
            member = self.bot.get_chat_member(chat_id, user_id)
            is_chat_admin = getattr(member, "status", "") in {"creator", "administrator"}
            with self._cache_lock:
                self._admin_cache[cache_key] = (time() + self.ADMIN_CACHE_TTL_SECONDS, is_chat_admin)
            return is_chat_admin
        except Exception:
            return False

    def target_user_id(self, message):
        if getattr(message, "reply_to_message", None) and message.reply_to_message.from_user:
            return message.reply_to_message.from_user.id
        parts = (message.text or "").split()
        if len(parts) >= 2:
            return as_int(parts[1], None)
        return None

    def command_reason(self, message):
        parts = (message.text or "").split(maxsplit=2)
        return parts[2] if len(parts) >= 3 else ""

    def message_text(self, message):
        return "\n".join(
            part
            for part in (
                getattr(message, "text", None),
                getattr(message, "caption", None),
            )
            if part
        )
