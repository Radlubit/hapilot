#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

VERSION="$(tr -d '[:space:]' < "$ROOT/VERSION")"
VENV_PY="$ROOT/.venv-linux/bin/python3"

if [ ! -x "$VENV_PY" ]; then
    python3 -m venv "$ROOT/.venv-linux"
    "$VENV_PY" -m pip install --upgrade pip
    "$VENV_PY" -m pip install -r "$ROOT/requirements.txt" pyinstaller
fi

"$VENV_PY" -m PyInstaller --noconfirm --onedir \
    --name hapilot \
    --distpath "$ROOT/dist/linux" \
    --workpath "$ROOT/build/linux" \
    --specpath "$ROOT/build/linux" \
    --paths "$ROOT/hapilot_client" \
    --add-data "$ROOT/hapilot_client/icon.svg:." \
    --add-data "$ROOT/VERSION:." \
    --add-data "$ROOT/hapilot_bridge:hapilot_bridge" \
    "$ROOT/hapilot_client/main.py"

PKG="$ROOT/build/deb/hapilot-client_${VERSION}_amd64"
rm -rf "$ROOT/build/deb"
mkdir -p \
    "$PKG/DEBIAN" \
    "$PKG/opt" \
    "$PKG/usr/bin" \
    "$PKG/usr/share/applications" \
    "$PKG/usr/share/icons/hicolor/scalable/apps" \
    "$PKG/usr/share/gnome-shell/extensions" \
    "$PKG/etc/xdg/autostart"

cp -r "$ROOT/dist/linux/hapilot" "$PKG/opt/hapilot"
cp "$ROOT/hapilot_client/icon.svg" "$PKG/usr/share/icons/hicolor/scalable/apps/hapilot.svg"
cp -r "$ROOT/packaging/linux/hapilot-panel@radlubit" "$PKG/usr/share/gnome-shell/extensions/"
ln -s /opt/hapilot/hapilot "$PKG/usr/bin/hapilot"

cat << 'DESKTOP_EOF' > "$PKG/usr/share/applications/hapilot.desktop"
[Desktop Entry]
Type=Application
Name=HAPilot
Comment=Панель Home Assistant, уведомления и медиацентр ПК
Exec=/usr/bin/hapilot --toggle
Icon=hapilot
Terminal=false
Categories=Utility;Network;
DESKTOP_EOF

cat << 'AUTO_EOF' > "$PKG/etc/xdg/autostart/hapilot.desktop"
[Desktop Entry]
Type=Application
Name=HAPilot
Exec=/usr/bin/hapilot
Icon=hapilot
Terminal=false
X-GNOME-Autostart-enabled=true
X-GNOME-Autostart-Delay=5
AUTO_EOF

cat << CTRL_EOF > "$PKG/DEBIAN/control"
Package: hapilot-client
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: amd64
Maintainer: Radlubit <https://github.com/Radlubit/hapilot>
Depends: playerctl, libnotify-bin, wireplumber | pulseaudio-utils, pipewire-bin | pulseaudio-utils, libxcb-cursor0, libnss3, libegl1, libxkbcommon0
Description: HAPilot Client — cross-platform Home Assistant desktop companion (tray, notifications, media center, telemetry)
CTRL_EOF

cat << 'POST_EOF' > "$PKG/DEBIAN/postinst"
#!/bin/sh
set -e
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q /usr/share/applications || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
POST_EOF
cp "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/postrm"
chmod 0755 "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/postrm"

mkdir -p "$ROOT/release"
dpkg-deb --root-owner-group --build "$PKG" "$ROOT/release/hapilot-client_${VERSION}_amd64.deb"
echo "Готово: $ROOT/release/hapilot-client_${VERSION}_amd64.deb"
