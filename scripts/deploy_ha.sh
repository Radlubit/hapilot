#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_PARENT="$ROOT/custom_components"
COMP="hapilot"

HA_HOST="${HA_SSH_HOST:-haos}"
DO_RESTART="${HA_RESTART:-1}"

if [ ! -d "$SRC_PARENT/$COMP" ]; then
    echo "Ошибка: каталог $SRC_PARENT/$COMP не найден." >&2
    exit 1
fi

echo "1/2 Отправка интеграции $COMP на $HA_HOST..."
tar -C "$SRC_PARENT" \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    -cf - "$COMP" | ssh "$HA_HOST" \
    "sudo -n sh -c 'mkdir -p /config/custom_components && rm -rf /config/custom_components/$COMP && tar -C /config/custom_components -xf -'"

echo "Файлы интеграции скопированы в /config/custom_components/$COMP."

if [ "$DO_RESTART" = "1" ]; then
    echo "2/2 Проверка конфигурации и перезапуск Home Assistant..."
    ssh "$HA_HOST" "sudo -n sh -c '
        for f in /run/s6/container_environment/SUPERVISOR_TOKEN /var/run/s6/container_environment/SUPERVISOR_TOKEN; do
            if [ -r \"\$f\" ]; then
                export SUPERVISOR_TOKEN=\"\$(cat \"\$f\")\"
                break
            fi
        done
        if [ -n \"\${SUPERVISOR_TOKEN:-}\" ]; then
            ha core check && ha core restart
        else
            zsh -l -c \"ha core check && ha core restart\"
        fi
    '"
    echo "Home Assistant перезапускается (обычно занимает 30–60 секунд)."
else
    echo "2/2 Перезапуск HA пропущен (HA_RESTART=0)."
fi