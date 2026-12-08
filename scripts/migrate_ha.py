#!/usr/bin/env python3
"""Этап 4: Безопасная миграция конфигураций Home Assistant с ha_desktop_agent на hapilot."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

REMOTE_WORKER = r'''
import difflib, json, pathlib, sys, tarfile
from datetime import datetime

mode = sys.argv[1]  # dry-run | apply
cfg_dir = pathlib.Path("/config")
ts = datetime.now().strftime("%Y%m%d_%H%M%S")

REPLACEMENTS = (
    ("ha_desktop_agent_notification_action", "hapilot_notification_action"),
    ("ha_desktop_agent.notify", "hapilot.notify"),
    ("ha_desktop_agent.open_url", "hapilot.open_url"),
    ("ha_desktop_agent", "hapilot"),
)

targets = []
for name in ("configuration.yaml", "automations.yaml", "scripts.yaml", "scenes.yaml"):
    p = cfg_dir / name
    if p.is_file():
        targets.append(p)

pkg_dir = cfg_dir / "packages"
if pkg_dir.is_dir():
    targets.extend(sorted(p for p in pkg_dir.rglob("*.yaml") if p.is_file()))

storage_dir = cfg_dir / ".storage"
if storage_dir.is_dir():
    targets.extend(sorted(p for p in storage_dir.glob("lovelace*") if p.is_file()))

changes = []
for path in targets:
    try:
        orig = path.read_text(encoding="utf-8")
    except Exception as exc:
        print(f"SKIP {path}: {exc}")
        continue
    updated = orig
    counts = {}
    for old, new in REPLACEMENTS:
        n = updated.count(old)
        if n:
            counts[old] = n
            updated = updated.replace(old, new)
    if updated != orig:
        if path.parent == storage_dir:
            json.loads(updated)  # Проверяем корректность JSON для .storage/lovelace*
        changes.append((path, orig, updated, counts))

print(f"=== Сканирование {cfg_dir} ({len(targets)} файлов) ===")
if not changes:
    print("Упоминаний ha_desktop_agent в конфигах и дашбордах не найдено.")
else:
    for path, orig, updated, counts in changes:
        rel = path.relative_to(cfg_dir).as_posix()
        summary = ", ".join(f"{k}: {v}" for k, v in counts.items())
        print(f"  [ИЗМЕНЕНИЕ] {rel} ({summary})")
        diff = list(
            difflib.unified_diff(
                orig.splitlines(),
                updated.splitlines(),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                n=1,
                lineterm="",
            )
        )
        for line in diff[2:30]:
            print(f"    {line[:160]}")

er_path = storage_dir / "core.entity_registry"
if er_path.is_file():
    try:
        er = json.loads(er_path.read_text(encoding="utf-8"))
        entities = er.get("data", {}).get("entities", [])
        old_ents = [e["entity_id"] for e in entities if e.get("platform") == "ha_desktop_agent"]
        dup_new = [
            e["entity_id"] for e in entities
            if e.get("platform") == "hapilot" and str(e.get("entity_id", "")).endswith("_2")
        ]
        print("\n=== Диагностика реестра сущностей ===")
        print(f"Старых сущностей ha_desktop_agent: {len(old_ents)}")
        if old_ents:
            print("  (Удалите интеграцию 'HA Desktop Agent' в Настройки -> Устройства и службы после проверки)")
        if dup_new:
            print(f"Сущностей hapilot с суффиксом _2 ({len(dup_new)}):")
            for eid in dup_new[:20]:
                print(f"  - {eid}")
            if len(dup_new) > 20:
                print(f"  ... и ещё {len(dup_new) - 20}")
            print("  Совет: после удаления старой интеграции переименуйте _2 обратно в UI HA (или удалите и перезагрузите HAPilot Server).")
    except Exception as exc:
        print(f"\nПредупреждение при чтении core.entity_registry: {exc}")

if mode == "apply" and changes:
    backup_dir = cfg_dir / ".backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_file = backup_dir / f"hapilot_migration_{ts}.tar.gz"
    with tarfile.open(backup_file, "w:gz") as tf:
        for path, _, _, _ in changes:
            tf.add(path, arcname=path.relative_to(cfg_dir).as_posix())
    print(f"\nСоздан бэкап: {backup_file}")
    for path, _, updated, _ in changes:
        path.write_text(updated, encoding="utf-8")
    print(f"Обновлено файлов: {len(changes)}.")
elif mode == "dry-run":
    print("\nРежим DRY-RUN: файлы на сервере не изменялись.")
'''


def _run_local(config_dir: Path, apply: bool) -> int:
    """Локальный запуск на каталоге конфига HA (для тестирования или запуска прямо на HA)."""
    mode = "apply" if apply else "dry-run"
    code = REMOTE_WORKER.replace('pathlib.Path("/config")', f"pathlib.Path({str(config_dir)!r})")
    proc = subprocess.run([sys.executable, "-", mode], input=code, text=True, check=False)
    return proc.returncode


def _run_ssh(host: str, apply: bool, check_config: bool) -> int:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        print("Ошибка: утилита ssh не найдена в PATH.", file=sys.stderr)
        return 1

    mode = "apply" if apply else "dry-run"
    remote_cmd = f"sudo -n python3 - {mode}"
    proc = subprocess.run([ssh_bin, host, remote_cmd], input=REMOTE_WORKER, text=True, check=False)
    if proc.returncode != 0:
        return proc.returncode

    if apply and check_config:
        print("\nПроверка конфигурации Home Assistant (ha core check)...")
        chk = subprocess.run(
            [
                ssh_bin,
                host,
                "sudo -n sh -c 'for f in /run/s6/container_environment/SUPERVISOR_TOKEN /var/run/s6/container_environment/SUPERVISOR_TOKEN; do [ -r \"$f\" ] && export SUPERVISOR_TOKEN=\"$(cat \"$f\")\" && break; done; ha core check'",
            ],
            check=False,
        )
        return chk.returncode
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Миграция автоматизаций, скриптов и дашбордов Home Assistant с ha_desktop_agent на hapilot"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HA_SSH_HOST", "haos"),
        help="SSH-хост Home Assistant (по умолчанию HA_SSH_HOST или 'haos')",
    )
    parser.add_argument(
        "--local-config",
        type=Path,
        help="Выполнить на локальной папке /config вместо SSH (для тестов или запуска на сервере)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Применить замены (с обязательным созданием бэкапа). Без флага работает dry-run.",
    )
    parser.add_argument(
        "--no-check",
        action="store_true",
        help="Не запускать ha core check после --apply",
    )
    args = parser.parse_args()

    if args.local_config:
        return _run_local(args.local_config.resolve(), args.apply)
    return _run_ssh(args.host, args.apply, not args.no_check)


if __name__ == "__main__":
    raise SystemExit(main())
