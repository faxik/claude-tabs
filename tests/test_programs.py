"""Правила для программ во вкладках: загрузка, разбор аргументов, проверка
процесса и файлов, захват, план и запуск (claude_tabs/programs.py)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from claude_tabs import programs as P
from claude_tabs.common import Paths, dump_json
from claude_tabs.procfs import ProcFS
from claude_tabs.restore import build_plan, program_argv, run_tab, save_plan
from claude_tabs.store import Entry
from tests.fakes import FakeSystem

TTY = "/dev/pts/7"
REAL_SAME = P.same_program   # в PaneCase и CaptureTest подменяется: поддельный /proc, настоящих файлов нет


def rules_with(text: str = "") -> P.RuleSet:
    d = tempfile.mkdtemp()
    if text:
        Path(d, "programs.toml").write_text(text, encoding="utf-8")
    return P.load_rules(d)


def args_ok(rs, rule, argv):
    return P.check_args(argv, rs.by_name(rule).args)[0]


class Sandbox:
    """Настоящие папки для проверки файлов: work — обычная, tmp — «временная»."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp())
        self.work, self.tmp = self.root / "work", self.root / "tmp"
        self.work.mkdir()
        self.tmp.mkdir()

    def files(self, pos, shell_cwd=None, prog_cwd=None, env=None):
        sc = str(self.work) if shell_cwd is None else shell_cwd
        return P.check_files(pos, sc, sc if prog_cwd is None else prog_cwd, env, temp_dirs=(str(self.tmp),))


def add_proc(fs: FakeSystem, pid, ppid, argv, cwd, *, tty=TTY, fds=None, env=None, exe=None, comm=None,
             ns=("mnt:[1]", "net:[2]"), start=1000, pgrp=None):
    fs.process(pid, ppid, argv, cwd=cwd, start=start)
    d = fs.proc / str(pid)
    rest = ["S", str(ppid), str(pid if pgrp is None else pgrp)] + ["0"] * 16 + [str(start), "0", "0"]
    (d / "stat").write_text(f"{pid} ({os.path.basename(argv[0])[:15]}) " + " ".join(rest) + "\n")
    (d / "fd").mkdir()
    for fd, target in enumerate(fds or (tty, tty, tty)):
        os.symlink(target, d / "fd" / str(fd))
    (d / "ns").mkdir()
    os.symlink(ns[0], d / "ns" / "mnt")
    os.symlink(ns[1], d / "ns" / "net")
    (d / "environ").write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in (env or {}).items()))
    os.symlink(exe or ("/usr/bin/" + os.path.basename(argv[0])), d / "exe")
    (d / "comm").write_text((comm or os.path.basename(argv[0]))[:15] + "\n")


class PaneCase(unittest.TestCase):
    """Оболочка 100 и программа 200 на её терминале; правила встроенные."""

    def setUp(self):
        self.fs = FakeSystem()
        self.sb = Sandbox()
        self.rules = rules_with()
        add_proc(self.fs, 100, 1, ["zsh"], str(self.sb.work), exe="/usr/bin/zsh")
        self.proc = ProcFS(self.fs.proc)
        same = mock.patch.object(P, "same_program", lambda *a: True)
        same.start()
        self.addCleanup(same.stop)

    def tearDown(self):
        self.fs.close()

    def prog(self, argv, **kw):
        kw.setdefault("cwd", str(self.sb.work))
        add_proc(self.fs, 200, kw.pop("ppid", 100), argv, kw.pop("cwd"), **kw)

    def inspect(self, rules=None):
        tab = {"kind": "shell", "shell_pid": 100, "fg_pid": 200}
        return P.inspect_pane(tab, self.proc, rules or self.rules, temp_dirs=(str(self.sb.tmp),))


# --- загрузка ---------------------------------------------------------------------

class LoadTest(unittest.TestCase):
    def test_builtin_rules_load_without_errors(self):
        rs = rules_with()
        self.assertEqual(rs.errors, [])
        self.assertIsNone(rs.fatal)
        self.assertEqual([r.name for r in rs.rules if r.enabled], ["ssh", "vim", "tmux"])

    def test_user_table_changes_only_named_keys(self):
        rs = rules_with('[ssh.args]\nvalues = { o = ["StrictHostKeyChecking=*"] }\n')
        self.assertEqual(rs.by_name("ssh").source, "встроенное, изменено вами")
        self.assertIsNone(args_ok(rs, "ssh", ["ssh", "-o", "StrictHostKeyChecking=no", "h"]))
        # остальная защита встроенного правила осталась
        self.assertIsNotNone(args_ok(rs, "ssh", ["ssh", "h", "rm", "-rf", "x"]))
        self.assertIsNotNone(args_ok(rs, "ssh", ["ssh", "-L", "1:h:2", "h"]))

    def test_enabled_false_disables_builtin(self):
        rs = rules_with("[tmux]\nenabled = false\n")
        self.assertIsNone(rs.match(["tmux"]))
        self.assertIsNotNone(rs.match(["ssh"]))

    def test_unreadable_user_file_disables_all_programs(self):
        rs = rules_with("[ssh]\nenabled = false\n[vim\n")
        self.assertIsNotNone(rs.fatal)
        self.assertIsNone(rs.match(["ssh"]))
        self.assertIsNone(rs.match(["vim"]))

    def test_broken_user_rule_shadows_builtin_through_programs(self):
        rs = rules_with('[deny_ssh]\nprograms = ["ssh"]\nenabled = "no"\n')
        rule = rs.match(["ssh"])
        self.assertEqual(rule.name, "deny_ssh")
        self.assertTrue(rule.broken)

    def test_broken_table_with_builtin_name_disables_builtin(self):
        self.assertTrue(rules_with("[ssh]\nbogus = 1\n").match(["ssh"]).broken)

    def test_invalid_rules_are_rejected_whole(self):
        bad = {
            "unknown key": '[a]\nfoo = 1\n',
            "captured without capture": '[a]\nrestore = ["x", "{captured}"]\n',
            "capture unused": '[a]\ncapture = ["x"]\n',
            "argv inside element": '[a]\nrestore = ["x", "--{argv}"]\n',
            "bad order": '[a.args]\norder = "middle"\n',
            "max below min": '[a.args]\nmin = 2\nmax = 1\n',
            "values for unknown option": '[a.args]\nshort = "x"\nvalues = { y = ["*"] }\n',
            "paths for unknown option": '[a.args]\nshort = "x"\npaths = ["y"]\n',
            "optional value syntax": '[a.args]\nshort = "o::"\n',
            "path in programs": '[a]\nprograms = ["/usr/bin/a"]\n',
            "empty restore program": '[a]\nrestore = [""]\n',
            "control char": '[a]\nrestore = ["x\\b"]\n',
            "args string": '[a]\nargs = "some"\n',
        }
        for what, text in bad.items():
            with self.subTest(what):
                rs = rules_with(text)
                self.assertTrue(rs.by_name("a").broken, what)
                self.assertEqual(len(rs.errors), 1)

    def test_broken_programs_list_still_denies_named_programs(self):
        rs = rules_with('[deny_ssh]\nprograms = ["ssh", 1]\n')
        self.assertIsNone(rs.fatal)
        self.assertTrue(rs.match(["ssh"]).broken)
        self.assertTrue(rules_with('[deny_ssh]\nprograms = ["/usr/bin/ssh"]\n').match(["ssh"]).broken)

    def test_programs_without_any_name_disables_all(self):
        rs = rules_with('[deny_ssh]\nprograms = [1]\n')
        self.assertIsNotNone(rs.fatal)
        self.assertIsNone(rs.match(["ssh"]))

    def test_loader_never_raises(self):
        texts = {"число в 5000 цифр": "[a]\nenabled = " + "1" * 5000 + "\n",
                 "вложенность глубже стека": "x = " + "[" * 5000 + "]" * 5000 + "\n",
                 "дата вместо true": "[a]\nenabled = 1979-05-27\n",
                 "правило — не таблица": "ssh = 5\n"}
        for what, text in texts.items():
            with self.subTest(what):
                rs = rules_with(text)
                self.assertTrue(rs.fatal or rs.errors, what)
                self.assertIsNone(rs.match(["ssh"]) if rs.fatal else None)
        self.assertTrue(rules_with("ssh = 5\n").match(["ssh"]).broken)

    def test_rule_without_args_allows_only_bare_program(self):
        rs = rules_with("[htop]\n")
        self.assertIsNone(args_ok(rs, "htop", ["htop"]))
        self.assertIsNotNone(args_ok(rs, "htop", ["htop", "-d", "10"]))
        self.assertIsNotNone(args_ok(rs, "htop", ["htop", "x"]))
        rs = rules_with('[btop]\nargs = "any"\n')
        self.assertIsNone(args_ok(rs, "btop", ["btop", "-x", "anything", "--at-all"]))

    def test_fingerprint_follows_rule_content_and_check_version(self):
        a = rules_with().by_name("ssh").fingerprint
        self.assertEqual(a, rules_with().by_name("ssh").fingerprint)
        self.assertNotEqual(a, rules_with("[ssh.args]\nmax = 2\n").by_name("ssh").fingerprint)
        with mock.patch.object(P, "CHECK_VERSION", P.CHECK_VERSION + 1):
            self.assertNotEqual(a, rules_with().by_name("ssh").fingerprint)

    def test_first_matching_rule_decides_including_refusal(self):
        rs = rules_with('[myssh]\nprograms = ["ssh"]\n')
        self.assertEqual(rs.match(["ssh"]).name, "myssh")
        self.assertIsNotNone(args_ok(rs, "myssh", ["ssh", "host"]))  # встроенное не спасает


# --- разбор аргументов -----------------------------------------------------------

class GrammarTest(unittest.TestCase):
    rs = rules_with()

    def test_ssh_interactive_login_accepted(self):
        for argv in (["ssh", "myhost.local"], ["ssh", "-p", "22", "h"], ["ssh", "-p22", "h"], ["ssh", "-At", "h"],
                     ["ssh", "-vvv", "h"], ["ssh", "h", "-p", "22"], ["ssh", "-o", "ServerAliveInterval=30", "h"],
                     ["ssh", "-oserveraliveinterval=30", "h"], ["ssh", "-J", "bastion", "u@h"], ["ssh", "--", "h"]):
            with self.subTest(argv):
                self.assertIsNone(args_ok(self.rs, "ssh", argv))

    def test_ssh_one_shot_actions_refused(self):
        for argv in (["ssh", "h", "ls"], ["ssh", "--", "h", "ls"], ["ssh", "h", "--", "ls"],
                     ["ssh", "-oRemoteCommand=x", "h"], ["ssh", "-o", "ProxyCommand=nc %h %p", "h"],
                     ["ssh", "-o", "Port=22 RemoteCommand=x", "h"], ["ssh", "-L", "1:h:2", "h"],
                     ["ssh", "-R", "1:h:2", "h"], ["ssh", "-D", "1080", "h"], ["ssh", "-N", "h"], ["ssh", "-f", "h"],
                     ["ssh", "-W", "h:22", "g"], ["ssh", "-O", "exit", "h"], ["ssh", "-M", "h"], ["ssh", "-T", "h"],
                     ["ssh", "-F", "one-shot.conf", "h"], ["ssh", "-G", "h"], ["ssh"], ["ssh", "-p"],
                     ["ssh", "-oIdentityFile=/tmp/k", "h"]):
            with self.subTest(argv):
                self.assertIsNotNone(args_ok(self.rs, "ssh", argv))

    def test_vim_plain_editing_accepted(self):
        for argv in (["vim"], ["vim", "a.txt"], ["vim", "-R", "a"], ["vim", "-o", "a", "b"], ["vim", "+12", "a"],
                     ["vim", "--clean", "a"], ["vim", "-Rd", "a", "b"], ["vim", "a", "-R"]):
            with self.subTest(argv):
                self.assertIsNone(args_ok(self.rs, "vim", argv))

    def test_vim_commands_refused(self):
        for argv in (["vim", "-c", "!x", "a"], ["vim", "--cmd", "x"], ["vim", "-S", "s.vim"], ["vim", "-s", "keys"],
                     ["vim", "-w", "out"], ["vim", "-o2", "a"], ["vim", "-o2c!x", "a"], ["vim", "-Rc", "x"],
                     ["vim", "--cleanx"], ["vim", "--cl"], ["vim", "--clean=1"],
                     ["vim", "-nb", "f"], ["vim", "-Rnb", "f"], ["vim", "-b", "f"]):
            with self.subTest(argv):
                self.assertIsNotNone(args_ok(self.rs, "vim", argv))

    def test_parse_ignores_posixly_correct(self):
        # gnu_getopt при POSIXLY_CORRECT остановился бы на «f», и -c стал бы «файлом»
        with mock.patch.dict(os.environ, {"POSIXLY_CORRECT": "1"}):
            self.assertIsNotNone(args_ok(self.rs, "vim", ["vim", "f", "-c", "!x"]))

    def test_double_dash_marks_following_args(self):
        opts, pos = P.parse_args(["-R", "--", "-c", "+12"], self.rs.by_name("vim").args)
        self.assertEqual(opts, [("R", None)])
        self.assertEqual(pos, [("-c", True), ("+12", True)])

    def test_tmux_global_options(self):
        for argv in (["tmux"], ["tmux", "attach", "-t", "x"], ["tmux", "new", "-s", "y"], ["tmux", "-u", "a"]):
            with self.subTest(argv):
                self.assertIsNone(args_ok(self.rs, "tmux", argv))
        for argv in (["tmux", "-L", "s"], ["tmux", "-S", "/p", "a"], ["tmux", "-c", "cmd"], ["tmux", "-f", "c"],
                     ["tmux", "-C"], ["tmux", "-D"]):
            with self.subTest(argv):
                self.assertIsNotNone(args_ok(self.rs, "tmux", argv))


@unittest.skipUnless(shutil.which("ssh"), "нет ssh")
class SshArityOracleTest(unittest.TestCase):
    """Таблица «какой ключ со значением» в правиле ssh несущая: повторяется
    записанная строка, а проверялся её разбор. Сверяем с установленным ssh:
    ssh -G с каждым разрешённым ключом должен назвать тот же хост."""
    VALUES = {"B": "lo", "b": "127.0.0.1", "c": "aes128-ctr", "e": "~", "I": "/nonexistent.so",
              "i": "/nonexistent-key", "J": "jump.example", "l": "someone", "m": "hmac-sha2-256",
              "o": "Port=22", "P": "tag", "p": "2222", "S": "none"}

    def ssh_host(self, args):
        out = subprocess.run(["ssh", "-F", "/dev/null", "-G", *args], capture_output=True, text=True,
                             timeout=10, stdin=subprocess.DEVNULL).stdout
        return next((line.split(" ", 1)[1] for line in out.splitlines() if line.startswith("hostname ")), None)

    def test_each_allowed_option_has_the_arity_ssh_has(self):
        spec = rules_with().by_name("ssh").args
        for ch in sorted(spec.flags):
            with self.subTest(flag=ch):
                self.assertEqual(self.ssh_host([f"-{ch}", "probe.example"]), "probe.example")
        for ch in sorted(spec.valued):
            with self.subTest(option=ch):
                self.assertEqual(self.ssh_host([f"-{ch}", self.VALUES[ch], "probe.example"]), "probe.example")

    def test_oracle_can_see_a_wrong_arity(self):
        # контроль: ключ со значением, записанный как флаг, съел бы хост
        self.assertNotEqual(self.ssh_host(["-p", "probe.example"]), "probe.example")


# --- файлы ------------------------------------------------------------------------

class FilesTest(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox()

    def test_regular_and_new_files_accepted(self):
        (self.sb.work / "a.txt").write_text("x")
        self.assertIsNone(self.sb.files([("a.txt", False), ("new.txt", False), (str(self.sb.work), False)]))

    def test_temporary_dir_refused(self):
        self.assertIn("временной", self.sb.files([(str(self.sb.tmp / "msg"), False)]))

    def test_symlink_into_temporary_dir_refused(self):
        target = self.sb.tmp / "real"
        target.write_text("x")
        os.symlink(target, self.sb.work / "link")
        self.assertIn("временной", self.sb.files([("link", False)]))

    def test_program_tmpdir_refused(self):
        other = self.sb.root / "mytmp"
        other.mkdir()
        self.assertIsNotNone(self.sb.files([(str(other / "f"), False)], env={"TMPDIR": str(other)}))
        self.assertIsNone(self.sb.files([(str(other / "f"), False)]))

    def test_fifo_refused(self):
        os.mkfifo(self.sb.work / "pipe")
        self.assertIn("не обычный файл", self.sb.files([("pipe", False)]))

    def test_relative_name_with_diverged_cwd_refused(self):
        self.assertIsNotNone(self.sb.files([("a.txt", False)], prog_cwd="/elsewhere"))
        self.assertIsNone(self.sb.files([("/abs/a.txt", False)], prog_cwd="/elsewhere"))

    def test_editor_commands_stdin_and_urls_refused(self):
        self.assertIsNone(self.sb.files([("+12", False), ("+", False)]))
        for tok in ("+PlugUpdate", "+/pat", "-", "scp://h/x"):
            with self.subTest(tok):
                self.assertIsNotNone(self.sb.files([(tok, False)]))

    def test_after_double_dash_plus_is_a_file(self):
        os.symlink(self.sb.tmp / "x", self.sb.work / "+12")
        self.assertIsNotNone(self.sb.files([("+12", True)]))

    def test_option_paths_in_temp_refused(self):
        tmp = (str(self.sb.tmp),)
        self.assertIsNotNone(P.check_paths([str(self.sb.tmp / "p11.so")], str(self.sb.work), {}, tmp))
        self.assertIsNone(P.check_paths([str(self.sb.work / "id_ed25519"), "none"], str(self.sb.work), {}, tmp))


class SameProgramTest(unittest.TestCase):
    def setUp(self):
        self.bin = Path(tempfile.mkdtemp())
        for n in ("ssh", "sh", "vim.basic"):
            (self.bin / n).write_text("#!/bin/true\n")
            (self.bin / n).chmod(0o755)
        os.symlink(self.bin / "vim.basic", self.bin / "vim")
        self.env = {"PATH": str(self.bin)}

    def test_path_lookup_and_symlinks(self):
        self.assertTrue(REAL_SAME("ssh", str(self.bin / "ssh"), "/", self.env))
        self.assertTrue(REAL_SAME("vim", str(self.bin / "vim.basic"), "/", self.env))
        self.assertTrue(REAL_SAME("./ssh", str(self.bin / "ssh"), str(self.bin), {}))
        self.assertTrue(REAL_SAME("ssh", str(self.bin / "ssh") + " (deleted)", "/", self.env))

    def test_relative_path_entries_count_from_launch_dir(self):
        launch = self.bin.parent
        rel = os.path.relpath(self.bin, launch)
        self.assertTrue(REAL_SAME("ssh", str(self.bin / "ssh"), str(launch), {"PATH": rel}))
        self.assertTrue(REAL_SAME("ssh", str(self.bin / "ssh"), str(self.bin), {"PATH": ""}))   # пустой элемент — папка запуска
        self.assertFalse(REAL_SAME("ssh", str(self.bin / "ssh"), "/", {"PATH": rel}))

    def test_other_or_missing_file(self):
        self.assertFalse(REAL_SAME("sh", str(self.bin / "ssh"), "/", self.env))
        self.assertFalse(REAL_SAME("nope", str(self.bin / "ssh"), "/", self.env))
        self.assertFalse(REAL_SAME("ssh", None, "/", self.env))


# --- процесс панели ----------------------------------------------------------------

class InspectTest(PaneCase):
    def test_interactive_ssh_gets_command(self):
        self.prog(["ssh", "myhost.local"])
        rec = self.inspect()
        self.assertNotIn("refused", rec)
        self.assertEqual(rec["command"], ["ssh", "myhost.local"])
        self.assertEqual(rec["rule"], "ssh")

    def test_program_without_rule_is_not_recorded(self):
        self.prog(["psql", "postgresql://u:secret@h/db"])
        self.assertIsNone(self.inspect())

    def test_script_matched_by_process_name(self):
        rs = rules_with('[ranger]\nargs = "any"\n')
        self.prog(["/usr/bin/python3", "/usr/bin/ranger"], comm="ranger", exe="/usr/bin/python3.14")
        self.assertEqual(self.inspect(rs)["command"], ["/usr/bin/python3", "/usr/bin/ranger"])

    def test_not_direct_child_of_shell_refused(self):
        self.prog(["ssh", "h"], ppid=150)
        self.assertIn("не прямо из оболочки", self.inspect()["refused"])

    def test_redirected_io_refused(self):
        self.prog(["ssh", "h"], fds=(TTY, "pipe:[77]", TTY))
        self.assertIn("перенаправление", self.inspect()["refused"])

    def test_logged_in_ssh_with_output_on_dev_null_accepted(self):
        # форма дескрипторов настоящего ssh после входа (замер 03.12.2026):
        # 0 и 2 — терминал, 1 — /dev/null, терминал — в копиях 4, 5, 6
        self.prog(["ssh", "myhost.local"], fds=(TTY, "/dev/null", TTY, "socket:[1]", TTY, TTY, TTY))
        self.assertEqual(self.inspect().get("command"), ["ssh", "myhost.local"])

    def test_input_not_from_terminal_refused(self):
        self.prog(["ssh", "h"], fds=("/dev/null", TTY, TTY))
        self.assertIn("перенаправление", self.inspect()["refused"])

    def test_pipeline_partner_refused(self):
        self.prog(["ssh", "h"], fds=(TTY, "/dev/null", TTY))
        add_proc(self.fs, 201, 100, ["tee", "log"], str(self.sb.work), pgrp=200, fds=("pipe:[5]", TTY, TTY))
        self.assertIn("конвейер", self.inspect()["refused"])

    def test_own_child_in_group_accepted(self):
        self.prog(["ssh", "-J", "bastion", "h"])
        add_proc(self.fs, 201, 200, ["ssh", "-W", "[h]:22", "bastion"], str(self.sb.work), pgrp=200)
        self.assertEqual(self.inspect().get("command"), ["ssh", "-J", "bastion", "h"])

    def test_other_namespace_refused(self):
        self.prog(["ssh", "h"], ns=("mnt:[1]", "net:[99]"))
        self.assertIn("пространстве имён", self.inspect()["refused"])

    def test_ld_preload_wrapper_refused(self):
        self.prog(["ssh", "h"], env={"LD_PRELOAD": "/usr/lib/torsocks/libtorsocks.so"})
        self.assertIn("LD_PRELOAD", self.inspect()["refused"])

    def test_unexpected_executable_refused(self):
        self.prog(["ssh", "h"], exe="/home/me/bin/fake-ssh")
        self.assertIn("исполняемый файл", self.inspect()["refused"])

    def test_vim_basic_executable_accepted(self):
        self.prog(["vim", "a.txt"], exe="/usr/bin/vim.basic")
        self.assertEqual(self.inspect()["command"], ["vim", "a.txt"])

    def test_vim_file_in_temp_dir_refused(self):
        self.prog(["vim", str(self.sb.tmp / "COMMIT_EDITMSG")], exe="/usr/bin/vim.basic")
        self.assertIn("временной", self.inspect()["refused"])

    def test_ssh_identity_from_temp_dir_refused(self):
        self.prog(["ssh", "-i", str(self.sb.tmp / "key"), "h"])
        self.assertIn("временной", self.inspect()["refused"])

    def test_program_path_in_temp_dir_refused(self):
        self.prog([str(self.sb.tmp / "ssh"), "h"])
        self.assertIn("временной", self.inspect()["refused"])

    def bin_with(self, *names):
        d = self.sb.work / "bin"
        d.mkdir(exist_ok=True)
        for n in names:
            (d / n).write_text("#!/bin/true\n")
            (d / n).chmod(0o755)
        return d

    def test_argv0_naming_another_file_refused(self):
        d = self.bin_with("ssh", "sh")
        with mock.patch.object(P, "same_program", REAL_SAME):
            self.prog(["sh", "host"], comm="ssh", exe=str(d / "ssh"), env={"PATH": str(d)})
            self.assertIn("не тот файл", self.inspect()["refused"])

    def test_argv0_naming_running_file_accepted(self):
        d = self.bin_with("ssh")
        with mock.patch.object(P, "same_program", REAL_SAME):
            self.prog(["ssh", "host"], exe=str(d / "ssh"), env={"PATH": str(d)})
            self.assertEqual(self.inspect().get("command"), ["ssh", "host"])

    def test_upgraded_executable_still_matches_rule(self):
        self.prog(["ssh", "h"], exe="/usr/bin/ssh (deleted)")
        self.assertEqual(self.inspect().get("command"), ["ssh", "h"])

    def test_claude_is_never_a_program(self):
        rs = rules_with('[claude]\nargs = "any"\n')
        self.prog(["claude", "--resume", "abc"], exe="/home/me/.local/bin/claude")
        self.assertIn("Claude", self.inspect(rs)["refused"])

    def test_process_changed_during_inspection_refused(self):
        self.prog(["ssh", "h"])
        real = ProcFS.cmdline
        calls = {"n": 0}

        def flaky(this, pid):
            calls["n"] += 1
            return ["ssh", "other"] if pid == 200 and calls["n"] > 1 else real(this, pid)

        with mock.patch.object(ProcFS, "cmdline", flaky):
            self.assertIn("сменился", self.inspect()["refused"])

    def test_too_long_command_refused_without_argv(self):
        self.prog(["vim"] + [f"f{i}" for i in range(80)], exe="/usr/bin/vim")
        rec = self.inspect()
        self.assertIn("слишком длинная", rec["refused"])
        self.assertNotIn("argv", rec)

    def test_control_characters_refused(self):
        self.prog(["ssh", "h\nx"])
        self.assertIn("управляющие", self.inspect()["refused"])

    def test_broken_rule_refuses(self):
        self.prog(["ssh", "h"])
        self.assertIn("с ошибкой", self.inspect(rules_with("[ssh]\nbogus = 1\n"))["refused"])


# --- захват ------------------------------------------------------------------------

class CaptureTest(unittest.TestCase):
    def setUp(self):
        self.fs = FakeSystem()
        self.root = Path(tempfile.mkdtemp())
        self.rules = rules_with()
        self.calls = []
        tabs = []
        for sh, fg, tty in [(100, 200, "/dev/pts/1"), (101, 201, "/dev/pts/2")]:
            add_proc(self.fs, sh, 1, ["zsh"], str(self.root), tty=tty)
            add_proc(self.fs, fg, sh, ["tmux", "attach"], str(self.root), tty=tty,
                     env={"TMUX_TMPDIR": "/run/user/1000/tm"})
            tabs.append({"kind": "shell", "shell_pid": sh, "fg_pid": fg})
        self.snap = {"windows": [{"tabs": tabs}]}
        self.proc = ProcFS(self.fs.proc)
        same = mock.patch.object(P, "same_program", lambda *a: True)
        same.start()
        self.addCleanup(same.stop)

    def tearDown(self):
        self.fs.close()

    def run_with(self, answer):
        def capture(argv, env, timeout):
            self.calls.append((argv, env))
            return answer
        P.annotate(self.snap, self.proc, self.rules, machine_id="m1", capture=capture)
        return [t["program"] for t in self.snap["windows"][0]["tabs"]]

    def test_one_call_per_rule_values_by_client_pid(self):
        recs = self.run_with((["200\twork", "201\tмоя работа", "999\tother"], None))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], {"TMUX_TMPDIR": "/run/user/1000/tm"})
        self.assertEqual(recs[0]["command"], ["tmux", "new-session", "-A", "-s", "work"])
        self.assertEqual(recs[1]["command"], ["tmux", "new-session", "-A", "-s", "моя работа"])
        self.assertEqual(self.snap["machine_id"], "m1")
        self.assertNotIn("_capture", recs[0])

    def test_missing_or_ambiguous_value_refused(self):
        recs = self.run_with((["200\ta", "200\tb"], None))
        self.assertIn("несколько", recs[0]["refused"])
        self.assertIn("не назвал", recs[1]["refused"])

    def test_format_characters_in_value_refused(self):
        recs = self.run_with((["200\tx#(touch /tmp/p)y", "201\t" + "a" * 201], None))
        self.assertIn("недопустимо", recs[0]["refused"])
        self.assertIn("недопустимо", recs[1]["refused"])

    def test_capture_failure_refuses_not_raises(self):
        recs = self.run_with((None, "нет ответа за 2 с"))
        self.assertIn("не удался", recs[0]["refused"])
        self.assertNotIn("command", recs[0])

    def test_budget_exhausted_refuses(self):
        P.annotate(self.snap, self.proc, self.rules, machine_id="m1", budget=0,
                   capture=lambda *a: self.fail("захват при исчерпанном бюджете"))
        self.assertIn("времени", self.snap["windows"][0]["tabs"][0]["program"]["refused"])

    def test_fatal_rules_record_nothing(self):
        # правила при этом есть: запрет держится на признаке fatal, а не на пустом списке
        rs = P.RuleSet(self.rules.rules, [], "файл правил с ошибкой", None)
        self.assertIsNotNone(rs.match(["tmux"]))
        P.annotate(self.snap, self.proc, rs, machine_id="m1", capture=lambda *a: self.fail())
        self.assertNotIn("program", self.snap["windows"][0]["tabs"][0])


class RunCaptureTest(unittest.TestCase):
    def py(self, code, timeout=2.0):
        return P.run_capture([sys.executable, "-I", "-c", code], {}, timeout)

    def test_lines_returned(self):
        self.assertEqual(self.py("print('1\\ta'); print('2\\tb')"), (["1\ta", "2\tb"], None))

    def test_oversized_answer_refused_not_truncated(self):
        lines, err = self.py(f"import sys; sys.stdout.write('1\\t' + 'a' * {P.CAPTURE_MAX_BYTES + 10})")
        self.assertIsNone(lines)
        self.assertIn("длинный", err)

    def test_timeout_kills_and_refuses(self):
        lines, err = self.py("import time; time.sleep(30)", timeout=0.5)
        self.assertIsNone(lines)
        self.assertIn("нет ответа", err)

    def test_nonzero_exit_refused(self):
        self.assertIsNone(self.py("raise SystemExit(3)")[0])


class SubstituteTest(unittest.TestCase):
    def test_single_pass(self):
        self.assertEqual(P.substitute(["{argv}"], ["vim", "{captured}"], "X"), ["vim", "{captured}"])
        self.assertEqual(P.substitute(["t", "-s", "{captured}", "{args}"], ["a", "b"], "w"), ["t", "-s", "w", "b"])


# --- план и запуск ------------------------------------------------------------------

def entry_with(prog, machine="m1"):
    snap = {"version": 2, "taken_at": 1.0, "boot_id": "old", "outside": [], "machine_id": machine,
            "windows": [{"service": "s", "window": "/Windows/1", "current_index": 0, "layout": None, "tabs": [
                {"kind": "claude", "session_id": "S1", "cwd": "/w", "flags": [], "title": "", "profile": ""},
                {"kind": "shell", "cwd": "/w", "profile": "", "title": "", "program": prog}]}]}
    return Entry("e1", 1.0, 1.0, 1, "old", [], snap)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.rules = rules_with()
        ssh = self.rules.by_name("ssh")
        self.prog = {"rule": "ssh", "fingerprint": ssh.fingerprint, "names": ["ssh"], "argv": ["ssh", "h"],
                     "command": ["ssh", "h"]}

    def pane(self, prog=None, rules="default", **kw):
        plan = build_plan(entry_with(prog or self.prog, kw.pop("snap_machine", "m1")), set(), current_boot="now",
                          rules=self.rules if rules == "default" else rules, machine_id="m1", **kw)
        return plan["windows"][0]["tabs"][1]

    def test_command_planned_when_same_rule_decides(self):
        self.assertEqual(self.pane()["command"], ["ssh", "h"])

    def test_rule_changed_after_snapshot(self):
        self.assertIn("изменилось", self.pane(rules=rules_with("[ssh.args]\nmax = 2\n"))["program_why"])

    def test_new_first_rule_wins_over_old_fingerprint(self):
        self.assertIn("изменилось", self.pane(rules=rules_with('[myssh]\nprograms = ["ssh"]\n'))["program_why"])

    def test_other_machine_refused(self):
        self.assertIn("другой машине", self.pane(snap_machine="m2")["program_why"])

    def test_no_programs_flag(self):
        self.assertIn("--no-programs", self.pane(programs=False)["program_why"])

    def test_unreadable_rules_refuse(self):
        self.assertIn("не прочитан", self.pane(rules=rules_with("[x\n"))["program_why"])

    def test_refusal_from_snapshot_carried(self):
        prog = {**self.prog, "refused": "лишние аргументы", "command": None}
        self.assertEqual(self.pane(prog)["program_why"], "лишние аргументы")

    def test_consent_limits_what_runs(self):
        self.assertEqual(self.pane(consent={("/w", ("ssh", "h"))})["command"], ["ssh", "h"])
        self.assertIn("уведомлении", self.pane(consent=set())["program_why"])
        self.assertIn("уведомлении", self.pane(consent={("/other", ("ssh", "h"))})["program_why"])

    def test_corrupted_program_record_does_not_break_plan(self):
        pane = self.pane(prog={"names": 5, "rule": "ssh"})
        self.assertNotIn("command", pane)
        self.assertIn("не разобрана", pane["program_why"])

    def test_without_rules_nothing_runs(self):
        self.assertNotIn("command", self.pane(rules=None))


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.paths = Paths(self.root / "claude", self.root / "state", self.root / "config")
        self.work = self.root / "work"
        self.work.mkdir()
        self.cmd = ["ssh", "-i", "", "h", b"\xff".decode("utf-8", "surrogateescape")]
        plan = {"id": "20261203-142200-abcd", "windows": [{"tabs": [
            {"kind": "shell", "cwd": str(self.work), "command": self.cmd, "program_line": "ssh h"},
            {"kind": "shell", "cwd": str(self.root / "gone"), "command": ["vim"]},
            {"kind": "shell", "cwd": str(self.work)}]}]}
        save_plan(self.paths, plan)
        self.pid = plan["id"]

    def argv_call(self, ref):
        lines = []
        sink = mock.Mock()
        sink.write = lambda s: lines.append(s)
        return program_argv(self.paths, self.pid, ref, out=sink, err=sink), "".join(lines)

    def test_argv_file_holds_exact_bytes(self):
        code, text = self.argv_call("w0t0")
        self.assertEqual(code, 0)
        self.assertEqual(Path(text.strip()).read_bytes(),
                         os.fsencode(str(self.work)) + b"\0" + b"ssh\0-i\0\0h\0\xff\0")

    def test_second_launch_of_same_pane_refused(self):
        self.assertEqual(self.argv_call("w0t0")[0], 0)
        self.assertEqual(self.argv_call("w0t0")[0], 4)
        self.assertEqual([p.name for p in self.paths.launch_dir.iterdir() if p.name.startswith(".")], [])

    def test_missing_dir_refused(self):
        code, text = self.argv_call("w0t1")
        self.assertEqual(code, 3)
        self.assertIn("больше нет", text)

    def test_plain_shell_pane_has_no_program(self):
        self.assertEqual(self.argv_call("w0t2")[0], 1)

    def test_run_tab_without_flag_never_runs_programs(self):
        ex = mock.Mock()
        self.assertEqual(run_tab(self.paths, self.pid, "w0t0", ProcFS(), out=mock.Mock(), execvp=ex), 0)
        ex.assert_not_called()

    def test_run_tab_with_flag_execs_once(self):
        ex = mock.Mock()
        cwd = os.getcwd()
        try:
            run_tab(self.paths, self.pid, "w0t0", ProcFS(), out=mock.Mock(), execvp=ex, programs=True)
        finally:
            os.chdir(cwd)
        ex.assert_called_once_with("ssh", self.cmd)
        self.assertEqual(run_tab(self.paths, self.pid, "w0t0", ProcFS(), out=mock.Mock(), execvp=ex,
                                 programs=True), 4)


class FishChdirTest(unittest.TestCase):
    def setUp(self):
        LaunchTest.setUp(self)

    def test_unreachable_dir_refuses_without_exec(self):
        self.work.chmod(0)
        self.addCleanup(self.work.chmod, 0o755)
        ex = mock.Mock()
        out = mock.Mock()
        self.assertEqual(run_tab(self.paths, self.pid, "w0t0", ProcFS(), out=out, execvp=ex, programs=True), 3)
        ex.assert_not_called()


class StorageTest(unittest.TestCase):
    def test_non_utf8_argv_survives_snapshot_write(self):
        v = b"vim \xff.txt".decode("utf-8", "surrogateescape")
        self.assertEqual(json.loads(dump_json({"a": v}))["a"], v)
        self.assertIn("Заголовок", dump_json({"t": "Заголовок"}))

    def test_program_reaches_disk_when_tab_layout_is_unchanged(self):
        # Таймер обычно застаёт тот же состав вкладок: запись обновляется, а не
        # создаётся. Программа, запущенная в уже открытой панели, должна дойти до
        # диска, а завершившаяся — исчезнуть с него.
        from claude_tabs.store import Store
        from tests.test_store import snap
        root = Path(tempfile.mkdtemp())
        paths = Paths(root / "claude", root / "state", root / "config")
        Store(paths).record(snap([["x", "s"]], "A", 10))
        s2 = snap([["x", "s"]], "A", 20)
        s2["machine_id"] = "m1"
        s2["windows"][0]["tabs"][1]["program"] = {"rule": "ssh", "command": ["ssh", "h"]}
        self.assertFalse(Store(paths).record(s2)[1])
        got = Store(paths).entries()[-1].snapshot
        self.assertEqual(got["windows"][0]["tabs"][1]["program"]["command"], ["ssh", "h"])
        self.assertEqual(got["machine_id"], "m1")
        Store(paths).record(snap([["x", "s"]], "A", 30))
        self.assertNotIn("program", Store(paths).entries()[-1].snapshot["windows"][0]["tabs"][1])

    def test_empty_arguments_kept(self):
        fs = FakeSystem()
        try:
            (fs.proc / "5").mkdir()
            (fs.proc / "5" / "cmdline").write_bytes(b"ssh\0-i\0\0host\0")
            self.assertEqual(ProcFS(fs.proc).cmdline(5), ["ssh", "-i", "", "host"])
        finally:
            fs.close()


class PromptTextTest(unittest.TestCase):
    def test_notification_names_programs(self):
        from claude_tabs.prompt import programs_text
        self.assertIn("ssh myhost.local", programs_text(["ssh myhost.local", "vim a"]))
        text = programs_text(["a", "b", "c", "d", "e", "f"])
        self.assertTrue(all(f" {x}" in text for x in "abcdef"), text)   # кнопка запускает все — названы все
        self.assertNotIn("ещё", text)
        self.assertEqual(programs_text([]), "")

    def test_notification_body_is_escaped(self):
        from claude_tabs import prompt
        from claude_tabs.store import Choice
        sent = []
        choice = mock.Mock(spec=Choice)
        with mock.patch.object(prompt, "body_text", lambda c, p: "Открыть? В оболочках запустятся: vim '<!--x'."), \
                mock.patch.object(prompt.shutil, "which", lambda n: "/usr/bin/notify-send"):
            prompt.ask(choice, runner=lambda cmd, **kw: sent.append(cmd) or mock.Mock(stdout="restore", returncode=0))
        self.assertIn("&lt;!--x", sent[0][-1])
        self.assertNotIn("<!--", sent[0][-1])


if __name__ == "__main__":
    unittest.main()
