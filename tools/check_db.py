"""Проверка файла базы без запуска приложения: целостность и основные счётчики.

    python tools/check_db.py                     # data/leads.sqlite3 рядом с main.py
    python tools/check_db.py D:/backups/radar-2026-11-22.sqlite3

Только чтение: файл открывается в режиме ``mode=ro``, ничего не мигрируется и не пишется.
Код возврата 0 — `quick_check` вернул `ok`, иначе 1 (файл повреждён или это не база Radar).
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def report(path: Path) -> tuple[bool, list[str]]:
    lines = [f'Файл: {path}', f'Размер: {path.stat().st_size:,} байт'.replace(',', ' ')]
    con = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=5)
    try:
        integrity = con.execute('PRAGMA quick_check').fetchone()[0]
        lines.append(f'quick_check: {integrity}')
        ok = integrity == 'ok'
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'leads' not in tables:
            return False, lines + ['Это не база Radar: нет таблицы leads.']
        columns = {row[1] for row in con.execute('PRAGMA table_info(leads)')}
        total = con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]
        if 'rank_gate' in columns:
            override = 'COALESCE(gate_override,0)=1' if 'gate_override' in columns else '0'
            archived = "COALESCE(archived_at,'')<>''" if 'archived_at' in columns else '0'
            demo = con.execute('SELECT COUNT(*) FROM leads WHERE demo=1').fetchone()[0] if 'demo' in columns else 0
            live = f' AND demo=0' if 'demo' in columns else ''
            feed = con.execute(f"SELECT COUNT(*) FROM leads WHERE (COALESCE(rank_gate,'')='' OR {override})"
                               f" AND NOT ({archived}){live}").fetchone()[0]
            audit = con.execute(f"SELECT COUNT(*) FROM leads WHERE COALESCE(rank_gate,'')<>'' AND {override}=0{live}").fetchone()[0]
            in_archive = con.execute(f"SELECT COUNT(*) FROM leads WHERE {archived}{live}").fetchone()[0]
            demo_note = f' (демо {demo}, в счётчики ленты не входят)' if demo else ''
            archive_note = f' · в архиве {in_archive}' if 'archived_at' in columns else ''
            lines.append(f'Лидов: {total}{demo_note} · в ленте {feed} · в аудите отбора {audit}{archive_note}')
        else:
            lines.append(f'Лидов: {total} · схема старше ranking/2 (rank_gate нет)')
        if 'lead_events' in tables:
            events = con.execute('SELECT COUNT(*) FROM lead_events').fetchone()[0]
            last = con.execute('SELECT type,created_at FROM lead_events ORDER BY id DESC LIMIT 1').fetchone()
            tail = f', последнее {last[0]} в {last[1]}' if last else ''
            lines.append(f'Событий: {events}{tail}')
        if 'rank_version' in columns:
            version = con.execute('SELECT rank_version, COUNT(*) FROM leads GROUP BY 1 ORDER BY 2 DESC LIMIT 1').fetchone()
            if version:
                lines.append(f'Ранжирование: {version[0]} ({version[1]} лидов)')
        return ok, lines
    finally:
        con.close()


def main():
    raw = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / 'data' / 'leads.sqlite3')
    path = Path(raw).expanduser()
    if not path.is_file():
        print(f'Файл не найден: {path}')
        return 1
    try:
        ok, lines = report(path)
    except sqlite3.DatabaseError as error:
        print(f'Файл не читается как база SQLite: {error}')
        return 1
    print('\n'.join(lines))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
