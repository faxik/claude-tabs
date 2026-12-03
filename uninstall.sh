#!/bin/sh
# Удаление claude-tabs. Снимки остаются (на случай, если они ещё нужны);
#   ./uninstall.sh --purge  — удалить и их.
set -eu
CFG="${XDG_CONFIG_HOME:-$HOME/.config}"
CONF="$CFG/claude-tabs"
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/claude-tabs"
PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

systemctl --user disable --now claude-tabs-save.timer 2>/dev/null || true
rm -f "$CFG/systemd/user/claude-tabs-save.timer" "$CFG/systemd/user/claude-tabs-save.service"
systemctl --user daemon-reload || true
rm -f "$CFG/autostart/claude-tabs-prompt.desktop" "${XDG_DATA_HOME:-$HOME/.local/share}/applications/claude-tabs.desktop"
[ -L "$HOME/.local/bin/claude-tabs" ] && rm -f "$HOME/.local/bin/claude-tabs"

if [ -f "$CONF/kde-excludeApps.before" ]; then
  KW=$(command -v kwriteconfig6 || command -v kwriteconfig5 || true)
  if [ -n "$KW" ]; then
    before=$(cat "$CONF/kde-excludeApps.before")
    "$KW" --file ksmserverrc --group General --key excludeApps "$before"
    echo "Исключения сеанса KDE возвращены к прежнему значению: «$before»."
  fi
  rm -f "$CONF/kde-excludeApps.before"
fi
rm -f "$CONF/debug"
rmdir "$CONF" 2>/dev/null || true
if [ "$PURGE" = 1 ]; then
  rm -rf "$STATE"
  echo "Снимки удалены."
else
  echo "Снимки оставлены в $STATE (удалить: ./uninstall.sh --purge)."
fi
echo "claude-tabs удалён."
