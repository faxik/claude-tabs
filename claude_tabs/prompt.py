"""Уведомление при входе в систему: «найден снимок, восстановить?»."""
from __future__ import annotations

import html
import shutil
import subprocess

from .common import LOG, fmt_time, plural
from .store import Choice


def programs_text(programs: list[str], limit: int = 4) -> str:
    """Фраза для уведомления: какие программы запустятся вместе с сессиями."""
    if not programs:
        return ""
    shown = "; ".join(programs[:limit])
    more = f" и ещё {len(programs) - limit}" if len(programs) > limit else ""
    return f" В оболочках запустятся: {shown}{more}."


def body_text(choice: Choice, programs: list[str] | None = None) -> str:
    e = choice.entry
    n = len(choice.restorable)
    wins = e.window_count()
    if choice.source == "pinned":
        n_pin = n - len(choice.extra)
        text = (f"Вы закрепили {plural(n_pin, 'сессию', 'сессии', 'сессий')} Claude {fmt_time(choice.pinned_at)} "
                f"(окон Konsole: {wins}). Открыть их снова?")
        if choice.extra:
            text += f" Добавятся и {plural(len(choice.extra), 'сессия', 'сессии', 'сессий')}, открытые после закрепления."
    elif choice.source == "previous-boot":
        text = (f"До перезагрузки было открыто {plural(n, 'сессия', 'сессии', 'сессий')} Claude "
                f"в {plural(wins, 'окне', 'окнах', 'окнах')} Konsole (снимок {fmt_time(e.last_seen)}). "
                f"Открыть их снова?")
    else:
        text = (f"Не открыто {plural(n, 'сессия', 'сессии', 'сессий')} Claude, которые работали "
                f"{fmt_time(e.last_seen)}. Открыть их снова?")
    text += programs_text(programs or [])
    if choice.alternatives:
        text += " Есть и другие снимки: claude-tabs list."
    return text


def ask(choice: Choice, runner=subprocess.run, programs: list[str] | None = None) -> str | None:
    """Показать уведомление и дождаться ответа. Возвращает «restore», «dismiss»
    или None (уведомление закрыли без выбора)."""
    exe = shutil.which("notify-send")
    if not exe:
        LOG.error("нет программы notify-send (пакет libnotify-bin)")
        return None
    cmd = [exe, "--app-name=claude-tabs", "--icon=utilities-terminal", "--urgency=critical", "--wait",
           "--action=restore=Восстановить", "--action=dismiss=Не нужно",
           # Plasma читает тело уведомления как разметку: имя файла вида «<!--» спрятало
           # бы остаток текста, в том числе список программ, на который дают согласие.
           "Вкладки Claude Code", html.escape(body_text(choice, programs), quote=False)]
    LOG.debug("уведомление: %s", cmd)
    res = runner(cmd, capture_output=True, text=True)
    action = (res.stdout or "").strip().splitlines()[-1:] or [""]
    LOG.info("уведомление: ответ %r (код %s)", action[0], res.returncode)
    return action[0] if action[0] in ("restore", "dismiss") else None


def notify_result(text: str, runner=subprocess.run) -> None:
    exe = shutil.which("notify-send")
    if exe:
        runner([exe, "--app-name=claude-tabs", "--icon=utilities-terminal", "Вкладки Claude Code", text],
               capture_output=True, text=True)
