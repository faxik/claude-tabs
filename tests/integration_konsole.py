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
    split_phase(env, ct, bus, proc)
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


def split_phase(base_env, ct, bus, proc):
    """Вкладки, поделённые на панели: сборка, пропорции, текущая панель,
    отсутствие оставшихся заготовок и круг «восстановить → снять»."""
    from claude_tabs.layout import leaves, parse_hierarchy, shape, unwrap
    from claude_tabs.snapshot import window_tabs
    print("6. Деление экрана: вкладки из нескольких панелей")
    tmp3 = Path(tempfile.mkdtemp(prefix="claude-tabs-it-"))
    env = dict(base_env)
    env.update(CLAUDE_CONFIG_DIR=str(tmp3 / "claude"), CLAUDE_TABS_STATE_DIR=str(tmp3 / "state"),
               CLAUDE_TABS_TEST_LOG=str(tmp3 / "log"))
    (tmp3 / "log").mkdir()
    work = tmp3 / "w"
    work.mkdir()
    paths = Paths(tmp3 / "claude", tmp3 / "state", tmp3 / "config")

    def c(sid, ks):
        return {"kind": "claude", "session_id": sid, "cwd": str(work), "flags": [], "name": sid, "status": "idle",
                "title": sid, "profile": "", "extra": False, "konsole_session": ks}
    title = "Куратор проверки · it-x1"
    tabs = [{**c("it-x1", "1"), "title_format": [title, "(%u) %H"]}, c("it-x2", "2"), {"kind": "shell", "cwd": str(work), "profile": "", "title": "",
                                               "konsole_session": "3"},
            c("it-x3", "4"), c("it-x6", "7"), c("it-x4", "5"), c("it-x5", "6")]
    layout = [{"o": "v", "sizes": [40, 60], "c": ["1", {"o": "h", "sizes": [20, 30, 50], "c": ["2", "3", "4"]}]},
              "7", {"o": "h", "sizes": None, "c": ["5", "6"]}]
    Store(paths).record({"version": 2, "taken_at": time.time() - 600, "boot_id": "it-previous-boot", "outside": [],
                         "windows": [{"service": "x", "window": "/Windows/1", "current_index": 5, "tabs": tabs,
                                      "layout": layout, "layout_exact": True}]})
    before = set(bus.services())
    t0 = time.monotonic()
    r = subprocess.run([ct, "restore", "-y", "--delay", "0.2"], env=env, capture_output=True, text=True, timeout=180)
    print("\n".join("     | " + l for l in r.stdout.splitlines()))
    check(r.returncode == 0, f"restore с делением успешен (код {r.returncode}, {time.monotonic() - t0:.1f} с) "
                             f"{r.stderr.strip()[-500:]}")
    new = sorted(set(bus.services()) - before)
    check(len(new) == 1, f"открылось одно окно ({new})")
    if not new:
        return
    svc = new[0]
    kpid = int(svc.rsplit("-", 1)[1])
    try:
        win = bus.windows(svc)[0]
        hier = [parse_hierarchy(x) for x in bus.view_hierarchy(svc, win)]
        shapes = [shape(unwrap(t)) for t in hier]
        check(shapes == ["v(L,h(L,L,L))", "L", "h(L,L)"], f"формы вкладок как в снимке: {shapes}")
        if shapes and shapes[0] == "v(L,h(L,L,L))":
            top = unwrap(hier[0])
            inner = top["c"][1]
            pv = bus.split_proportions(svc, win, top["id"])
            ph = bus.split_proportions(svc, win, inner["id"])
            close = lambda got, want: len(got) == len(want) and all(abs(g - w) <= 3 for g, w in zip(got, want))
            check(close(pv, [40, 60]), f"пропорции сверху вниз ≈ 40/60: {[round(x, 1) for x in pv]}")
            check(close(ph, [20, 30, 50]), f"пропорции слева направо ≈ 20/30/50: {[round(x, 1) for x in ph]}")
        time.sleep(1.5)
        slots = [p for p, pp in proc.ppid_map().items()
                 if pp == kpid and any("claude-tabs-slot" in a for a in proc.cmdline(p))]
        check(not slots, f"ни одной заготовки не осталось ({slots})")
        started = sorted(p.stem for p in (tmp3 / "log").glob("*.json"))
        check(started == ["it-x1", "it-x2", "it-x3", "it-x4", "it-x5", "it-x6"], f"все шесть сессий возобновлены: {started}")
        r2 = subprocess.run([ct, "save"], env=env, capture_output=True, text=True, timeout=60)
        latest = Store(paths).entries()[-1]
        mine = [w for w in latest.snapshot["windows"] if w["service"] == svc]
        groups = [[t.get("session_id", "shell") for t in g] for g in window_tabs(mine[0])] if mine else None
        check(groups == [["it-x1", "it-x2", "shell", "it-x3"], ["it-x6"], ["it-x4", "it-x5"]],
              f"круг «восстановить → снять»: панели по вкладкам совпали ({groups})")
        if mine:
            panes = mine[0]["tabs"]
            cur = panes[mine[0]["current_index"]].get("session_id")
            check(cur == "it-x4", f"текущая панель — it-x4 ({cur})")
            back = [shape(t) if isinstance(t, dict) else "L" for t in mine[0]["layout"]]
            check(back == ["v(L,h(L,L,L))", "L", "h(L,L)"], f"снятое дерево той же формы: {back}")
            x1 = next((t for t in panes if t.get("session_id") == "it-x1"), {})
            check((x1.get("title_format") or [None])[0] == title,
                  f"заголовок вкладки, заданный сессией, восстановлен: {x1.get('title_format')}")
            x2 = next((t for t in panes if t.get("session_id") == "it-x2"), {})
            check((x2.get("title_format") or [title])[0] != title, "соседняя панель свой заголовок не получила чужим")
    finally:
        os.kill(kpid, signal.SIGTERM)
        time.sleep(1)
    if not FAILS:
        shutil.rmtree(tmp3, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
