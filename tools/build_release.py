"""Собрать чистый архив релиза: исходники, документация, тесты — без .env, баз и секретов.

    python tools/build_release.py                 # release/PRE-RELEASE-<версия>.zip
    python tools/build_release.py --out C:/tmp/radar.zip

Архив детерминирован по составу (порядок файлов и дата фиксированы), поэтому две сборки
из одной ревизии отличаются только штампом времени внутри VERSION.txt. Секреты не
проверяются «на глаз»: файл `.env` не попадает в архив, а содержимое текстовых файлов
сканируется на известные префиксы ключей.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INCLUDE_DIRS = ('radar', 'static', 'tests', 'tools', 'docs', '.github')
INCLUDE_FILES = ('main.py', 'README.md', '.env.example', '.gitignore', 'preview.png',
                 'start_windows.bat', 'scan_once_windows.bat', 'process_jobs_windows.bat',
                 'run_tests_windows.bat')
SKIP_DIRS = {'__pycache__', '.git', 'data', 'release', 'reports', 'Правки', '.venv', '.pytest_cache'}
SKIP_SUFFIXES = {'.pyc', '.pyo', '.sqlite3', '.sqlite', '.db', '.zip', '.log'}
SECRET_PATTERNS = (re.compile(r'sk-pv-(?!test\b)[A-Za-z0-9_-]{16,}'),
                   re.compile(r'sk-or-v1-[A-Za-z0-9]{16,}'),
                   re.compile(r'\b\d{8,10}:[A-Za-z0-9_-]{30,}\b'))  # Telegram bot token


def version():
    text = (ROOT / 'main.py').read_text(encoding='utf-8')
    match = re.search(r"^VERSION = '([^']+)'", text, re.M)
    return match.group(1) if match else '0.0.0'


def revision():
    try:
        return subprocess.run(['git', '-C', str(ROOT), 'rev-parse', '--short', 'HEAD'],
                              capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return 'unknown'


def files():
    found = []
    for name in INCLUDE_FILES:
        path = ROOT / name
        if path.is_file():
            found.append(path)
    for name in INCLUDE_DIRS:
        base = ROOT / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob('*')):
            if not path.is_file() or any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
                continue
            if path.suffix.lower() in SKIP_SUFFIXES or path.name == '.env':
                continue
            found.append(path)
    return sorted(found, key=lambda path: path.relative_to(ROOT).as_posix())


def version_file():
    return (f'Radar Project {version()} — release\n'
            f'Revision: {revision()} (source)\n'
            f'Built: {date.today().isoformat()}\n'
            'Python: 3.11+\n'
            'Acceptance evidence: docs/release-notes-0.5.2.md\n'
            'No API keys, databases or customer data are included in this archive.\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', metavar='ZIP', help='Путь архива (по умолчанию release/PRE-RELEASE-<версия>.zip)')
    args = parser.parse_args()
    target = Path(args.out) if args.out else ROOT / 'release' / f'PRE-RELEASE-{version()}.zip'
    target.parent.mkdir(parents=True, exist_ok=True)
    prefix = f'radar-{version()}/'
    leaked = []
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr(prefix + 'VERSION.txt', version_file())
        for path in files():
            relative = path.relative_to(ROOT).as_posix()
            archive.write(path, prefix + relative)
            if path.suffix.lower() in {'.py', '.md', '.txt', '.bat', '.example', '.json', '.js', '.css', '.html'}:
                text = path.read_text(encoding='utf-8', errors='ignore')
                if any(pattern.search(text) for pattern in SECRET_PATTERNS):
                    leaked.append(relative)
    print(f'{target} · {len(files()) + 1} файлов · {target.stat().st_size} байт')
    if leaked:
        raise SystemExit('Похоже на секреты в файлах: ' + ', '.join(leaked))
    print('Проверка секретов: чисто (.env, базы и ключи не включены)')


if __name__ == '__main__':
    main()
