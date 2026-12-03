"""Снимок: какие окна и вкладки открыты в Konsole и какая сессия Claude в какой вкладке."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from .common import LOG
from .konsole import KonsoleBus
from .procfs import ClaudeSession, ProcFS, live_sessions, looks_like_claude

SNAPSHOT_VERSION = 1

# Флаги запуска, которые переносятся при возобновлении. Всё остальное
# отбрасывается: позиционные аргументы (стартовый запрос — его нельзя
# отправить повторно), выбор сессии (--resume, --continue, --session-id,
# --fork-session, --name), а также любые незнакомые флаги.
BOOL_FLAGS = {
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--chrome", "--no-chrome", "--ide", "--strict-mcp-config", "--verbose",
}
VALUE_FLAGS = {"--permission-mode", "--model", "--effort", "--agent", "--fallback-model",
               "--settings", "--plugin-dir"}
VARIADIC_FLAGS = {"--add-dir", "--mcp-config", "--allowedTools", "--allowed-tools",
                  "--disallowedTools", "--disallowed-tools"}
PATH_FLAGS = {"--add-dir", "--plugin-dir", "--mcp-config", "--settings"}
# Флаги, которые не переносятся, но берут значение: значение отбрасывается
# вместе с ними, иначе текст вроде «--dangerously-skip-permissions» в значении
# прочитался бы как флаг.
DROP_REQUIRED_VALUE = {"--session-id", "--name", "-n", "--system-prompt", "--append-system-prompt",
                       "--system-prompt-file", "--append-system-prompt-file", "--output-format",
                       "--input-format", "--max-turns", "--tools", "--betas", "--setting-sources",
                       "--json-schema", "--permission-prompt-tool", "--max-budget-usd", "--agents",
                       "--environment", "--plugin-url", "--remote-control-session-name-prefix"}
DROP_OPTIONAL_VALUE = {"--resume", "-r", "--worktree", "-w", "--from-pr", "--teleport", "--cloud",
                       "--remote-control", "--debug"}


def _absolute(value: str, cwd: str) -> str:
    """Относительный путь в флаге делаем абсолютным относительно папки запуска."""
    if not value or value.startswith(("{", "[", "/")) or not cwd:
        return value
    return os.path.normpath(os.path.join(cwd, value))


def filter_flags(argv: list[str], cwd: str) -> list[str]:
    """Оставить только переносимые флаги из командной строки процесса Claude."""
    out: list[str] = []
    args = argv[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break  # дальше только позиционные аргументы (текст запроса)
        if arg.startswith("--") and "=" in arg:
            name, _, inline = arg.partition("=")
        else:
            name, inline = arg, None
        if name in BOOL_FLAGS and inline is None:
            out.append(name)
            i += 1
            continue
        if name in VALUE_FLAGS or name in VARIADIC_FLAGS:
            i += 1
            values: list[str] = []
            if inline is not None:
                values = [inline]
            elif name in VARIADIC_FLAGS:
                while i < len(args) and not args[i].startswith("-"):
                    values.append(args[i])
                    i += 1
            elif i < len(args):
                values = [args[i]]
                i += 1
            if not values:
                continue
            if name in PATH_FLAGS:
                values = [_absolute(v, cwd) for v in values]
            if name in VARIADIC_FLAGS:
                out.append(name)
                out.extend(values)
            else:
                out.extend([name, values[0]])
            continue
        if inline is None and name in DROP_REQUIRED_VALUE:
            i += 2  # флаг и его значение, каким бы оно ни было
            continue
        if inline is None and name in DROP_OPTIONAL_VALUE:
            i += 2 if i + 1 < len(args) and not args[i + 1].startswith("-") else 1
            continue
        i += 1  # позиционный аргумент, выбор сессии или незнакомый флаг — не переносим
    return out


@dataclass
class Candidate:
    session: ClaudeSession
    chain: list[int] = field(default_factory=list)  # от процесса сессии вверх, без процесса вкладки
    tab_pid: int = 0


def assign_sessions(live: list[ClaudeSession], tab_pids: set[int],
                    ppid: dict[int, int]) -> tuple[dict[int, list[Candidate]], list[ClaudeSession]]:
    """Привязать живые сессии к вкладкам по цепочке родительских процессов.

    Сессия, у которой среди предков есть другая живая сессия Claude, — это
    вложенный запуск (Claude, запущенный из Claude), её пропускаем. Сессии без
    вкладки или не интерактивные (фоновые) уходят в список «вне Konsole».
    """
    live_pids = {s.pid for s in live}
    by_tab: dict[int, list[Candidate]] = {}
    outside: list[ClaudeSession] = []
    for s in live:
        chain: list[int] = []
        pid = s.pid
        found = None
        nested = False
        for _ in range(256):
            if pid in tab_pids:
                found = pid
                break
            if pid != s.pid and pid in live_pids:
                nested = True
                break
            chain.append(pid)
            pid = ppid.get(pid, 0)
            if pid <= 1:
                break
        if nested:
            LOG.debug("привязка: сессия %s (процесс %s) вложена в другую сессию Claude — пропускаю", s.session_id, s.pid)
            continue
        if found is None or s.kind != "interactive":
            LOG.debug("привязка: сессия %s (процесс %s, вид %s) вне вкладок Konsole", s.session_id, s.pid, s.kind)
            outside.append(s)
            continue
        LOG.debug("привязка: сессия %s (процесс %s) → вкладка с процессом %s, цепочка %s", s.session_id, s.pid, found, chain)
        by_tab.setdefault(found, []).append(Candidate(s, chain, found))
    return by_tab, outside


def pick_for_tab(cands: list[Candidate], fg_pid: int) -> tuple[Candidate, list[Candidate]]:
    """Если под одной вкладкой несколько сессий (например, одна приостановлена
    по Ctrl+Z), главной считается та, что на переднем плане; остальные не
    теряются, а получат отдельные вкладки рядом."""
    def is_fg(c: Candidate) -> bool:
        return fg_pid == c.session.pid or fg_pid in c.chain
    ordered = sorted(cands, key=lambda c: (not is_fg(c), len(c.chain), -(c.session.started_at or 0)))
    return ordered[0], ordered[1:]


def _topmost_claude(cand: Candidate, proc: ProcFS) -> int:
    """Процесс, который набрал человек: самый верхний похожий на Claude в цепочке."""
    seq = cand.chain or [cand.session.pid]
    for pid in reversed(seq):
        if looks_like_claude(proc.cmdline(pid)):
            return pid
    return cand.session.pid


def _claude_tab(cand: Candidate, tab: dict, proc: ProcFS, extra: bool) -> dict:
    s = cand.session
    argv = proc.cmdline(_topmost_claude(cand, proc))
    return {
        "kind": "claude",
        "session_id": s.session_id,
        "cwd": s.cwd,
        "shell_cwd": proc.cwd(tab["shell_pid"]),
        "name": s.name,
        "status": s.status,
        "title": "" if extra else tab.get("title", ""),
        "profile": tab.get("profile", ""),
        "flags": filter_flags(argv, s.cwd),
        "pid": s.pid,
        "shell_pid": tab["shell_pid"],
        "konsole_session": tab["konsole_session"],
        "extra": extra,
    }


def _shell_tab(tab: dict, proc: ProcFS) -> dict:
    fg = tab.get("fg_pid")
    fg_cmd = proc.cmdline(fg) if fg and fg != tab["shell_pid"] else []
    cwd = proc.cwd(tab["shell_pid"])
    if cwd is None:
        LOG.debug("вкладка %s: папку процесса %s прочитать нельзя (процесс завершился?), беру домашнюю",
                  tab["konsole_session"], tab["shell_pid"])
    return {
        "kind": "shell",
        "cwd": cwd or str(Path.home()),
        "cwd_unknown": cwd is None,
        "shell_pid": tab["shell_pid"],
        "title": tab.get("title", ""),
        "profile": tab.get("profile", ""),
        "foreground": " ".join(fg_cmd)[:200],
        "konsole_session": tab["konsole_session"],
    }


def build_snapshot(raw_windows: list[dict], live: list[ClaudeSession], proc: ProcFS,
                   ppid: dict[int, int], boot_id: str, now: float) -> dict:
    tab_pids = {t["shell_pid"] for w in raw_windows for t in w["tabs"]}
    by_tab, outside = assign_sessions(live, tab_pids, ppid)
    windows = []
    for w in raw_windows:
        tabs: list[dict] = []
        current_index = 0
        for t in w["tabs"]:
            if t["konsole_session"] == w.get("current"):
                current_index = len(tabs)
            cands = by_tab.get(t["shell_pid"], [])
            if cands:
                primary, extras = pick_for_tab(cands, t.get("fg_pid", 0))
                tabs.append(_claude_tab(primary, t, proc, extra=False))
                for c in extras:
                    LOG.debug("привязка: под вкладкой %s ещё сессия %s — будет отдельной вкладкой", t["konsole_session"], c.session.session_id)
                    tabs.append(_claude_tab(c, t, proc, extra=True))
            else:
                tabs.append(_shell_tab(t, proc))
        windows.append({"service": w["service"], "window": w["window"],
                        "current_index": current_index, "tabs": tabs})
    return {
        "version": SNAPSHOT_VERSION,
        "taken_at": now,
        "boot_id": boot_id,
        "windows": windows,
        "outside": [{"session_id": s.session_id, "cwd": s.cwd, "name": s.name, "kind": s.kind,
                     "job_id": s.job_id, "status": s.status, "pid": s.pid} for s in outside],
    }


def observe(bus: KonsoleBus, proc: ProcFS, sessions_dir: Path, now: float | None = None) -> dict:
    """Снять снимок с живой системы. Любая ошибка D-Bus поднимается наверх:
    неполный снимок не записывается (иначе непрочитанная вкладка выглядела бы
    обычной оболочкой и сессия Claude пропала бы из снимка)."""
    now = time.time() if now is None else now
    live = live_sessions(sessions_dir, proc)
    raw_windows = []
    for service in bus.services():
        for window in bus.windows(service):
            sessions = bus.session_list(service, window)
            current = bus.current_session(service, window)
            tabs = [bus.session_info(service, s) for s in sessions]
            raw_windows.append({"service": service, "window": window, "current": current, "tabs": tabs})
    return build_snapshot(raw_windows, live, proc, proc.ppid_map(), proc.boot_id(), now)


def composition(snapshot: dict) -> list:
    """Состав снимка: окна → вкладки по порядку → (Claude, идентификатор) или оболочка.

    Папки оболочек, заголовки, состояние и флаги в состав не входят: они
    обновляются в последней записи истории при каждом наблюдении и не
    плодят новых записей."""
    return [[["claude", t["session_id"]] if t["kind"] == "claude" else ["shell"] for t in w["tabs"]]
            for w in snapshot.get("windows", [])]


def claude_tabs(snapshot: dict) -> list[dict]:
    return [t for w in snapshot.get("windows", []) for t in w["tabs"] if t["kind"] == "claude"]
