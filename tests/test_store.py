import tempfile
import unittest
from pathlib import Path

from claude_tabs.common import Paths
from claude_tabs.snapshot import composition
from claude_tabs.store import Entry, Store, choose


def snap(windows, boot="A", t=0.0):
    """windows: список окон, окно — список ("c", id) или "s"."""
    ws = []
    for w in windows:
        tabs = []
        for x in w:
            if x == "s":
                tabs.append({"kind": "shell", "cwd": "/s"})
            else:
                tabs.append({"kind": "claude", "session_id": x, "cwd": "/w", "flags": []})
        ws.append({"service": "k", "window": "/Windows/1", "current_index": 0, "tabs": tabs})
    return {"version": 1, "taken_at": t, "boot_id": boot, "windows": ws, "outside": []}


_n = [0]


def entry(windows, boot, first, last=None):
    _n[0] += 1
    s = snap(windows, boot, first)
    return Entry(f"e{_n[0]}", first, last if last is not None else first, 1, boot, composition(s), s)


class ChooseTest(unittest.TestCase):
    def test_after_reboot_last_state_of_previous_boot(self):
        a1 = entry([["x"]], "A", 10)
        a2 = entry([["x", "y", "s"]], "A", 20)
        c = choose([a1, a2], set(), "B", set())
        self.assertIs(c.entry, a2)
        self.assertEqual(c.source, "previous-boot")
        self.assertEqual([t["session_id"] for t in c.restorable], ["x", "y"])

    def test_activity_after_login_does_not_hide_previous_boot(self):
        a = entry([["x", "y"]], "A", 10)
        b = entry([["z"]], "B", 100)          # после входа открыли и закрыли новую сессию
        c = choose([a, b], set(), "B", set())
        self.assertIs(c.entry, a)
        self.assertEqual([alt[0] for alt in c.alternatives], [b])

    def test_deliberate_close_in_current_boot_is_not_resurrected(self):
        b1 = entry([["x", "y"]], "B", 10)
        b2 = entry([["x"]], "B", 20)          # y закрыли сами, x работает
        c = choose([b1, b2], {"x"}, "B", set())
        self.assertIsNone(c.entry)

    def test_konsole_crash_in_current_boot(self):
        b1 = entry([["x", "y"]], "B", 10, 50)
        b2 = entry([], "B", 60, 70)           # Konsole упала: окон нет
        c = choose([b1, b2], set(), "B", set())
        self.assertIs(c.entry, b1)
        self.assertEqual(c.source, "current-boot")

    def test_short_empty_tail_of_previous_boot_is_logout_artifact(self):
        a1 = entry([["x", "y"]], "A", 10, 100)
        a2 = entry([], "A", 110, 170)         # выход из сеанса: все окна закрылись разом
        c = choose([a1, a2], set(), "B", set())
        self.assertIs(c.entry, a1)

    def test_long_empty_tail_means_user_closed_everything(self):
        a1 = entry([["x", "y"]], "A", 10, 100)
        a2 = entry([], "A", 110, 110 + 1200)
        c = choose([a1, a2], set(), "B", set())
        self.assertIsNone(c.entry)

    def test_resolved_entry_not_offered_and_live_sessions_skipped(self):
        a = entry([["x", "y"]], "A", 10)
        self.assertIsNone(choose([a], set(), "B", {a.id: {"how": "restored", "at": 10}}).entry)
        c = choose([a], {"x"}, "B", set())
        self.assertEqual([t["session_id"] for t in c.restorable], ["y"])
        self.assertIsNone(choose([a], {"x", "y"}, "B", set()).entry)

    def test_resolution_expires_when_composition_is_observed_again(self):
        # Konsole упала, вкладки восстановлены, таймер увидел тот же состав и
        # обновил запись: после следующей перезагрузки её надо предлагать снова.
        b = entry([["x", "y"]], "A", 10, 100)
        resolved = {b.id: {"how": "restored", "at": 100}}
        self.assertIsNone(choose([b], set(), "B", resolved).entry)
        b.last_seen = 300
        self.assertIs(choose([b], set(), "B", resolved).entry, b)

    def test_boot_without_claude_is_transparent(self):
        # Две аварии подряд: между ними короткая загрузка, где Claude не открывали.
        a = entry([["x", "y"]], "A", 10)
        b_empty = entry([], "B", 100, 130)
        self.assertIs(choose([a, b_empty], set(), "C", {}).entry, a)
        b_shells = entry([["s", "s"]], "B", 100, 130)   # KDE открыл пустую Konsole
        self.assertIs(choose([a, b_shells], set(), "C", {}).entry, a)

    def test_boot_with_claude_stops_the_search(self):
        a = entry([["x", "y"]], "A", 10)
        b1 = entry([["z"]], "B", 100, 200)
        b2 = entry([], "B", 210, 210 + 1200)            # всё закрыли сознательно
        self.assertIsNone(choose([a, b1, b2], set(), "C", {}).entry)

    def test_older_boot_is_hint_not_default(self):
        a = entry([["x", "y"]], "A", 10)
        b = entry([["z"]], "B", 100)
        c = choose([a, b], set(), "C", set(), now=200)
        self.assertIs(c.entry, b)
        self.assertEqual([alt[0] for alt in c.alternatives], [a])


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = Paths(root / "claude", root / "state", root / "config")
        self.store = Store(self.paths)

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_composition_refreshes_last_entry_entirely(self):
        s1 = snap([["x"]], "A", 1000)
        e1, created1 = self.store.record(s1)
        s2 = snap([["x"]], "A", 1120)
        s2["windows"][0]["tabs"][0]["flags"] = ["--permission-mode", "plan"]
        e2, created2 = self.store.record(s2)
        self.assertTrue(created1)
        self.assertFalse(created2)
        entries = self.store.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].observations, 2)
        self.assertEqual(entries[0].last_seen, 1120)
        self.assertEqual(entries[0].claude_tabs()[0]["flags"], ["--permission-mode", "plan"])

    def test_new_boot_or_new_composition_creates_entry(self):
        self.store.record(snap([["x"]], "A", 1000))
        self.store.record(snap([["x"]], "B", 2000))
        self.store.record(snap([["x", "y"]], "B", 3000))
        self.assertEqual(len(self.store.entries()), 3)

    def test_resolved_roundtrip_and_prune_keeps_last_of_boot(self):
        for i in range(40):
            self.store.record(snap([[f"x{i}"]], "A", 1000 + i))
        self.store.record(snap([["y"]], "B", 5000))
        self.store.mark_resolved(["nope"], "dismissed")
        removed = self.store.prune(now=10_000_000, keep_days=1, keep_min=5, keep_boots=5)
        ids = [e.key for e in self.store.entries()]
        self.assertGreater(removed, 0)
        self.assertIn([[["claude", "x39"]]], ids)   # последнее состояние загрузки A осталось
        self.assertIn([[["claude", "y"]]], ids)


if __name__ == "__main__":
    unittest.main()
