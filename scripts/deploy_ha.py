#!/usr/bin/env python3
"""Кроссплатформенный деплой интеграции custom_components/hapilot на Home Assistant по SSH."""

from __future__ import annotations

import argparse
import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMP_NAME = "hapilot"
SRC_DIR = ROOT / "custom_components" / COMP_NAME


def _build_tar_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for path in sorted([SRC_DIR, *SRC_DIR.rglob("*")]):
            rel_parts = path.relative_to(SRC_DIR.parent).parts
            if "__pycache__" in rel_parts or path.suffix in (".pyc", ".pyo"):
                continue
            arcname = "/".join(rel_parts)
            ti = tf.gettarinfo(str(path), arcname=arcname)
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            ti.mode = 0o755 if path.is_dir() else 0o644
            if path.is_file():
                with path.open("rb") as f:
                    tf.addfile(ti, f)
            else:
                tf.addfile(ti)
    return buf.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description="Деплой интеграции HAPilot Server на Home Assistant")
    parser.add_argument(
        "--host",
        default=os.environ.get("HA_SSH_HOST", "haos"),
        help="SSH-хост Home Assistant (по умолчанию HA_SSH_HOST или 'haos')",
    )
    parser.add_argument(
        "--no-restart",
        action="store_true",
        help="Не перезапускать Home Assistant после копирования",
    )
    args = parser.parse_args()

    if not SRC_DIR.is_dir():
        print(f"Ошибка: каталог {SRC_DIR} не найден.", file=sys.stderr)
        return 1

    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        print("Ошибка: утилита ssh не найдена в PATH.", file=sys.stderr)
        return 1

    do_restart = (not args.no_restart) and os.environ.get("HA_RESTART", "1") == "1"

    print(f"1/2 Отправка интеграции {COMP_NAME} на {args.host}...")
    tar_data = _build_tar_bytes()
    remote_unpack = (
        f"sudo -n sh -c 'mkdir -p /config/custom_components && "
        f"rm -rf /config/custom_components/{COMP_NAME} && "
        f"tar -C /config/custom_components -xf -'"
    )
    p1 = subprocess.run([ssh_bin, args.host, remote_unpack], input=tar_data, check=False)
    if p1.returncode != 0:
        return p1.returncode
    print(f"Файлы интеграции скопированы в /config/custom_components/{COMP_NAME}.")

    if do_restart:
        print("2/2 Проверка конфигурации и перезапуск Home Assistant...")
        remote_restart = (
            "sudo -n sh -c '\n"
            "for f in /run/s6/container_environment/SUPERVISOR_TOKEN /var/run/s6/container_environment/SUPERVISOR_TOKEN; do\n"
            "  if [ -r \"$f\" ]; then export SUPERVISOR_TOKEN=\"$(cat \"$f\")\"; break; fi\n"
            "done\n"
            "if [ -n \"${SUPERVISOR_TOKEN:-}\" ]; then\n"
            "  ha core check && ha core restart\n"
            "else\n"
            "  zsh -l -c \"ha core check && ha core restart\"\n"
            "fi\n"
            "'"
        )
        p2 = subprocess.run([ssh_bin, args.host, remote_restart], check=False)
        if p2.returncode != 0:
            return p2.returncode
        print("Home Assistant перезапускается (обычно занимает 30–60 секунд).")
    else:
        print("2/2 Перезапуск HA пропущен.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
