import os
import shutil
import subprocess
import threading
import time
import unittest

from unittest import mock

from claude_tabs import notifier
from claude_tabs.notifier import CALL, NAME, PATH, SIGNAL, Bus, NotifyError, Writer, ask_with_buttons
from tests.fake_notifications import FakeNotifications, available

BUTTONS = [("restore", "Восстановить"), ("dismiss", "Не нужно")]


@unittest.skipUnless(available(), "нет dbus-daemon")
class NotifierTest(unittest.TestCase):
    def ask(self, server, body="Открыть их снова?"):
        """Спросить в отдельном потоке: бесконечное ожидание — это провал, а не зависший набор."""
        got = {}

        def run():
            try:
                got["answer"] = ask_with_buttons("Вкладки Claude Code", body, BUTTONS, address=server.address)
            except NotifyError as exc:
                got["error"] = exc
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "ответа не дождались")
        if "error" in got:
            raise got["error"]
        return got["answer"]

    def test_pressed_button_is_returned(self):
        for key, _label in BUTTONS:
            with self.subTest(key), FakeNotifications(lambda s: s.click(key)) as server:
                self.assertEqual(self.ask(server), key)

    def test_both_buttons_and_the_text_reach_the_server(self):
        with FakeNotifications(lambda s: s.close()) as server:
            self.ask(server, "Запустится: vim «отчёт».txt")
        self.assertEqual(server.shown, [{"app": "claude-tabs", "icon": "utilities-terminal", "summary": "Вкладки Claude Code",
                                         "body": "Запустится: vim «отчёт».txt",
                                         "actions": ["restore", "Восстановить", "dismiss", "Не нужно"]}])

    def test_closed_without_a_choice(self):
        with FakeNotifications(lambda s: s.close()) as server:
            self.assertIsNone(self.ask(server))

    def test_other_notifications_do_not_answer_for_ours(self):
        def react(s):
            s.click("restore", nid=7)
            s.close(nid=7)
            s.click("dismiss")
        with FakeNotifications(react) as server:
            self.assertEqual(self.ask(server), "dismiss")

    def test_server_gone_means_no_choice_not_endless_wait(self):
        with FakeNotifications(lambda s: s.quit()) as server:
            self.assertIsNone(self.ask(server))

    def test_answer_that_outruns_the_reply_is_not_lost(self):
        with FakeNotifications(before=lambda s: s.click("restore")) as server:
            self.assertEqual(self.ask(server), "restore")
        with FakeNotifications(before=lambda s: s.close()) as server:
            self.assertIsNone(self.ask(server))

    def test_stranger_on_the_bus_cannot_press_the_button(self):
        """Сигнал, посланный прямо нам, шина доставляет от кого угодно, мимо всех правил отбора."""
        def react(s):
            stranger = Bus(s.address, timeout=5)
            body = Writer().u32(42).string("restore")
            stranger.send(SIGNAL, path=PATH, interface=NAME, member="ActionInvoked", destination=s.client,
                          signature="us", body=body)
            gone = Writer().string(NAME).string(":1.1").string("")
            stranger.send(SIGNAL, path="/org/freedesktop/DBus", interface="org.freedesktop.DBus",
                          member="NameOwnerChanged", destination=s.client, signature="sss", body=gone)
            stranger.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetId")
            stranger.close()
            s.bus.send(SIGNAL, path=PATH, interface="org.example.Other", member="ActionInvoked", destination=s.client,
                       signature="us", body=Writer().u32(42).string("restore"))
            s.bus.send(CALL, path=PATH, interface=NAME, member="ActionInvoked", destination=s.client,
                       signature="us", body=Writer().u32(42).string("restore"))     # вызов, а не сигнал
            s.click("dismiss")
        with FakeNotifications(react) as server:
            self.assertEqual(self.ask(server), "dismiss")

    def test_other_server_leaving_is_not_ours_leaving(self):
        """Смена владельца имени, случившаяся до показа, к нашему уведомлению не относится."""
        def before(s):
            w = Writer().string(NAME).string(":1.999").string("")
            real = Bus.next_signal

            def once(bus):
                monkey.stop()
                m = real(bus)
                m.sender, m.member, m.signature = "org.freedesktop.DBus", "NameOwnerChanged", "sss"
                m.body = notifier.Reader(bytes(w.data), "<")
                return m
            monkey = mock.patch.object(Bus, "next_signal", once)
            monkey.start()
            s.close(nid=7)
        with FakeNotifications(lambda s: s.click("restore"), before=before) as server:
            self.assertEqual(self.ask(server), "restore")

    def test_server_without_buttons_is_an_error_at_once(self):
        with FakeNotifications(caps=("body",)) as server:
            with self.assertRaises(NotifyError):
                self.ask(server)
            self.assertEqual(server.shown, [])

    def test_stream_of_other_signals_does_not_extend_the_wait(self):
        with mock.patch.object(notifier, "REPLY_WAIT", 0.5), FakeNotifications(silent=True) as server:
            with self.assertRaises(NotifyError):
                self.ask(server)
            server.silent = False

    def test_malformed_reply_is_an_error(self):
        for how in ((None, None), ("s", Writer().string("abc")), ("u", Writer().u32(0))):
            with self.subTest(how[0]), FakeNotifications(malformed=how) as server, self.assertRaises(NotifyError):
                self.ask(server)

    def test_server_replaced_after_the_question_about_buttons(self):
        """Новый сервер кнопок может не уметь: показывать надо тому, кого спросили."""
        others = []

        def replace(s):
            s.release()
            other = Bus(s.address, timeout=5)
            s.own(other)
            other.wait_forever()
            others.append(other)

            def serve():
                try:
                    while True:
                        m = other.read()
                        if m.member == "Notify":
                            other.send(notifier.REPLY, destination=m.sender, reply_to=m.serial, signature="u", body=Writer().u32(43))
                except (OSError, EOFError):
                    pass
            threading.Thread(target=serve, daemon=True).start()
        with FakeNotifications(lambda s: s.click("restore"), on_caps=replace) as server:
            self.assertEqual(self.ask(server), "restore")
            others[0].close()

    def test_server_that_gave_its_name_away_will_not_answer(self):
        with FakeNotifications(lambda s: s.release()) as server:
            self.assertIsNone(self.ask(server))

    def test_restart_of_the_server_before_the_show_is_not_its_end(self):
        def restart(s):
            s.release()
            s.own()
        with FakeNotifications(lambda s: s.click("restore"), on_caps=restart) as server:
            self.assertEqual(self.ask(server), "restore")

    def test_second_address_is_tried_when_the_first_is_dead(self):
        with FakeNotifications(lambda s: s.click("restore")) as server:
            real, server.address = server.address, "unix:path=/nonexistent/bus;" + server.address
            self.assertEqual(self.ask(server), "restore")
            server.address = real

    def test_nothing_stays_open(self):
        made = []
        real = notifier._connect
        with mock.patch.object(notifier, "_connect", lambda *a: made.append(real(*a)) or made[-1]):
            for how in ({"react": lambda s: s.click("restore")}, {"refuse": True}, {"malformed": (None, None)}):
                with FakeNotifications(**how) as server:
                    made.clear()                                 # соединение самого сервера
                    try:
                        self.ask(server)
                    except NotifyError:
                        pass
                    self.assertEqual([s.fileno() for s in made], [-1])

    def test_answer_may_come_long_after_the_notification_is_shown(self):
        def react(s):
            time.sleep(1)
            s.click("restore")
        with mock.patch.object(notifier, "REPLY_WAIT", 0.3), FakeNotifications(react) as server:
            self.assertEqual(self.ask(server), "restore")      # срок — на показ, а не на раздумья

    def test_failure_to_show_is_an_error(self):
        with FakeNotifications(refuse=True) as server, self.assertRaises(NotifyError):
            self.ask(server)
        with FakeNotifications(serve=False) as server, self.assertRaises(NotifyError):
            self.ask(server)                                   # шина есть, сервера уведомлений нет
        with self.assertRaises(NotifyError):
            ask_with_buttons("a", "b", BUTTONS, address="unix:path=/nonexistent/bus")
        with self.assertRaises(NotifyError):
            ask_with_buttons("a", "b", BUTTONS, address="tcp:host=localhost,port=1")

    def test_name_that_is_not_text_does_not_break_the_message(self):
        with FakeNotifications(lambda s: s.click("restore")) as server:
            self.assertEqual(self.ask(server, os.fsdecode(b"vim \xff.txt") + "\0"), "restore")
        self.assertEqual(server.shown[0]["body"], "vim ?.txt?")

    @unittest.skipUnless(shutil.which("dbus-monitor"), "нет dbus-monitor")
    def test_independent_reader_sees_a_critical_notification_that_never_expires(self):
        # Поддельный сервер читает сообщение тем же кодом, каким оно написано; dbus-monitor — чужим.
        def react(s):
            time.sleep(0.3)
            s.close()
        with FakeNotifications(react) as server:
            mon = subprocess.Popen(["dbus-monitor", "--address", server.address, "member='Notify'"],
                                   stdout=subprocess.PIPE, text=True)
            time.sleep(0.5)
            self.ask(server)
            time.sleep(0.2)
            mon.terminate()
            text = mon.communicate()[0]
        call = " ".join(text[text.index("member=Notify"):].split())
        self.assertIn('array [ string "restore" string "Восстановить" string "dismiss" string "Не нужно" ]', call)
        self.assertIn('dict entry( string "urgency" variant byte 2 )', call)
        self.assertRegex(call, r"\] int32 0\b")             # последний параметр: не закрывать по времени


if __name__ == "__main__":
    unittest.main()
