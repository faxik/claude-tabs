"""Восстановление: план, запуск окон Konsole и помощник внутри вкладки."""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from pathlib import Path

from .common import LOG, Paths, atomic_write_json, atomic_write_text, short_path
from .procfs import ProcFS, live_sessions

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


def build_plan(entry, live_ids: set[str], delay: float = 0.8, all_windows: bool = False) -> dict:
    """Что именно откроем. Уже работающие сессии и повторы пропускаются;
    окна, где не осталось ни одной сессии Claude, не открываются (если не
    попросили --all-windows)."""
    snap = entry.snapshot
    seen: set[str] = set()
    windows, skipped = [], []
    k = 0
    for wi, w in enumerate(snap.get("windows", [])):
        tabs: list[dict] = []
        current_new = 0
        has_claude = False
        for ti, t in enumerate(w["tabs"]):
            if ti == w.get("current_index", 0):
                current_new = len(tabs)
            if t["kind"] == "claude":
                sid = t["session_id"]
                if sid in live_ids:
                    skipped.append({**t, "reason": "уже открыта"})
                    continue
                if sid in seen:
                    skipped.append({**t, "reason": "повтор в снимке"})
                    continue
                seen.add(sid)
                tabs.append({"kind": "claude", "session_id": sid, "cwd": t["cwd"], "flags": list(t.get("flags", [])),
                             "name": t.get("name"), "title": t.get("title", ""), "status": t.get("status"),
                             "profile": t.get("profile", ""), "delay": round(k * delay, 2)})
                k += 1
                has_claude = True
            else:
                tabs.append({"kind": "shell", "cwd": t["cwd"], "profile": t.get("profile", ""),
                             "title": t.get("title", ""), "foreground": t.get("foreground", "")})
        if not tabs or (not has_claude and not all_windows):
            continue
        windows.append({"source_window": wi, "current_index": min(current_new, len(tabs) - 1), "tabs": tabs})
    return {"id": new_plan_id(), "created": time.time(), "source": entry.id,
            "windows": windows, "skipped": skipped, "outside": snap.get("outside", [])}


def plan_claude_tabs(plan: dict) -> list[dict]:
    return [t for w in plan["windows"] for t in w["tabs"] if t["kind"] == "claude"]


def _safe_value(value: str | None) -> bool:
    """Можно ли записать значение в файл вкладок Konsole: строки там режутся
    по «;;», ключ отделяется первым «:», края обрезаются."""
    return bool(value) and value == value.strip() and ";;" not in value and not any(c in value for c in "\n\r\0")


def tab_helper_path() -> Path:
    return Path(__file__).resolve().parent.parent / "bin" / "claude-tabs-tab"


def konsole_command(helper: Path, plan_id: str, wi: int, tabs: list[dict],
                    tabs_file: Path) -> tuple[list[str], str | None]:
    """Командная строка Konsole для одного окна и содержимое файла вкладок.

    Konsole создаёт вкладки из файла (--tabs-from-file) и ещё одну, «свою»,
    в конце. Поэтому последняя вкладка задаётся через --workdir/-e, а
    остальные — файлом. Команду из файла Konsole режет по пробелам, поэтому в
    ней только путь помощника (без пробелов) и два безопасных токена.
    """
    helper_s = str(helper)
    if not SAFE_TOKEN_RE.fullmatch(helper_s) or not PLAN_ID_RE.fullmatch(plan_id):
        raise ValueError(f"путь помощника не должен содержать пробелов и «;»: {helper_s}")
    argv = ["konsole", "--separate"]
    content = None
    if len(tabs) > 1:
        lines = []
        for ti, t in enumerate(tabs[:-1]):
            parts = []
            if _safe_value(t.get("profile")):
                parts.append(f"profile: {t['profile']}")
            if _safe_value(t.get("cwd")):
                parts.append(f"workdir: {t['cwd']}")
            parts.append(f"command: {helper_s} {plan_id} w{wi}t{ti}")
            lines.append(";; ".join(parts))
        content = "\n".join(lines) + "\n"
        argv += ["--tabs-from-file", str(tabs_file)]
    last = tabs[-1]
    if _safe_value(last.get("profile")):
        argv += ["--profile", last["profile"]]
    if last.get("cwd") and os.path.isdir(last["cwd"]):
        argv += ["--workdir", last["cwd"]]
    argv += ["-e", helper_s, plan_id, f"w{wi}t{len(tabs) - 1}"]
    return argv, content


def save_plan(paths: Paths, plan: dict) -> Path:
    path = paths.launch_dir / f"{plan['id']}.json"
    atomic_write_json(path, plan)
    return path


def launch(paths: Paths, plan: dict, bus, out=sys.stdout, popen=subprocess.Popen,
           use_scope: bool | None = None) -> list[dict]:
    """Открыть окна Konsole по плану. Возвращает сведения о запущенных окнах."""
    import shutil
    if use_scope is None:
        use_scope = shutil.which("systemd-run") is not None
    helper = tab_helper_path()
    save_plan(paths, plan)
    launched = []
    log_fh = open(paths.state_dir / "konsole-launch.log", "a", encoding="utf-8")
    try:
        for wi, w in enumerate(plan["windows"]):
            tabs_file = paths.launch_dir / f"{plan['id']}-w{wi}.tabs"
            argv, content = konsole_command(helper, plan["id"], wi, w["tabs"], tabs_file)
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
            proc = popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=log_fh, stderr=log_fh, env=os.environ.copy())
            info = {"window": wi, "pid": proc.pid, "service": None}
            found = bus.wait_for_window(proc.pid) if bus else None
            if found:
                service, window = found
                info["service"] = service
                want = len(w["tabs"])
                deadline = time.monotonic() + 10
                sessions: list[str] = []
                while time.monotonic() < deadline:
                    try:
                        sessions = bus.session_list(service, window)
                    except Exception:  # noqa: BLE001 — окно ещё поднимается
                        sessions = []
                    if len(sessions) >= want:
                        break
                    time.sleep(0.2)
                idx = w.get("current_index", 0)
                if len(sessions) == want and 0 <= idx < want:
                    try:
                        bus.set_current_session(service, window, sessions[idx])
                    except Exception as exc:  # noqa: BLE001
                        LOG.warning("не удалось выбрать текущую вкладку: %s", exc)
                elif len(sessions) != want:
                    LOG.warning("окно %s: ожидалось вкладок %s, открылось %s", wi + 1, want, len(sessions))
            else:
                LOG.warning("окно %s: Konsole (процесс %s) не ответил по D-Bus", wi + 1, proc.pid)
            print(f"  окно {wi + 1}: открыто вкладок {len(w['tabs'])}", file=out)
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
    """Через пару секунд после запуска убедиться, что каждая сессия живёт
    именно во вкладке нового окна. Возвращает вкладки плана, которые не
    закрепились (например, оболочка вкладки завершилась и сессия осталась без
    терминала), или None, если проверить не удалось (тогда успехом это не считается). Такое наблюдалось один раз из многих прогонов; причина не
    установлена, поэтому проверка обязательна, а не «на всякий случай»."""
    from .snapshot import observe  # локальный импорт: snapshot зависит от konsole
    if bus is None:
        return []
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
    services = {w["service"] for w in launched if w.get("service")}
    attached = {t["session_id"] for w in snap["windows"] if w["service"] in services
                for t in w["tabs"] if t["kind"] == "claude"}
    missing = [t for t in plan_claude_tabs(plan) if t["session_id"] not in attached]
    for t in missing:
        LOG.warning("сессия %s не закрепилась во вкладке нового окна", t["session_id"])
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


def run_tab(paths: Paths, plan_id: str, ref: str, proc: ProcFS, out=sys.stdout,
            execvp=os.execvp, sleep=time.sleep) -> int:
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
