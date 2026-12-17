"""Уведомление при входе в систему: «найден снимок, восстановить?»."""
from __future__ import annotations

import html
import shutil
import subprocess

from .common import LOG, fmt_time, plural
from .notifier import NotifyError, ask_with_buttons
from .store import Choice


def programs_text(programs: list[str]) -> str:
    """Фраза для уведомления: какие программы запустятся вместе с сессиями. Все до
    одной: кнопка запускает ровно этот список, «и ещё N» было бы согласием вслепую."""
    if not programs:
        return ""
    return f" В оболочках запустятся: {'; '.join(programs)}."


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


def ask(choice: Choice, programs: list[str] | None = None, show=ask_with_buttons) -> str | None:
    """Показать уведомление и дождаться ответа. Возвращает «restore», «dismiss»
    или None (уведомление закрыли без выбора либо показать его с кнопками не вышло)."""
    # Plasma читает тело уведомления как разметку: имя файла вида «<!--» спрятало
    # бы остаток текста, в том числе список программ, на который дают согласие.
    body = html.escape(body_text(choice, programs), quote=False)
    try:
        answer = show("Вкладки Claude Code", body, [("restore", "Восстановить"), ("dismiss", "Не нужно")])
    except NotifyError as exc:
        LOG.warning("%s; показываю без кнопок", exc)
        notify_result(f"{body} Команда в терминале: claude-tabs restore", urgent=True)
        return None
    LOG.info("уведомление: ответ %r", answer)
    return answer


def notify_result(text: str, urgent: bool = False, runner=subprocess.run) -> None:
    """Уведомление без кнопок: ответа не ждёт."""
    exe = shutil.which("notify-send")
    if not exe:
        LOG.error("нет программы notify-send (пакет libnotify-bin): %s", text)
        return
    try:
        runner([exe, "--app-name=claude-tabs", "--icon=utilities-terminal", *(["--urgency=critical"] if urgent else []),
                "Вкладки Claude Code", text], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:      # зависший показ не должен держать prompt.lock
        LOG.error("notify-send не ответил: %s", text)
