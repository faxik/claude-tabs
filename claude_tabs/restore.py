"""Восстановление: план, запуск окон Konsole и помощник внутри вкладки."""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .common import LOG, Paths, atomic_write_json, atomic_write_text, short_path
from .layout import leaves, prune
from .procfs import ProcFS, live_sessions
from .programs import plan_command, program_line

PLAN_ID_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
TAB_REF_RE = re.compile(r"w(\d+)t(\d+)")
SAFE_TOKEN_RE = re.compile(r"[^\s;]+")
SESSION_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,100}")


def new_plan_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def manual_command(tab: dict) -> str:
    """Команда для ручного возобновления (для показа человеку)."""
    parts = ["claude", "--resume", tab["session_id"], *tab.get("flags", [])]
    return f"cd -- {shlex.quote(tab['cwd'])} && " + " ".join(shlex.quote(p) for p in parts)


def window_alive(w: dict, alive: set) -> bool:
    """Открыто ли сейчас окно снимка: та же служба Konsole, тот же путь окна и
    (если записано) то же время старта процесса Konsole — номер процесса мог
    достаться новому Konsole."""
    for service, window, start in alive:
        if service == w.get("service") and window == w.get("window"):
            if w.get("konsole_start") is None or start is None or str(start) == str(w["konsole_start"]):
                return True
    return False


def build_plan(entry, live_ids: set[str], delay: float = 0.8, all_windows: bool = False, *,
               current_boot: str | None = None, alive_windows: set | None = None,
               skip_shells: bool = False, extra: list[dict] | None = None,
               rules=None, machine_id: str | None = None, programs: bool = True,
               consent: set | None = None) -> dict:
    """Что именно откроем.

    Уже работающие сессии и повторы пропускаются. Оболочки не открываются, если
    исходное окно ещё открыто (снимок этой загрузки) или если этот снимок уже
    восстанавливали (повтор после частичного сбоя) — иначе они задвоились бы.
    Окна, где не осталось ни одной сессии Claude, не открываются (если не
    попросили --all-windows). Деление экрана переносится из снимка: из дерева
    удаляются пропущенные панели. extra — сессии, открытые после закрепления:
    они добавляются отдельными вкладками в последнее окно. Панели-оболочки с
    программой из правил получают готовую команду (command) или причину, почему
    её нет (program_why); решение принято при снимке, здесь лишь проверяется,
    что за программу и сейчас решает то же правило (programs.plan_command)."""
    snap = entry.snapshot
    alive_windows = alive_windows or set()
    seen: set[str] = set()
    windows, skipped = [], []
    k = 0

    def claude_pane(t: dict) -> dict | None:
        nonlocal k
        sid = t["session_id"]
        if sid in live_ids:
            skipped.append({**t, "reason": "уже открыта"})
            return None
        if sid in seen:
            skipped.append({**t, "reason": "повтор в снимке"})
            return None
        seen.add(sid)
        pane = {"kind": "claude", "session_id": sid, "cwd": t["cwd"], "flags": list(t.get("flags", [])),
                "name": t.get("name"), "title": t.get("title", ""), "status": t.get("status"),
                "title_format": t.get("title_format"),
                "profile": t.get("profile", ""), "delay": round(k * delay, 2)}
        k += 1
        return pane

    for wi, w in enumerate(snap.get("windows", [])):
        alive = entry.boot_id == current_boot and window_alive(w, alive_windows)
        drop_shells = skip_shells or alive
        panes: list[dict] = []
        index_of: dict[int, int] = {}   # номер панели в снимке → номер в плане
        current_new, pending = None, False
        shells_dropped = 0
        for ti, t in enumerate(w["tabs"]):
            if ti == w.get("current_index", 0):
                pending = True
            if t["kind"] == "claude":
                pane = claude_pane(t)
            elif drop_shells:
                pane, shells_dropped = None, shells_dropped + 1
            else:
                pane = {"kind": "shell", "cwd": t["cwd"], "profile": t.get("profile", ""),
                        "title": t.get("title", ""), "title_format": t.get("title_format"),
                        "foreground": t.get("foreground", "")}
                prog = t.get("program")
                if prog:
                    try:
                        cmd, why = plan_command(prog, rules, machine_id=machine_id,
                                                snapshot_machine=snap.get("machine_id"), enabled=programs)
                        line, rule_name = program_line(prog), prog.get("rule")
                    except Exception as exc:  # noqa: BLE001 — запись программы не должна срывать Claude
                        cmd, why, line, rule_name = None, f"запись программы в снимке не разобрана ({exc})", "?", None
                    if cmd and consent is not None and (t["cwd"], tuple(cmd)) not in consent:
                        # Кнопка «Восстановить» запускает без плана: только то, что
                        # уведомление назвало (оно составлено чуть раньше и могло
                        # разойтись с этим планом).
                        cmd, why = None, "не была названа в уведомлении; запустить можно вручную"
                    pane["program_line"] = line
                    pane["program_rule"] = rule_name
                    if cmd:
                        pane["command"] = cmd
                    else:
                        pane["program_why"] = why
            if pane is None:
                continue
            index_of[ti] = len(panes)
            panes.append(pane)
            if pending and current_new is None:
                current_new = index_of[ti]
        if not panes or (not any(p["kind"] == "claude" for p in panes) and not all_windows):
            continue
        windows.append({"source_window": wi, "current_index": current_new if current_new is not None else len(panes) - 1,
                        "tabs": panes, "layout": _plan_layout(w, index_of), "shells_dropped": shells_dropped,
                        "layout_exact": w.get("layout_exact", True),
                        "shells_reason": "окно ещё открыто" if alive else ("уже открывались" if skip_shells else None)})

    extra_panes = [p for p in (claude_pane(t) for t in (extra or []) if t.get("kind") == "claude") if p]
    if extra_panes:
        if not windows:
            windows.append({"source_window": None, "current_index": 0, "tabs": [], "layout": [],
                            "shells_dropped": 0, "shells_reason": None})
        w = windows[-1]
        for p in extra_panes:
            p["after_pin"] = True
            w["layout"].append(len(w["tabs"]))
            w["tabs"].append(p)
    return {"id": new_plan_id(), "created": time.time(), "source": entry.id,
            "windows": windows, "skipped": skipped, "outside": snap.get("outside", [])}


def _plan_layout(w: dict, index_of: dict[int, int]) -> list:
    """Вкладки окна плана: дерево деления с листьями — номерами панелей плана.

    Вторая сессия под той же панелью (extra) открывается отдельной вкладкой
    сразу после вкладки своей панели — даже если сама вкладка выпала целиком.
    Панели, которых нет в дереве (снимок без деления), — каждая своей вкладкой."""
    src = w.get("layout")
    if not src:
        return [index_of[ti] for ti in sorted(index_of)]
    primary, extras = {}, {}
    for ti, t in enumerate(w["tabs"]):
        key = t.get("konsole_session")
        if not t.get("extra") and key not in primary:
            primary[key] = ti
        else:
            extras.setdefault(key, []).append(ti)
    trees, used = [], set()
    for tree in src:
        mapping = {}
        for key in leaves(tree):
            ti = primary.get(key)
            if ti is not None:
                used.add(ti)
                if ti in index_of:
                    mapping[key] = index_of[ti]
        pruned = prune(tree, mapping)
        if pruned is not None:
            trees.append(pruned)
        for key in leaves(tree):
            for ti in extras.get(key, []):
                used.add(ti)
                if ti in index_of:
                    trees.append(index_of[ti])
    trees += [index_of[ti] for ti in sorted(index_of) if ti not in used]
    return trees


def plan_claude_tabs(plan: dict) -> list[dict]:
    return [t for w in plan["windows"] for t in w["tabs"] if t["kind"] == "claude"]


def _safe_value(value: str | None) -> bool:
    """Можно ли записать значение в файл вкладок Konsole: строки там режутся
    по «;;», ключ отделяется первым «:», края обрезаются."""
    return bool(value) and value == value.strip() and ";;" not in value and not any(c in value for c in "\n\r\0")


def tab_helper_path() -> Path:
    return Path(__file__).resolve().parent.parent / "bin" / "claude-tabs-tab"


def apply_titles(bus, service: str, plan_window: dict, pane_sessions: dict) -> int:
    """Вернуть вкладкам заголовки, заданные вручную или самой сессией
    (например, «Общий куратор · проект-29»). Формат выставляется, только если
    он отличается от того, что новая вкладка получила из профиля; трогаются
    только сессии нового окна. Возвращает, сколько форматов выставлено."""
    n = 0
    for i, pane in enumerate(plan_window["tabs"]):
        formats, session = pane.get("title_format"), pane_sessions.get(i)
        if not formats or not session:
            continue
        try:
            current = bus.title_formats(service, session) or []
            for ctx, fmt in enumerate(formats[:2]):
                if fmt and (ctx >= len(current) or current[ctx] != fmt):
                    bus.set_title_format(service, session, ctx, fmt)
                    n += 1
        except Exception as exc:  # noqa: BLE001 — заголовок не стоит сорванного восстановления
            LOG.info("заголовок панели %s не восстановлен: %s", i + 1, exc)
    return n


def window_lines(w: dict, use_slots: bool) -> list[tuple[str, int]]:
    """Вкладки, которые откроет Konsole, по порядку: ("pane", номер панели) или
    ("slot", номер вкладки плана) — заготовка перед панелями поделённой вкладки."""
    lines: list[tuple[str, int]] = []
    for ti, tree in enumerate(w.get("layout") if w.get("layout") is not None else range(len(w["tabs"]))):
        if isinstance(tree, dict) and use_slots:
            lines.append(("slot", ti))
        lines += [("pane", i) for i in leaves(tree)]
    return lines


def konsole_command(helper: Path, plan_id: str, wi: int, tabs: list[dict],
                    tabs_file: Path, lines: list[tuple[str, int]] | None = None,
                    slot: Path | None = None) -> tuple[list[str], str | None]:
    """Командная строка Konsole для одного окна и содержимое файла вкладок.

    Konsole создаёт вкладки из файла (--tabs-from-file) и ещё одну, «свою»,
    в конце. Поэтому последняя вкладка задаётся через --workdir/-e, а
    остальные — файлом. Команду из файла Konsole режет по пробелам, поэтому в
    ней только путь помощника (без пробелов) и два безопасных токена.
    """
    helper_s = str(helper)
    if not SAFE_TOKEN_RE.fullmatch(helper_s) or not PLAN_ID_RE.fullmatch(plan_id):
        raise ValueError(f"путь помощника не должен содержать пробелов и «;»: {helper_s}")
    lines = lines if lines is not None else [("pane", i) for i in range(len(tabs))]
    if not lines or lines[-1][0] != "pane":
        raise ValueError("последней вкладкой окна должна быть панель плана")
    if any(kind == "slot" for kind, _ in lines) and (slot is None or not SAFE_TOKEN_RE.fullmatch(str(slot))):
        raise ValueError(f"путь заготовки не должен содержать пробелов и «;»: {slot}")
    argv = ["konsole", "--separate"]
    content = None
    if len(lines) > 1:
        out = []
        for kind, i in lines[:-1]:
            if kind == "slot":
                out.append(f"command: {slot}")
                continue
            t = tabs[i]
            parts = []
            if _safe_value(t.get("profile")):
                parts.append(f"profile: {t['profile']}")
            if _safe_value(t.get("cwd")):
                parts.append(f"workdir: {t['cwd']}")
            parts.append(f"command: {helper_s} {plan_id} w{wi}t{i}")
            out.append(";; ".join(parts))
        content = "\n".join(out) + "\n"
        argv += ["--tabs-from-file", str(tabs_file)]
    li = lines[-1][1]
    last = tabs[li]
    if _safe_value(last.get("profile")):
        argv += ["--profile", last["profile"]]
    if last.get("cwd") and os.path.isdir(last["cwd"]):
        argv += ["--workdir", last["cwd"]]
    argv += ["-e", helper_s, plan_id, f"w{wi}t{li}"]
    return argv, content


def save_plan(paths: Paths, plan: dict) -> Path:
    path = paths.launch_dir / f"{plan['id']}.json"
    atomic_write_json(path, plan)
    return path


def launch(paths: Paths, plan: dict, bus, out=sys.stdout, popen=subprocess.Popen,
           use_scope: bool | None = None, proc: ProcFS | None = None) -> list[dict]:
    """Открыть окна Konsole по плану и собрать в них деление экрана.
    Возвращает сведения о каждом окне: служба Konsole, какая сессия Konsole
    досталась каждой панели плана, удалось ли собрать деление."""
    import shutil
    from .assemble import AssemblyError, WindowBuilder, kill_slots, slot_helper_path
    from .konsole import DBusError
    from .layout import LayoutError
    if use_scope is None:
        use_scope = shutil.which("systemd-run") is not None
    proc = proc or ProcFS()
    helper = tab_helper_path()
    save_plan(paths, plan)
    launched = []
    log_fh = open(paths.state_dir / "konsole-launch.log", "a", encoding="utf-8")
    try:
        for wi, w in enumerate(plan["windows"]):
            split = any(isinstance(t, dict) for t in w.get("layout", []))
            use_slots = bus is not None and split
            lines = window_lines(w, use_slots)
            tabs_file = paths.launch_dir / f"{plan['id']}-w{wi}.tabs"
            argv, content = konsole_command(helper, plan["id"], wi, w["tabs"], tabs_file, lines, slot_helper_path())
            if content is not None:
                atomic_write_text(tabs_file, content)
                LOG.debug("файл вкладок %s:\n%s", tabs_file, content)
            # Окно запускается в собственной группе процессов systemd: иначе оно
            # принадлежало бы тому, кто вызвал восстановление (служба автозапуска,
            # терминал), и могло бы закрыться вместе с ним.
            if use_scope:
                argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                        f"--unit=claude-tabs-{plan['id']}-w{wi}", *argv]
            LOG.info("запускаю окно %s: %s", wi + 1, " ".join(shlex.quote(a) for a in argv))
            child = popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=log_fh, stderr=log_fh, env=os.environ.copy())
            info = {"window": wi, "pid": child.pid, "service": None, "window_path": None, "pane_sessions": None,
                    "layout_ok": not split, "problems": [] if bus is not None or not split
                    else ["D-Bus недоступен: деление экрана не собрано, панели открыты отдельными вкладками"]}
            found = bus.wait_for_window(child.pid) if bus else None
            if found:
                service, window = found
                info["service"], info["window_path"] = service, window
                deadline = time.monotonic() + 15
                sessions: list[str] = []
                while time.monotonic() < deadline:
                    try:
                        sessions = bus.session_list(service, window)
                    except Exception:  # noqa: BLE001 — окно ещё поднимается
                        sessions = []
                    if len(sessions) >= len(lines):
                        break
                    time.sleep(0.2)
                try:
                    info.update(WindowBuilder(bus, service, window, proc, child.pid).build(w, lines))
                except (AssemblyError, DBusError, LayoutError) as exc:
                    LOG.warning("окно %s: панели не сопоставлены, деление не собрано: %s", wi + 1, exc)
                    info["problems"].append(
                        f"панели нового окна не сопоставлены ({exc}); "
                        + ("деление экрана не собрано, все панели открыты отдельными вкладками; " if split else "")
                        + "заголовки и текущая вкладка не выставлены")
                    info["layout_ok"] = not split
                    if use_slots:
                        kill_slots(proc, child.pid)
                if info.get("pane_sessions"):
                    apply_titles(bus, service, w, info["pane_sessions"])
                cur = (info.get("pane_sessions") or {}).get(w.get("current_index", 0))
                if cur:
                    try:
                        bus.set_current_session(service, window, cur)
                    except Exception as exc:  # noqa: BLE001
                        LOG.warning("не удалось выбрать текущую панель: %s", exc)
            elif bus:
                LOG.warning("окно %s: Konsole (процесс %s) не ответил по D-Bus", wi + 1, child.pid)
                info["problems"].append("Konsole нового окна не ответил по D-Bus: "
                                        + ("деление экрана не собрано, " if split else "")
                                        + "заголовки и текущая вкладка не выставлены")
                if use_slots:
                    kill_slots(proc, child.pid)  # работает через /proc, D-Bus не нужен
            n_tabs = len(w.get("layout") or w["tabs"])
            print(f"  окно {wi + 1}: по плану вкладок {n_tabs}, панелей {len(w['tabs'])}", file=out)
            launched.append(info)
    finally:
        log_fh.close()
    return launched


def verify(paths: Paths, plan: dict, proc: ProcFS, timeout: float | None = None,
           out=sys.stdout, interactive: bool = False) -> dict[str, bool]:
    """Дождаться, пока каждая возобновлённая сессия появится в реестре Claude."""
    wanted = {t["session_id"] for t in plan_claude_tabs(plan)}
    if not wanted:
        return {}
    max_delay = max((t.get("delay", 0) for t in plan_claude_tabs(plan)), default=0)
    timeout = (max_delay + 60) if timeout is None else timeout
    deadline = time.monotonic() + timeout
    ok: set[str] = set()
    last_report = -1
    while time.monotonic() < deadline:
        ok = wanted & {s.session_id for s in live_sessions(paths.sessions_dir, proc)}
        if interactive and len(ok) != last_report:
            print(f"\r  запущено сессий: {len(ok)} из {len(wanted)}", end="", file=out, flush=True)
            last_report = len(ok)
        if ok == wanted:
            break
        time.sleep(1)
    if interactive:
        print(file=out)
    return {sid: sid in ok for sid in wanted}


def settle_check(paths: Paths, plan: dict, launched: list[dict], bus, proc: ProcFS,
                 wait: float = 2.0, sleep=time.sleep) -> list[dict] | None:
    """Через пару секунд после запуска убедиться, что каждая сессия Claude
    живёт именно в своей панели: панель плана → сессия Konsole, назначенная ей
    при открытии окна → Claude с нужным идентификатором. Проверка взаимно
    однозначная, а не «сессия где-то в новых окнах»: так видно и сессию,
    оставшуюся без терминала (такое однажды наблюдалось, причина не
    установлена), и перепутанные панели. Возвращает панели плана, которые не
    закрепились, или None, если проверить нельзя (тогда успехом это не считается)."""
    from .snapshot import observe  # локальный импорт: snapshot зависит от konsole
    if bus is None:
        return None
    for w_info in launched:
        if not w_info.get("service") or w_info.get("pane_sessions") is None:
            return None
    snap = None
    for attempt in range(3):
        sleep(wait)
        try:
            snap = observe(bus, proc, paths.sessions_dir)
            break
        except Exception as exc:  # noqa: BLE001 — например, соседнее окно закрылось во время опроса
            LOG.warning("итоговая проверка, попытка %s: %s", attempt + 1, exc)
    if snap is None:
        return None
    by_window = {w_info["window"]: w_info for w_info in launched}
    missing = []
    for wi, w in enumerate(plan["windows"]):
        info = by_window.get(wi)
        found = {}
        for sw in snap["windows"]:
            if info and sw["service"] == info["service"] and sw.get("window") == info.get("window_path"):
                for t in sw["tabs"]:
                    if not t.get("extra"):
                        found.setdefault(t.get("konsole_session"), t)
        for i, t in enumerate(w["tabs"]):
            if t["kind"] != "claude":
                continue
            got = found.get((info or {}).get("pane_sessions", {}).get(i))
            if not got or got["kind"] != "claude" or got.get("session_id") != t["session_id"]:
                LOG.warning("сессия %s не закрепилась в своей панели нового окна", t["session_id"])
                missing.append(t)
    return missing


# --- помощник внутри вкладки ---------------------------------------------

def load_plan(paths: Paths, plan_id: str) -> dict:
    if not PLAN_ID_RE.fullmatch(plan_id):
        raise ValueError(f"неверный номер плана: {plan_id!r}")
    return json.loads((paths.launch_dir / f"{plan_id}.json").read_text())


def find_tab(plan: dict, ref: str) -> dict:
    m = TAB_REF_RE.fullmatch(ref)
    if not m:
        raise ValueError(f"неверная ссылка на вкладку: {ref!r}")
    return plan["windows"][int(m.group(1))]["tabs"][int(m.group(2))]


def tab_dir(paths: Paths, plan_id: str, ref: str) -> str | None:
    try:
        tab = find_tab(load_plan(paths, plan_id), ref)
    except (OSError, ValueError, KeyError, IndexError):
        return None
    return tab.get("cwd") or None


def claim_session(paths: Paths, sid: str, proc: ProcFS, my_pid: int | None = None) -> int | None:
    """Записать отметку запуска сессии. Возвращает номер процесса, который уже
    запускает её (тогда отметка не пишется), или None."""
    from .common import FileLock
    my_pid = os.getpid() if my_pid is None else my_pid
    folder = paths.state_dir / "session-locks"
    guard = FileLock(folder / f"{sid}.lock")  # дескриптор не наследуется (PEP 446)
    guard.acquire(timeout=5)
    try:
        marker = folder / f"{sid}.json"
        try:
            old = json.loads(marker.read_text())
            st = proc.stat(int(old["pid"]))
            if int(old["pid"]) != my_pid and st and st.start == str(old.get("start")) and st.state not in ("Z", "X"):
                return int(old["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        mine = proc.stat(my_pid)
        atomic_write_json(marker, {"pid": my_pid, "start": mine.start if mine else None, "at": time.time()})
        return None
    finally:
        guard.release()


def _program_pane(paths: Paths, plan_id: str, ref: str, err) -> tuple[dict | None, int]:
    """Панель плана с командой программы, если её можно запускать сейчас."""
    try:
        tab = find_tab(load_plan(paths, plan_id), ref)
    except (OSError, ValueError, KeyError, IndexError) as exc:
        LOG.error("вкладка %s/%s: план не прочитан: %s", plan_id, ref, exc)
        return None, 2
    cmd = tab.get("command") if tab.get("kind") == "shell" else None
    if not cmd:
        return None, 1
    line = tab.get("program_line") or shlex.join(cmd)
    if not os.path.isdir(tab.get("cwd") or ""):
        LOG.warning("вкладка %s/%s: папки %s нет, «%s» не запущена", plan_id, ref, tab.get("cwd"), line)
        print(f"claude-tabs: папки {tab.get('cwd')} больше нет, поэтому «{line}» я не запускаю.", file=err)
        return None, 3
    return tab, 0


def claim_program(paths: Paths, plan_id: str, ref: str, cwd: str, cmd: list[str]) -> Path | None:
    """Файл аргументов: первая запись — папка панели, затем аргументы; каждая
    завершена нулевым байтом. Папка едет здесь же, а не через подстановку $(…)
    в оболочке: та срезала бы концевые переводы строки и увела бы запуск в
    соседнюю папку. Файл — он же отметка «панель плана запущена»: второй запуск
    той же панели того же плана (ручное деление восстановленной панели: Konsole
    запускает в новой части ту же команду) программу не повторяет."""
    path = paths.launch_dir / f"{plan_id}.{ref}.argv"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Сначала полный файл под временным именем, затем жёсткая ссылка на
    # окончательное: появляется сразу целым (обрезанная команда не запустится) и
    # не появляется вовсе, если имя уже занято.
    fd, tmp = tempfile.mkstemp(prefix=f".{plan_id}.{ref}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"".join(os.fsencode(a) + b"\0" for a in [cwd, *cmd]))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return None
    finally:
        os.unlink(tmp)
    return path


def program_argv(paths: Paths, plan_id: str, ref: str, out=sys.stdout, err=sys.stderr) -> int:
    """Для обёрток zsh/bash: напечатать путь к файлу аргументов программы панели.
    Код 0 — программа будет запущена обёрткой; иначе — обычная оболочка."""
    if not PLAN_ID_RE.fullmatch(plan_id) or not TAB_REF_RE.fullmatch(ref):
        return 2
    tab, code = _program_pane(paths, plan_id, ref, err)
    if tab is None:
        return code
    path = claim_program(paths, plan_id, ref, tab["cwd"], tab["command"])
    if path is None:
        LOG.debug("вкладка %s/%s: программа этой панели уже запускалась, повторно не запускаю", plan_id, ref)
        return 4
    LOG.info("вкладка %s/%s: запускаю %s в %s (правило %s)", plan_id, ref, shlex.join(tab["command"]),
             tab["cwd"], tab.get("program_rule"))
    print(path, file=out)
    return 0


def run_tab(paths: Paths, plan_id: str, ref: str, proc: ProcFS, out=sys.stdout,
            execvp=os.execvp, sleep=time.sleep, programs: bool = False) -> int:
    """Выполняется внутри восстановленной вкладки, в интерактивной оболочке
    пользователя (поэтому окружение — как при обычном запуске из zsh).
    Для вкладки с Claude заменяет себя на «claude --resume …»; когда Claude
    завершится, оболочка-обёртка откроет обычную оболочку в той же папке."""
    try:
        tab = find_tab(load_plan(paths, plan_id), ref)
    except (OSError, ValueError, KeyError, IndexError) as exc:
        LOG.error("вкладка %s/%s: план не прочитан: %s", plan_id, ref, exc)
        print(f"claude-tabs: не удалось прочитать план восстановления ({exc}).", file=out)
        return 2
    if tab["kind"] != "claude":
        if programs and tab.get("command"):
            # Оболочки без обёртки (fish и др.): программа — до оболочки, без
            # управления заданиями; zsh и bash идут через program_argv.
            ptab, code = _program_pane(paths, plan_id, ref, out)
            if ptab is None:
                return code
            if claim_program(paths, plan_id, ref, ptab["cwd"], ptab["command"]) is None:
                return 4
            argv = ptab["command"]
            LOG.info("вкладка %s/%s: запускаю %s в %s", plan_id, ref, shlex.join(argv), ptab["cwd"])
            try:
                os.chdir(ptab["cwd"])
            except OSError as exc:
                print(f"claude-tabs: не перейти в {ptab['cwd']} ({exc.strerror}), "
                      f"поэтому «{shlex.join(argv)}» я не запускаю.", file=out)
                return 3
            try:
                execvp(argv[0], argv)
            except OSError as exc:
                print(f"claude-tabs: не удалось запустить {argv[0]}: {exc}", file=out)
                return 5
            return 0
        LOG.debug("вкладка %s/%s: обычная оболочка в %s", plan_id, ref, tab.get("cwd"))
        return 0
    sid, cwd = tab["session_id"], tab["cwd"]
    label = tab.get("title") or tab.get("name") or sid
    if not SESSION_ID_RE.fullmatch(sid):
        print(f"claude-tabs: странный идентификатор сессии {sid!r}, не запускаю.", file=out)
        return 2
    if not os.path.isdir(cwd):
        LOG.warning("вкладка %s/%s: папки %s нет, сессия %s не запущена", plan_id, ref, cwd, sid)
        print(f"claude-tabs: папки {cwd} больше нет, поэтому сессию «{label}» я не запускаю:\n"
              f"в другой папке Claude работал бы не с теми файлами. Если папка переехала:\n"
              f"  cd <новая папка> && claude --resume {sid}", file=out)
        return 3
    # Отметка запуска: «эту сессию запустил процесс P со временем старта S».
    # После exec номер процесса остаётся номером самого Claude, поэтому отметка
    # действует ровно, пока жив он (а не его дочерние процессы). Вторая вкладка
    # с той же сессией, пока первая ещё стартует и не появилась в реестре
    # Claude, получит отказ.
    holder = claim_session(paths, sid, proc)
    if holder is not None:
        LOG.warning("вкладка %s/%s: сессию %s уже запускает процесс %s", plan_id, ref, sid, holder)
        print(f"claude-tabs: сессию «{label}» уже запускает другая вкладка (процесс {holder});\n"
              f"второй экземпляр испортил бы её журнал. Здесь — обычная оболочка.", file=out)
        return 4
    delay = float(tab.get("delay") or 0)
    if delay > 0:
        sleep(delay)
    for s in live_sessions(paths.sessions_dir, proc):
        if s.session_id == sid:
            LOG.warning("вкладка %s/%s: сессия %s уже работает (процесс %s), второй раз не запускаю", plan_id, ref, sid, s.pid)
            print(f"claude-tabs: сессия «{label}» уже открыта в другом месте (процесс {s.pid}),\n"
                  f"второй экземпляр испортил бы её журнал. Здесь — обычная оболочка.", file=out)
            return 4
    claude = os.environ.get("CLAUDE_TABS_CLAUDE_BIN") or "claude"
    argv = [claude, "--resume", sid, *tab.get("flags", [])]
    print(f"claude-tabs: возобновляю «{label}» в {short_path(cwd)}", file=out, flush=True)
    LOG.info("вкладка %s/%s: запускаю %s в %s", plan_id, ref, " ".join(shlex.quote(a) for a in argv), cwd)
    os.chdir(cwd)
    try:
        execvp(argv[0], argv)
    except OSError as exc:
        LOG.error("вкладка %s/%s: не удалось запустить %s: %s", plan_id, ref, argv[0], exc)
        print(f"claude-tabs: не удалось запустить {argv[0]}: {exc}", file=out)
        return 5
    return 0
