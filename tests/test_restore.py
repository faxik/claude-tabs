import json
import os
import tempfile
import unittest
from pathlib import Path

from claude_tabs.common import Paths
from claude_tabs.procfs import ProcFS
from claude_tabs.restore import build_plan, konsole_command, run_tab, save_plan, tab_dir
from tests.fakes import FakeSystem
from tests.test_store import entry


class PlanTest(unittest.TestCase):
    def test_live_and_duplicate_sessions_skipped_delays_grow(self):
        e = entry([["x", "s", "y", "x"]], "A", 10)
        plan = build_plan(e, {"y"}, delay=0.5)
        tabs = plan["windows"][0]["tabs"]
        self.assertEqual([t["kind"] for t in tabs], ["claude", "shell"])
        self.assertEqual({t["reason"] for t in plan["skipped"]}, {"уже открыта", "повтор в снимке"})
        e2 = entry([["a", "b", "c"]], "A", 10)
        self.assertEqual([t["delay"] for t in build_plan(e2, set(), delay=0.5)["windows"][0]["tabs"]], [0, 0.5, 1.0])

    def test_window_without_claude_skipped_unless_asked(self):
        e = entry([["s", "s"], ["x"]], "A", 10)
        self.assertEqual(len(build_plan(e, set())["windows"]), 1)
        self.assertEqual(len(build_plan(e, set(), all_windows=True)["windows"]), 2)

    def test_current_tab_index_follows_skips(self):
        # Текущей была вкладка b; вкладку a пропускаем (сессия уже открыта),
        # значит в новом окне b окажется первой (индекс 0), а не второй.
        e = entry([["a", "b", "c"]], "A", 10)
        e.snapshot["windows"][0]["current_index"] = 1
        plan = build_plan(e, {"a"})
        self.assertEqual(plan["windows"][0]["current_index"], 0)


class KonsoleCommandTest(unittest.TestCase):
    helper = Path("/opt/ct/bin/claude-tabs-tab")
    pid = "20261203-142200-abcd"

    def test_single_tab_uses_dash_e_only(self):
        argv, content = konsole_command(self.helper, self.pid, 0, [{"kind": "shell", "cwd": "/"}], Path("/t"))
        self.assertIsNone(content)
        self.assertNotIn("--tabs-from-file", argv)
        self.assertEqual(argv[-4:], ["-e", str(self.helper), self.pid, "w0t0"])

    def test_tabs_file_for_all_but_last_unsafe_workdir_omitted(self):
        tabs = [{"kind": "claude", "cwd": "/a b", "profile": "Profile 2"},
                {"kind": "shell", "cwd": "/x;;y"},
                {"kind": "shell", "cwd": "/"}]
        argv, content = konsole_command(self.helper, self.pid, 1, tabs, Path("/t.tabs"))
        lines = content.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], f"profile: Profile 2;; workdir: /a b;; command: {self.helper} {self.pid} w1t0")
        self.assertNotIn("workdir", lines[1])
        self.assertIn("--tabs-from-file", argv)
        self.assertEqual(argv[-1], "w1t2")

    def test_helper_path_with_space_rejected(self):
        with self.assertRaises(ValueError):
            konsole_command(Path("/my dir/claude-tabs-tab"), self.pid, 0, [{"kind": "shell", "cwd": "/"}], Path("/t"))


class SettleCheckTest(unittest.TestCase):
    def test_reports_session_not_attached_to_new_window(self):
        from claude_tabs import restore as r
        plan = {"windows": [{"tabs": [{"kind": "claude", "session_id": "A"}, {"kind": "claude", "session_id": "B"}]}]}
        snap = {"windows": [{"service": "new", "tabs": [{"kind": "claude", "session_id": "A"}]},
                            {"service": "old", "tabs": [{"kind": "claude", "session_id": "B"}]}]}
        import claude_tabs.snapshot as s
        orig = s.observe
        s.observe = lambda bus, proc, sessions_dir: snap
        try:
            paths = Paths(Path("/x"), Path("/y"), Path("/z"))
            missing = r.settle_check(paths, plan, [{"service": "new"}], bus=object(), proc=None, sleep=lambda x: None)
        finally:
            s.observe = orig
        self.assertEqual([t["session_id"] for t in missing], ["B"])


class RunTabTest(unittest.TestCase):
    def setUp(self):
        self.fs = FakeSystem()
        self.proc = ProcFS(self.fs.proc)
        root = self.fs.root
        self.paths = Paths(root / "claude", root / "state", root / "config")
        self.workdir = root / "work"
        self.workdir.mkdir()
        self.plan = {"id": "20261203-142200-abcd", "windows": [{"current_index": 0, "tabs": [
            {"kind": "claude", "session_id": "S1", "cwd": str(self.workdir), "flags": ["--model", "opus"], "delay": 0},
            {"kind": "shell", "cwd": "/"},
            {"kind": "claude", "session_id": "S2", "cwd": str(root / "gone"), "flags": [], "delay": 0},
        ]}]}
        save_plan(self.paths, self.plan)
        self.calls = []
        self.old_cwd = os.getcwd()
        self.devnull = open(os.devnull, "w")

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.devnull.close()
        self.fs.close()

    def run_tab(self, ref):
        return run_tab(self.paths, self.plan["id"], ref, self.proc, out=self.devnull,
                       execvp=lambda f, a: self.calls.append((f, a, os.getcwd())), sleep=lambda s: None)

    def test_resumes_with_flags_in_its_directory(self):
        os.environ.pop("CLAUDE_TABS_CLAUDE_BIN", None)
        self.assertEqual(self.run_tab("w0t0"), 0)
        self.assertEqual(self.calls, [("claude", ["claude", "--resume", "S1", "--model", "opus"], str(self.workdir))])

    def test_second_tab_refused_while_first_launcher_alive(self):
        from claude_tabs.restore import claim_session
        self.fs.process(950, 1, ["claude"], start=77)
        self.assertIsNone(claim_session(self.paths, "S1", self.proc, my_pid=950))  # первая вкладка
        self.assertEqual(self.run_tab("w0t0"), 4)                                    # вторая — отказ
        self.assertEqual(self.calls, [])

    def test_stale_marker_of_dead_process_does_not_block(self):
        from claude_tabs.restore import claim_session
        self.assertIsNone(claim_session(self.paths, "S1", self.proc, my_pid=951))  # процесса 951 нет
        self.assertEqual(self.run_tab("w0t0"), 0)
        self.assertEqual(len(self.calls), 1)

    def test_shell_tab_does_nothing(self):
        self.assertEqual(self.run_tab("w0t1"), 0)
        self.assertEqual(self.calls, [])

    def test_already_live_session_not_started_twice(self):
        self.fs.process(900, 1, ["claude"], start=42)
        self.fs.session(900, "S1", start=42)
        self.assertEqual(self.run_tab("w0t0"), 4)
        self.assertEqual(self.calls, [])

    def test_missing_directory_not_started(self):
        self.assertEqual(self.run_tab("w0t2"), 3)
        self.assertEqual(self.calls, [])

    def test_bad_references_rejected(self):
        self.assertIsNone(tab_dir(self.paths, "../../etc/passwd", "w0t0"))
        self.assertEqual(tab_dir(self.paths, self.plan["id"], "w0t0"), str(self.workdir))
        self.assertEqual(run_tab(self.paths, self.plan["id"], "w9t9", self.proc, out=self.devnull,
                                 execvp=lambda f, a: self.calls.append(a), sleep=lambda s: None), 2)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
