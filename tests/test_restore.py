import os
import unittest
from pathlib import Path
from unittest import mock

from claude_tabs.common import Paths
from claude_tabs.procfs import ProcFS
from claude_tabs.layout import leaves
from claude_tabs.restore import build_plan, konsole_command, run_tab, save_plan, tab_dir, verify
from claude_tabs.sessions import mark
from tests.fakes import FakeSystem
from tests.test_store import entry


class PlanTest(unittest.TestCase):
    def test_live_and_duplicate_sessions_skipped_delays_grow(self):
        e = entry([["x", "s", "y", "x"]], "A", 10)
        plan = build_plan(e, {"y"}, delay=0.5)
        tabs = plan["windows"][0]["tabs"]
        self.assertEqual([t["kind"] for t in tabs], ["claude", "shell"])
        self.assertEqual({t["reason"] for t in plan["skipped"]}, {"уже открыта или занята другим процессом", "повтор в снимке"})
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
    """Проверка взаимно однозначная: каждая сессия Claude должна сидеть в той
    панели нового окна, которая ей назначена, а не «где-нибудь»."""

    def check(self, snap, launched):
        from claude_tabs import restore as r
        import claude_tabs.snapshot as s
        plan = {"windows": [{"tabs": [{"kind": "claude", "session_id": "A"}, {"kind": "claude", "session_id": "B"},
                                      {"kind": "shell", "cwd": "/"}]}]}
        orig = s.observe
        fs = FakeSystem()
        s.observe = lambda bus, look: snap
        try:
            paths = Paths(fs.root / "claude", fs.root / "state", fs.root / "config")
            return r.settle_check(paths, plan, launched, bus=object(), proc=ProcFS(fs.proc), sleep=lambda x: None)
        finally:
            s.observe = orig
            fs.close()

    def test_every_attempt_reads_the_registry_anew_and_after_the_pause(self):
        from claude_tabs import restore as r
        fs = FakeSystem()
        fs.process(900, 1, ["claude"], start=42)
        seen, pauses = [], []

        def sleep(_):
            pauses.append(1)
            fs.session(900, f"S{len(pauses)}", start=42)

        def observe(bus, look):
            seen.append([s.session_id for s in look.live])
            raise RuntimeError("окно закрылось во время опроса")
        try:
            with mock.patch("claude_tabs.snapshot.observe", observe):
                paths = Paths(fs.root / "claude", fs.root / "state", fs.root / "config")
                self.assertIsNone(r.settle_check(paths, {"windows": []}, self.launched, bus=object(),
                                                 proc=ProcFS(fs.proc), sleep=sleep))
        finally:
            fs.close()
        self.assertEqual(seen, [["S1"], ["S2"], ["S3"]])

    launched = [{"window": 0, "service": "new", "window_path": "/Windows/1", "pane_sessions": {0: "1", 1: "2", 2: "3"}}]

    def test_each_session_in_its_own_pane(self):
        snap = {"windows": [{"service": "new", "window": "/Windows/1", "tabs": [
            {"kind": "claude", "session_id": "A", "konsole_session": "1"},
            {"kind": "claude", "session_id": "B", "konsole_session": "2"},
            {"kind": "shell", "konsole_session": "3"}]}]}
        self.assertEqual(self.check(snap, self.launched), [])

    def test_session_in_wrong_pane_or_other_window_is_reported(self):
        snap = {"windows": [
            {"service": "new", "window": "/Windows/1", "tabs": [{"kind": "claude", "session_id": "B", "konsole_session": "1"},
                                        {"kind": "shell", "konsole_session": "2"},
                                        {"kind": "shell", "konsole_session": "3"}]},
            {"service": "old", "tabs": [{"kind": "claude", "session_id": "A", "konsole_session": "1"}]}]}
        self.assertEqual([t["session_id"] for t in self.check(snap, self.launched)], ["A", "B"])

    def test_same_konsole_other_window_is_not_its_pane(self):
        snap = {"windows": [
            {"service": "new", "window": "/Windows/1", "tabs": [{"kind": "shell", "konsole_session": "9"}]},
            {"service": "new", "window": "/Windows/2", "tabs": [
                {"kind": "claude", "session_id": "A", "konsole_session": "1"},
                {"kind": "claude", "session_id": "B", "konsole_session": "2"}]}]}
        self.assertEqual([t["session_id"] for t in self.check(snap, self.launched)], ["A", "B"])

    def test_unknown_mapping_is_not_success(self):
        self.assertIsNone(self.check({"windows": []}, [{"window": 0, "service": "new", "pane_sessions": None}]))


class SplitPlanTest(unittest.TestCase):
    """Деление экрана в плане: из дерева убираются пропущенные панели, вторая
    сессия той же панели встаёт отдельной вкладкой сразу после своей, текущая
    панель и оболочки — по правилам."""

    def entry(self, tabs, layout, boot="A", current=0):
        from claude_tabs.store import Entry
        w = {"service": "org.kde.konsole-7", "window": "/Windows/1", "konsole_start": 99,
             "current_index": current, "tabs": tabs, "layout": layout}
        s = {"version": 2, "taken_at": 1, "boot_id": boot, "windows": [w], "outside": []}
        return Entry("e1", 1, 1, 1, boot, [], s)

    @staticmethod
    def c(sid, ks, extra=False):
        return {"kind": "claude", "session_id": sid, "cwd": "/w", "flags": [], "konsole_session": ks, "extra": extra}

    @staticmethod
    def sh(ks):
        return {"kind": "shell", "cwd": "/s", "konsole_session": ks}

    def test_tree_follows_plan_indexes_and_prunes_live_pane(self):
        tabs = [self.c("a", "1"), self.c("b", "2"), self.c("c", "3"), self.sh("4")]
        layout = [{"o": "h", "sizes": [20, 30, 50], "c": ["1", "2", "3"]}, "4"]
        plan = build_plan(self.entry(tabs, layout, current=2), {"b"})
        w = plan["windows"][0]
        self.assertEqual([t.get("session_id", "shell") for t in w["tabs"]], ["a", "c", "shell"])
        self.assertEqual(w["layout"], [{"o": "h", "sizes": [29, 71], "c": [0, 1]}, 2])  # 20 и 50 из 70
        self.assertEqual(w["current_index"], 1)

    def test_extra_session_gets_own_tab_after_its_pane_even_if_pane_pruned(self):
        tabs = [self.c("a", "1"), self.c("b", "2"), self.c("x", "2", extra=True), self.c("d", "5")]
        layout = [{"o": "v", "sizes": None, "c": ["1", "2"]}, "5"]
        plan = build_plan(self.entry(tabs, layout), {"b"})
        w = plan["windows"][0]
        self.assertEqual([t["session_id"] for t in w["tabs"]], ["a", "x", "d"])
        self.assertEqual(w["layout"], [0, 1, 2])
        self.assertEqual(sorted(i for t in w["layout"] for i in leaves(t)), list(range(len(w["tabs"]))))

    def test_shells_of_a_window_still_open_in_this_boot_are_skipped(self):
        tabs = [self.c("a", "1"), self.sh("2")]
        e = self.entry(tabs, [{"o": "h", "sizes": None, "c": ["1", "2"]}], boot="B")
        same = build_plan(e, set(), current_boot="B", alive_windows={("org.kde.konsole-7", "/Windows/1", 99)})
        self.assertEqual([t["kind"] for t in same["windows"][0]["tabs"]], ["claude"])
        self.assertEqual(same["windows"][0]["layout"], [0])
        # Тот же номер процесса, но другой Konsole (другое время старта) — окно не то же.
        other = build_plan(e, set(), current_boot="B", alive_windows={("org.kde.konsole-7", "/Windows/1", 5)})
        self.assertEqual([t["kind"] for t in other["windows"][0]["tabs"]], ["claude", "shell"])
        later = build_plan(e, set(), current_boot="C", alive_windows={("org.kde.konsole-7", "/Windows/1", 99)})
        self.assertEqual([t["kind"] for t in later["windows"][0]["tabs"]], ["claude", "shell"])


class TitleTest(unittest.TestCase):
    def test_custom_title_format_restored_default_left_alone(self):
        from claude_tabs.restore import apply_titles
        from tests.fake_konsole import FakeKonsole
        k = FakeKonsole()
        s1, s2 = (k.session_of[k.open_tab(["x"])] for _ in range(2))
        w = {"tabs": [{"title_format": ["Общий куратор · проект-29", "(%u) %H"]},
                      {"title_format": ["%d : %n", "(%u) %H"]}]}
        self.assertEqual(apply_titles(k, "s", w, {0: s1, 1: s2}), 1)
        self.assertEqual(k.title_formats("s", s1)[0], "Общий куратор · проект-29")
        self.assertEqual([c for c in k.calls if c[0] == "setTabTitleFormat"],
                         [("setTabTitleFormat", s1, 0, "Общий куратор · проект-29")])

    def test_title_format_travels_from_snapshot_to_plan(self):
        e = entry([["x", "s"]], "A", 10)
        for t in e.snapshot["windows"][0]["tabs"]:
            t["title_format"] = ["Имя · " + t["kind"], "%H"]
        tabs = build_plan(e, set())["windows"][0]["tabs"]
        self.assertEqual([t["title_format"][0] for t in tabs], ["Имя · claude", "Имя · shell"])


class SlotLinesTest(unittest.TestCase):
    def test_slot_line_before_split_tab_and_none_without_dbus(self):
        from claude_tabs.restore import window_lines
        w = {"tabs": [{}, {}, {}], "layout": [0, {"o": "h", "sizes": None, "c": [1, 2]}]}
        self.assertEqual(window_lines(w, True), [("pane", 0), ("slot", 1), ("pane", 1), ("pane", 2)])
        self.assertEqual(window_lines(w, False), [("pane", 0), ("pane", 1), ("pane", 2)])
        argv, content = konsole_command(Path("/opt/ct/bin/claude-tabs-tab"), "20261203-142200-abcd", 0, [{"kind": "shell", "cwd": "/"}] * 3, Path("/t"),
                                        window_lines(w, True), Path("/opt/ct/bin/claude-tabs-slot"))
        self.assertEqual(content.splitlines()[1], "command: /opt/ct/bin/claude-tabs-slot")
        self.assertEqual(argv[-1], "w0t2")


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
        self.fs.process(os.getpid(), 1, ["python3", "claude-tabs", "run-tab"], start=900)
        self.old_cwd = os.getcwd()
        self.devnull = open(os.devnull, "w")

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.devnull.close()
        self.fs.close()

    def run_tab(self, ref, sleep=lambda s: None):
        return run_tab(self.paths, self.plan["id"], ref, self.proc, out=self.devnull,
                       execvp=lambda f, a: self.calls.append((f, a, os.getcwd())), sleep=sleep)

    def test_resumes_with_flags_in_its_directory(self):
        os.environ.pop("CLAUDE_TABS_CLAUDE_BIN", None)
        self.assertEqual(self.run_tab("w0t0"), 0)
        self.assertEqual(self.calls, [("claude", ["claude", "--resume", "S1", "--model", "opus"], str(self.workdir))])

    def test_second_tab_refused_while_first_launcher_alive(self):
        self.fs.process(950, 1, ["claude"], start=77)
        self.assertIsNone(mark(self.paths, "S1", self.proc, pid=950))  # первая вкладка
        self.assertEqual(self.run_tab("w0t0"), 4)                                    # вторая — отказ
        self.assertEqual(self.calls, [])

    def test_stale_marker_of_dead_process_does_not_block(self):
        self.fs.process(951, 1, ["claude"], start=77)
        self.assertIsNone(mark(self.paths, "S1", self.proc, pid=951))
        self.fs.kill(951)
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

    def delayed(self, during):
        """Вкладка ждёт своей очереди; during — что случилось за время паузы."""
        self.plan["windows"][0]["tabs"][0].update(delay=3, name="Почта")
        save_plan(self.paths, self.plan)
        return self.run_tab("w0t0", sleep=lambda s: during())

    def test_copy_opened_by_hand_during_the_delay_is_not_doubled(self):
        """Claude, ждущий ответа о доверии к папке, в реестр ещё не попал."""
        for argv in (["claude", "--resume", "S1"], ["claude", "--resume", "Почта"]):
            with self.subTest(argv):
                self.assertEqual(self.delayed(lambda: self.fs.process(900, 1, argv, start=42)), 4)
                self.assertEqual(self.calls, [])
                self.fs.kill(900)
        self.assertEqual(self.delayed(lambda: None), 0)                              # контроль

    def test_unknown_holder_is_a_refusal(self):
        self.fs.kill(os.getpid())                                # себя в /proc не видно: держать сессию некому
        self.assertEqual(self.run_tab("w0t0"), 4)
        self.assertEqual(self.calls, [])

    def test_waiting_tab_holds_its_place(self):
        def other():
            self.fs.process(950, 1, ["claude"], start=77)
            self.assertEqual(mark(self.paths, "S1", self.proc, pid=950), os.getpid())
        self.assertEqual(self.delayed(other), 0)

    def test_copy_gone_during_the_delay_does_not_stop_the_start(self):
        self.fs.process(900, 1, ["claude"], start=42)
        self.fs.session(900, "S1", start=42)
        self.assertEqual(self.delayed(lambda: self.fs.kill(900)), 0)

    def test_verify_waits_for_the_registry_not_for_the_mark(self):
        mark(self.paths, "S1", self.proc)
        plan = {"windows": [{"tabs": [self.plan["windows"][0]["tabs"][0]]}]}
        self.assertEqual(verify(self.paths, plan, self.proc, timeout=0.01), {"S1": False})
        self.fs.process(900, 1, ["claude"], start=42)
        self.fs.session(900, "S1", start=42)
        self.assertEqual(verify(self.paths, plan, self.proc, timeout=0.01), {"S1": True})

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
