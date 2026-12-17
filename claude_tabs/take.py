"""claude-tabs take: забрать работающую сессию Claude в этот терминал.

Сессия закрывается там, где открыта (SIGTERM, никогда не SIGKILL), и
продолжается здесь через «claude --resume». Две работающие копии портят общий
журнал, поэтому здесь ничего не запускается, пока прежний процесс жив. Место
сессии в Konsole запоминается до остановки: на каком бы шаге перенос ни
оборвался, следующий take её покажет и откроет.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field

from .common import LOG, FileLock, Paths, fit, plain, short_path, text_width
from .konsole import DBusError
from .procfs import ClaudeSession, ProcFS
from .restore import SESSION_ID_RE, claude_binary, start_claude
from .sessions import ClaimError, Record, Sessions, claim, mark, save_record
from .snapshot import assign_sessions, observe

LOCK_WAIT = 15.0
EXIT_WAIT = 30.0
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
NOTICE = "claude-tabs: эту сессию забрали в другой терминал; вернуть её сюда: claude-tabs take"


@dataclass(frozen=True)
class State:
    label: str
    loss: str | None = None      # что пропадёт — об этом спрашиваем
    refusal: str | None = None   # почему забрать нельзя


STATES = {
    "free": State("свободна"),
    "waiting": State("ждёт вашего ответа", loss="Вопрос, который Claude задал, исчезнет с экрана: его придётся "
                                                "попросить повторить."),
    "busy": State("занята", loss="Задача, которую она сейчас выполняет, прервётся. Продолжить можно словом «продолжай»."),
    "background": State("выполняет фоновую команду", loss="Команда, которую она держит в фоне, завершится."),
    "unknown": State("состояние неизвестно", loss="Состояние этой сессии программе незнакомо: возможно, она занята, и работа "
                                                  "прервётся."),
    "suspended": State("приостановлена (Ctrl+Z)", refusal="она приостановлена и сигнала не услышит. Продолжите её "
                                                          "командой fg в её терминале."),
    "moving": State("закрывается или запускается", refusal="её держит процесс в другом терминале: он закрывается, запускается "
                                                            "или начал там другой разговор. Подождите немного; если не "
                                                            "помогает, закройте его там."),
    "double": State("открыта дважды", refusal="она открыта дважды, и две копии портят общий журнал. Закройте одну из них сами."),
    "closed": State("закрыта, открыть здесь"),
}


@dataclass
class Row:
    session_id: str
    tab: str
    name: str
    state: str
    cwd: str
    flags: list[str] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)
    session: ClaudeSession | None = None
    away: bool = False
    window_name: str = ""
    title: str = ""          # заголовок прежней вкладки, чтобы показывать его, пока сессия не там
    start: str | None = None  # время старта процесса: номер мог достаться другому

    @property
    def label(self) -> str:
        return STATES[self.state].label + (", в другом терминале" if self.away and self.session else "")

    @property
    def selectable(self) -> bool:
        return self.state != "double"


@dataclass
class Survey:
    rows: list[Row]
    background: list[str]
    konsole: bool


def classify(session: ClaudeSession, look: Sessions) -> str:
    """Насколько сессия свободна. Незнакомое значение — не «свободна»."""
    st = look.proc.stat(session.pid)
    if st and st.state in ("T", "t"):
        return "suspended"
    if session.status in ("waiting", "busy"):
        return session.status
    if session.status == "shell":   # замерено: так реестр называет «ждёт ввода, но держит фоновую команду»
        return "background"
    if session.status != "idle":
        return "unknown"
    children = (pid for pid, parent in look.ppid.items() if parent == session.pid)
    return "background" if any(look.proc.comm(pid) in SHELLS for pid in children) else "free"


def state_of(session_id: str, look: Sessions) -> tuple[str, ClaudeSession | None]:
    found = look.state(session_id)
    return (classify(found.session, look) if found.session else found.kind), found.session


def tab_label(title: str, cwd: str) -> str:
    """Имя вкладки без хвоста « : claude», который есть у каждой."""
    text = re.sub(r"\s*:\s*claude$", "", plain(title))
    return text or plain(os.path.basename(cwd.rstrip("/"))) or plain(cwd)


def _custom_title(pane: dict) -> bool:
    fmt = (pane.get("title_format") or [""])[0]
    return bool(fmt) and "%" not in fmt


def _row(session_id: str, look: Sessions, tab: str, name: str | None, cwd: str, away: bool = False,
         custom: bool = False, title: str = "") -> Row:
    state, session = state_of(session_id, look)
    name = plain(name) or session_id[:8]
    row = Row(session_id, tab, name, state, cwd, session=session, away=away, window_name=tab if custom else name,
              title=plain(title))
    if session:
        row.flags, row.lost = look.flags(session) or ([], [])   # не прочитались — transfer откажет
        st = look.proc.stat(session.pid)
        row.start = st.start if st else None
    elif session_id in look.records:
        row.flags = list(look.records[session_id].flags)
    return row


def survey(paths: Paths, proc: ProcFS, bus, my_pid: int | None = None) -> Survey:
    """Что можно забрать: сначала вкладки Konsole по порядку, затем сессии вне
    Konsole, в конце — забранные раньше и уже закрытые."""
    look = Sessions(paths, proc)
    inside = set(look.ancestors(os.getpid() if my_pid is None else my_pid))
    mine = {s.session_id for s in look.live if s.pid in inside}   # take запущен из самого Claude
    rows: dict[str, Row] = {}
    snap = None
    if bus is not None:
        try:
            snap = observe(bus, look, guests=look.guests())
        except DBusError as exc:
            LOG.warning("Konsole не ответил: %s", exc)
    if snap is not None:
        for w in snap["windows"]:
            for t in w["tabs"]:
                if t["kind"] == "claude" and t["session_id"] not in rows:
                    label = tab_label(t.get("title", ""), t["cwd"])
                    rows[t["session_id"]] = _row(t["session_id"], look, label, t.get("name"), t["cwd"],
                                                 t.get("away", False), _custom_title(t), title=label)
    for s in assign_sessions(look.live, set(), look.ppid)[1]:
        if s.kind == "interactive" and s.session_id not in rows:
            rec = look.record_of(s)
            title = rec.title if rec else ""
            in_tab = snap is None and look.place_of(s) is not None   # Konsole молчит, но вкладка видна по процессам
            tab = plain(title) or ("(вкладка Konsole)" if in_tab else "(вне Konsole)")
            rows[s.session_id] = _row(s.session_id, look, tab, s.name, s.cwd, away=bool(rec), title=title)
    for sid in look.moving():
        rec = look.records.get(sid)
        if rec and sid not in rows:   # закрывается или запускается: показать, почему её нельзя забрать
            tab = plain(rec.title) or ("(вкладка Konsole)" if rec.place else "(вне Konsole)")
            rows[sid] = _row(sid, look, tab, rec.name, rec.cwd, title=rec.title)
    for rec in look.closed():
        if rec.session_id not in rows:
            tab = plain(rec.title) or ("(вкладка Konsole)" if rec.place else "(вне Konsole)")
            rows[rec.session_id] = _row(rec.session_id, look, tab, rec.name, rec.cwd, title=rec.title)
    background = [plain(s.name) or s.session_id[:8] for s in look.live if s.kind != "interactive"]
    return Survey([r for sid, r in rows.items() if sid not in mine], background, snap is not None)


# --- показ -----------------------------------------------------------------

def table(rows: list[Row], width: int) -> list[str]:
    """Список для выбора. В узком терминале (телефон) — по две строки на сессию."""
    numbers, n = [], 0
    for r in rows:
        n += r.selectable
        numbers.append(str(n) if r.selectable else "–")
    state_w = max([text_width("Состояние")] + [text_width(r.label) for r in rows])
    rest = width - state_w - 10
    if rest < 40:
        out = []
        for num, r in zip(numbers, rows):
            out.append(f"{num:>3}  " + fit(r.name, max(10, width - 6)).rstrip())
            out.append("     " + fit(f"{r.tab} · {r.label}", max(10, width - 6)).rstrip())
        return out
    tab_w = min(max([text_width("Вкладка")] + [text_width(r.tab) for r in rows]), rest * 2 // 5)
    name_w = min(max([text_width("Сессия")] + [text_width(r.name) for r in rows]), rest - tab_w)
    line = lambda a, b, c, d: f"{a:>3}  {fit(b, tab_w)}  {fit(c, name_w)}  {d}".rstrip()
    return [line("", "Вкладка", "Сессия", "Состояние")] + [line(num, r.tab, r.name, r.label) for num, r in zip(numbers, rows)]


def _yes(question: str, ask) -> bool:
    return ask(question).strip().lower() in ("д", "да", "y", "yes")


# --- перенос ---------------------------------------------------------------

def send_term(pid: int, start: str, proc: ProcFS) -> bool:
    """SIGTERM именно тому процессу: через дескриптор, чтобы сигнал не достался
    чужому процессу, получившему тот же номер."""
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return False
    try:
        st = proc.stat(pid)
        if not st or st.start != start:
            return False
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        return True
    except OSError as exc:
        LOG.warning("сигнал процессу %s не послан: %s", pid, exc)
        return False
    finally:
        os.close(fd)


def open_terminal(proc: ProcFS, pid: int) -> int | None:
    """Терминал процесса на вывод; открывается до остановки, пока номер
    терминала не мог достаться другому окну. Без блокировки: остановленный по
    Ctrl+S терминал не должен подвесить перенос."""
    path = proc.fd_target(pid, 0) or ""
    if not re.fullmatch(r"/dev/pts/\d+", path):
        return None
    try:
        if os.isatty(0) and os.ttyname(0) == path:
            return None
        fd = os.open(path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as exc:
        LOG.info("терминал %s не открыт: %s", path, exc)
        return None
    if os.isatty(fd):
        return fd
    os.close(fd)
    return None


def name_tmux_window(name: str, env=None, run=subprocess.run) -> None:
    """Назвать окно tmux именем сессии. tmux раскрывает в имени форматы, и
    «#(команда)» выполнилась бы, поэтому «#» вырезается."""
    env = os.environ if env is None else env
    pane = env.get("TMUX_PANE")
    name = fit(plain(name.replace("#", "")), 40).rstrip()
    if not env.get("TMUX") or not pane or not name:
        return
    try:
        res = run(["tmux", "rename-window", "-t", pane, "--", name], capture_output=True, text=True, timeout=3)
        if res.returncode:
            LOG.info("окно tmux не названо: %s", res.stderr.strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.info("окно tmux не названо: %s", exc)


class Refused(RuntimeError):
    """Перенос не состоялся; текст — для человека."""


def preflight(row: Row) -> None:
    """Всё, что может не получиться здесь, выясняется, пока сессия ещё цела."""
    if not SESSION_ID_RE.fullmatch(row.session_id):
        raise Refused(f"странный идентификатор сессии {row.session_id!r}")
    if not shutil.which(claude_binary()):
        raise Refused(f"программа {claude_binary()} здесь не находится (PATH этого терминала другой?)")
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise Refused("этот Python не умеет посылать сигнал точно нужному процессу (нужен Python 3.9 и Linux 5.3)")
    try:
        os.chdir(row.cwd)
    except OSError as exc:
        raise Refused(f"не перейти в папку сессии {plain(short_path(row.cwd))}: {exc.strerror}") from exc


def _recheck(row: Row, look: Sessions) -> ClaudeSession | None:
    """Сессия сейчас та же и в том же состоянии, что видел человек (или уже свободна)."""
    if look.unreadable:      # claim откажет тоже, но тогда сессия была бы уже закрыта
        raise Refused(f"не прочитать, какую сессию ведёт Claude{f' (процесс {look.unreadable[0]})' if look.unreadable[0] else ''}; "
                      "вдруг это её вторая копия. Запустите claude-tabs take ещё раз.")
    state, session = state_of(row.session_id, look)
    if STATES[state].refusal:
        raise Refused(STATES[state].refusal)
    now = look.proc.stat(session.pid) if session else None
    same = ((session.pid, now.start if now else None) if session else None) == (
        (row.session.pid, row.start) if row.session else None)
    if not same or (state != row.state and state != "free"):
        raise Refused(f"пока вы выбирали, она изменилась (сейчас: {STATES[state].label}). Запустите claude-tabs take ещё раз.")
    return session


def _stop(row: Row, paths: Paths, proc: ProcFS, look: Sessions, session: ClaudeSession, wait: float, terminate, sleep,
          out) -> int | None:
    """Закрыть прежнюю копию и дождаться её конца. Возвращает её терминал на вывод."""
    chain = look.chain(session)
    starts = {}
    for pid in chain:
        st = proc.stat(pid)
        if st:
            starts[pid] = st.start
    if session.pid not in starts:
        raise Refused("она только что закрылась сама. Запустите claude-tabs take ещё раз.")
    # Отметка — на сам процесс сессии: это он пишет журнал, и пока он жив,
    # сессия «в пути», даже если обёртка над ним уже завершилась.
    holder = mark(paths, row.session_id, proc, pid=session.pid, replace=set(chain))
    if holder is not None:
        raise Refused(f"её держит другой процесс ({holder})")
    terminal = open_terminal(proc, session.pid)
    try:
        last = Sessions(paths, proc)
        now = _recheck(row, last)
        if now and now.name != session.name:      # по названию узнаётся копия, открытая вручную
            raise Refused("пока вы выбирали, её переименовали. Запустите claude-tabs take ещё раз.")
        others = last.also_named_by(session)
        if others:
            raise Refused(f"её или сессию с тем же названием держит ещё один процесс ({others[0]}); сессия не тронута. "
                          "Закройте его сами.")
        if not terminate(session.pid, starts[session.pid], proc):
            raise Refused("не удалось послать ей сигнал: возможно, она только что закрылась. Запустите claude-tabs take ещё раз.")
        LOG.info("перенос: сессии %s (процесс %s) послан SIGTERM", row.session_id, session.pid)
        print("Закрываю её в прежнем терминале…", file=out, flush=True)

        def alive(pid: int) -> bool:
            st = proc.stat(pid)
            return bool(st) and st.start == starts[pid] and st.state not in ("Z", "X")
        deadline = time.monotonic() + wait
        while any(alive(pid) for pid in starts):
            if time.monotonic() >= deadline:
                raise Refused(f"за {wait:g} секунд она не закрылась. Вторую копию я не открываю. Когда она закроется, "
                              "claude-tabs take покажет её как закрытую.")
            sleep(0.1)
    except BaseException:
        if terminal is not None:
            os.close(terminal)
        raise
    return terminal


def _notify_terminal(terminal: int | None) -> None:
    """Строка в прежнем терминале: Claude оставил там подсказку «claude
    --resume …», а она открыла бы вторую копию."""
    if terminal is None:
        return
    try:
        os.write(terminal, f"\r\n{NOTICE}\r\n".encode())
    except OSError as exc:
        LOG.info("строка в прежний терминал не выведена: %s", exc)
    finally:
        os.close(terminal)


def _nobody_else(paths: Paths, proc: ProcFS, sid: str, name: str) -> None:
    """Последняя проверка перед запуском: сессия теперь за нами и больше ни за кем."""
    state = claim(paths, proc, sid, name=name)
    if state.kind == "moving":
        raise Refused(f"её уже открывает другой терминал или восстановление вкладок (процесс {state.pid})")
    if state.kind != "mine":
        raise Refused(f"её уже открыли в другом терминале (процесс {state.pid})")


def transfer(paths: Paths, row: Row, proc: ProcFS, *, out=sys.stdout, execvp=os.execvp, terminate=send_term,
             sleep=time.sleep, wait: float = EXIT_WAIT, rename=name_tmux_window) -> int:
    """Закрыть сессию там и продолжить здесь. Возвращается, только если не вышло."""
    preflight(row)
    lock = FileLock(paths.restore_lock)
    if not lock.acquire(timeout=LOCK_WAIT):
        raise Refused("сейчас идёт восстановление вкладок или другой перенос; повторите через минуту")
    # Остановленная по Ctrl+Z команда держала бы блокировку, и снимки встали бы.
    # Обычная обработка возвращается в последний миг перед заменой на claude.
    stop_key = signal.signal(signal.SIGTSTP, signal.SIG_IGN)
    terminal = None
    try:
        try:
            look = Sessions(paths, proc, strict=True)
        except OSError as exc:
            raise Refused(f"не удалось прочитать, где её место ({exc}); сессия не тронута") from exc
        session = _recheck(row, look)
        if session and look.flags(session) != (row.flags, row.lost):
            raise Refused("не удалось точно узнать её ключи запуска; сессия не тронута. Запустите claude-tabs take ещё раз.")
        rec = look.record_of(session) if session else look.records.get(row.session_id)
        now = time.time()
        # Название — как есть, а не как показано в списке: по нему узнаётся копия,
        # которую открывают командой claude --resume "название".
        name = (session.name if session else rec.name if rec else "") or row.name
        try:
            save_record(paths, Record(session_id=row.session_id, cwd=row.cwd, flags=row.flags, name=name,
                                      title=row.title,
                                      seen=now if session or not rec else rec.seen, taken_at=now,
                                      place=look.place_of(session) if session else rec.place if rec else None),
                        drop=(rec.session_id,) if rec and rec.session_id != row.session_id else ())
        except OSError as exc:
            raise Refused(f"не удалось записать, где её место ({exc}); сессия не тронута") from exc
        if session:
            terminal = _stop(row, paths, proc, look, session, wait, terminate, sleep, out)
        fd, terminal = terminal, None      # дальше дескриптор закрывает _notify_terminal
        _notify_terminal(fd)
        rename(row.window_name)
        _nobody_else(paths, proc, row.session_id, name)
        # Блокировка снимается самой заменой процесса: её дескриптор не наследуется.
        return start_claude(row.session_id, row.flags, row.cwd, row.name, out=out, execvp=execvp,
                            before_exec=lambda: signal.signal(signal.SIGTSTP, stop_key))
    except ClaimError as exc:
        raise Refused(str(exc)) from exc
    finally:
        if terminal is not None:
            os.close(terminal)
        signal.signal(signal.SIGTSTP, stop_key)
        lock.release()


def run(paths: Paths, proc: ProcFS, bus, *, ask=input, out=sys.stdout, env=None, **how) -> int:
    """Показать список, спросить и перенести."""
    env = os.environ if env is None else env
    found = survey(paths, proc, bus)
    if not found.konsole:
        print("Konsole не отвечает, поэтому имён вкладок нет; забрать сессию всё равно можно.", file=out)
    if env.get("SSH_CONNECTION") and not env.get("TMUX") and not env.get("STY"):
        print("Вы зашли по SSH и не запустили tmux: если связь оборвётся, сессия здесь закроется.\n"
              "Надёжнее сначала набрать tmux, а в нём — claude-tabs take.", file=out)
    if not found.rows:
        print("Забирать нечего: работающих сессий Claude нет.", file=out)
        return 0
    print("\n".join(table(found.rows, shutil.get_terminal_size((100, 24)).columns)), file=out)
    if found.background:
        print(f"Фоновые сессии ({', '.join(found.background)}) открывает команда claude attach.", file=out)
    choices = [r for r in found.rows if r.selectable]
    if any(not r.selectable for r in found.rows):
        print("Открытую дважды забрать нельзя: сначала закройте одну копию.", file=out)
    if not choices:
        return 1
    try:
        answer = ask("Какую забрать? (Enter — никакую) ").strip()
    except EOFError:
        answer = ""
    if not answer:
        return 0
    if not re.fullmatch(r"[0-9]{1,4}", answer) or not 1 <= int(answer) <= len(choices):
        print(f"Нужен номер от 1 до {len(choices)}.", file=out)
        return 1
    row = choices[int(answer) - 1]
    state = STATES[row.state]
    try:
        if state.refusal:
            raise Refused(state.refusal)
        warnings = [state.loss] if state.loss else []
        if row.lost:
            warnings.append(f"Не переносятся ключи запуска: {', '.join(plain(x) for x in row.lost)}. Здесь она продолжит без них.")
        if warnings:
            print("\n".join(warnings), file=out)
            try:
                agreed = _yes("Всё равно забрать? [д/Н] ", ask)
            except EOFError:
                agreed = False
            if not agreed:
                print("Отменено, сессия не тронута.", file=out)
                return 1
        return transfer(paths, row, proc, out=out, **how)
    except Refused as exc:
        LOG.info("перенос %s не состоялся: %s", row.session_id, exc)
        print(f"Не забираю «{row.name}»: {exc}", file=out)
        return 1
    except KeyboardInterrupt:
        print("\nПрервано. Если сессия успела закрыться, claude-tabs take покажет её как закрытую и откроет.", file=out)
        return 130
