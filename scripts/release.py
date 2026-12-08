#!/usr/bin/env python3
"""Кроссплатформенный скрипт выпуска релиза HAPilot (Windows + Ubuntu)."""

from __future__ import annotations

import argparse
import json
import py_compile
import re
import subprocess
import sys
from pathlib import Path

from firefox_signing import inspect_signed_xpi

ROOT = Path(__file__).resolve().parent.parent


def _run(cmd: list[str], capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        capture_output=capture,
        check=False,
    )


def _find_python() -> str:
    for rel in (
        ROOT / ".venv-win" / "Scripts" / "python.exe",
        ROOT / ".venv-linux" / "bin" / "python3",
    ):
        if rel.is_file():
            return str(rel)
    return sys.executable


def main() -> int:
    parser = argparse.ArgumentParser(description="Подготовка и публикация релиза HAPilot")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Выполнить проверки и синхронизацию версий без git commit/tag/push",
    )
    args = parser.parse_args()

    version_file = ROOT / "VERSION"
    changelog_file = ROOT / "CHANGELOG.md"
    if not version_file.is_file():
        print("Ошибка: файл VERSION не найден.", file=sys.stderr)
        return 1
    if not changelog_file.is_file():
        print("Ошибка: файл CHANGELOG.md не найден.", file=sys.stderr)
        return 1

    version = version_file.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        print(f"Ошибка: некорректный формат VERSION ('{version}'). Ожидается X.Y.Z", file=sys.stderr)
        return 1

    tag = f"v{version}"
    print(f"=== Подготовка релиза HAPilot {tag} ===")

    changelog = changelog_file.read_text(encoding="utf-8")
    if not re.search(rf"^##\s+\[?v?{re.escape(version)}\]?", changelog, flags=re.MULTILINE):
        print(f"Ошибка: в CHANGELOG.md не найден раздел '## [{version}]'.", file=sys.stderr)
        print(f"Добавьте описание изменений для {version} в начало CHANGELOG.md и повторите.", file=sys.stderr)
        return 1

    if _run(["git", "rev-parse", tag], capture=True).returncode == 0:
        print(f"Ошибка: локальный тег {tag} уже существует. Увеличьте версию в VERSION.", file=sys.stderr)
        return 1

    ls_tags = _run(["git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}"], capture=True)
    if ls_tags.returncode != 0:
        print(f"Ошибка проверки тегов на origin:\n{ls_tags.stderr}", file=sys.stderr)
        return 1
    if tag in (ls_tags.stdout or ""):
        print(f"Ошибка: тег {tag} уже опубликован на GitHub. Увеличьте версию в VERSION.", file=sys.stderr)
        return 1

    for rel in (
        "custom_components/hapilot/manifest.json",
        "hapilot_bridge/manifest.json",
        "hapilot_bridge/manifest.firefox.json",
    ):
        p = ROOT / rel
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("version") != version:
                data["version"] = version
                p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                print(f"Обновлён {rel} -> {version}")

    py_files = sorted(
        list((ROOT / "hapilot_client").rglob("*.py"))
        + list((ROOT / "custom_components").rglob("*.py"))
        + list((ROOT / "scripts").rglob("*.py"))
    )
    print(f"Проверка синтаксиса Python ({len(py_files)} файлов)...")
    for pf in py_files:
        py_compile.compile(str(pf), doraise=True)

    xpi_info = inspect_signed_xpi()
    if xpi_info.get("exact_match"):
        print(f"Firefox signed.xpi актуален для v{version}.")
    else:
        print(
            "Примечание: локальный signed.xpi отличается от текущей версии/файлов "
            f"(xpi={xpi_info.get('xpi_version') or 'нет'}, repo={version}). "
            "При сборке в GitHub Actions расширение будет автоматически подписано через AMO (web-ext)."
        )

    if args.dry_run:
        print(f"DRY-RUN завершён успешно для {tag} (git commit/tag/push пропущены).")
        return 0

    if _run(["git", "add", "-A"]).returncode != 0:
        return 1

    has_changes = _run(["git", "diff", "--cached", "--quiet"]).returncode != 0
    if has_changes:
        if _run(["git", "commit", "-m", f"Release {tag}"]).returncode != 0:
            return 1
    else:
        print("Новых изменений для коммита нет — публикую текущий HEAD.")

    if _run(["git", "push", "origin", "main"]).returncode != 0:
        return 1
    if _run(["git", "tag", "-a", tag, "-m", f"Release {tag}"]).returncode != 0:
        return 1
    if _run(["git", "push", "origin", tag]).returncode != 0:
        return 1

    print("")
    print(f"ГОТОВО! Тег {tag} отправлен на GitHub.")
    print("Сборка:  https://github.com/Radlubit/hapilot/actions")
    print("Релизы:  https://github.com/Radlubit/hapilot/releases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
