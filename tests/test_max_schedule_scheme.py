"""Схема в MAX: запускается кнопкой «Удалить предмет из расписания», обычное расписание отдельно."""

import copy
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from db import database, programs_crud, textbook_crud, users_crud
from handlers import schedule as schedule_handlers
from main_max import build_application
from main_tg import post_init
from services.max_transport import MaxTransport

USER_ID = -67637892
BOT_INFO = {"user_id": 33, "first_name": "Школа", "username": "school_bot", "is_bot": True}
TIMESTAMP = 1_798_000_000_000

LESSONS = [
    {"id": 10, "tg_id": USER_ID, "subject": "Алгебра", "day": "понедельник", "number_subject": 1, "start_time": "08:05", "end_time": "08:45", "room": "101", "status": "active", "description": ""},
    {"id": 77, "tg_id": USER_ID, "subject": "География", "day": "среда", "number_subject": 2, "start_time": "08:55", "end_time": "09:35", "room": "12", "status": "active", "description": "§ 5"},
    {"id": 78, "tg_id": USER_ID, "subject": "Английский язык", "day": "среда", "number_subject": 3, "start_time": "09:55", "end_time": "10:35", "room": "5", "status": "active", "description": ""},
    {"id": 99, "tg_id": USER_ID, "subject": "Физика", "day": "суббота", "number_subject": 1, "start_time": "09:00", "end_time": "09:45", "room": "7", "status": "archived", "description": ""},
    {"id": 50, "tg_id": -999, "subject": "Чужой предмет", "day": "среда", "number_subject": 1, "start_time": "08:00", "end_time": "08:40", "room": "", "status": "active", "description": ""},
]


class MaxScheduleSchemeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        working_directory = Path.cwd()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, working_directory)
        os.chdir(directory.name)

        patches = [
            patch.object(database, "DB_PATH", str(Path(directory.name) / "lead.db"), create=True),
            patch.object(programs_crud, "DB_PATH", str(Path(directory.name) / "lead.db"), create=True),
            patch.object(textbook_crud, "DB_PATH", str(Path(directory.name) / "lead.db")),
            patch.object(users_crud, "DB_PATH", str(Path(directory.name) / "lead.db")),
            patch.object(
                schedule_handlers,
                "get_schedule_items",
                new=AsyncMock(
                    side_effect=lambda uid, **kw: [
                        copy.deepcopy(x) for x in LESSONS
                        if x["tg_id"] == uid and (kw.get("include_archived") or x["status"] == "active")
                    ]
                ),
            ),
            patch.object(
                schedule_handlers,
                "get_schedule_item_by_id",
                new=AsyncMock(
                    side_effect=lambda uid, lid: next(
                        (copy.deepcopy(x) for x in LESSONS if x["tg_id"] == uid and x["id"] == lid),
                        None,
                    )
                ),
            ),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

        self.sent = []
        self.edited = []
        self.max = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(model_dump=lambda: BOT_INFO)),
            set_my_commands=AsyncMock(),
            send_message=AsyncMock(side_effect=self._fake_send),
            edit_message=AsyncMock(side_effect=self._fake_edit),
            delete_message=AsyncMock(return_value=SimpleNamespace(success=True)),
            send_callback=AsyncMock(return_value=SimpleNamespace(success=True)),
        )
        self.transport = MaxTransport(self.max)
        self.application = build_application(self.transport)
        await self.application.initialize()
        self.addAsyncCleanup(self.application.shutdown)
        await post_init(self.application)

        from db.users_crud import create_user, update_user, mark_onboarding_done
        await create_user(USER_ID, None)
        await update_user(USER_ID, 7)
        await mark_onboarding_done(USER_ID)

    async def _fake_send(self, **params):
        mid = f"mid.bot.{len(self.sent) + 1}"
        self.sent.append((mid, params))
        return SimpleNamespace(
            message=SimpleNamespace(
                body=SimpleNamespace(model_dump=lambda: {"mid": mid, "text": params.get("text") or ""}),
                timestamp=TIMESTAMP,
            )
        )

    async def _fake_edit(self, mid, text=None, attachments=None, format=None):
        self.edited.append((mid, text, attachments, format))
        return SimpleNamespace(success=True)

    def screen(self):
        if self.edited:
            mid, text, attachments, _fmt = self.edited[-1]
        else:
            mid, params = self.sent[-1]
            text = params.get("text")
            attachments = params.get("attachments")
        rows = []
        for att in attachments or []:
            dump = att.model_dump()
            if dump.get("type") == "inline_keyboard":
                rows.extend(dump["payload"]["buttons"])
        buttons = [(b["text"], b.get("payload")) for row in rows for b in row]
        return text, buttons

    async def click(self, payload, mid="mid.screen.1"):
        user = {"user_id": abs(USER_ID), "first_name": "Александр"}
        event = {
            "update_type": "message_callback",
            "timestamp": TIMESTAMP,
            "callback": {"user": user, "callback_id": f"cb-{payload}-{len(self.edited)}", "payload": payload},
            "message": {
                "body": {"mid": mid, "text": "Экран", "attachments": []},
                "sender": BOT_INFO,
                "recipient": {"chat_type": "dialog", "chat_id": 12345},
                "timestamp": TIMESTAMP,
            },
        }
        updates = list(self.transport.updates(event, self.application.bot))
        self.assertEqual(len(updates), 1)
        await self.application.process_update(updates[0])

    async def test_open_schedule_plain_text_with_new_button_only(self):
        await self.click("open_schedule")
        text, buttons = self.screen()
        self.assertIn("География", text)
        self.assertIn("08:55", text)
        self.assertNotIn("t.me", text)
        self.assertNotIn("<a", text)
        callbacks = [cb for _t, cb in buttons]
        self.assertIn("sched_del_start", callbacks)
        labels_by_cb = dict((cb, label) for label, cb in buttons)
        self.assertEqual(labels_by_cb["sched_del_start"], "Удалить предмет из расписания")
        self.assertFalse(any(str(cb).startswith("schday:") for cb in callbacks))

    async def test_scheme_starts_only_from_new_button_and_navigates(self):
        await self.click("sched_del_start")
        text, buttons = self.screen()
        self.assertEqual(text, "Расписание. Выбери день недели:")
        self.assertEqual(
            buttons,
            [
                ("Понедельник", "schday:0"),
                ("Среда", "schday:2"),
                ("Назад", "open_schedule"),
                ("В главное меню", "main_menu"),
            ],
        )

        await self.click("schday:2")
        _text, buttons = self.screen()
        self.assertEqual(
            buttons,
            [
                ("2. География · 08:55", "schitem:77"),
                ("3. Английский язык · 09:55", "schitem:78"),
                ("Назад", "sched_del_start"),
                ("В главное меню", "main_menu"),
            ],
        )
        self.assertNotIn("каб.", str(buttons))
        self.assertNotIn("12", buttons[0][0])

        await self.click("sched_del_start")
        self.assertEqual(self.screen()[0], "Расписание. Выбери день недели:")

        await self.click("schday:2")
        await self.click("schitem:77")
        text, buttons = self.screen()
        self.assertIn("Предмет: «География»", text)
        self.assertIn("Домашнее задание: § 5", text)
        self.assertIn("Выберите действие.", text)
        self.assertEqual(
            [cb for _t, cb in buttons],
            ["subj_study:77", "subj_desc:77", "request_subject_deletion", "schday:2"],
        )

        await self.click("request_subject_deletion")
        text, buttons = self.screen()
        self.assertIn("Убрать предмет «География» в архив?", text)
        self.assertEqual([cb for _t, cb in buttons], ["confirm_subject_deletion", "cancel_subject_deletion"])

        await self.click("cancel_subject_deletion")
        self.assertIn("География", self.screen()[0])
        self.assertIn("sched_del_start", [cb for _t, cb in self.screen()[1]])

        await self.click("sched_del_start")
        await self.click("schday:0")
        self.assertEqual(self.screen()[1][0], ("1. Алгебра · 08:05", "schitem:10"))

    async def test_card_back_button_returns_to_same_day_list(self):
        await self.click("sched_del_start")
        await self.click("schday:2")
        await self.click("schitem:78")
        _text, buttons = self.screen()
        back_payload = [p for t, p in buttons if t == "Назад"][0]
        self.assertEqual(back_payload, "schday:2")

        await self.click(back_payload)
        self.assertEqual(self.screen()[1][0], ("2. География · 08:55", "schitem:77"))

    async def test_missing_number_and_time_label_fallback(self):
        custom = copy.deepcopy(LESSONS)
        custom[1]["number_subject"] = 0
        custom[1]["start_time"] = ""
        with patch.object(
            schedule_handlers,
            "get_schedule_items",
            new=AsyncMock(side_effect=lambda uid, **kw: [dict(x) for x in custom if x["tg_id"] == uid and x["status"] == "active"]),
        ):
            await self.click("sched_del_start")
            await self.click("schday:2")
            _text, buttons = self.screen()
            labels = [label for label, _cb in buttons]
            self.assertIn("2. География", labels)
            self.assertNotIn("2. География ·", labels)


class TgScheduleUnchangedTests(unittest.IsolatedAsyncioTestCase):
    async def test_tg_open_schedule_unchanged_and_no_new_button(self):
        items = [
            {"id": 77, "subject": "География", "day": "среда", "number_subject": 2, "start_time": "08:55", "end_time": "09:35", "status": "active", "room": "12", "description": ""}
        ]
        query = SimpleNamespace(
            data="open_schedule",
            message=SimpleNamespace(message_id=10),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        upd = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42),
        )
        bot = SimpleNamespace(
            request=object(),
            get_me=AsyncMock(return_value=SimpleNamespace(username="tg_bot")),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=11)),
        )
        ctx = SimpleNamespace(user_data={}, bot_data={"deep_link_domain": "t.me"}, bot=bot)
        with patch.object(schedule_handlers, "get_schedule_items", new=AsyncMock(return_value=items)):
            await schedule_handlers.open_schedule(upd, ctx)
        kw = query.edit_message_text.await_args.kwargs
        text = kw.get("text") or query.edit_message_text.await_args.args[0]
        self.assertEqual(kw.get("parse_mode"), "HTML")
        self.assertIn("<a href=", text)
        self.assertIn("https://t.me/tg_bot", text)
        callbacks = [b.callback_data for row in kw["reply_markup"].inline_keyboard for b in row]
        self.assertNotIn("sched_del_start", callbacks)
        self.assertFalse(any(c.startswith("schday:") for c in callbacks))


if __name__ == "__main__":
    unittest.main()


class MaxArchiveButtonTests(MaxScheduleSchemeTests):
    async def test_single_archive_button_and_restore_flow(self):
        rows = copy.deepcopy(LESSONS)

        async def fake_get(uid, include_archived=False):
            return [
                copy.deepcopy(x)
                for x in rows
                if x["tg_id"] == uid and (include_archived or x["status"] == "active")
            ]

        async def fake_restore(uid, lesson_id):
            for x in rows:
                if x["tg_id"] == uid and x["id"] == lesson_id and x["status"] == "archived":
                    x["status"] = "active"
                    return True
            return False

        with (
            patch.object(schedule_handlers, "get_schedule_items", new=AsyncMock(side_effect=fake_get)),
            patch.object(schedule_handlers, "restore_schedule_item", new=AsyncMock(side_effect=fake_restore)) as restore_mock,
        ):
            await self.click("open_schedule")
            text, buttons = self.screen()
            callbacks = [cb for _t, cb in buttons]
            self.assertIn("open_archive", callbacks)
            self.assertFalse(any(str(cb).startswith("restore_subject:") for cb in callbacks))

            await self.click("open_archive")
            text, buttons = self.screen()
            self.assertIn("Архив уроков", text)
            self.assertEqual(
                buttons,
                [
                    ("Физика · Суббота", "restore_subject:99"),
                    ("Назад", "open_schedule"),
                    ("В главное меню", "main_menu"),
                ],
            )

            await self.click("restore_subject:99")
            restore_mock.assert_awaited_once_with(USER_ID, 99)
            text, buttons = self.screen()
            self.assertIn("Физика", text)
            self.assertNotIn("open_archive", [cb for _t, cb in buttons])

    async def test_tg_keeps_per_item_restore_buttons(self):
        items = [copy.deepcopy(x) for x in LESSONS if x["tg_id"] == USER_ID]
        query = SimpleNamespace(
            data="open_schedule",
            message=SimpleNamespace(message_id=10),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        upd = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=USER_ID),
            effective_chat=SimpleNamespace(id=USER_ID),
        )
        bot = SimpleNamespace(
            request=object(),
            get_me=AsyncMock(return_value=SimpleNamespace(username="tg_bot")),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=11)),
        )
        ctx = SimpleNamespace(user_data={}, bot_data={"deep_link_domain": "t.me"}, bot=bot)
        with patch.object(schedule_handlers, "get_schedule_items", new=AsyncMock(return_value=items)):
            await schedule_handlers.open_schedule(upd, ctx)
        kw = query.edit_message_text.await_args.kwargs
        callbacks = [b.callback_data for row in kw["reply_markup"].inline_keyboard for b in row]
        self.assertIn("restore_subject:99", callbacks)
        self.assertNotIn("open_archive", callbacks)
