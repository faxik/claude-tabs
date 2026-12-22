"""Обёртки оболочек (shell/zsh, shell/bash): программа панели запускается
обычным заданием с точными аргументами, повтор из истории даёт ту же строку,
данные не исполняются, окружение после запуска чистое, хуки пользователя
отрабатывают раньше, псевдонимы пользователя запуск не перехватывают.

Каждый тест запускает настоящую оболочку в псевдотерминале с временной
домашней папкой и своим файлом истории: файлы пользователя не читаются и не
меняются."""
import json
import os
import pty
import select
import shutil
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PROBE = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["PROBE_OUT"], "a") as f:
    f.write(json.dumps({"argv": [os.fsencode(a).hex() for a in sys.argv[1:]], "cwd": os.getcwd(),
                        "job": os.getpgrp() == os.tcgetpgrp(0) and os.getpgrp() != os.getsid(0),
                        "env": sorted(k for k in os.environ if k.startswith("CLAUDE_TABS"))}) + "\n")
if os.environ.get("ORDER_LOG"):
    with open(os.environ["ORDER_LOG"], "a") as f:
        f.write("prog\n")
'''
ARGS = [b"'", b"$(touch PWN)", b"`touch PWN2`", b"a;b", b"*", b"~", b"=x", b"-lead", b"a b", b"",
        b"it's \"q\"", b"\xff.txt", b"$HOME", b""]


def run_pty(argv, env, cwd, keys, settle=4.0):
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(cwd)
        os.execvpe(argv[0], argv, env)
    out = b""

    def drain(t):
        nonlocal out
        end = time.time() + t
        while time.time() < end:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if ready:
                try:
                    out += os.read(fd, 65536)
                except OSError:
                    return
    drain(settle)
    for data, wait in keys:
        os.write(fd, data)
        drain(wait)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    os.waitpid(pid, 0)
    return out.decode("utf-8", "replace")


class WrapperCase:
    shell = None

    def setUp(self):
        if not shutil.which(self.shell):
            self.skipTest(f"нет {self.shell}")
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-wrap-"))
        self.home = self.tmp / "home"
        self.work = self.tmp / "панель work"
        self.home.mkdir()
        self.work.mkdir()
        self.probe = self.tmp / "probe"
        self.probe.write_text(PROBE)
        self.probe.chmod(0o755)
        self.out = self.tmp / "probe.jsonl"
        self.hooklog = self.tmp / "order.log"

    def tearDown(self):
        shutil.rmtree(getattr(self, "tmp", "/nonexistent"), ignore_errors=True)

    def launch(self, args=ARGS, keys=(), workdir=None, rc_extra="", argv_path=None):
        argvfile = self.tmp / "argv"
        d = self.work if workdir is None else workdir
        argvfile.write_bytes(b"".join(a + b"\0" for a in [os.fsencode(str(d)), os.fsencode(str(self.probe))] + list(args)))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ZDOTDIR", "CLAUDE_TABS", "BASH_ENV"))}
        env.update(HOME=str(self.home), TERM="xterm-256color", PROBE_OUT=str(self.out), HISTFILE=str(self.tmp / "hist"),
                   CLAUDE_TABS_ARGV=str(argv_path or argvfile), PS1="$ ",
                   ORDER_LOG=str(self.hooklog))
        hook = f"echo hook >> {self.hooklog}"
        if self.shell == "zsh":
            (self.home / ".zshrc").write_text(f"PS1='%% '\n__u_hook() {{ {hook}; }}\nprecmd_functions+=(__u_hook)\n{rc_extra}")
            env["ZDOTDIR"] = str(REPO / "shell" / "zsh")
            argv = ["zsh", "-i"]
        else:
            (self.home / ".bashrc").write_text(f"PS1='$ '\nPROMPT_COMMAND='{hook}'\n{rc_extra}")
            argv = ["bash", "--rcfile", str(REPO / "shell" / "bash" / "rc"), "-i"]
        self.text = run_pty(argv, env, str(self.home), list(keys))
        return [json.loads(line) for line in self.out.read_text().splitlines()] if self.out.exists() else []

    def test_exact_argv_as_a_job_and_same_line_from_history(self):
        runs = self.launch(keys=[(b"\x1b[A", 1.0), (b"\r", 2.5)])
        want = [a.hex() for a in ARGS]
        self.assertEqual(len(runs), 2, self.text[-600:])
        self.assertEqual(runs[0]["argv"], want)
        self.assertEqual(runs[1]["argv"], want)       # повтор: стрелка вверх и Enter
        self.assertTrue(runs[0]["job"])               # отдельное задание переднего плана
        self.assertEqual(runs[0]["cwd"], str(self.work))
        self.assertEqual(runs[0]["env"], [])          # служебные переменные сняты
        for name in ("PWN", "PWN2"):
            self.assertFalse((self.home / name).exists() or (self.work / name).exists())

    def test_user_hooks_run_before_program(self):
        self.launch(args=[b"x"])
        order = self.hooklog.read_text().split() if self.hooklog.exists() else []
        self.assertEqual(order[:2], ["hook", "prog"], self.text[-400:])

    def test_user_alias_does_not_hijack_launch(self):
        runs = self.launch(args=[b"x"], rc_extra="alias command='echo HIJACK'\nalias cd='echo HIJACK'\n")
        self.assertEqual(len(runs), 1, self.text[-400:])
        self.assertNotIn("HIJACK", self.text)

    def test_missing_dir_blocks_launch(self):
        self.assertEqual(self.launch(args=[b"x"], workdir=self.tmp / "gone"), [])

    def test_empty_dir_record_blocks_launch(self):
        self.assertEqual(self.launch(args=[b"x"], workdir=""), [])

    def test_dir_with_trailing_newline_kept(self):
        nl = self.tmp / "proj\n"
        nl.mkdir()
        (self.tmp / "proj").mkdir()
        runs = self.launch(args=[b"x"], workdir=nl)
        self.assertEqual([r["cwd"] for r in runs], [str(nl)], self.text[-400:])

    def test_no_argv_file_no_launch(self):
        self.assertEqual(self.launch(args=[b"x"], argv_path=self.tmp / "missing"), [])
        self.assertNotIn("command not found", self.text)


class HelperChainCase:
    """Вся цепочка без Konsole: помощник вкладки bin/claude-tabs-tab → claude-tabs
    program-argv → обёртка оболочки → программа. Второй запуск той же панели
    того же плана программу не повторяет (ручное деление панели)."""
    shell = None

    def test_tab_helper_runs_program_once(self):
        if not shutil.which(self.shell):
            self.skipTest(f"нет {self.shell}")
        sys.path.insert(0, str(REPO))
        from claude_tabs.common import Paths
        from claude_tabs.restore import save_plan
        tmp = Path(tempfile.mkdtemp(prefix="ct-chain-"))
        try:
            home, work = tmp / "home", tmp / "w d"
            home.mkdir()
            work.mkdir()
            (home / ".zshrc").write_text("PS1='%% '\n")
            (home / ".bashrc").write_text("PS1='$ '\n")
            probe = tmp / "probe"
            probe.write_text(PROBE)
            probe.chmod(0o755)
            out = tmp / "probe.jsonl"
            paths = Paths(tmp / "claude", tmp / "state", tmp / "config")
            plan = {"id": "20261203-150000-beef", "windows": [{"tabs": [
                {"kind": "shell", "cwd": str(work), "command": [str(probe), "a b", ""], "program_line": "probe"}]}]}
            save_plan(paths, plan)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("ZDOTDIR", "CLAUDE_TABS", "BASH_ENV"))}
            env.update(HOME=str(home), TERM="xterm-256color", PROBE_OUT=str(out), HISTFILE=str(tmp / "hist"),
                       SHELL=shutil.which(self.shell), CLAUDE_TABS_STATE_DIR=str(tmp / "state"),
                       CLAUDE_CONFIG_DIR=str(tmp / "claude"), CLAUDE_TABS_CONFIG_DIR=str(tmp / "config"))
            helper = [str(REPO / "bin" / "claude-tabs-tab"), plan["id"], "w0t0"]
            text = run_pty(helper, env, str(home), [(b"echo PWD=$PWD\r", 1.5)], settle=5.0)
            runs = [json.loads(x) for x in out.read_text().splitlines()] if out.exists() else []
            self.assertEqual(len(runs), 1, text[-600:])
            self.assertEqual(runs[0]["argv"], [b"a b".hex(), ""])
            self.assertTrue(runs[0]["job"])
            self.assertEqual(runs[0]["cwd"], str(work))
            self.assertIn(f"PWD={work}", text)
            run_pty(helper, env, str(home), [], settle=4.0)
            self.assertEqual(len(out.read_text().splitlines()), 1)   # второй запуск — без программы
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class HelperClaudeOnceTest(unittest.TestCase):
    """Деление восстановленной вкладки с Claude: Konsole запускает в новой части
    ту же команду. Сессия к тому времени может быть уже закрыта, так что защита
    «сессия занята» не действует — помощник сам обязан сработать один раз."""

    def setUp(self):
        sys.path.insert(0, str(REPO))
        from claude_tabs.common import Paths
        from claude_tabs.restore import save_plan
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-once-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work, self.other = self.tmp / "work", self.tmp / "other"
        self.work.mkdir()
        self.other.mkdir()
        (self.tmp / ".bashrc").write_text("PS1='$ '\n")
        self.out = self.tmp / "claude.log"
        fake = self.tmp / "claude"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{self.out}"\n')   # записал запуск и сразу вышел
        fake.chmod(0o755)
        self.paths = Paths(self.tmp / "c", self.tmp / "state", self.tmp / "config")
        self.plan = "20261221-150000-beef"
        tab = {"kind": "claude", "cwd": str(self.work), "flags": [], "delay": 0}
        save_plan(self.paths, {"id": self.plan, "windows": [{"tabs": [
            {**tab, "session_id": "S1"}, {**tab, "session_id": "S2"}]}]})
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("ZDOTDIR", "CLAUDE_TABS", "BASH_ENV"))}
        self.env.update(HOME=str(self.tmp), SHELL=shutil.which("bash"), HISTFILE=str(self.tmp / "hist"),
                        CLAUDE_TABS_STATE_DIR=str(self.paths.state_dir), CLAUDE_CONFIG_DIR=str(self.paths.claude_dir),
                        CLAUDE_TABS_CONFIG_DIR=str(self.paths.config_dir), CLAUDE_TABS_CLAUDE_BIN=str(fake))

    def open(self, ref, cwd):
        return run_pty([str(REPO / "bin" / "claude-tabs-tab"), self.plan, ref], self.env, str(cwd),
                       [(b"echo PWD=$PWD\r", 1.0)], settle=3.0)

    def runs(self):
        return self.out.read_text().splitlines() if self.out.exists() else []

    def test_repeat_opens_plain_shell_where_konsole_put_it(self):
        self.assertIn(f"PWD={self.work}", self.open("w0t0", self.other))
        self.assertEqual(self.runs(), ["--resume S1"])
        text = self.open("w0t0", self.other)
        self.assertEqual(self.runs(), ["--resume S1"], text)
        self.assertIn(f"PWD={self.other}", text)
        self.assertNotIn("claude-tabs:", text)
        self.open("w0t1", self.other)                                # соседняя панель плана не задета
        self.assertEqual(self.runs(), ["--resume S1", "--resume S2"])

    def test_pruned_plan_opens_plain_shell(self):
        (self.paths.launch_dir / f"{self.plan}.json").unlink()
        text = self.open("w0t0", self.other)
        self.assertIn(f"PWD={self.other}", text)
        self.assertNotIn("claude-tabs:", text)

    @unittest.skipIf(os.geteuid() == 0, "root пишет и в закрытую папку")
    def test_unwritable_mark_does_not_block_restore(self):
        self.paths.launch_dir.chmod(0o500)
        self.addCleanup(self.paths.launch_dir.chmod, 0o700)
        self.open("w0t0", self.other)
        self.assertEqual(self.runs(), ["--resume S1"])


class ZshHelperChainTest(HelperChainCase, unittest.TestCase):
    shell = "zsh"


class BashHelperChainTest(HelperChainCase, unittest.TestCase):
    shell = "bash"


class ZshWrapperTest(WrapperCase, unittest.TestCase):
    shell = "zsh"


class BashWrapperTest(WrapperCase, unittest.TestCase):
    shell = "bash"

    def test_history_keeps_last_old_line(self):
        # man bash: history -s удаляет последнюю запись перед добавлением —
        # проверяем, что старая строка истории на месте
        (self.tmp / "hist").write_text("old-one\nold-two\n")
        self.launch(args=[b"x"], keys=[(b"history\r", 1.5)])
        tail = self.text.split("history", 1)[-1] if "history" in self.text else ""
        self.assertIn("old-two", tail, self.text[-500:])


if __name__ == "__main__":
    unittest.main()
