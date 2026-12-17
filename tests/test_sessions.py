import json
import os
import unittest
from unittest import mock

from claude_tabs import sessions, take
from claude_tabs.common import FileLock, Paths
from claude_tabs.procfs import ProcFS
from claude_tabs.sessions import (KEEP_CLOSED, ClaimError, Place, Record, Sessions, SessionState, claim, mark,
                                  read_records, refresh_records, running_ids, save_record)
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
        windows = [{"service": "k", "window": "/Windows/1", "current": "1", "tabs": tabs or [tab("1", 100)]}]
        look = self.look()
        return build_snapshot(windows, look, self.proc.ppid_map(), 1.0, guests=look.guests())


class ClaimTest(Base):
    def test_lock_failure_is_a_refusal_not_a_success(self):
        with mock.patch.object(FileLock, "acquire", lambda self, *a, **k: False):
            with self.assertRaises(ClaimError):
                mark(self.paths, "S", self.proc, pid=100)
        self.assertFalse((self.paths.state_dir / "session-locks" / "S.json").exists())

    def test_mark_of_another_boot_does_not_hold(self):
        self.assertIsNone(mark(self.paths, "S", self.proc, pid=100))
        marker = self.paths.state_dir / "session-locks" / "S.json"
        data = json.loads(marker.read_text())
        self.assertEqual(data["boot_id"], "boot-now")
        self.assertEqual(mark(self.paths, "S", self.proc, pid=50), 100)   # контроль: держит
        marker.write_text(json.dumps({**data, "boot_id": "boot-old"}))
        self.assertIsNone(mark(self.paths, "S", self.proc, pid=50))


class OpenHereTest(Base):
    """«Можно ли открыть эту сессию здесь»: claim отвечает тому, кто спрашивает, open_ids — плану."""

    def setUp(self):
        super().setUp()
        self.me = os.getpid()
        self.fs.process(self.me, 100, ["python3", "claude-tabs", "run-tab"], start=900)

    def registered(self):
        self.fs.process(200, 100, ["claude"], start=5)
        self.fs.session(200, "S", start=5)

    def registered_with_its_own_mark(self):
        self.registered()
        mark(self.paths, "S", self.proc, pid=200)

    def twice(self):
        self.registered()
        self.fs.process(300, 1, ["claude", "-r", "S"], start=6)

    def launching(self):
        self.fs.process(200, 100, ["claude"], start=5)
        mark(self.paths, "S", self.proc, pid=200)

    def by_hand(self):
        self.fs.process(300, 1, ["claude", "--resume", "S"], start=5)

    def closing_over_its_child(self):
        """Ушла из реестра, но ещё пишет журнал; под ней работает Claude, запущенный ею без оболочки."""
        self.launching()
        self.fs.process(201, 200, ["claude", "-p", "x"], start=6)
        self.fs.session(201, "child", start=6)

    def by_hand_closing_over_its_child(self):
        """То же без отметки: сессию открыли командой, а не этой программой."""
        self.fs.process(300, 1, ["claude", "--resume", "S"], start=5)
        self.fs.process(301, 300, ["claude", "-p", "x"], start=6)
        self.fs.session(301, "child", start=6)

    def wrapper_over_itself(self):
        self.fs.process(300, 1, ["claude", "--resume", "S"], start=5)
        self.fs.process(301, 300, ["/x/claude/versions/2"], start=6)
        self.fs.session(301, "S", start=6)

    def registered_twice(self):
        self.registered()
        self.fs.process(301, 1, ["claude"], start=6)
        self.fs.session(301, "S", start=6)

    def script_with_another_claude(self):
        """Скрипт держит S и ещё не дошёл до её запуска, а пока запустил другой Claude."""
        self.fs.process(200, 1, ["/bin/bash", "/home/u/bin/my-claude"], start=5)
        mark(self.paths, "S", self.proc, pid=200)
        self.fs.process(201, 200, ["claude", "-p", "x"], start=6)
        self.fs.session(201, "helper", start=6)

    def cleared(self):
        self.launching()
        self.fs.session(200, "NEW", start=5)

    def nobody(self):
        pass

    def dead_mark(self):
        self.launching()
        self.fs.kill(200)

    def closed_with_a_record(self):
        self.record()

    def test_plan_and_gate_give_the_same_right_answer(self):
        busy = {self.registered: ("running", 200), self.registered_with_its_own_mark: ("running", 200),
                self.twice: ("double", 200), self.registered_twice: ("double", 200),
                self.wrapper_over_itself: ("running", 301), self.by_hand_closing_over_its_child: ("moving", 300),
                self.launching: ("moving", 200), self.by_hand: ("moving", 300),
                self.closing_over_its_child: ("moving", 200), self.script_with_another_claude: ("moving", 200),
                self.cleared: ("moving", 200)}
        free = (self.nobody, self.dead_mark, self.closed_with_a_record)
        for arrange in (*busy, *free):
            with self.subTest(arrange.__name__):
                self.tearDown()
                self.setUp()
                arrange()
                planned = "S" in self.look().open_ids()
                seen = self.look().state("S")                      # ответ постороннему: список take
                self.assertEqual((seen.kind, seen.pid), busy.get(arrange, ("closed", None)))
                got = claim(self.paths, self.proc, "S")
                self.assertEqual(planned, arrange in busy)
                self.assertEqual((got.kind, got.pid), busy.get(arrange, ("mine", self.me)))

    def test_own_mark_does_not_stop_own_start_but_stops_others(self):
        for _ in range(2):                                        # повторный вызов — перепроверка
            self.assertEqual(claim(self.paths, self.proc, "S").kind, "mine")
        self.assertIn("S", self.look().open_ids())
        self.assertEqual(self.look().state("S", me=100), SessionState("moving", pid=self.me))

    def test_own_mark_does_not_hide_a_copy_started_by_hand(self):
        self.assertEqual(claim(self.paths, self.proc, "S").kind, "mine")
        self.by_hand()
        self.assertEqual(claim(self.paths, self.proc, "S"), SessionState("moving", pid=300))
        self.fs.session(300, "S", start=5)
        self.assertEqual(claim(self.paths, self.proc, "S").kind, "running")

    def test_copy_started_by_the_name_from_the_plan(self):
        """Обычную сессию, которую никуда не забирали, программа по названию не знает — знает план."""
        self.fs.process(300, 1, ["claude", "--resume", "Почта"], start=5)
        self.assertEqual(claim(self.paths, self.proc, "S", name="Почта"), SessionState("moving", pid=300))
        self.assertEqual(claim(self.paths, self.proc, "S", name="Другая").kind, "mine")

    def test_child_with_the_same_name_does_not_prove_which_session_it_is(self):
        """Под закрывающейся «Почтой» работает другая «Почта»: первая ещё пишет журнал."""
        self.fs.process(300, 1, ["claude", "--resume", "Почта"], start=5)
        self.fs.process(301, 300, ["claude", "-p", "x"], start=6)
        self.fs.session(301, "T", start=6, name="Почта")
        self.assertEqual(claim(self.paths, self.proc, "S", name="Почта"), SessionState("moving", pid=300))
        self.assertEqual(claim(self.paths, self.proc, "T", name="Почта").kind, "running")

    def test_pause_for_a_torn_entry_is_followed_by_a_complete_reading(self):
        """Пока ждали, чтобы чужая запись дописалась, нашу сессию открыли командой."""
        self.fs.process(400, 1, ["claude"], start=5)
        self.fs.session(400, "other", start=5)
        entry = self.fs.sessions / "400.json"
        good = entry.read_text()
        entry.write_text(good[:20])

        def meanwhile(_):
            if not (self.fs.proc / "300").exists():
                self.by_hand()
            entry.write_text(good)
        with mock.patch.object(sessions.time, "sleep", meanwhile):
            self.assertEqual(claim(self.paths, self.proc, "S"), SessionState("moving", pid=300))

    def test_leftover_of_another_process_is_not_an_unreadable_entry(self):
        self.fs.process(400, 1, ["claude"], start=9)
        (self.fs.sessions / "400.json").write_text('{"pid": 400, "procStart": "5"}')   # номер достался новому Claude
        (self.fs.sessions / "²").with_suffix(".json").write_text("{")
        self.assertEqual(claim(self.paths, self.proc, "S").kind, "mine")
        with mock.patch.object(ProcFS, "pid_namespace", lambda self: "pid:[1]"):           # запись из контейнера
            (self.fs.sessions / "400.json").write_text('{"pid": 400, "pidDomain": "linux:m:pid:[2]"}')
            self.assertEqual(claim(self.paths, self.proc, "S").kind, "mine")
        (self.fs.sessions / "400.json").write_text('{"pid": 400, "procStart": "9"}')   # контроль: его собственная
        with self.assertRaises(ClaimError):
            claim(self.paths, self.proc, "T")

    def test_holder_that_cannot_be_examined_is_not_dead(self):
        self.fs.process(300, 1, ["python3", "claude-tabs", "take"], start=5)
        mark(self.paths, "S", self.proc, pid=300)
        with mock.patch.object(ProcFS, "boot_id", lambda self: "unknown"):
            self.assertEqual(claim(self.paths, self.proc, "S").kind, "moving")
        (self.fs.proc / "300" / "stat").chmod(0)
        with self.assertRaises(ClaimError):
            claim(self.paths, self.proc, "S")
        real = os.stat

        def blind(path, *a, **kw):
            if str(path) == str(self.fs.proc / "300"):
                raise PermissionError("нельзя")
            return real(path, *a, **kw)
        with mock.patch.object(sessions.os, "stat", blind), self.assertRaises(ClaimError):
            mark(self.paths, "S", self.proc)

    def test_holder_gone_between_the_mark_and_the_reading_is_still_a_refusal(self):
        self.launching()
        real = Sessions

        def late(*a):
            self.fs.kill(200)
            return real(*a)
        with mock.patch.object(sessions, "Sessions", late):
            self.assertEqual(claim(self.paths, self.proc, "S"), SessionState("moving", pid=200))

    def test_copy_registered_while_we_were_reading_is_seen(self):
        """claude -c не называет сессию в командной строке: её видно только в реестре."""
        fs = self.fs
        fs.process(300, 1, ["claude", "-c"], start=5)

        class Slow(ProcFS):
            def cmdline(self, pid):
                if pid == 300 and not (fs.sessions / "300.json").exists():
                    fs.session(300, "S", start=5)
                return super().cmdline(pid)
        self.assertEqual(claim(self.paths, Slow(fs.proc), "S").kind, "running")

    def test_unreadable_registry_is_an_error_not_a_permission(self):
        entry = self.fs.sessions / "200.json"
        self.registered()
        good = entry.read_text()
        for broken in ("", good[:20], "{}"):
            with self.subTest(broken):
                entry.write_text(broken)
                with self.assertRaises(ClaimError):
                    claim(self.paths, self.proc, "S")
        with mock.patch.object(sessions.time, "sleep", lambda s: entry.write_text(good)):    # дописали
            self.assertEqual(claim(self.paths, self.proc, "S").kind, "running")
        self.fs.kill(200)
        entry.write_text(good[:20])
        self.fs.process(200, 1, ["/usr/bin/vim"], start=9)          # номер уже не у Claude: остаток аварии
        self.assertEqual(claim(self.paths, self.proc, "S").kind, "mine")
        self.fs.sessions.chmod(0)
        try:
            with self.assertRaises(ClaimError):
                claim(self.paths, self.proc, "S")
        finally:
            self.fs.sessions.chmod(0o700)

    def test_unreadable_or_unwritable_mark_is_an_error(self):
        self.fs.process(300, 1, ["python3", "claude-tabs", "take"], start=5)
        mark(self.paths, "S", self.proc, pid=300)                   # держит живой
        folder = self.paths.state_dir / "session-locks"
        (folder / "S.json").chmod(0)
        with self.assertRaises(ClaimError):
            claim(self.paths, self.proc, "S")
        (folder / "S.json").chmod(0o600)
        with mock.patch.object(sessions, "atomic_write_json", side_effect=OSError("диск полон")), \
                self.assertRaises(ClaimError):
            claim(self.paths, self.proc, "T")
        (folder / "S.json").write_text("{")                         # остался от сбоя питания
        self.assertEqual(claim(self.paths, self.proc, "S").kind, "mine")

    def test_unknown_caller_is_an_error(self):
        self.fs.kill(self.me)
        with self.assertRaises(ClaimError):
            claim(self.paths, self.proc, "S")

    def test_registered_is_a_narrower_question(self):
        self.launching()
        self.fs.process(300, 1, ["claude", "--resume", "T"], start=5)
        self.assertEqual(running_ids(self.paths, self.proc), set())
        self.assertEqual(self.look().open_ids(), {"S", "T"})
        self.fs.session(200, "S", start=5)
        self.assertEqual(running_ids(self.paths, self.proc), {"S"})
        self.fs.process(301, 1, ["claude", "--resume", "S"], start=5)     # запускают вторую — первая всё равно работает
        self.assertEqual(running_ids(self.paths, self.proc), {"S"})


class FlagsTest(Base):
    """Ключи запуска — из верхнего процесса непрерывной цепочки Claude, для всех одинаково."""

    def everywhere(self, sid="S"):
        """Ключи одной сессии: в списке take, в снимке и в записи переноса."""
        s = self.look()
        session = next(x for x in s.live if x.session_id == sid)
        shown = [t["flags"] for t in self.snap()["windows"][0]["tabs"] if t.get("session_id") == sid]
        refresh_records(self.paths, self.proc, set(), now=2000.0)
        row = next(r for r in take.survey(self.paths, self.proc, None, my_pid=1).rows if r.session_id == sid)
        return [row.flags, *shown, read_records(self.paths)[sid].flags]

    def test_wrapper_of_the_same_copy(self):
        self.record()
        self.fs.process(200, 100, ["claude", "--model", "sonnet"], start=5)
        self.fs.process(201, 200, ["/x/claude/versions/2.1.346"], start=6)
        self.fs.session(201, "S", start=6)
        self.assertEqual(self.everywhere(), [["--model", "sonnet"]] * 3)

    def test_wrapper_that_is_the_tab_itself(self):
        self.record()
        self.fs.process(120, 50, ["claude", "--model", "sonnet"], start=5)
        self.fs.process(121, 120, ["/x/claude/versions/2.1.346"], start=6)
        self.fs.session(121, "S", start=6)
        pane = self.snap([tab("1", 120)])["windows"][0]["tabs"][0]
        self.assertEqual((pane["session_id"], pane["flags"]), ("S", ["--model", "sonnet"]))

    def test_claude_started_by_a_command_of_a_closing_session_gets_nothing_from_it(self):
        self.record()
        self.fs.process(200, 100, ["claude", "--dangerously-skip-permissions"], start=5)   # закрывается
        self.fs.process(201, 200, ["/usr/bin/zsh", "-c", "claude"], start=6)
        self.fs.process(202, 201, ["claude", "--verbose"], start=7)
        self.fs.session(202, "S", start=7)
        self.assertEqual(self.everywhere(), [["--verbose"]] * 3)

    def test_process_gone_after_the_reading_does_not_erase_flags(self):
        self.record()
        self.fs.process(301, 1, ["claude", "--model", "sonnet"], start=5)
        self.fs.session(301, "S", start=5)
        look = self.look()
        self.fs.kill(301)
        self.assertEqual(look.flags(look.live[0])[0], ["--model", "sonnet"])
        refresh_records(self.paths, self.proc, set(), now=2000.0, look=look)
        self.assertEqual(read_records(self.paths)["S"].flags, ["--model", "sonnet"])

    def test_unreadable_wrapper_means_unknown_flags_not_none(self):
        self.record()
        self.fs.process(300, 1, ["claude", "--model", "sonnet"], start=5)
        self.fs.process(301, 300, ["/x/claude/versions/2"], start=6)
        self.fs.session(301, "S", start=6)

        class Dying(ProcFS):
            def cmdline(self, pid):
                return [] if pid == 300 else super().cmdline(pid)
        look = Sessions(self.paths, Dying(self.fs.proc))
        self.assertIsNone(look.flags(look.live[0]))
        refresh_records(self.paths, self.proc, set(), now=2000.0, look=look)
        self.assertEqual(read_records(self.paths)["S"].flags, ["--model", "opus"])

    def test_unreadable_command_line_keeps_the_recorded_flags(self):
        self.record()
        self.fs.process(301, 1, ["claude"], start=5)
        self.fs.session(301, "S", start=5)
        left = [1]

        class Dying(ProcFS):                                       # завершился между чтением реестра и /proc
            def cmdline(self, pid):
                return super().cmdline(pid) if pid != 301 or left and left.pop() else []
        look = Sessions(self.paths, Dying(self.fs.proc))
        self.assertIsNone(look.flags(look.live[0]))
        refresh_records(self.paths, self.proc, set(), now=2000.0, look=look)
        self.assertEqual(read_records(self.paths)["S"].flags, ["--model", "opus"])


class StateTest(Base):
    def test_moving_while_mark_holder_alive_then_closed(self):
        self.record()
        self.fs.process(200, 100, ["claude"], start=5)
        mark(self.paths, "S", self.proc, pid=200)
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
        mark(self.paths, "S", self.proc, pid=200)
        self.fs.session(200, "NEW", start=5)
        look = self.look()
        self.assertEqual(look.moving(), {})
        self.assertEqual(look.record_of(look.live[0]).session_id, "S")

    def test_nested_claude_does_not_steal_the_record(self):
        self.record()
        self.fs.process(200, 1, ["claude"], start=5)
        mark(self.paths, "S", self.proc, pid=200)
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
        mark(self.paths, "S", self.proc, pid=200)
        self.fs.process(201, 200, ["/x/claude/versions/2.1.346"], start=6)
        self.fs.session(201, "NEW", start=6)
        look = self.look()
        self.assertEqual((look.moving(), look.record_of(look.live[0]).session_id), ({}, "S"))

    def test_nested_claude_under_a_closing_session_is_another_session(self):
        """Запущенный командой сессии claude -p не наследует её запись, пока она закрывается."""
        self.record()
        self.fs.process(200, 1, ["claude"], start=5)
        mark(self.paths, "S", self.proc, pid=200)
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

    def test_short_option_names_a_session_too(self):
        self.fs.process(300, 1, ["claude", "-rS"], start=5)
        self.fs.process(301, 1, ["claude", "-pr", "T", "привет"], start=5)
        self.fs.process(302, 1, ["claude", "-p", "-rU"], start=5)
        self.assertEqual(self.look().moving(), {"S": 300, "T": 301, "U": 302})

    def test_copy_opened_by_name_is_moving(self):
        self.record(sid="S")                                                       # название «Почта»
        self.fs.process(300, 1, ["claude", "--resume", "Почта"], start=5)
        self.assertEqual(self.look().moving().get("S"), 300)

    def test_script_launcher_holds_the_first_claude_below_it(self):
        """Запуск через свой скрипт: bash → timeout → claude; после /clear запись идёт за ним."""
        self.record()
        self.fs.process(200, 1, ["/bin/bash", "/home/u/bin/my-claude"], start=5)
        mark(self.paths, "S", self.proc, pid=200)
        self.fs.process(201, 200, ["timeout", "8h", "claude"], start=6)
        self.fs.process(202, 201, ["claude"], start=7)
        self.fs.session(202, "NEW", start=7)
        look = self.look()
        self.assertEqual((look.moving(), look.record_of(look.live[0]).session_id), ({}, "S"))

    def test_script_launcher_does_not_hold_a_nested_claude(self):
        self.record()
        self.fs.process(200, 1, ["/bin/bash", "/home/u/bin/my-claude"], start=5)
        mark(self.paths, "S", self.proc, pid=200)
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
        mark(self.paths, "S", self.proc, pid=200)
        self.assertEqual(mark(self.paths, "S", self.proc, pid=201), 200)
        self.assertIsNone(mark(self.paths, "S", self.proc, pid=201, replace={200, 201}))
        self.assertEqual(self.look().state("S"), SessionState("moving", pid=201))

    def test_claude_started_directly_by_claude_is_not_the_held_one(self):
        """Ближайший Claude под держателем — его сессия, а не тот, что запущен им самим."""
        self.record()
        self.fs.process(200, 1, ["claude"], start=5)
        mark(self.paths, "S", self.proc, pid=200)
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
        mark(self.paths, "S", self.proc, pid=400)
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
        mark(self.paths, "S", self.proc, pid=301)
        self.fs.session(301, "NEW", start=5)
        recs = self.refresh()
        self.assertEqual(list(recs), ["NEW"])
        self.assertEqual(recs["NEW"].place, Place("boot-now", 100, "11"))
        (self.fs.sessions / "301.json").unlink()                 # закрывается: держит отметка нового имени
        self.assertEqual(self.look().moving().get("NEW"), 301)

    def test_exact_record_wins_over_the_inherited_one(self):
        """Записи есть и у прежнего, и у нового идентификатора: процессу принадлежит точная."""
        for order in (("S", "NEW"), ("NEW", "S")):
            with self.subTest(order):
                self.paths.taken_file.unlink(missing_ok=True)
                for sid in order:
                    self.record(sid, title_override=sid)
                if not (self.fs.proc / "301").exists():
                    self.fs.process(301, 1, ["claude"], start=5)
                    self.fs.session(301, "NEW", start=5)
                    mark(self.paths, "S", self.proc, pid=301)
                self.assertEqual(self.look().record_of(self.look().live[0]).title, "NEW")
                self.assertEqual({sid: r.title for sid, r in self.refresh().items()}, {"S": "S", "NEW": "NEW"})

    def test_flags_follow_the_running_copy(self):
        self.record()
        self.fs.process(301, 1, ["claude", "--resume", "S", "--model", "sonnet"], start=5)
        self.fs.session(301, "S", start=5)
        self.assertEqual(self.refresh()["S"].flags, ["--model", "sonnet"])

    def test_stale_marks_are_pruned(self):
        marks = self.paths.state_dir / "session-locks"
        mark(self.paths, "old", self.proc, pid=100)
        mark(self.paths, "fresh", self.proc, pid=100)
        mark(self.paths, "alive", self.proc, pid=100)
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

    def test_file_unreadable_only_for_a_moment_is_not_overwritten(self):
        self.record()
        real, failures = type(self.paths.taken_file).read_text, [OSError("сбой чтения")]

        def flaky(path, *a, **kw):
            if path == self.paths.taken_file and failures:
                raise failures.pop()
            return real(path, *a, **kw)
        with mock.patch.object(type(self.paths.taken_file), "read_text", flaky), self.assertRaises(OSError):
            save_record(self.paths, Record(session_id="N", cwd="/n"))
        self.assertEqual(list(read_records(self.paths)), ["S"])

    def test_failed_mark_does_not_lose_the_record(self):
        self.record()
        self.fs.process(301, 1, ["claude"], start=5)
        mark(self.paths, "S", self.proc, pid=301)
        self.fs.session(301, "NEW", start=5)
        with mock.patch.object(sessions, "mark", side_effect=ClaimError("занято")):
            self.assertEqual(list(self.refresh()), ["NEW"])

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
