"""Снимок: какие окна и вкладки открыты в Konsole и какая сессия Claude в какой вкладке."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .common import LOG
from .konsole import DBusError, KonsoleBus
from .layout import LayoutError, leaves, normalize_percents, pair_window, parse_hierarchy, unwrap
from .procfs import ClaudeSession, ProcFS, live_sessions, looks_like_claude
from .sessions import Guest

SNAPSHOT_VERSION = 2  # 2: деление экрана (поле layout окна), панели в наглядном порядке

# SPLIT:EXTRACT:claude_tabs/claude_args.py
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
# Выбор и имя сессии: при возобновлении их заменяет --resume, терять нечего.
OPTION_RE = re.compile(r"--?[A-Za-z][\w-]*")   # имя ключа, а не текст запроса, начатый с «-»
SESSION_FLAGS = {"--resume", "-r", "--continue", "-c", "--session-id", "--fork-session", "--name", "-n"}
DROP_OPTIONAL_VALUE = {"--resume", "-r", "--worktree", "-w", "--from-pr", "--teleport", "--cloud",
                       "--remote-control", "--debug"}


def _absolute(value: str, cwd: str) -> str:
    """Относительный путь в флаге делаем абсолютным относительно папки запуска."""
    if not value or value.startswith(("{", "[", "/")) or not cwd:
        return value
    return os.path.normpath(os.path.join(cwd, value))


def filter_flags(argv: list[str], cwd: str) -> list[str]:
    """Оставить только переносимые флаги из командной строки процесса Claude."""
    return split_flags(argv, cwd)[0]


def split_flags(argv: list[str], cwd: str) -> tuple[list[str], list[str]]:
    """Переносимые флаги и имена тех, что потеряются (без значений: в них
    бывают секреты). Стартовый запрос и выбор сессии потерей не считаются."""
    out: list[str] = []
    lost: list[str] = []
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
        if OPTION_RE.fullmatch(name) and name not in SESSION_FLAGS and name not in lost:
            lost.append(name)
        if inline is None and name in DROP_REQUIRED_VALUE:
            i += 2  # флаг и его значение, каким бы оно ни было
            continue
        if inline is None and name in DROP_OPTIONAL_VALUE:
            i += 2 if i + 1 < len(args) and not args[i + 1].startswith("-") else 1
            continue
        i += 1  # позиционный аргумент, выбор сессии или незнакомый флаг — не переносим
    return out, lost
# SPLIT:ENDBLOCK


@dataclass
class Candidate:
    session: ClaudeSession
    chain: list[int] = field(default_factory=list)  # от процесса сессии вверх, без процесса вкладки
    tab_pid: int = 0
    guest: Guest | None = None  # сессия забрана в другой терминал, здесь — её место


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
    по Ctrl+Z), главной считается та, что на переднем плане; за ней — забранные
    в другой терминал, последняя раньше прочих; затем остальные. Неглавные не
    теряются, а получат отдельные вкладки рядом."""
    def is_fg(c: Candidate) -> bool:
        return fg_pid == c.session.pid or fg_pid in c.chain

    def key(c: Candidate):
        if c.guest:
            return (1, 0, -c.guest.taken_at)
        return (0 if is_fg(c) else 2, len(c.chain), -(c.session.started_at or 0))
    ordered = sorted(cands, key=key)
    return ordered[0], ordered[1:]


def _topmost_claude(cand: Candidate, proc: ProcFS) -> int:
    """Процесс, который набрал человек: самый верхний похожий на Claude в цепочке."""
    seq = cand.chain or [cand.session.pid]
    for pid in reversed(seq):
        if looks_like_claude(proc.cmdline(pid)):
            return pid
    return cand.session.pid


def _claude_tab(cand: Candidate, tab: dict, proc: ProcFS, extra: bool) -> dict:
    s, guest = cand.session, cand.guest
    if guest and guest.flags is not None:
        flags = guest.flags
    else:
        flags = filter_flags(proc.cmdline(_topmost_claude(cand, proc)), s.cwd)
    title = "" if extra else tab.get("title", "")
    pane = {
        "kind": "claude",
        "session_id": s.session_id,
        "cwd": s.cwd,
        "shell_cwd": proc.cwd(tab["shell_pid"]),
        "name": s.name,
        "status": s.status,
        "title": guest.title if guest else title,
        "title_format": None if extra else tab.get("title_format"),
        "profile": tab.get("profile", ""),
        "flags": flags,
        "pid": s.pid,
        "shell_pid": tab["shell_pid"],
        "konsole_session": tab["konsole_session"],
        "extra": extra,
    }
    if guest:
        pane["away"] = True  # работает в другом терминале, после перезагрузки вернётся сюда
    return pane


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
        "fg_pid": fg or None,
        "title": tab.get("title", ""),
        "title_format": tab.get("title_format"),
        "profile": tab.get("profile", ""),
        "foreground": " ".join(fg_cmd)[:200],
        "konsole_session": tab["konsole_session"],
    }


def _seat_guests(by_tab: dict[int, list[Candidate]], outside: list[ClaudeSession], tab_pids: set[int],
                 guests, proc: ProcFS, ppid: dict[int, int]) -> list[ClaudeSession]:
    """Посадить забранные сессии в их прежние вкладки. Возвращает тех, кто
    остался вне Konsole. Сессия, уже привязанная к вкладке по процессам, сидит
    там, где живёт, — её запись ни на что не влияет."""
    native = {c.session.session_id for cands in by_tab.values() for c in cands}
    for g in guests:
        sid = g.session.session_id
        if sid in native or g.shell_pid not in tab_pids:
            continue
        native.add(sid)
        session = next((s for s in outside if s.session_id == sid), g.session)
        outside = [s for s in outside if s.session_id != sid]
        LOG.debug("привязка: сессия %s забрана в другой терминал, её место — вкладка с процессом %s", sid, g.shell_pid)
        # Цепочка — сам Claude и обёртки над ним: флаги бывают у обёртки.
        chain = [session.pid]
        while ppid.get(chain[-1], 0) > 1 and looks_like_claude(proc.cmdline(ppid[chain[-1]])):
            chain.append(ppid[chain[-1]])
        by_tab.setdefault(g.shell_pid, []).append(Candidate(session, chain, g.shell_pid, guest=g))
    return outside


def build_snapshot(raw_windows: list[dict], live: list[ClaudeSession], proc: ProcFS,
                   ppid: dict[int, int], boot_id: str, now: float, guests=()) -> dict:
    tab_pids = {t["shell_pid"] for w in raw_windows for t in w["tabs"]}
    by_tab, outside = assign_sessions(live, tab_pids, ppid)
    outside = _seat_guests(by_tab, outside, tab_pids, guests, proc, ppid)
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
                        "konsole_start": w.get("konsole_start"),
                        "current_index": current_index, "tabs": tabs,
                        "layout": w.get("layout"), "layout_exact": w.get("layout_exact", True)})
    return {
        "version": SNAPSHOT_VERSION,
        "taken_at": now,
        "boot_id": boot_id,
        "windows": windows,
        "outside": [{"session_id": s.session_id, "cwd": s.cwd, "name": s.name, "kind": s.kind,
                     "job_id": s.job_id, "status": s.status, "pid": s.pid} for s in outside],
    }


def _hierarchy(bus: KonsoleBus, service: str, window: str) -> list[str] | None:
    """Дерево деления окна или None, если этот Konsole его не сообщает (старше 23.08)."""
    try:
        return bus.view_hierarchy(service, window)
    except DBusError as exc:
        text = str(exc)
        if "No such method" in text or "Cannot find" in text or "UnknownMethod" in text:
            LOG.debug("окно %s: Konsole не сообщает дерево деления (%s) — снимок без деления", window, text)
            return None
        raise


def _snapshot_tree(bus: KonsoleBus, service: str, window: str, tree):
    """Дерево из pair_window (с номерами разделителей) → формат снимка с долями."""
    tree = unwrap(tree)
    if not isinstance(tree, dict):
        return tree
    sizes = None
    try:
        props = bus.split_proportions(service, window, tree["id"])
        if len(props) == len(tree["c"]):
            sizes = normalize_percents(props)
    except DBusError as exc:
        LOG.debug("пропорции разделителя %s не прочитаны: %s", tree["id"], exc)
    return {"o": tree["o"], "sizes": sizes, "c": [_snapshot_tree(bus, service, window, c) for c in tree["c"]]}


def read_window(bus: KonsoleBus, service: str, window: str) -> dict:
    """Один согласованный опрос окна.

    Дерево деления читается до и после списка сессий; если между вызовами окно
    изменилось (человек перетащил панель, закрыл вкладку), опрос повторяется, а
    при повторном расхождении поднимается ошибка и снимок не пишется: неверная
    раскладка затёрла бы верную из прошлого наблюдения."""
    for attempt in range(2):
        before = _hierarchy(bus, service, window)
        sessions = bus.session_list(service, window)
        current = bus.current_session(service, window)
        after = _hierarchy(bus, service, window) if before is not None else None
        if before == after:
            break
        LOG.debug("окно %s менялось во время опроса (попытка %s): %s → %s", window, attempt + 1, before, after)
    else:
        raise DBusError(f"окно {window} службы {service} менялось во время опроса")
    layout, exact, paired = None, True, None
    if before is not None:
        try:
            paired, exact = pair_window([parse_hierarchy(x) for x in before], sessions)
        except LayoutError as exc:
            # Устойчивое расхождение (а не смена окна во время опроса — её ловит
            # двойное чтение выше). Сессии важнее деления: окно пишется как в
            # снимках версии 1, каждая панель — отдельной вкладкой.
            LOG.warning("окно %s: дерево деления не сошлось со списком сессий (%s); "
                        "деление этого окна в снимок не записано", window, exc)
    if paired is not None:
        if not exact:
            LOG.warning("окно %s: сопоставление панелей и сессий не сошлось по вкладкам; "
                        "состав вкладок верный, расположение панелей внутри вкладки может быть неточным", window)
        sessions = [s for t in paired for s in leaves(t)]  # наглядный порядок: вкладка за вкладкой
        layout = [_snapshot_tree(bus, service, window, t) for t in paired]
    return {"service": service, "window": window, "current": current, "layout": layout, "layout_exact": exact,
            "tabs": [bus.session_info(service, s) for s in sessions]}


def observe(bus: KonsoleBus, proc: ProcFS, sessions_dir: Path, now: float | None = None, guests=()) -> dict:
    """Снять снимок с живой системы. Любая ошибка D-Bus поднимается наверх:
    неполный снимок не записывается (иначе непрочитанная вкладка выглядела бы
    обычной оболочкой и сессия Claude пропала бы из снимка). guests — сессии,
    забранные в другой терминал (sessions.Sessions.guests): они записываются в
    свои прежние вкладки."""
    now = time.time() if now is None else now
    live = live_sessions(sessions_dir, proc)
    raw_windows = []
    for service in bus.services():
        try:
            st = proc.stat(int(service.rsplit("-", 1)[1]))
        except ValueError:
            st = None
        for window in bus.windows(service):
            raw = read_window(bus, service, window)
            raw["konsole_start"] = st.start if st else None
            raw_windows.append(raw)
    return build_snapshot(raw_windows, live, proc, proc.ppid_map(), proc.boot_id(), now, guests=guests)


def window_tabs(w: dict) -> list[list[dict]]:
    """Панели окна снимка по вкладкам Konsole. Без сведений о делении каждая
    панель — отдельная вкладка (так записаны снимки до версии 2)."""
    panes = w.get("tabs", [])
    layout = w.get("layout")
    if not layout:
        return [[p] for p in panes]
    by_key: dict = {}
    for i, p in enumerate(panes):
        by_key.setdefault(p.get("konsole_session"), []).append(i)
    groups, used = [], set()
    for tree in layout:
        g = []
        for key in leaves(tree):
            for i in by_key.get(key, []):
                if i not in used:
                    used.add(i)
                    g.append(panes[i])
        if g:
            groups.append(g)
    groups += [[p] for i, p in enumerate(panes) if i not in used]
    return groups


def composition(snapshot: dict) -> list:
    """Состав снимка: окна → вкладки → панели по порядку → (Claude, идентификатор)
    или оболочка.

    Папки оболочек, заголовки, состояние, флаги и пропорции панелей в состав не
    входят: они обновляются в последней записи истории при каждом наблюдении и
    не плодят новых записей. Перестановка панелей по вкладкам — входит."""
    return [[[["claude", t["session_id"]] if t["kind"] == "claude" else ["shell"] for t in g]
             for g in window_tabs(w)]
            for w in snapshot.get("windows", [])]


def claude_tabs(snapshot: dict) -> list[dict]:
    return [t for w in snapshot.get("windows", []) for t in w["tabs"] if t["kind"] == "claude"]
