import unittest

from claude_tabs.assemble import WindowBuilder
from claude_tabs.layout import (LayoutError, leaves, normalize_percents, pair_window, parse_hierarchy, prune,
                                shape, unwrap, zip_trees)
from claude_tabs.restore import window_lines
from tests.fake_konsole import FakeKonsole

SLOT = ["/bin/sh", "/opt/ct/bin/claude-tabs-slot"]


def H(*c, sizes=None):
    return {"o": "h", "sizes": sizes, "c": list(c)}


def V(*c, sizes=None):
    return {"o": "v", "sizes": sizes, "c": list(c)}


class ParseTest(unittest.TestCase):
    def test_nested_tree(self):
        t = parse_hierarchy("(0){11|(24)[30|66|62]}")
        self.assertEqual(t, {"id": 0, "o": "v", "c": [11, {"id": 24, "o": "h", "c": [30, 66, 62]}]})
        self.assertEqual(shape(t), "v(L,h(L,L,L))")
        self.assertEqual(leaves(t), [11, 30, 66, 62])

    def test_single_pane_tab_unwraps_to_view(self):
        self.assertEqual(unwrap(parse_hierarchy("(7)[12]")), 12)

    def test_garbage_rejected(self):
        for bad in ("", "(0)[1|2", "(0)[1|2]x", "(0)[1,2]", "[1|2]"):
            with self.assertRaises(LayoutError, msg=bad):
                parse_hierarchy(bad)


class PairTest(unittest.TestCase):
    def test_kth_view_belongs_to_kth_session(self):
        # Вкладка 1: две панели (виды 11 и 14), вкладка 2: одна (вид 12).
        trees = [parse_hierarchy("(0)[14|11]"), parse_hierarchy("(1)[12]")]
        paired, exact = pair_window(trees, ["3", "5", "4"])
        self.assertTrue(exact)
        self.assertEqual([leaves(t) for t in paired], [["5", "3"], ["4"]])

    def test_mismatch_falls_back_to_tab_segments(self):
        # Сопоставление по рангу дало бы вкладке 1 сессии {3, 4}, а sessionList
        # говорит {3, 5}: состав вкладок берётся из sessionList, флаг — неточно.
        trees = [parse_hierarchy("(0)[11|12]"), parse_hierarchy("(1)[13]")]
        paired, exact = pair_window(trees, ["3", "5", "4"])
        self.assertFalse(exact)
        self.assertEqual([sorted(leaves(t)) for t in paired], [["3", "5"], ["4"]])

    def test_count_mismatch_is_error(self):
        with self.assertRaises(LayoutError):
            pair_window([parse_hierarchy("(0)[1|2]")], ["1"])


class PairPerTabTest(unittest.TestCase):
    def test_one_inexact_tab_does_not_spoil_the_others(self):
        # Вкладка 1 сопоставлена точно (виды 12, 11 → сессии 2, 1), вкладки 2 и 3
        # по рангу получили бы 3 и 4, а sessionList говорит 4 и 3.
        trees = [parse_hierarchy("(0)[12|11]"), parse_hierarchy("(1)[13]"), parse_hierarchy("(2)[14]")]
        paired, exact = pair_window(trees, ["1", "2", "4", "3"])
        self.assertFalse(exact)
        self.assertEqual(leaves(paired[0]), ["2", "1"])
        self.assertEqual([leaves(t) for t in paired[1:]], [["4"], ["3"]])


class PercentTest(unittest.TestCase):
    def test_sum_is_exactly_100(self):
        self.assertEqual(normalize_percents([20.0156, 29.9844, 50]), [20, 30, 50])
        r = normalize_percents([1, 1, 1])
        self.assertEqual(sum(r), 100)
        self.assertEqual(sorted(r), [33, 33, 34])

    def test_hidden_pane_or_empty_gives_none(self):
        self.assertIsNone(normalize_percents([0, 100]))
        self.assertIsNone(normalize_percents([]))
        self.assertIsNone(normalize_percents([100]))
        self.assertIsNone(normalize_percents(None))


class PruneTest(unittest.TestCase):
    tree = H("A", V("B", "C", sizes=[50, 50]), "D", sizes=[20, 30, 50])

    def test_nothing_removed_keeps_tree(self):
        m = {k: k for k in "ABCD"}
        self.assertEqual(prune(self.tree, m), self.tree)

    def test_single_child_collapses_and_sizes_renormalized(self):
        self.assertEqual(prune(self.tree, {"A": 0, "C": 1, "D": 2}), H(0, 1, 2, sizes=[20, 30, 50]))
        self.assertEqual(prune(self.tree, {"A": 0, "B": 1, "C": 2}),
                         H(0, V(1, 2, sizes=[50, 50]), sizes=[40, 60]))

    def test_same_orientation_child_is_flattened(self):
        t = H("A", V("B", H("C", "D", sizes=[50, 50]), sizes=[50, 50]), sizes=[40, 60])
        self.assertEqual(prune(t, {"A": "A", "C": "C", "D": "D"}), H("A", "C", "D", sizes=[40, 30, 30]))

    def test_everything_removed(self):
        self.assertIsNone(prune(self.tree, {}))
        self.assertEqual(prune(self.tree, {"B": 7}), 7)

    def test_unknown_sizes_stay_unknown(self):
        t = H("A", "B", "C")
        self.assertEqual(prune(t, {"A": 0, "C": 1}), H(0, 1))


class BuildTest(unittest.TestCase):
    """Сборка в модели окна Konsole: каждая панель плана открыта отдельной
    вкладкой, перед поделёнными — заготовка; после сборки окно должно совпасть
    с планом, и каждая панель должна остаться своей сессией."""

    def run_build(self, layout, n_panes, fail_move=False):
        plan_w = {"tabs": [{"kind": "claude", "session_id": f"S{i}"} for i in range(n_panes)], "layout": layout}
        lines = window_lines(plan_w, use_slots=True)
        k = FakeKonsole()
        k.fail_move = fail_move
        for kind, i in lines:
            k.open_tab(SLOT if kind == "slot" else ["helper", "plan", f"w0t{i}"])
        sessions_before = dict(zip(lines, k.session_list("s", "w")))
        res = WindowBuilder(k, "s", "w", k, k.konsole_pid, timeout=0.05, kill=k.kill, slot=SLOT[1]).build(plan_w, lines)
        return k, res, sessions_before, lines

    def assert_matches(self, k, layout, res, sessions_before):
        tabs = [parse_hierarchy(x) for x in k.view_hierarchy("s", "w")]
        self.assertEqual(len(tabs), len(layout))
        for tree, tab in zip(layout, tabs):
            pairs = zip_trees(tree, tab)
            self.assertIsNotNone(pairs, (tree, tab))
            for leaf, view in pairs:
                if not isinstance(leaf, dict):
                    self.assertEqual(k.session_of[view], sessions_before[("pane", leaf)])
                    self.assertEqual(res["pane_sessions"][leaf], sessions_before[("pane", leaf)])
        self.assertFalse([c for c in k.cmd_of.values() if "claude-tabs-slot" in " ".join(c)], "заготовки остались")

    def test_shapes_of_the_real_window(self):
        # Формы вкладок настоящего окна владельца и несколько вложенных; листья
        # нумеруются подряд, как панели в плане.
        layout = [V("_", H("_", "_", "_", sizes=[20, 30, 50]), sizes=[40, 60]), "_",
                  H("_", V("_", "_")), H(V("_", "_"), V("_", "_")),
                  V(H("_", "_"), H("_", V("_", "_"))), H("_", "_"), "_"]
        counter = iter(range(100))

        def number(t):
            return next(counter) if not isinstance(t, dict) else {**t, "c": [number(c) for c in t["c"]]}
        layout = [number(t) for t in layout]
        n = len(leaves({"c": layout, "o": "h"}))
        k, res, before, _ = self.run_build(layout, n)
        self.assertEqual(res["problems"], [])
        self.assertTrue(res["layout_ok"])
        self.assert_matches(k, layout, res, before)
        self.assertIn([20, 30, 50], [p for _, p in k.resized])
        self.assertIn([40, 60], [p for _, p in k.resized])

    def test_failed_move_leaves_tabs_and_kills_slots(self):
        layout = [H(0, 1), 2]
        k, res, before, _ = self.run_build(layout, 3, fail_move=True)
        self.assertFalse(res["layout_ok"])
        self.assertTrue(res["problems"])
        self.assertFalse([c for c in k.cmd_of.values() if "claude-tabs-slot" in " ".join(c)], "заготовки остались")
        # Все три панели живы и открыты отдельными вкладками.
        self.assertEqual(sorted(res["pane_sessions"].values()), sorted(k.session_list("s", "w")))
        self.assertEqual(len(k.tabs), 3)

    def test_only_slot_children_of_this_konsole_are_killed(self):
        from claude_tabs.assemble import kill_slots
        k = FakeKonsole()
        k.other = {
            900: (k.konsole_pid, ["/bin/zsh", "-i"]),                                       # панель этого окна
            901: (k.konsole_pid, ["/bin/sh", "/home/u/claude-tabs-slots/bin/claude-tabs-tab", "p", "w0t1"]),
            902: (k.konsole_pid, ["vim", SLOT[1]]),                                          # файл заготовки открыт в vim
            903: (1234, list(SLOT)),                                                         # заготовка чужого окна
            904: (k.konsole_pid, list(SLOT)),                                                # заготовка этого окна
        }
        self.assertEqual(kill_slots(k, k.konsole_pid, kill=k.kill, slot=SLOT[1]), 1)
        self.assertEqual(k.killed, [904])
        k.killed.clear()
        kill_slots(k, k.konsole_pid, only={900, 902, 903}, kill=k.kill, slot=SLOT[1])
        self.assertEqual(k.killed, [])

    def test_reordered_tabs_refused_before_any_change(self):
        plan_w = {"tabs": [{"kind": "shell"}] * 2, "layout": [H(0, 1)]}
        lines = window_lines(plan_w, use_slots=True)        # заготовка, панель 0, панель 1
        k = FakeKonsole()
        k.open_tab(["helper", "plan", "w0t0"])              # кто-то успел переставить вкладки
        k.open_tab(SLOT)
        k.open_tab(["helper", "plan", "w0t1"])
        from claude_tabs.assemble import AssemblyError
        with self.assertRaises(AssemblyError):
            WindowBuilder(k, "s", "w", k, k.konsole_pid, timeout=0.05, kill=k.kill, slot=SLOT[1]).build(plan_w, lines)
        self.assertEqual([c for c in k.calls if c[0] in ("createSplit", "moveView")], [])

    def test_unexpected_window_refused_before_any_change(self):
        plan_w = {"tabs": [{"kind": "shell"}] * 2, "layout": [H(0, 1)]}
        lines = window_lines(plan_w, use_slots=True)
        k = FakeKonsole()
        k.open_tab(SLOT)
        k.open_tab(["helper"])  # одной вкладки не хватает
        from claude_tabs.assemble import AssemblyError
        with self.assertRaises(AssemblyError):
            WindowBuilder(k, "s", "w", k, k.konsole_pid, timeout=0.05, kill=k.kill, slot=SLOT[1]).build(plan_w, lines)
        self.assertEqual(k.calls, [])


if __name__ == "__main__":
    unittest.main()
