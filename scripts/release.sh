#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

[[ -f VERSION ]] || { echo "Ошибка: файл VERSION не найден." >&2; exit 1; }
[[ -f CHANGELOG.md ]] || { echo "Ошибка: файл CHANGELOG.md не найден." >&2; exit 1; }

VERSION="$(tr -d '[:space:]' < VERSION)"
if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "Ошибка: некорректный формат VERSION ('$VERSION'). Ожидается X.Y.Z" >&2
    exit 1
fi
TAG="v${VERSION}"

echo "=== Подготовка релиза HAPilot ${TAG} ==="

if ! grep -Eq "^##[[:space:]]+\[?v?${VERSION//./\\.}\]?" CHANGELOG.md; then
    echo "Ошибка: в CHANGELOG.md не найден раздел '## [${VERSION}]'." >&2
    echo "Добавьте описание изменений для ${VERSION} в начало CHANGELOG.md и повторите." >&2
    exit 1
fi

if git rev-parse "$TAG" >/dev/null 2>&1; then
    echo "Ошибка: локальный тег ${TAG} уже существует. Увеличьте версию в VERSION." >&2
    exit 1
fi
if git ls-remote --tags origin "refs/tags/${TAG}" | grep -q "${TAG}"; then
    echo "Ошибка: тег ${TAG} уже опубликован на GitHub. Увеличьте версию в VERSION." >&2
    exit 1
fi

python3 - "$VERSION" <<'PY'
import json, pathlib, sys
ver = sys.argv[1]
for rel in (
    "custom_components/hapilot/manifest.json",
    "hapilot_bridge/manifest.json",
    "hapilot_bridge/manifest.firefox.json",
):
    p = pathlib.Path(rel)
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
        if data.get("version") != ver:
            data["version"] = ver
            p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Обновлён {rel} -> {ver}")
PY

PYTHON_BIN="${ROOT}/.venv-linux/bin/python3"
[[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="python3"
echo "Проверка синтаксиса Python..."
mapfile -t PY_FILES < <(find hapilot_client custom_components -name '*.py' -type f)
"$PYTHON_BIN" -m py_compile "${PY_FILES[@]}"

git add -A
if ! git diff --cached --quiet; then
    git commit -m "Release ${TAG}"
else
    echo "Новых изменений для коммита нет — публикую текущий HEAD."
fi

git push origin main
git tag -a "$TAG" -m "Release ${TAG}"
git push origin "$TAG"

echo ""
echo "ГОТОВО! Тег ${TAG} отправлен на GitHub."
echo "Сборка:  https://github.com/Radlubit/hapilot/actions"
echo "Релизы:  https://github.com/Radlubit/hapilot/releases"
