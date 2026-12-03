"""Модель окна Konsole для тестов сборки деления экрана.

Повторяет правила Konsole 25.12, на которые опирается сборка (проверены на
настоящем Konsole в экспериментах 03.12.2026): createSplit добавляет новую
панель сразу после делимой, а при другой ориентации родителя с двумя и более
детьми — вкладывает пару в новый разделитель; разделитель с одним ребёнком
схлопывается в родителя, пустой — исчезает, пустая вкладка закрывается;
заготовка, получив сигнал, выходит с кодом 0, и Konsole закрывает её панель.
"""


class FakeKonsole:
    def __init__(self, konsole_pid: int = 4000):
        self.konsole_pid = konsole_pid
        self.tabs: list[dict] = []
        self._view, self._split, self._sess, self._pid = 10, 0, 1, 5000
        self.session_of: dict[int, str] = {}
        self.pid_of: dict[str, int] = {}
        self.cmd_of: dict[int, list[str]] = {}
        self.resized: list = []
        self.current = None
        self.fail_move = False
        self.calls: list = []
        self.other: dict[int, tuple[int, list[str]]] = {}   # посторонние процессы: номер → (родитель, argv)
        self.killed: list[int] = []

    # --- построение окна ---------------------------------------------------
    def _new_view(self, cmd) -> int:
        v, s, p = self._view, str(self._sess), self._pid
        self._view, self._sess, self._pid = v + 1, self._sess + 1, p + 1
        self.session_of[v], self.pid_of[s], self.cmd_of[p] = s, p, list(cmd)
        return v

    def _new_splitter(self, o: str, c: list) -> dict:
        n = {"id": self._split, "o": o, "c": c}
        self._split += 1
        return n

    def open_tab(self, cmd) -> int:
        v = self._new_view(cmd)
        self.tabs.append(self._new_splitter("h", [v]))
        return v

    def _find(self, view, node=None):
        for n in ([node] if node else self.tabs):
            for i, c in enumerate(n["c"]):
                if c == view and not isinstance(c, dict):
                    return n, i
                if isinstance(c, dict):
                    r = self._find(view, c)
                    if r:
                        return r
        return None

    def _splitter(self, sid, node=None):
        for n in ([node] if node else self.tabs):
            if n["id"] == sid:
                return n
            for c in n["c"]:
                if isinstance(c, dict):
                    r = self._splitter(sid, c)
                    if r:
                        return r
        return None

    def _normalize(self) -> None:
        def fix(n):
            out = []
            for c in n["c"]:
                if isinstance(c, dict):
                    fix(c)
                    if not c["c"]:
                        continue
                    if len(c["c"]) == 1:
                        out.append(c["c"][0])
                        continue
                out.append(c)
            n["c"] = out
        for t in self.tabs:
            fix(t)
        self.tabs = [t for t in self.tabs if t["c"]]

    def _detach(self, view) -> None:
        cont, i = self._find(view)
        del cont["c"][i]
        self._normalize()

    # --- методы D-Bus, которыми пользуется claude-tabs --------------------
    def _fmt(self, n) -> str:
        if not isinstance(n, dict):
            return str(n)
        o, c = ("[", "]") if n["o"] == "h" else ("{", "}")
        return f"({n['id']}){o}" + "|".join(self._fmt(x) for x in n["c"]) + c

    def view_hierarchy(self, service, window):
        return [self._fmt(t) for t in self.tabs]

    def _leaves(self, n):
        return [x for c in n["c"] for x in (self._leaves(c) if isinstance(c, dict) else [c])]

    def session_list(self, service, window):
        # Внутри вкладки Konsole перечисляет сессии не по расположению, а по
        # порядку создания — модель делает так же, чтобы сопоставление
        # проверялось честно.
        out = []
        for t in self.tabs:
            out += sorted((self.session_of[v] for v in self._leaves(t)), key=int)
        return out

    def current_session(self, service, window):
        return self.current or (self.session_list(service, window) or [""])[0]

    def split_proportions(self, service, window, sid):
        n = self._splitter(sid)
        return [100 / len(n["c"])] * len(n["c"])

    def create_split(self, service, window, view, horizontal):
        self.calls.append(("createSplit", view, horizontal))
        cont, i = self._find(view)
        o = "h" if horizontal else "v"
        new = self._new_view(self.cmd_of[self.pid_of[self.session_of[view]]])
        if len(cont["c"]) < 2:
            cont["o"] = o
            cont["c"].insert(i + 1, new)
        elif cont["o"] == o:
            cont["c"].insert(i + 1, new)
        else:
            cont["c"][i] = self._new_splitter(o, [view, new])
        return True

    def move_view(self, service, window, view, sid, index):
        self.calls.append(("moveView", view, sid, index))
        target = self._splitter(sid)
        if self.fail_move or target is None:
            return False
        cont, i = self._find(view)
        del cont["c"][i]
        target["c"].insert(index, view)
        self._normalize()
        return True

    def resize_splits(self, service, window, sid, percents):
        self.resized.append((sid, list(percents)))
        return True

    def title_formats(self, service, session):
        return list(getattr(self, "formats", {}).get(session, ["%d : %n", "(%u) %H"]))

    def set_title_format(self, service, session, ctx, fmt):
        self.__dict__.setdefault("formats", {})
        cur = self.title_formats(service, session)
        cur[ctx] = fmt
        self.formats[session] = cur
        self.calls.append(("setTabTitleFormat", session, ctx, fmt))

    def session_pid(self, service, session):
        return self.pid_of.get(session, 0)

    def set_current_session(self, service, window, session):
        self.current = session

    # --- процессы ----------------------------------------------------------
    def ppid_map(self):
        return {**{p: self.konsole_pid for p in self.cmd_of}, **{p: pp for p, (pp, _) in self.other.items()}}

    def cmdline(self, pid):
        return self.cmd_of.get(pid) or self.other.get(pid, (0, []))[1]

    def kill(self, pid, sig):
        self.killed.append(pid)
        if pid in self.other:
            return
        s = next(s for s, p in self.pid_of.items() if p == pid)
        v = next(v for v, ss in self.session_of.items() if ss == s)
        del self.cmd_of[pid], self.pid_of[s], self.session_of[v]
        self._detach(v)
