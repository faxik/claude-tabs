"""Сквозная проверка claude-tabs take на настоящих процессах, без Konsole.

Запуск: python3 -I tests/integration_take.py
Прежние «сессии» — заглушки claude в псевдотерминалах; take работает в своих
псевдотерминалах и в отдельном сервере tmux (только чтобы проверить имя окна).
Konsole, ваш tmux и настоящий реестр сессий Claude не трогаются: всё живёт во
временной папке, а D-Bus для команды намеренно недоступен.
"""
import json
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import termios
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STUB = REPO / "tests" / "stub" / "claude"
CT = REPO / "bin" / "claude-tabs"
FAILS = []


def check(cond, what):
    print(("  ✓ " if cond else "  ✗ ") + what)
    if not cond:
        FAILS.append(what)


class Term:
    """Процесс в своём псевдотерминале; вывод копится в out."""

    def __init__(self, argv, env, cwd):
        self.master, self.slave = pty.openpty()
        termios.tcsetwinsize(self.slave, (40, 120))
        self.p = subprocess.Popen(argv, stdin=self.slave, stdout=self.slave, stderr=self.slave, env=env, cwd=cwd,
                                  start_new_session=True)
        os.set_blocking(self.master, False)
        self.raw = b""

    @property
    def out(self) -> str:
        try:
            while chunk := os.read(self.master, 65536):
                self.raw += chunk
        except (BlockingIOError, OSError):
            pass
        return self.raw.decode(errors="replace")

    def wait_for(self, text, timeout=15.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text in self.out:
                return True
            time.sleep(0.05)
        return False

    def send(self, text):
        os.write(self.master, text.encode())

    def close(self):
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait(5)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


def registered(paths_claude: Path, sid: str, timeout=10.0) -> int | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for f in (paths_claude / "sessions").glob("*.json"):
            try:
                if json.loads(f.read_text())["sessionId"] == sid:
                    return int(f.stem)
            except (OSError, ValueError, KeyError):
                pass
        time.sleep(0.05)
    return None


def choose(term: Term, name: str) -> None:
    """Выбрать сессию по названию и согласиться на потери. Заглушка запущена
    как «python3 -I …», поэтому take всегда предупреждает о ключе -I."""
    term.send(number_of(term.out, name) + "\n")
    if term.wait_for("Всё равно забрать?", 5):
        term.send("д\n")


def number_of(screen: str, name: str) -> str | None:
    for line in screen.splitlines():
        if name in line and line.split()[0].isdigit():
            return line.split()[0]
    return None


def detached() -> int:
    """Запустить проверку вне Konsole. Процесс, рождённый во вкладке Konsole, take
    справедливо считает живущим в этой вкладке, а проверить нужно случай SSH:
    сессии вне Konsole. Дважды отделённый процесс усыновляет systemd."""
    fd, out = tempfile.mkstemp(prefix="claude-tabs-take-it-", suffix=".log")
    os.close(fd)
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            fd = os.open(out, os.O_WRONLY | os.O_TRUNC)
            os.dup2(fd, 1)
            os.dup2(fd, 2)
            os.execve(sys.executable, [sys.executable, "-I", __file__], {**os.environ, "IT_DETACHED": "1"})
        os._exit(0)
    os.wait()
    deadline = time.monotonic() + 240
    text = ""
    while time.monotonic() < deadline and "\nКОД " not in text:
        time.sleep(0.2)
        text = Path(out).read_text(errors="replace")
    os.unlink(out)
    print(text)
    return int(text.rsplit("\nКОД ", 1)[1].split()[0]) if "\nКОД " in text else 1


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="claude-tabs-take-it-"))
    terms = []
    sock = tmp / "tmux.sock"
    try:
        return run(tmp, terms, sock)
    finally:
        if FAILS:
            for i, t in enumerate(terms):
                print(f"--- вывод терминала {i}:\n" + t.out[-1500:])
        for t in terms:
            t.close()
        subprocess.run(["tmux", "-S", str(sock), "kill-server"], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


def run(tmp: Path, terms: list, sock: Path) -> int:
    claude_dir, log = tmp / "claude", tmp / "log"
    work_a, work_b, elsewhere = tmp / "work A", tmp / "work B", tmp / "ssh"
    for d in (log, work_a, work_b, elsewhere):
        d.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "STY", "SSH_CONNECTION")}
    env.update(CLAUDE_CONFIG_DIR=str(claude_dir), CLAUDE_TABS_STATE_DIR=str(tmp / "state"),
               CLAUDE_TABS_CONFIG_DIR=str(tmp / "config"), CLAUDE_TABS_TEST_LOG=str(log),
               CLAUDE_TABS_CLAUDE_BIN=str(STUB), CLAUDE_TABS_STUB_SLOW="1.5",
               DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(tmp / "no-bus"), XDG_RUNTIME_DIR=str(tmp))
    subprocess.run(["tmux", "-S", str(sock), "-f", "/dev/null", "new-session", "-d", "-s", "it", "sleep 600"],
                   check=True, env=env)
    pane, server = subprocess.run(["tmux", "-S", str(sock), "display", "-p", "-t", "it", "#{pane_id} #{pid}"],
                                  check=True, capture_output=True, text=True).stdout.split()
    in_tmux = {**env, "TMUX": f"{sock},{server},0", "TMUX_PANE": pane}
    pwned = tmp / "pwned"

    print("1. Свободная сессия с непереносимым ключом: спросить, закрыть там, открыть здесь")
    sid_a, sid_b = str(uuid.uuid4()), str(uuid.uuid4())
    old_a = Term([str(STUB), "--resume", sid_a, "--model", "opus", "--tools", "Read"],
                 {**env, "CLAUDE_TABS_STUB_NAME": f"Почта #(touch {pwned}) #{{pid}}"}, work_a)
    terms.append(old_a)
    old_pid = registered(claude_dir, sid_a)
    check(old_pid == old_a.p.pid, "прежняя копия видна в реестре")
    take1 = Term([str(CT), "take"], in_tmux, elsewhere)
    terms.append(take1)
    check(take1.wait_for("Какую забрать?"), "take показал список и спросил номер")
    screen = take1.out
    check("Почта" in screen and "свободна" in screen and "(вне Konsole)" in screen, "в списке название, место и состояние")
    check("Konsole не отвечает" in screen, "без Konsole take честно говорит, что имён вкладок нет")
    take1.send(number_of(screen, "Почта") + "\n")
    check(take1.wait_for("Всё равно забрать?"), "спросил согласия на потерю ключа")
    check("--tools" in take1.out and "Read" not in take1.out.split("Всё равно")[0].split("ключи запуска")[-1],
          "назвал ключ --tools без его значения")
    t0 = time.monotonic()
    take1.send("д\n")
    check(take1.wait_for(f"[заглушка claude] сессия {sid_a}", 20), "сессия запустилась здесь")
    took = time.monotonic() - t0
    check(old_a.p.wait(5) == 0, "прежняя копия завершилась сама, по SIGTERM")
    check(took >= 1.5, f"новая копия ждала конца прежней ({took:.1f} с при задержке выхода 1,5 с)")
    started = json.loads((log / f"{sid_a}.json").read_text())
    check(started["twins"] == [], "в момент запуска второй копии той же сессии не было")
    check(started["args"] == ["--resume", sid_a, "--model", "opus"], f"переносимые ключи сохранены: {started['args']}")
    check(started["cwd"] == str(work_a), "запущена в папке сессии")
    check(registered(claude_dir, sid_a) == take1.p.pid, "take заменил себя на claude (тот же процесс)")
    check("забрали в другой терминал" in old_a.out, "в прежнем терминале осталась строка о переносе")
    name = subprocess.run(["tmux", "-S", str(sock), "display", "-p", "-t", pane, "#W"],
                          capture_output=True, text=True).stdout.strip()
    check(name.startswith("Почта (touch") and "#" not in name, f"окно tmux названо по сессии: «{name}»")
    time.sleep(0.5)
    check(not pwned.exists(), "«#(команда)» в названии не выполнилась")
    rec = json.loads((tmp / "state" / "taken.json").read_text())["sessions"].get(sid_a)
    check(rec is not None and rec["place"] is None, "запись переноса есть; места в Konsole у неё нет")

    print("2. Прежний терминал остановлен по Ctrl+S: перенос не зависает")
    old_b = Term([str(STUB), "--resume", sid_b], {**env, "CLAUDE_TABS_STUB_NAME": "Сканы"}, work_b)
    terms.append(old_b)
    check(registered(claude_dir, sid_b) == old_b.p.pid, "вторая сессия видна в реестре")
    check(old_b.wait_for("[заглушка claude]"), "заглушка вывела приветствие и ждёт")
    termios.tcflow(old_b.slave, termios.TCOOFF)
    take2 = Term([str(CT), "take"], in_tmux, elsewhere)
    terms.append(take2)
    check(take2.wait_for("Какую забрать?"), "take показал список")
    screen = take2.out
    check("в другом терминале" in screen, "уже забранная сессия помечена «в другом терминале»")
    choose(take2, "Сканы")
    check(take2.wait_for(f"[заглушка claude] сессия {sid_b}", 20), "сессия запустилась, хотя прежний терминал стоит")
    termios.tcflow(old_b.slave, termios.TCOON)
    check(old_b.p.wait(5) == 0, "прежняя копия завершилась")

    print("3. Вернуть первую сессию ещё раз: из терминала, куда её забрали")
    take3 = Term([str(CT), "take"], in_tmux, elsewhere)
    terms.append(take3)
    check(take3.wait_for("Какую забрать?"), "take показал список")
    screen = take3.out
    choose(take3, f"stub-{sid_a[:6]}")
    check(take3.wait_for(f"[заглушка claude] сессия {sid_a}", 20), "сессия перешла в третий терминал")
    check(take1.p.wait(5) == 0, "копия во втором терминале завершилась")
    check("забрали в другой терминал" in take1.out, "там тоже осталась строка о переносе")
    check(json.loads((log / f"{sid_a}.json").read_text())["twins"] == [], "и снова без второй копии")

    print("\nПРОВАЛЕНО проверок: %d" % len(FAILS) if FAILS else "\nВсе проверки прошли.")
    return 1 if FAILS else 0


if __name__ == "__main__":
    if os.environ.get("IT_DETACHED"):
        code = 1
        try:
            code = main()
        finally:
            print(f"\nКОД {code}", flush=True)
        sys.exit(code)
    sys.exit(detached())
