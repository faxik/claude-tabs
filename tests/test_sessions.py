import json
import unittest
from unittest import mock

from claude_tabs.common import FileLock, Paths
from claude_tabs.procfs import ProcFS, live_sessions
from claude_tabs.sessions import (KEEP_CLOSED, ClaimError, Place, Record, Sessions, claim_session,
                                  read_records, refresh_records, save_record)
from claude_tabs.snapshot import build_snapshot, composition
from tests.fakes import FakeSystem
from tests.test_mapping import tab


class Base(unittest.TestCase):
    """Окно Konsole (процесс 50) с вкладкой-оболочкой 100; сессии — по надобности."""

    def setUp(self):
        self.fs = FakeSystem()
        self.proc = ProcFS(self.fs.proc)
        self.paths = Paths(self.fs.root / "claude", self.fs.root / "state", self.fs.root / "config")
        self.fs.process(50, 1, ["/usr/bin/konsole"])
        self.fs.process(100, 50, ["/usr/bin/zsh"], cwd="/w", start=11)

    def tearDown(self):
        self.fs.close()

    def look(self):
        return Sessions(self.paths, self.proc)

    def record(self, sid="S", shell=100, start="11", boot="boot-now", seen=1000.0, taken_at=1000.0,
               title_override=None, **kw):
        place = Place(boot, shell, start) if shell else None
        rec = Record(session_id=sid, cwd="/w", flags=["--model", "opus"], name="Почта",
                     title="photoalbum" if title_override is None else title_override,
                     seen=seen, taken_at=taken_at, place=place, **kw)
        save_record(self.paths, rec)
        return rec

    def snap(self, tabs=None):
        live = live_sessions(self.fs.sessions, self.proc)
        windows = [{"service": "k", "window": "/Windows/1", "current": "1", "tabs": tabs or [tab("1", 100)]}]
        return build_snapshot(windows, live, self.proc, self.proc.ppid_map(), "boot-now", 1.0,
                              guests=self.look().guests())


class ClaimTest(Base):
    def test_lock_failure_is_a_refusal_not_a_success(self):
        with mock.patch.object(FileLock, "acquire", lambda self, *a, **k: False):
            with self.assertRaises(ClaimError):
                claim_session(self.paths, "S", self.proc, my_pid=100)
        self.assertFalse((self.paths.state_dir / "session-locks" / "S.json").exists())

    def test_mark_of_another_boot_does_not_hold(self):
        self.assertIsNone(claim_session(self.paths, "S", self.proc, my_pid=100))
        marker = self.paths.state_dir / "session-locks" / "S.json"
        data = json.loads(marker.read_text())
        self.assertEqual(data["boot_id"], "boot-now")
        self.assertEqual(claim_session(self.paths, "S", self.proc, my_pid=50), 100)   # контроль: держит
        marker.write_text(json.dumps({**data, "boot_id": "boot-old"}))
        self.assertIsNone(claim_session(self.paths, "S", self.proc, my_pid=50))


class StateTest(Base):
    def test_moving_while_mark_holder_alive_then_closed(self):
        self.record()
        self.fs.process(200, 100, ["claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.assertEqual(self.look().moving(), {"S": 200})          # в реестре нет, процесс жив
        self.assertIn("S", self.look().open_ids())
        self.assertEqual(self.look().closed(), [])
        self.fs.session(200, "S", start=5)                           # появилась в реестре — работает
        self.assertEqual(self.look().moving(), {})
        self.assertIn("S", self.look().open_ids())
        self.fs.kill(200)
        self.assertEqual(self.look().moving(), {})
        self.assertNotIn("S", self.look().open_ids())
        self.assertEqual([r.session_id for r in self.look().closed()], ["S"])

    def test_new_id_under_same_process_is_not_moving(self):
        """/clear: тот же процесс, другой идентификатор — старый не «в пути», а запись — нового."""
        self.record()
        self.fs.process(200, 1, ["claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.fs.session(200, "NEW", start=5)
        look = self.look()
        self.assertEqual(look.moving(), {})
        self.assertNotIn("S", look.open_ids())
        self.assertEqual(look.record_of(look.live[0]).session_id, "S")

    def test_nested_claude_does_not_steal_the_record(self):
        self.record()
        self.fs.process(200, 1, ["claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.fs.session(200, "NEW", start=5)
        self.fs.process(201, 200, ["zsh"])
        self.fs.process(202, 201, ["claude"], start=6)
        self.fs.session(202, "inner", start=6)
        look = self.look()
        got = {s.session_id: bool(look.record_of(s)) for s in look.live}
        self.assertEqual(got, {"NEW": True, "inner": False})

    def test_wrapper_over_new_id_is_the_same_session(self):
        self.record()
        self.fs.process(200, 1, ["claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.fs.process(201, 200, ["/x/claude/versions/2.1.346"], start=6)
        self.fs.session(201, "NEW", start=6)
        look = self.look()
        self.assertEqual((look.moving(), look.record_of(look.live[0]).session_id), ({}, "S"))

    def test_nested_claude_under_a_closing_session_is_another_session(self):
        """Запущенный командой сессии claude -p не наследует её запись, пока она закрывается."""
        self.record()
        self.fs.process(200, 1, ["claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.fs.process(201, 200, ["/usr/bin/zsh", "-c", "claude -p"])
        self.fs.process(202, 201, ["claude", "-p", "x"], start=6)
        self.fs.session(202, "INNER", start=6)
        look = self.look()
        self.assertEqual(look.moving(), {"S": 200})
        self.assertIsNone(look.record_of(look.live[0]))
        refresh_records(self.paths, self.proc, set(), now=2000.0)
        self.assertEqual(list(read_records(self.paths)), ["S"])

    def test_copy_started_by_hand_is_moving_until_registered(self):
        self.fs.process(300, 1, ["claude", "--resume", "S", "--model", "opus"], start=5)
        self.fs.process(301, 1, ["claude", "--resume=T"], start=5)
        self.fs.process(302, 1, ["claude"], start=5)                                # без сессии: не знаем, какая
        self.fs.process(303, 1, ["python3", "x.py", "--resume", "U"], start=5)     # не Claude
        self.assertEqual(self.look().moving(), {"S": 300, "T": 301})
        self.assertIn("S", self.look().open_ids())
        self.fs.session(300, "S", start=5)
        self.assertEqual(self.look().moving(), {"T": 301})

    def test_values_and_prompt_text_do_not_name_a_session(self):
        self.fs.process(300, 1, ["claude", "--system-prompt", "--resume=T", "--resume", "S"], start=5)
        self.fs.process(301, 1, ["claude", "--", "--resume=U"], start=5)
        self.fs.process(302, 1, ["claude", "--resume", "V", "--fork-session"], start=5)   # новая сессия, не V
        self.fs.process(303, 1, ["claude", "--resume", "W", "--append-system-prompt", "--resume=Z"], start=5)
        self.assertEqual(self.look().moving(), {"S": 300, "W": 303})

    def test_copy_opened_by_name_is_moving(self):
        self.record(sid="S")                                                       # название «Почта»
        self.fs.process(300, 1, ["claude", "--resume", "Почта"], start=5)
        self.assertEqual(self.look().moving().get("S"), 300)

    def test_script_launcher_holds_the_first_claude_below_it(self):
        """Запуск через свой скрипт: bash → timeout → claude; после /clear запись идёт за ним."""
        self.record()
        self.fs.process(200, 1, ["/bin/bash", "/home/u/bin/my-claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.fs.process(201, 200, ["timeout", "8h", "claude"], start=6)
        self.fs.process(202, 201, ["claude"], start=7)
        self.fs.session(202, "NEW", start=7)
        look = self.look()
        self.assertEqual((look.moving(), look.record_of(look.live[0]).session_id), ({}, "S"))

    def test_script_launcher_does_not_hold_a_nested_claude(self):
        self.record()
        self.fs.process(200, 1, ["/bin/bash", "/home/u/bin/my-claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.fs.process(201, 200, ["claude"], start=6)                              # сама сессия, закрывается
        self.fs.process(202, 201, ["/usr/bin/zsh", "-c", "claude -p"], start=7)
        self.fs.process(203, 202, ["claude", "-p", "x"], start=8)
        self.fs.session(203, "INNER", start=8)
        look = self.look()
        self.assertEqual(look.moving(), {"S": 200})
        self.assertIsNone(look.record_of(look.live[0]))

    def test_argv_of_a_running_session_after_clear_is_not_moving(self):
        self.fs.process(300, 1, ["claude", "--resume", "S"], start=5)
        self.fs.session(300, "NEW", start=5)
        self.assertEqual(self.look().moving(), {})
        self.fs.process(200, 1, ["claude", "--resume", "W"], start=5)              # обёртка над работающей
        self.fs.process(201, 200, ["/x/claude/versions/2"], start=6)
        self.fs.session(201, "W2", start=6)
        self.assertEqual(self.look().moving(), {})

    def test_mark_of_the_same_copy_can_be_replaced(self):
        self.fs.process(200, 100, ["claude"], start=5)
        self.fs.process(201, 200, ["claude"], start=6)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.assertEqual(claim_session(self.paths, "S", self.proc, my_pid=201), 200)
        self.assertIsNone(claim_session(self.paths, "S", self.proc, my_pid=201, replace={200, 201}))
        self.assertEqual(self.look()._holders, {"S": 201})

    def test_claude_started_directly_by_claude_is_not_the_held_one(self):
        """Ближайший Claude под держателем — его сессия, а не тот, что запущен им самим."""
        self.record()
        self.fs.process(200, 1, ["claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=200)
        self.fs.session(200, "NEW", start=5)
        self.fs.process(201, 200, ["claude", "-p", "x"], start=6)
        self.fs.session(201, "deep", start=6)
        look = self.look()
        self.assertEqual({s.session_id: bool(look.record_of(s)) for s in look.live}, {"NEW": True, "deep": False})

    def test_place_is_found_through_proc_without_dbus(self):
        self.fs.process(200, 100, ["claude"], start=5)
        self.fs.session(200, "S", start=5)
        look = self.look()
        self.assertEqual(look.place_of(look.live[0]), Place("boot-now", 100, "11"))

    def test_place_of_outside_session_comes_from_its_record(self):
        self.record()
        self.fs.process(300, 1, ["tmux"])
        self.fs.process(301, 300, ["claude"], start=5)
        self.fs.session(301, "S", start=5)
        self.fs.process(302, 300, ["claude"], start=5)
        self.fs.session(302, "tmux-born", start=5)
        look = self.look()
        got = {s.session_id: look.place_of(s) for s in look.live}
        self.assertEqual(got, {"S": Place("boot-now", 100, "11"), "tmux-born": None})


class OverlayTest(Base):
    """Место забранной сессии в снимке."""

    def taken(self, sid="S", pid=301, **kw):
        self.fs.process(pid, 1, ["claude", "--resume", sid, "--model", "opus"], start=5)
        self.fs.session(pid, sid, start=5, cwd="/w", name="Почта", **kw)

    def test_taken_session_stays_in_its_tab_and_composition_is_unchanged(self):
        self.fs.process(200, 100, ["claude", "--model", "opus"], start=5)
        self.fs.session(200, "S", start=5, cwd="/w")
        before = composition(self.snap([tab("1", 100, fg_pid=200)]))
        self.fs.kill(200)
        self.record()
        self.taken()
        s = self.snap()
        self.assertEqual(composition(s), before)
        pane = s["windows"][0]["tabs"][0]
        self.assertTrue(pane["away"])
        self.assertEqual((pane["flags"], pane["title"]), (["--model", "opus"], "photoalbum"))
        self.assertEqual(s["outside"], [])

    def test_without_record_or_with_stale_place_it_is_outside(self):
        self.taken()
        for make in (lambda: None, lambda: self.record(boot="boot-old"), lambda: self.record(start="12"),
                     lambda: self.record(shell=777)):
            make()
            s = self.snap()
            self.assertEqual([t["kind"] for t in s["windows"][0]["tabs"]], ["shell"])
            self.assertEqual([o["session_id"] for o in s["outside"]], ["S"])

    def test_background_session_is_not_seated(self):
        """Фоновые сессии открывает claude attach, вкладке они не принадлежат."""
        self.record()
        self.taken()
        self.assertEqual(len(self.look().guests()), 1)                            # контроль
        self.fs.kill(301)
        self.taken(kind="bg")
        self.assertEqual(self.look().guests(), [])

    def test_taken_session_keeps_flags_of_its_wrapper(self):
        self.record()
        self.fs.process(300, 1, ["claude", "--resume", "S", "--permission-mode", "plan"], start=5)
        self.fs.process(301, 300, ["/x/claude/versions/2.1.346"], start=6)
        self.fs.session(301, "S", start=6, cwd="/w")
        self.assertEqual(self.snap()["windows"][0]["tabs"][0]["flags"], ["--permission-mode", "plan"])

    def test_taken_session_title_is_its_own_not_the_shell_title(self):
        self.record(title_override="")
        self.taken()
        pane = self.snap([tab("1", 100, title="photoalbum : zsh")])["windows"][0]["tabs"][0]
        self.assertEqual(pane["title"], "")

    def test_moving_session_is_written_from_the_record(self):
        self.record()
        self.fs.process(400, 1, ["python3", "claude-tabs", "take"], start=9)
        claim_session(self.paths, "S", self.proc, my_pid=400)
        pane = self.snap()["windows"][0]["tabs"][0]
        self.assertEqual((pane["kind"], pane["session_id"], pane["flags"], pane["status"], pane["cwd"]),
                         ("claude", "S", ["--model", "opus"], "moving", "/w"))

    def test_order_foreground_then_taken_then_suspended(self):
        self.record()
        self.record(sid="S2", taken_at=2000.0)
        self.taken()
        self.taken("S2", 302)
        self.fs.process(201, 100, ["claude"], start=5, state="T")
        self.fs.session(201, "suspended", start=5)
        ids = lambda s: [t["session_id"] for t in s["windows"][0]["tabs"]]
        self.assertEqual(ids(self.snap()), ["S2", "S", "suspended"])
        self.fs.process(202, 100, ["claude"], start=5)
        self.fs.session(202, "front", start=5)
        s = self.snap([tab("1", 100, fg_pid=202)])
        self.assertEqual(ids(s), ["front", "S2", "S", "suspended"])
        self.assertEqual([t["extra"] for t in s["windows"][0]["tabs"]], [False, True, True, True])

    def test_returned_session_is_native_again(self):
        self.record()
        self.fs.process(110, 50, ["zsh"], start=12)
        self.fs.process(210, 110, ["claude"], start=5)
        self.fs.session(210, "S", start=5)
        s = self.snap([tab("1", 100), tab("2", 110, fg_pid=210)])
        self.assertEqual([(t["kind"], t.get("away", False)) for t in s["windows"][0]["tabs"]],
                         [("shell", False), ("claude", False)])


class RefreshTest(Base):
    def refresh(self, native=(), now=2000.0):
        refresh_records(self.paths, self.proc, set(native), now=now)
        return read_records(self.paths)

    def test_working_outside_is_seen_and_native_is_dropped(self):
        self.record()
        self.fs.process(301, 1, ["claude"], start=5)
        self.fs.session(301, "S", start=5, cwd="/w2", name="Новое имя")
        rec = self.refresh()["S"]
        self.assertEqual((rec.seen, rec.name, rec.cwd), (2000.0, "Новое имя", "/w2"))
        self.assertEqual(self.refresh(native=["S"]), {})

    def test_new_id_takes_over_record_and_mark(self):
        self.record()
        self.fs.process(301, 1, ["claude"], start=5)
        claim_session(self.paths, "S", self.proc, my_pid=301)
        self.fs.session(301, "NEW", start=5)
        recs = self.refresh()
        self.assertEqual(list(recs), ["NEW"])
        self.assertEqual(recs["NEW"].place, Place("boot-now", 100, "11"))
        (self.fs.sessions / "301.json").unlink()                 # закрывается: держит отметка нового имени
        self.assertEqual(self.look().moving().get("NEW"), 301)

    def test_flags_follow_the_running_copy(self):
        self.record()
        self.fs.process(301, 1, ["claude", "--resume", "S", "--model", "sonnet"], start=5)
        self.fs.session(301, "S", start=5)
        self.assertEqual(self.refresh()["S"].flags, ["--model", "sonnet"])

    def test_stale_marks_are_pruned(self):
        marks = self.paths.state_dir / "session-locks"
        claim_session(self.paths, "old", self.proc, my_pid=100)
        claim_session(self.paths, "fresh", self.proc, my_pid=100)
        claim_session(self.paths, "alive", self.proc, my_pid=100)
        for sid, at in (("old", 0.0), ("fresh", 2000.0 - 60)):
            data = json.loads((marks / f"{sid}.json").read_text())
            (marks / f"{sid}.json").write_text(json.dumps({**data, "pid": 999, "at": at}))
        self.refresh(now=2000.0 + KEEP_CLOSED - 120)
        self.assertEqual(sorted(p.stem for p in marks.glob("*.json")), ["alive", "fresh"])

    def test_damaged_file_is_set_aside_not_overwritten(self):
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
        broken = '{"sessions": {"S": {"cwd": "/w"}, "T": []}}'
        self.paths.taken_file.write_text(broken)
        save_record(self.paths, Record(session_id="N", cwd="/n"))
        aside = list(self.paths.state_dir.glob("taken.json.damaged-*"))
        self.assertEqual([p.read_text() for p in aside], [broken])
        self.assertEqual(sorted(read_records(self.paths)), ["N", "S"])

    def test_unreadable_file_is_not_overwritten(self):
        self.record()
        self.paths.taken_file.chmod(0)
        try:
            with self.assertRaises(OSError):
                save_record(self.paths, Record(session_id="N", cwd="/n"))
        finally:
            self.paths.taken_file.chmod(0o600)
        self.assertEqual(list(read_records(self.paths)), ["S"])

    def test_closed_record_is_kept_for_a_week(self):
        self.record(seen=1000.0, boot="boot-old")
        self.assertEqual(list(self.refresh(now=1000.0 + KEEP_CLOSED - 1)), ["S"])
        self.assertEqual(self.refresh(now=1000.0 + KEEP_CLOSED + 1), {})

    def test_damaged_file_is_not_fatal(self):
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
        self.paths.taken_file.write_text('{"sessions": {"S": {"cwd": 1}, "T": []}')
        self.assertEqual(read_records(self.paths), {})
        self.paths.taken_file.write_text('{"sessions": {"S": {"cwd": "/w"}, "T": []}}')
        self.assertEqual(list(read_records(self.paths)), ["S"])


if __name__ == "__main__":
    unittest.main()
