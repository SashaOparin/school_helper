"""Фундамент программ, членства, инвайтов, ролей и доступа к учебникам."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aiosqlite

from config import settings
from db import database, programs_crud, textbook_crud, users_crud


class ProgramsRolesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "package_a.db")
        self.patches = [
            patch.object(database, "DB_PATH", self.db_path, create=True),
            patch.object(programs_crud, "DB_PATH", self.db_path, create=True),
            patch.object(users_crud, "DB_PATH", self.db_path),
            patch.object(textbook_crud, "DB_PATH", self.db_path),
        ]
        for item in self.patches:
            item.start()
        await database.create_tables(None)

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    async def test_schema_idempotent(self):
        await database.create_tables(None)

        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table'
                  AND name IN (
                      'programs', 'program_items', 'program_invites',
                      'program_memberships'
                  )
                """
            )
            tables = {row[0] for row in await cursor.fetchall()}
            columns = {}
            for table in ("users", "textbooks"):
                cursor = await db.execute(f"PRAGMA table_info({table})")
                columns[table] = {row[1] for row in await cursor.fetchall()}

        self.assertEqual(
            tables,
            {"programs", "program_items", "program_invites", "program_memberships"},
        )
        self.assertTrue({"role", "current_program_id"} <= columns["users"])
        self.assertIn("owner_user_id", columns["textbooks"])

    async def test_user_default_role(self):
        await users_crud.ensure_user(101, "student")

        self.assertEqual(await users_crud.get_user_role(101), "user")
        self.assertEqual((await users_crud.get_user(101))["role"], "user")

    def test_admin_from_env_only(self):
        with patch.dict(os.environ, {"ADMIN_IDS": "1, 2"}, clear=True):
            self.assertEqual(settings.admin_ids(), {1, 2})
            self.assertTrue(settings.is_admin(1))
            self.assertFalse(settings.is_admin(3))

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(settings.admin_ids(), set())
            self.assertFalse(settings.is_admin(1))

    async def test_program_create_and_activate(self):
        program_id = await programs_crud.create_program(
            "Учебный план Тестовый", grade=7, school_name="Школа №1"
        )

        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT name, grade, school_name, source, status "
                "FROM programs WHERE id = ?",
                (program_id,),
            )
            row = await cursor.fetchone()
        self.assertEqual(row, ("Учебный план Тестовый", 7, "Школа №1", "school_plan", "draft"))

        self.assertTrue(await programs_crud.set_program_status(program_id, "active"))
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT status FROM programs WHERE id = ?", (program_id,)
            )
            self.assertEqual((await cursor.fetchone())[0], "active")

    async def test_program_item_unique(self):
        program_id = await programs_crud.create_program("7 класс")
        first_id = await programs_crud.add_program_item(
            program_id, "Математика", title="Алгебра", author="Иванов"
        )
        second_id = await programs_crud.add_program_item(
            program_id, "Математика", title="Алгебра", author="Иванов"
        )

        self.assertEqual(first_id, second_id)
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM program_items WHERE program_id = ?",
                (program_id,),
            )
            self.assertEqual((await cursor.fetchone())[0], 1)

    async def test_invite_unique_and_revoke(self):
        program_id = await programs_crud.create_program("7 класс")
        code = await programs_crud.create_invite(program_id, created_by_user_id=1)

        with patch(
            "db.programs_crud.secrets.token_urlsafe",
            side_effect=[code, "unique-code"],
        ):
            other_code = await programs_crud.create_invite(program_id)
        self.assertEqual(other_code, "unique-code")
        self.assertNotEqual(code, other_code)
        self.assertEqual((await programs_crud.find_active_invite(code))["program_id"], program_id)

        self.assertTrue(await programs_crud.revoke_invite(code))
        self.assertIsNone(await programs_crud.find_active_invite(code))
        self.assertFalse(await programs_crud.revoke_invite(code))

    async def test_join_idempotent(self):
        await users_crud.ensure_user(201)
        await users_crud.ensure_user(202)
        program_id = await programs_crud.create_program("7 класс")
        code = await programs_crud.create_invite(program_id)

        first = await programs_crud.join_by_invite(201, code)
        second = await programs_crud.join_by_invite(201, code)

        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["state"], "active")
        self.assertEqual(first["grant_source"], "invite")
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM program_memberships "
                "WHERE user_id = ? AND program_id = ?",
                (201, program_id),
            )
            self.assertEqual((await cursor.fetchone())[0], 1)

        await programs_crud.revoke_invite(code)
        self.assertIsNone(await programs_crud.join_by_invite(202, code))

    async def test_join_sets_current_program(self):
        await users_crud.ensure_user(301)
        first_id = await programs_crud.create_program("Первая")
        second_id = await programs_crud.create_program("Вторая")
        code = await programs_crud.create_invite(first_id)

        await programs_crud.join_by_invite(301, code)

        current = await programs_crud.get_current_program(301)
        self.assertEqual(current["id"], first_id)
        self.assertEqual(
            [row["id"] for row in await programs_crud.list_user_programs(301)],
            [first_id],
        )
        self.assertFalse(await programs_crud.set_current_program(301, second_id))
        await programs_crud.add_membership(301, second_id)
        self.assertTrue(await programs_crud.set_current_program(301, second_id))
        self.assertEqual((await programs_crud.get_current_program(301))["id"], second_id)

    async def test_access_owner_only(self):
        textbook_id = await textbook_crud.add_textbook(
            401, {"subject": "Физика", "title": "Механика"}
        )

        self.assertTrue(await textbook_crud.can_access_textbook(401, textbook_id))
        self.assertEqual(await textbook_crud.accessible_textbook_ids(401), [textbook_id])
        books = await textbook_crud.get_accessible_textbooks(401)
        self.assertEqual([book["id"] for book in books], [textbook_id])
        self.assertEqual(books[0]["owner_user_id"], 401)

    async def test_access_program_member(self):
        textbook_id = await textbook_crud.add_textbook(
            501, {"subject": "Физика", "title": "Механика"}
        )
        program_id = await programs_crud.create_program("7 класс")
        await programs_crud.assign_textbook_to_program(program_id, textbook_id)
        await programs_crud.add_membership(502, program_id)

        self.assertTrue(await textbook_crud.can_access_textbook(502, textbook_id))
        self.assertEqual(await textbook_crud.accessible_textbook_ids(502), [textbook_id])
        books = await textbook_crud.get_accessible_textbooks(502)
        self.assertEqual([book["title"] for book in books], ["Механика"])

    async def test_access_stranger_denied(self):
        textbook_id = await textbook_crud.add_textbook(
            511, {"subject": "Физика", "title": "Механика"}
        )
        program_id = await programs_crud.create_program("7 класс")
        await programs_crud.assign_textbook_to_program(program_id, textbook_id)

        self.assertFalse(await textbook_crud.can_access_textbook(512, textbook_id))
        self.assertEqual(await textbook_crud.accessible_textbook_ids(512), [])
        self.assertEqual(await textbook_crud.get_accessible_textbooks(512), [])

    async def test_membership_revoke_blocks_access(self):
        await users_crud.ensure_user(601)
        textbook_id = await textbook_crud.add_textbook(
            602, {"subject": "История", "title": "История России"}
        )
        program_id = await programs_crud.create_program("8 класс")
        await programs_crud.assign_textbook_to_program(program_id, textbook_id)
        await programs_crud.add_membership(601, program_id)
        await programs_crud.set_current_program(601, program_id)
        self.assertTrue(await textbook_crud.can_access_textbook(601, textbook_id))

        self.assertTrue(await programs_crud.revoke_membership(601, program_id))

        self.assertFalse(await textbook_crud.can_access_textbook(601, textbook_id))
        self.assertEqual(await programs_crud.list_user_programs(601), [])
        self.assertIsNone(await programs_crud.get_current_program(601))
        self.assertFalse(await programs_crud.set_current_program(601, program_id))
        self.assertFalse(await programs_crud.revoke_membership(601, program_id))

    async def test_multi_program_assignment(self):
        textbook_id = await textbook_crud.add_textbook(
            701, {"subject": "География", "title": "География 7"}
        )
        first_program = await programs_crud.create_program("Первая")
        second_program = await programs_crud.create_program("Вторая")

        first_item = await programs_crud.assign_textbook_to_program(
            first_program, textbook_id
        )
        repeated_item = await programs_crud.assign_textbook_to_program(
            first_program, textbook_id
        )
        second_item = await programs_crud.assign_textbook_to_program(
            second_program, textbook_id
        )
        await programs_crud.add_membership(702, first_program)
        await programs_crud.add_membership(703, second_program)

        self.assertEqual(first_item, repeated_item)
        self.assertNotEqual(first_item, second_item)
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM program_items WHERE textbook_id = ?",
                (textbook_id,),
            )
            self.assertEqual((await cursor.fetchone())[0], 2)
        for user_id in (702, 703):
            with self.subTest(user_id=user_id):
                self.assertTrue(
                    await textbook_crud.can_access_textbook(user_id, textbook_id)
                )
                self.assertEqual(
                    await textbook_crud.accessible_textbook_ids(user_id), [textbook_id]
                )
                self.assertEqual(
                    len(await textbook_crud.get_accessible_textbooks(user_id)), 1
                )


if __name__ == "__main__":
    unittest.main()
