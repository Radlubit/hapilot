#!/usr/bin/env python3
"""Проверка, упаковка и автоматическая подпись Firefox-расширения HAPilot Bridge (AMO / web-ext)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BRIDGE_DIR = ROOT / "hapilot_bridge"
SIGNED_XPI = BRIDGE_DIR / "signed.xpi"
FIREFOX_MANIFEST = BRIDGE_DIR / "manifest.firefox.json"
SHARED_JS = ("background.js", "bridge.js", "hook.js")
EXPECTED_GECKO_ID = "bridge@hapilot.radlubit.local"


def _norm_bytes(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def inspect_signed_xpi(xpi_path: Path = SIGNED_XPI) -> dict:
    """Проверяет подпись Mozilla и соответствие файлов внутри .xpi текущему hapilot_bridge/."""
    if not xpi_path.is_file():
        return {"exists": False, "valid_sig": False, "reason": "signed.xpi отсутствует"}

    try:
        with zipfile.ZipFile(xpi_path) as zf:
            names = set(zf.namelist())
            has_sig = any(n.startswith("META-INF/") and n.endswith(".rsa") for n in names)
            if "manifest.json" not in names:
                return {"exists": True, "valid_sig": False, "reason": "в .xpi нет manifest.json"}
            xpi_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            gecko_id = (
                xpi_manifest.get("browser_specific_settings", {})
                .get("gecko", {})
                .get("id", "")
            )
            xpi_version = str(xpi_manifest.get("version", ""))

            repo_manifest = _load_json(FIREFOX_MANIFEST)
            repo_version = str(repo_manifest.get("version", ""))

            js_match = True
            mismatched_files: list[str] = []
            for fname in SHARED_JS:
                repo_file = BRIDGE_DIR / fname
                if fname not in names or not repo_file.is_file():
                    js_match = False
                    mismatched_files.append(fname)
                    continue
                if _norm_bytes(zf.read(fname)) != _norm_bytes(repo_file.read_bytes()):
                    js_match = False
                    mismatched_files.append(fname)

            xpi_m_no_ver = {k: v for k, v in xpi_manifest.items() if k != "version"}
            repo_m_no_ver = {k: v for k, v in repo_manifest.items() if k != "version"}
            manifest_body_match = xpi_m_no_ver == repo_m_no_ver
            if not manifest_body_match:
                mismatched_files.append("manifest.firefox.json")

            version_match = xpi_version == repo_version
            id_match = gecko_id == EXPECTED_GECKO_ID
            content_match = js_match and manifest_body_match

            return {
                "exists": True,
                "valid_sig": has_sig and id_match,
                "has_rsa": has_sig,
                "id_match": id_match,
                "gecko_id": gecko_id,
                "xpi_version": xpi_version,
                "repo_version": repo_version,
                "version_match": version_match,
                "content_match": content_match,
                "exact_match": has_sig and id_match and content_match and version_match,
                "mismatched_files": mismatched_files,
                "reason": "ok" if (has_sig and id_match) else "неверная подпись или Gecko ID",
            }
    except Exception as exc:
        return {"exists": True, "valid_sig": False, "reason": f"ошибка чтения .xpi: {exc}"}


def prepare_staging_dir(target_dir: Path) -> Path:
    """Собирает чистый каталог с LF-нормализованными файлами для web-ext."""
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIREFOX_MANIFEST, target_dir / "manifest.json")
    for fname in SHARED_JS:
        src = BRIDGE_DIR / fname
        if not src.is_file():
            raise FileNotFoundError(f"Отсутствует файл расширения: {src}")
        (target_dir / fname).write_bytes(_norm_bytes(src.read_bytes()))
    return target_dir


def _find_web_ext_cmd() -> list[str]:
    web_ext = shutil.which("web-ext")
    if web_ext:
        return [web_ext]
    npx = shutil.which("npx")
    if npx:
        return [npx, "--yes", "web-ext"]
    raise RuntimeError("Не найдены ни web-ext, ни npx (Node.js) для автоматической подписи.")


def sign_with_amo(issuer: str, secret: str, out_xpi: Path = SIGNED_XPI, timeout: int = 960) -> Path:
    """Подписывает текущую версию расширения на AMO (unlisted) и сохраняет в out_xpi."""
    cmd_base = _find_web_ext_cmd()
    with tempfile.TemporaryDirectory(prefix="hapilot-amo-") as tmp:
        tmp_path = Path(tmp)
        src_dir = prepare_staging_dir(tmp_path / "src")
        art_dir = tmp_path / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)

        cmd = [
            *cmd_base,
            "sign",
            "--channel=unlisted",
            f"--source-dir={src_dir}",
            f"--artifacts-dir={art_dir}",
            f"--api-key={issuer}",
            f"--api-secret={secret}",
        ]

        # Скрываем секреты при логировании команды
        safe_cmd = [
            (c.split("=", 1)[0] + "=***") if c.startswith(("--api-key=", "--api-secret=")) else c
            for c in cmd
        ]
        print("Запуск:", " ".join(safe_cmd))

        proc = subprocess.run(cmd, timeout=timeout, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"web-ext sign завершился с кодом {proc.returncode}")

        xpis = sorted(art_dir.glob("*.xpi"))
        if not xpis:
            raise RuntimeError("web-ext завершился успешно, но .xpi в артефактах не найден.")

        candidate = xpis[0]
        info = inspect_signed_xpi(candidate)
        if not info.get("valid_sig"):
            raise RuntimeError(f"Подписанный файл не прошёл проверку: {info.get('reason')}")

        out_xpi.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidate, out_xpi)
        print(f"Подписанный .xpi сохранён: {out_xpi} (v{info.get('xpi_version')})")
        return out_xpi


def cmd_check(strict: bool) -> int:
    info = inspect_signed_xpi()
    print(json.dumps(info, indent=2, ensure_ascii=False))
    if not info.get("valid_sig"):
        return 1
    if strict and not info.get("exact_match"):
        return 1
    return 0


def cmd_sign(strict: bool) -> int:
    info = inspect_signed_xpi()
    print("Текущее состояние signed.xpi:", json.dumps(info, ensure_ascii=False))

    if info.get("exact_match"):
        print("signed.xpi уже актуален и подписан для текущей версии — пропуск отправки на AMO.")
        return 0

    issuer = os.environ.get("AMO_JWT_ISSUER", "").strip()
    secret = os.environ.get("AMO_JWT_SECRET", "").strip()

    if not issuer or not secret:
        msg = "Переменные AMO_JWT_ISSUER / AMO_JWT_SECRET не заданы — автоподпись на AMO пропущена."
        if info.get("valid_sig") and info.get("content_match"):
            print(f"Предупреждение: {msg} Будет использован существующий signed.xpi (v{info.get('xpi_version')}).")
            return 0
        print(f"Предупреждение: {msg}", file=sys.stderr)
        return 1 if strict else 0

    if info.get("valid_sig") and info.get("version_match") and not info.get("content_match"):
        print(
            "Ошибка: файлы в hapilot_bridge/ изменились, но version в manifest.firefox.json "
            f"остался {info.get('repo_version')} (AMO не примет повторную загрузку той же версии). "
            "Увеличьте VERSION / version в manifest.firefox.json.",
            file=sys.stderr,
        )
        return 1

    sign_with_amo(issuer, secret)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Управление подписью Firefox-расширения HAPilot Bridge")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Проверить существующий hapilot_bridge/signed.xpi")
    group.add_argument("--sign", action="store_true", help="Подписать через AMO (если нужно и заданы ключи)")
    group.add_argument("--pack-unsigned", metavar="OUT_XPI", help="Собрать неподписанный .xpi")
    parser.add_argument("--strict", action="store_true", help="Падать при отсутствии ключей или несовпадении версии")
    args = parser.parse_args()

    if args.check:
        return cmd_check(args.strict)
    if args.sign:
        return cmd_sign(args.strict)

    out = Path(args.pack_unsigned).resolve()
    with tempfile.TemporaryDirectory(prefix="hapilot-unsigned-") as tmp:
        src_dir = prepare_staging_dir(Path(tmp))
        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name in ("manifest.json", *SHARED_JS):
                zf.write(src_dir / name, arcname=name)
    print(f"Собран неподписанный архив: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
