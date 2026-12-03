#!/bin/sh
# Установка claude-tabs для текущего пользователя. Повторный запуск безопасен.
#   ./install.sh                     — всё, включая исключение Konsole из восстановления сеанса KDE
#   ./install.sh --keep-kde-konsole  — не трогать настройки сеанса KDE
set -eu
REPO=$(cd "$(dirname "$0")" && pwd -P)
CFG="${XDG_CONFIG_HOME:-$HOME/.config}"
BIN_DIR="$HOME/.local/bin"
UNIT_DIR="$CFG/systemd/user"
AUTOSTART="$CFG/autostart"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
CONF="$CFG/claude-tabs"
KDE=1
for a in "$@"; do
  case "$a" in
    --keep-kde-konsole) KDE=0 ;;
    -h|--help) sed -n '2,4p' "$0"; exit 0 ;;
    *) echo "Неизвестный ключ: $a" >&2; exit 2 ;;
  esac
done

for p in "$REPO" "$HOME"; do
  case "$p" in
    *[!A-Za-z0-9._/-]*) echo "Путь содержит пробел или особые символы: $p" >&2
                        echo "Konsole режет команду вкладки по пробелам, а пути подставляются в файлы настроек," >&2
                        echo "поэтому допустимы только латинские буквы, цифры и . _ / -" >&2
                        exit 1 ;;
  esac
done
for c in python3 konsole notify-send systemctl; do
  command -v "$c" >/dev/null 2>&1 || { echo "Не найдена программа $c" >&2; exit 1; }
done
command -v qdbus6 >/dev/null 2>&1 || command -v qdbus-qt6 >/dev/null 2>&1 || command -v qdbus >/dev/null 2>&1 \
  || { echo "Не найдена программа qdbus6 (пакет qt6-tools)" >&2; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || { echo "Нужен Python 3.10 или новее" >&2; exit 1; }

chmod +x "$REPO/bin/claude-tabs" "$REPO/bin/claude-tabs-tab"
mkdir -p "$BIN_DIR" "$UNIT_DIR" "$AUTOSTART" "$APPS" "$CONF"
ln -sfn "$REPO/bin/claude-tabs" "$BIN_DIR/claude-tabs"
sub() { sed -e "s|@REPO@|$REPO|g" -e "s|@BIN@|$BIN_DIR/claude-tabs|g" "$1" > "$2"; }
sub "$REPO/systemd/claude-tabs-save.service" "$UNIT_DIR/claude-tabs-save.service"
sub "$REPO/systemd/claude-tabs-save.timer" "$UNIT_DIR/claude-tabs-save.timer"
sub "$REPO/desktop/claude-tabs-prompt.desktop" "$AUTOSTART/claude-tabs-prompt.desktop"
sub "$REPO/desktop/claude-tabs.desktop" "$APPS/claude-tabs.desktop"
systemctl --user daemon-reload
systemctl --user enable --now claude-tabs-save.timer
echo "Команда: $BIN_DIR/claude-tabs (ссылка на $REPO/bin/claude-tabs)"
echo "Таймер снимков включён: claude-tabs-save.timer, раз в 2 минуты, пока открыт сеанс Plasma."
echo "Уведомление после входа: $AUTOSTART/claude-tabs-prompt.desktop"
echo "Пункт меню «Восстановить вкладки Claude»: $APPS/claude-tabs.desktop"

if [ "$KDE" = 1 ]; then
  KW=$(command -v kwriteconfig6 || command -v kwriteconfig5 || true)
  KR=$(command -v kreadconfig6 || command -v kreadconfig5 || true)
  if [ -n "$KW" ] && [ -n "$KR" ]; then
    cur=$("$KR" --file ksmserverrc --group General --key excludeApps)
    if printf '%s\n' "$cur" | tr ',:' '\n\n' | grep -qix konsole; then
      echo "Konsole уже исключён из восстановления сеанса KDE."
    else
      printf '%s\n' "$cur" > "$CONF/kde-excludeApps.before"
      "$KW" --file ksmserverrc --group General --key excludeApps "${cur:+$cur,}konsole"
      echo "Konsole исключён из восстановления сеанса KDE (было: «$cur»). Отмена: ./uninstall.sh"
    fi
  else
    echo "kwriteconfig6 не найден: настройки сеанса KDE не менялись."
  fi
fi

"$BIN_DIR/claude-tabs" save || true
