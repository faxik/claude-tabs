import unittest

from claude_tabs.common import Paths
from claude_tabs.procfs import ProcFS, live_sessions
from claude_tabs.sessions import Sessions
from claude_tabs.snapshot import build_snapshot, composition
from tests.fakes import FakeSystem


def tab(sid, shell_pid, fg_pid=None, title="t", profile="P"):
    return {"konsole_session": sid, "shell_pid": shell_pid, "fg_pid": fg_pid or shell_pid,
            "title": title, "profile": profile}


class LiveSessionsTest(unittest.TestCase):
    def setUp(self):
        self.fs = FakeSystem()
        self.proc = ProcFS(self.fs.proc)

    def tearDown(self):
        self.fs.close()

    def test_alive_only_when_start_time_matches(self):
        self.fs.process(10, 1, ["claude"], start=500)
        self.fs.session(10, "alive", start=500)
        self.fs.process(11, 1, ["claude"], start=777)
        self.fs.session(11, "pid-reused", start=500)       # номер достался другому процессу
        self.fs.session(12, "no-process", start=500)       # процесса нет вовсе
        self.fs.process(13, 1, ["/usr/bin/vim"], start=500)
        self.fs.session(13, "not-claude", start=500)       # номер занят не Claude
        self.fs.process(14, 1, ["claude"], start=500)
        self.fs.session(14, "other-ns", start=500, domain="linux:m:pid:[999]")
        ids = {s.session_id for s in live_sessions(self.fs.sessions, self.proc)}
        self.assertEqual(ids, {"alive"})


class MappingTest(unittest.TestCase):
    def setUp(self):
        self.fs = FakeSystem()
        self.proc = ProcFS(self.fs.proc)

    def tearDown(self):
        self.fs.close()

    def snap(self, windows):
        look = Sessions(Paths(self.fs.root / "claude", self.fs.root / "state", self.fs.root / "config"), self.proc)
        return build_snapshot(windows, look, self.proc.ppid_map(), 1.0)

    def test_wrapper_process_maps_to_tab_and_flags_come_from_what_was_typed(self):
        self.fs.process(100, 1, ["/usr/bin/zsh"], cwd="/home/u")
        self.fs.process(101, 100, ["/home/u/.local/bin/claude", "--permission-mode", "auto", "привет"])
        self.fs.process(102, 101, ["/home/u/.local/share/claude/versions/2.1.329"])
        self.fs.session(102, "s-wrapped", cwd="/repo")
        snap = self.snap([{"service": "k", "window": "/Windows/1", "current": "1", "tabs": [tab("1", 100)]}])
        t = snap["windows"][0]["tabs"][0]
        self.assertEqual(t["kind"], "claude")
        self.assertEqual(t["session_id"], "s-wrapped")
        self.assertEqual(t["cwd"], "/repo")
        self.assertEqual(t["flags"], ["--permission-mode", "auto"])

    def test_nested_claude_is_ignored(self):
        self.fs.process(200, 1, ["zsh"])
        self.fs.process(201, 200, ["claude"])
        self.fs.session(201, "outer")
        self.fs.process(202, 201, ["zsh"])
        self.fs.process(203, 202, ["claude"])
        self.fs.session(203, "inner")
        snap = self.snap([{"service": "k", "window": "/Windows/1", "current": "1", "tabs": [tab("1", 200)]}])
        self.assertEqual(composition(snap), [[[["claude", "outer"]]]])  # окна → вкладки → панели
        self.assertEqual(snap["outside"], [])

    def test_two_sessions_in_one_tab_foreground_first_other_kept(self):
        self.fs.process(300, 1, ["zsh"])
        self.fs.process(301, 300, ["claude"], state="T")   # приостановлена по Ctrl+Z
        self.fs.session(301, "suspended")
        self.fs.process(302, 300, ["claude"])
        self.fs.session(302, "foreground")
        snap = self.snap([{"service": "k", "window": "/Windows/1", "current": "1",
                           "tabs": [tab("1", 300, fg_pid=302)]}])
        tabs = snap["windows"][0]["tabs"]
        self.assertEqual([t["session_id"] for t in tabs], ["foreground", "suspended"])
        self.assertEqual([t["extra"] for t in tabs], [False, True])

    def test_background_session_goes_outside(self):
        self.fs.process(400, 1, ["claude", "bg-pty-host"])
        self.fs.process(401, 400, ["/x/claude/versions/2.1.330"])
        self.fs.session(401, "bg-one", kind="bg")
        snap = self.snap([])
        self.assertEqual([o["session_id"] for o in snap["outside"]], ["bg-one"])

    def test_shell_tab_and_current_index(self):
        self.fs.process(500, 1, ["zsh"], cwd="/a")
        self.fs.process(501, 500, ["vim", "notes.md"], cwd="/a")
        self.fs.process(510, 1, ["zsh"], cwd="/b")
        self.fs.process(511, 510, ["claude"])
        self.fs.session(511, "c1", cwd="/b")
        snap = self.snap([{"service": "k", "window": "/Windows/1", "current": "2",
                           "tabs": [tab("1", 500, fg_pid=501), tab("2", 510, fg_pid=511)]}])
        w = snap["windows"][0]
        self.assertEqual(w["current_index"], 1)
        self.assertEqual(w["tabs"][0]["kind"], "shell")
        self.assertEqual(w["tabs"][0]["cwd"], "/a")
        self.assertEqual(w["tabs"][0]["foreground"], "vim notes.md")


class ReadWindowTest(unittest.TestCase):
    """Опрос окна с делением: дерево читается до и после списка сессий."""

    class Bus:
        def __init__(self, hierarchies, sessions):
            self.h = list(hierarchies)
            self.sessions = sessions

        def view_hierarchy(self, service, window):
            return self.h.pop(0) if len(self.h) > 1 else self.h[0]

        def session_list(self, service, window):
            return self.sessions

        def current_session(self, service, window):
            return self.sessions[0]

        def session_info(self, service, s):
            return {"konsole_session": s, "shell_pid": 1, "fg_pid": 1, "profile": "P", "title": "t"}

        def split_proportions(self, service, window, sid):
            return [25.0, 75.0]

    def test_panes_in_visual_order_with_layout(self):
        from claude_tabs.snapshot import read_window
        bus = self.Bus([["(0)[14|11]", "(1)[12]"]], ["3", "5", "4"])
        w = read_window(bus, "k", "/Windows/1")
        self.assertEqual([t["konsole_session"] for t in w["tabs"]], ["5", "3", "4"])
        self.assertEqual(w["layout"], [{"o": "h", "sizes": [25, 75], "c": ["5", "3"]}, "4"])
        self.assertTrue(w["layout_exact"])

    def test_window_changing_during_read_is_retried_then_refused(self):
        from claude_tabs.konsole import DBusError
        from claude_tabs.snapshot import read_window
        ok = self.Bus([["(0)[1]"], ["(0)[1|2]"], ["(0)[1|2]"], ["(0)[1|2]"]], ["1", "2"])
        self.assertEqual(len(read_window(ok, "k", "/Windows/1")["tabs"]), 2)   # со второй попытки
        bad = self.Bus([["(0)[1]"], ["(0)[1|2]"], ["(0)[2]"], ["(0)[1|2]"], ["(0)[1|2]"]], ["1", "2"])
        with self.assertRaises(DBusError):
            read_window(bad, "k", "/Windows/1")


class ReadWindowFallbackTest(ReadWindowTest):
    def test_persistent_mismatch_keeps_sessions_drops_layout(self):
        from claude_tabs.snapshot import read_window
        bus = self.Bus([["(0)[1]"]], ["1", "2"])      # дерево знает одну панель, Konsole — две сессии
        w = read_window(bus, "k", "/Windows/1")
        self.assertIsNone(w["layout"])
        self.assertEqual([t["konsole_session"] for t in w["tabs"]], ["1", "2"])


class CompositionTest(unittest.TestCase):
    def test_moving_a_pane_between_tabs_is_a_new_composition(self):
        from claude_tabs.snapshot import window_tabs
        tabs = [{"kind": "claude", "session_id": s, "konsole_session": k} for s, k in (("a", "1"), ("b", "2"))]
        split = {"windows": [{"tabs": tabs, "layout": [{"o": "h", "sizes": None, "c": ["1", "2"]}]}]}
        apart = {"windows": [{"tabs": tabs, "layout": ["1", "2"]}]}
        self.assertNotEqual(composition(split), composition(apart))
        self.assertEqual([len(g) for g in window_tabs(split["windows"][0])], [2])
        old = {"windows": [{"tabs": tabs}]}      # снимок до версии 2: каждая панель — вкладка
        self.assertEqual(composition(old), composition(apart))


if __name__ == "__main__":
    unittest.main()
