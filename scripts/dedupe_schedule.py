"""Слить дубли уже сохранённых уроков расписания без потери полей.

Один и тот же урок (день + время начала + предмет) мог быть сохранён дважды:
сначала частично (без кабинета, с number_subject=0 или без времени), а потом
полностью. Скрипт сливает такие строки в одну лучшую, дописывая пустые
поля room / number_subject / end_time / description и удаляя лишние ID.

Разные предметы на одно время и два разных времени одного предмета НЕ сливаются.
Без ``--apply`` только показывает отчёт, ничего не записывая.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import sqlite3
from pathlib import Path


def _num(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _merge_group(group: list[dict]) -> tuple[dict, list[int]]:
    """Выбрать лучшую строку группы и вернуть её (с заполненными полями) и ID для удаления."""
    survivor = min(
        group,
        key=lambda r: (
            0 if (r["room"] or "").strip() else 1,
            0 if _num(r["number_subject"]) > 0 else 1,
            0 if (r["start_time"] or "").strip() else 1,
            0 if (r["end_time"] or "").strip() else 1,
            r["id"],
        ),
    )
    merged = dict(survivor)
    for row in group:
        if row["id"] == survivor["id"]:
            continue
        for field in ("room", "end_time", "description"):
            if not str(merged.get(field) or "").strip() and str(row.get(field) or "").strip():
                merged[field] = row[field]
        if not _num(merged.get("number_subject")) and _num(row.get("number_subject")):
            merged["number_subject"] = _num(row["number_subject"])
    delete_ids = [r["id"] for r in group if r["id"] != survivor["id"]]
    return merged, delete_ids


def plan_dedupe(conn: sqlite3.Connection) -> tuple[list[tuple], list[int]]:
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM schedule ORDER BY tg_id, id").fetchall()]
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows:
        status = str(row.get("status") or "active").strip().lower() or "active"
        key = (
            row["tg_id"],
            status,
            str(row.get("day") or "").strip().casefold(),
            " ".join(str(row.get("subject") or "").split()).casefold(),
        )
        groups[key].append(row)

    updates = []
    deletes = []
    for group in groups.values():
        if len(group) < 2:
            continue
        timed = [r for r in group if str(r.get("start_time") or "").strip()]
        untimed = [r for r in group if not str(r.get("start_time") or "").strip()]

        survivors = []
        by_start: dict[str, list[dict]] = defaultdict(list)
        for row in timed:
            by_start[str(row["start_time"]).strip()].append(row)
        for sub in by_start.values():
            merged, del_ids = _merge_group(sub)
            survivors.append(merged)
            deletes.extend(del_ids)

        if untimed and survivors:
            # Если номер в неполной строке указан — ищем слот с тем же номером,
            # иначе первый временной слот этого предмета.
            for row in untimed:
                row_num = _num(row.get("number_subject"))
                target = next(
                    (s for s in survivors if row_num and _num(s.get("number_subject")) == row_num),
                    survivors[0],
                )
                merged, _ = _merge_group([target, row])
                target.update(merged)
                deletes.append(row["id"])
        elif untimed:
            merged, del_ids = _merge_group(untimed)
            survivors.append(merged)
            deletes.extend(del_ids)

        for survivor in survivors:
            updates.append(
                (
                    survivor["start_time"],
                    survivor["end_time"],
                    survivor["number_subject"],
                    survivor["room"],
                    survivor["description"],
                    survivor["id"],
                )
            )
    return updates, sorted(set(deletes))


def main() -> None:
    parser = argparse.ArgumentParser(description="Убрать дубли уроков в lead.db")
    parser.add_argument("--db", default="lead.db")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    conn = sqlite3.connect(args.db)
    updates, deletes = plan_dedupe(conn)
    affected_users = sorted({r[0] for r in conn.execute("SELECT tg_id FROM schedule").fetchall()})
    print(f"Строк в schedule: {conn.execute('SELECT COUNT(*) FROM schedule').fetchone()[0]}, пользователей: {len(affected_users)}")
    print(f"Обновить (дописать поля) строк: {len(updates)}, удалить дубли ID: {len(deletes)}")
    print("Удаляемые ID:", deletes)
    if not args.apply:
        print("Проверка без записи. Для применения добавь --apply.")
        conn.close()
        return

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            """
            UPDATE schedule
            SET start_time = ?, end_time = ?, number_subject = ?, room = ?, description = ?
            WHERE id = ?
            """,
            updates,
        )
        for row_id in deletes:
            conn.execute("DELETE FROM schedule WHERE id = ?", (row_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print("Изменения применены.")


if __name__ == "__main__":
    main()
