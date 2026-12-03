"""Сквозная проверка на настоящем Konsole с заглушкой вместо claude.

Запуск: python3 -I tests/integration_konsole.py
Открывает одно тестовое окно Konsole на несколько секунд и закрывает его.
Ваши вкладки, настоящий реестр сессий Claude и история снимков не трогаются:
всё работает во временной папке (переменные CLAUDE_CONFIG_DIR и
CLAUDE_TABS_STATE_DIR).
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from claude_tabs.common import Paths  # noqa: E402
from claude_tabs.konsole import KonsoleBus  # noqa: E402
from claude_tabs.procfs import ProcFS  # noqa: E402
from claude_tabs.store import Store  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ✓ " if cond else "  ✗ ") + what)
    if not cond:
        FAILS.append(what)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="claude-tabs-it-"))
    env = os.environ.copy()
    env.update(CLAUDE_CONFIG_DIR=str(tmp / "claude"), CLAUDE_TABS_STATE_DIR=str(tmp / "state"),
               CLAUDE_TABS_CONFIG_DIR=str(tmp / "config"), CLAUDE_TABS_TEST_LOG=str(tmp / "log"),
               CLAUDE_TABS_CLAUDE_BIN=str(REPO / "tests" / "stub" / "claude"), CLAUDE_TABS_DEBUG="1")
    (tmp / "log").mkdir()
    dir_a, dir_b, dir_c = tmp / "work A", tmp / "shell dir", tmp / "odd;;name"
    for d in (dir_a, dir_b, dir_c):
        d.mkdir()
    paths = Paths(tmp / "claude", tmp / "state", tmp / "config")
    snap = {"version": 1, "taken_at": time.time() - 600, "boot_id": "it-previous-boot", "outside": [],
            "windows": [{"service": "x", "window": "/Windows/1", "current_index": 2, "tabs": [
                {"kind": "claude", "session_id": "it-s1", "cwd": str(dir_a), "flags": ["--permission-mode", "auto"],
                 "name": "one", "status": "busy", "title": "T1", "profile": "", "extra": False},
                {"kind": "shell", "cwd": str(dir_b), "profile": "", "title": ""},
                {"kind": "claude", "session_id": "it-s2", "cwd": str(dir_c), "flags": [], "name": "two",
                 "status": "idle", "title": "T2", "profile": "", "extra": False},
                {"kind": "claude", "session_id": "it-s3", "cwd": str(dir_a), "flags": ["--model", "opus"],
                 "name": "three", "status": "idle", "title": "T3", "profile": "", "extra": False}]}]}
    entry, _ = Store(paths).record(snap)
    bus = KonsoleBus()
    proc = ProcFS()
    before = set(bus.services())
    ct = str(REPO / "bin" / "claude-tabs")
    print("1. Восстановление снимка из «предыдущей загрузки»")
    r = subprocess.run([ct, "restore", "-y", "--delay", "0.3"], env=env, capture_output=True, text=True, timeout=180)
    print("\n".join("     | " + l for l in r.stdout.splitlines()))
    if r.stderr.strip():
        print("     stderr:", r.stderr.strip()[-2000:])
    check(r.returncode == 0, f"restore завершился успешно (код {r.returncode})")
    new = sorted(set(bus.services()) - before)
    check(len(new) == 1, f"открылось ровно одно новое окно Konsole ({new})")
    if not new:
        return 1
    svc = new[0]
    kpid = int(svc.rsplit("-", 1)[1])
    try:
        win = bus.windows(svc)[0]
        sessions = bus.session_list(svc, win)
        check(len(sessions) == 4, f"в окне 4 вкладки (а не 5: лишняя вкладка Konsole занята последней), их {len(sessions)}")
        check(bus.current_session(svc, win) == sessions[2], "текущей стала третья вкладка, как в снимке")
        logs = {p.stem: json.loads(p.read_text()) for p in (tmp / "log").glob("*.json")}
        want = {"it-s1": (dir_a, ["--resume", "it-s1", "--permission-mode", "auto"]),
                "it-s2": (dir_c, ["--resume", "it-s2"]),
                "it-s3": (dir_a, ["--resume", "it-s3", "--model", "opus"])}
        for sid, (d, args) in want.items():
            got = logs.get(sid)
            check(got is not None and got["cwd"] == str(d) and got["args"] == args,
                  f"{sid}: запущен с {args} в «{d.name}» (получено: {got})")
        tabs = [bus.session_info(svc, s) for s in sessions]
        marker = json.loads((tmp / "state" / "session-locks" / "it-s1.json").read_text())
        check(marker["pid"] == tabs[0]["fg_pid"],
              f"отметка запуска it-s1 указывает на сам запущенный процесс ({marker['pid']} = {tabs[0]['fg_pid']})")
        cgroup = Path(f"/proc/{kpid}/cgroup").read_text().strip()
        mine = Path("/proc/self/cgroup").read_text().strip()
        check(cgroup != mine and cgroup.endswith(".scope"),
              f"окно Konsole не в группе процессов того, кто его открыл ({cgroup[-60:]})")
        shell_tab = tabs[1]
        check(shell_tab["fg_pid"] == shell_tab["shell_pid"] and "zsh" in " ".join(proc.cmdline(shell_tab["shell_pid"]))
              and proc.cwd(shell_tab["shell_pid"]) == str(dir_b),
              f"вторая вкладка — интерактивная оболочка в «{dir_b.name}» ({proc.cmdline(shell_tab['shell_pid'])}, {proc.cwd(shell_tab['shell_pid'])})")

        print("2. Снимок восстановленного окна совпадает с исходным")
        r2 = subprocess.run([ct, "save"], env=env, capture_output=True, text=True, timeout=60)
        check(r2.returncode == 0, f"save успешен ({r2.stdout.strip() or r2.stderr.strip()})")
        latest = Store(paths).entries()[-1]
        mine = [w for w in latest.snapshot["windows"] if w["service"] == svc]
        comp = [["claude", t["session_id"]] if t["kind"] == "claude" else ["shell"] for t in mine[0]["tabs"]] if mine else None
        check(comp == [["claude", "it-s1"], ["shell"], ["claude", "it-s2"], ["claude", "it-s3"]], f"состав окна в снимке: {comp}")
        if comp != [["claude", "it-s1"], ["shell"], ["claude", "it-s2"], ["claude", "it-s3"]]:
            for s in sessions:
                info = bus.session_info(svc, s)
                print(f"     вкладка {s}: процесс {info['shell_pid']} {proc.cmdline(info['shell_pid'])} в {proc.cwd(info['shell_pid'])}")
            print(subprocess.run(["ps", "-eo", "pid,ppid,stat,args", "--forest"], capture_output=True, text=True).stdout
                  .split("konsole --separate --tabs-from-file " + str(tmp))[-1][:3000])
        flags = {t["session_id"]: t["flags"] for t in mine[0]["tabs"] if t["kind"] == "claude"} if mine else {}
        check(flags == {"it-s1": ["--permission-mode", "auto"], "it-s2": [], "it-s3": ["--model", "opus"]},
              f"флаги пережили круг «восстановить → снять»: {flags}")
        check(mine and mine[0]["current_index"] == 2, "текущая вкладка в снимке — третья")

        print("3. Повторное восстановление ничего не задваивает")
        r3 = subprocess.run([ct, "restore", entry.id, "-y"], env=env, capture_output=True, text=True, timeout=60)
        check("Открывать нечего" in r3.stdout, "повторный restore того же снимка ничего не открыл")
        r4 = subprocess.run([ct, "restore", "-y"], env=env, capture_output=True, text=True, timeout=60)
        check("Восстанавливать нечего" in r4.stdout, "по умолчанию восстановленный снимок больше не предлагается")

        print("4. Когда Claude завершается, во вкладке остаётся оболочка")
        first = tabs[0]
        os.kill(first["fg_pid"], signal.SIGTERM)
        time.sleep(3)
        after = bus.session_info(svc, sessions[0])
        check(after["fg_pid"] == after["shell_pid"] and proc.cwd(after["shell_pid"]) == str(dir_a)
              and "-i" in proc.cmdline(after["shell_pid"]),
              f"первая вкладка жива: {proc.cmdline(after['shell_pid'])} в «{Path(proc.cwd(after['shell_pid']) or '').name}»")
    finally:
        if os.environ.get("IT_KEEP_OPEN"):
            print(f"Окно оставлено открытым для разбора: процесс Konsole {kpid}, временная папка {tmp}")
            return 1
        os.kill(kpid, signal.SIGTERM)
        time.sleep(1)
    prompt_phase(env, ct, bus)
    if FAILS:
        print(f"\nПРОВАЛЕНО проверок: {len(FAILS)}. Временная папка оставлена для разбора: {tmp}")
        return 1
    shutil.rmtree(tmp, ignore_errors=True)
    print("\nВсе проверки прошли.")
    return 0


def prompt_phase(base_env, ct, bus):
    print("5. Путь «уведомление после входа → кнопка «Восстановить»» без терминала")
    tmp2 = Path(tempfile.mkdtemp(prefix="claude-tabs-it-"))
    env = dict(base_env)
    env.update(CLAUDE_CONFIG_DIR=str(tmp2 / "claude"), CLAUDE_TABS_STATE_DIR=str(tmp2 / "state"),
               CLAUDE_TABS_TEST_LOG=str(tmp2 / "log"),
               PATH=str(REPO / "tests" / "stub-notify") + os.pathsep + base_env["PATH"])
    (tmp2 / "log").mkdir()
    work = tmp2 / "w"
    work.mkdir()
    paths = Paths(tmp2 / "claude", tmp2 / "state", tmp2 / "config")
    tab = lambda sid: {"kind": "claude", "session_id": sid, "cwd": str(work), "flags": [], "name": sid,
                       "status": "idle", "title": sid, "profile": "", "extra": False}
    entry, _ = Store(paths).record({"version": 1, "taken_at": time.time() - 600, "boot_id": "it-previous-boot",
                                    "outside": [], "windows": [{"service": "x", "window": "/Windows/1",
                                                                 "current_index": 0,
                                                                 "tabs": [tab("it-p1"), tab("it-p2")]}]})
    before = set(bus.services())
    r = subprocess.run([ct, "prompt", "--delay", "0.2"], env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=180)
    check(r.returncode == 0, f"prompt завершился успешно (код {r.returncode}) {r.stderr.strip()[-300:]}")
    new = sorted(set(bus.services()) - before)
    check(len(new) == 1, f"после «нажатия» открылось окно ({new})")
    started = sorted(p.stem for p in (tmp2 / "log").glob("*.json"))
    check(started == ["it-p1", "it-p2"], f"обе сессии возобновлены: {started}")
    check(entry.id in Store(paths).resolved(), "снимок помечен восстановленным")
    for svc in new:
        os.kill(int(svc.rsplit("-", 1)[1]), signal.SIGTERM)
    time.sleep(1)
    if not FAILS:
        shutil.rmtree(tmp2, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
