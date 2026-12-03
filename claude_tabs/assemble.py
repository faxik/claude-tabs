"""Сборка деления экрана в только что открытом окне Konsole.

Окно открывается так, что каждая панель плана — отдельная вкладка (обычный
путь, без впечатывания текста). Для каждой поделённой вкладки плана перед её
панелями открывается вкладка-заготовка (bin/claude-tabs-slot). Затем по D-Bus:
1. Konsole делит заготовку на нужные части (createSplit); новые части запускают
   ту же команду заготовки, а не оболочку пользователя;
2. на место каждой части встаёт настоящая панель (moveView); её прежняя
   вкладка опустевает и закрывается сама;
3. заготовки получают сигнал и тихо завершаются (код 0 — Konsole закрывает их
   без надписи и уведомления);
4. пропорции задаются по снимку (resizeSplits).
Все вызовы берут точные номера видов и разделителей, поэтому щелчок человека
по другой вкладке во время сборки ничего не сбивает. Если что-то не вышло,
заготовки всё равно завершаются, а панели остаются отдельными вкладками.
"""
from __future__ import annotations

import os
import signal
import time
from pathlib import Path

from .common import LOG
from .konsole import DBusError
from .layout import LayoutError, find_parent, leaves, parse_hierarchy, shape, unwrap, zip_trees

SLOT_NAME = "claude-tabs-slot"


class AssemblyError(RuntimeError):
    pass


def slot_helper_path() -> Path:
    return Path(__file__).resolve().parent.parent / "bin" / SLOT_NAME


def _wait(pred, timeout: float, step: float = 0.05):
    deadline = time.monotonic() + timeout
    while True:
        result = pred()
        if result or time.monotonic() >= deadline:
            return result
        time.sleep(step)


def is_slot(argv: list[str], slot: str) -> bool:
    """Процесс — именно заготовка: Konsole запускает скрипт заготовки, ядро по
    первой строке скрипта превращает это в «/bin/sh <путь заготовки>». Сравнение
    точное, а не поиск подстроки: путь к репозиторию в аргументах настоящих
    панелей может содержать то же слово."""
    if argv == [slot]:
        return True
    return len(argv) == 2 and argv[1] == slot and os.path.basename(argv[0]) in ("sh", "dash")


def kill_slots(proc, konsole_pid: int, only: set[int] | None = None, kill=os.kill,
               slot: str | None = None) -> int:
    """Завершить процессы заготовок этого окна. Убивается только процесс,
    который запущен самим Konsole этого окна и является заготовкой (и, если
    задан список, только из него)."""
    slot = slot or str(slot_helper_path())
    n = 0
    ppid = proc.ppid_map()
    for pid, parent in ppid.items():
        if parent != konsole_pid or (only is not None and pid not in only):
            continue
        if is_slot(proc.cmdline(pid), slot):
            try:
                kill(pid, signal.SIGTERM)
                n += 1
            except OSError:
                pass
    return n


class WindowBuilder:
    def __init__(self, bus, service: str, window: str, proc, konsole_pid: int, timeout: float = 5.0,
                 kill=os.kill, slot: str | None = None):
        self.bus, self.service, self.window = bus, service, window
        self.proc, self.konsole_pid, self.timeout, self.kill = proc, konsole_pid, timeout, kill
        self.slot = slot or str(slot_helper_path())

    def tabs(self) -> list[dict]:
        return [parse_hierarchy(x) for x in self.bus.view_hierarchy(self.service, self.window)]

    def views(self) -> set[int]:
        return {v for t in self.tabs() for v in leaves(t)}

    def sessions(self) -> list[str]:
        return self.bus.session_list(self.service, self.window)

    def tab_with(self, view: int) -> dict:
        for t in self.tabs():
            if view in leaves(t):
                return t
        raise AssemblyError(f"панели {view} нет в окне")

    def build(self, plan_window: dict, lines: list[tuple[str, int]]) -> dict:
        tabs, sessions = self.tabs(), self.sessions()
        if len(tabs) != len(lines) or len(sessions) != len(lines) or any(len(leaves(t)) != 1 for t in tabs):
            raise AssemblyError(f"ожидалось {len(lines)} вкладок по одной панели, а в окне {len(tabs)} "
                                f"вкладок и {len(sessions)} сессий")
        view_of = {line: leaves(t)[0] for line, t in zip(lines, tabs)}
        sess_of = dict(zip(lines, sessions))
        self.verify_lines(lines, sess_of)
        pane_views = {x: view_of[(k, x)] for k, x in lines if k == "pane"}
        pane_sessions = {x: sess_of[(k, x)] for k, x in lines if k == "pane"}
        problems = []
        for ti, tree in enumerate(plan_window.get("layout", [])):
            if not isinstance(tree, dict) or ("slot", ti) not in view_of:
                continue
            try:
                self.assemble_tab(tree, view_of[("slot", ti)], sess_of[("slot", ti)], pane_views)
            except (AssemblyError, DBusError, LayoutError) as exc:
                LOG.warning("окно %s, вкладка %s: деление не собрано: %s", self.window, ti + 1, exc)
                problems.append(f"вкладка {ti + 1}: деление собрано не полностью ({exc}); "
                                f"несобранные панели этой вкладки открыты отдельными вкладками")
        # Части заготовок, чья сессия так и не появилась, ловятся здесь — когда
        # все вкладки уже собраны и ни одна заготовка больше не нужна.
        kill_slots(self.proc, self.konsole_pid, kill=self.kill, slot=self.slot)
        layout_ok = not problems and self.check(plan_window.get("layout", []), pane_views)
        if not problems and not layout_ok:
            problems.append("итоговое расположение вкладок не совпало с планом")
        return {"pane_sessions": pane_sessions, "pane_views": pane_views, "layout_ok": layout_ok,
                "problems": problems}

    def verify_lines(self, lines: list[tuple[str, int]], sess_of: dict) -> None:
        """До первого изменения окна убедиться, что вкладки — те, за кого их
        принимает сопоставление по порядку: на месте заготовки работает
        заготовка, на месте панели — не заготовка. Иначе (кто-то успел
        перетащить вкладку) Konsole поделил бы настоящую панель и запустил
        вторую копию её помощника."""
        for line in lines:
            pid = self.bus.session_pid(self.service, sess_of[line])
            slot = bool(pid) and is_slot(self.proc.cmdline(pid), self.slot)
            if (line[0] == "slot") != slot:
                raise AssemblyError(f"вкладка {sess_of[line]} не та, что ожидалась по порядку "
                                    f"({'не заготовка' if line[0] == 'slot' else 'заготовка'})")

    def assemble_tab(self, tree: dict, slot_view: int, slot_session: str, pane_views: dict) -> None:
        slot_sessions = {slot_view: slot_session}
        try:
            self._split(tree, slot_view, slot_sessions)
            pairs = zip_trees(tree, self.tab_with(slot_view))
            if pairs is None:
                got = shape(unwrap(self.tab_with(slot_view)))
                raise AssemblyError(f"заготовка собралась в форме {got}, а нужна {shape(tree)}")
            slot_for = {leaf: v for leaf, v in pairs if not isinstance(leaf, dict)}
            for pane in leaves(tree):
                where = find_parent(self.tab_with(slot_for[pane]), slot_for[pane])
                if where is None:
                    raise AssemblyError(f"не найдено место части {slot_for[pane]}")
                if not self.bus.move_view(self.service, self.window, pane_views[pane], where[0], where[1]):
                    raise AssemblyError(f"Konsole не перенёс панель {pane_views[pane]}")
        finally:
            self._finish_slots(slot_sessions)
        pairs = zip_trees(tree, self.tab_with(pane_views[leaves(tree)[0]]))
        if pairs is None or [v for leaf, v in pairs if not isinstance(leaf, dict)] != [pane_views[p] for p in leaves(tree)]:
            raise AssemblyError("после замены заготовок вкладка не совпала с планом")
        for node, splitter in pairs:
            if isinstance(node, dict) and node.get("sizes"):
                try:
                    if not self.bus.resize_splits(self.service, self.window, splitter["id"], node["sizes"]):
                        LOG.info("пропорции разделителя %s не заданы (Konsole отказал)", splitter["id"])
                except DBusError as exc:
                    LOG.info("пропорции разделителя %s не заданы: %s", splitter["id"], exc)

    def _split(self, node, anchor: int, slot_sessions: dict) -> None:
        """Поделить часть заготовки anchor по форме узла: соседние части создаются
        справа (или снизу) от последней созданной, затем каждая делится дальше."""
        if not isinstance(node, dict):
            return
        made, last = [anchor], anchor
        for _ in node["c"][1:]:
            views_before, sessions_before = self.views(), set(self.sessions())
            if not self.bus.create_split(self.service, self.window, last, node["o"] == "h"):
                raise AssemblyError(f"Konsole отказался делить панель {last}")
            new_v = _wait(lambda: self.views() - views_before, self.timeout)
            new_s = _wait(lambda: set(self.sessions()) - sessions_before, self.timeout)
            if not new_v or not new_s or len(new_v) != 1 or len(new_s) != 1:
                raise AssemblyError("новая часть заготовки не появилась")
            last = new_v.pop()
            slot_sessions[last] = new_s.pop()
            made.append(last)
        for child, part in zip(node["c"], made):
            self._split(child, part, slot_sessions)

    def _finish_slots(self, slot_sessions: dict) -> None:
        pids = set()
        for session in slot_sessions.values():
            try:
                pid = self.bus.session_pid(self.service, session)
            except DBusError:
                pid = 0
            if pid:
                pids.add(pid)
        if pids:
            kill_slots(self.proc, self.konsole_pid, only=pids, kill=self.kill, slot=self.slot)
        try:
            gone = _wait(lambda: not (set(slot_sessions) & self.views()), self.timeout)
        except DBusError:
            gone = False
        if not gone:
            LOG.warning("заготовки %s не закрылись вовремя (сами закроются через 2 минуты)", sorted(slot_sessions))

    def check(self, layout: list, pane_views: dict) -> bool:
        """Сверить окно с планом: те же вкладки в том же порядке, те же панели на
        своих местах."""
        tabs = self.tabs()
        if len(tabs) != len(layout):
            return False
        for tree, tab in zip(layout, tabs):
            pairs = zip_trees(tree, tab)
            if pairs is None:
                return False
            if any(not isinstance(leaf, dict) and pane_views.get(leaf) != v for leaf, v in pairs):
                return False
        return True
