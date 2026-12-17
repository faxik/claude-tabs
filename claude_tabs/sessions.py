"""Кто держит сессию Claude и где её место.

Реестр Claude Code знает только работающие сессии. Здесь — всё остальное, что
нужно, чтобы сессию можно было забрать в другой терминал и не потерять:

- отметка запуска (session-locks/<сессия>.json): какой процесс сейчас держит
  сессию. Её ставят и восстановление (run-tab), и take; процесс, заменивший
  себя на claude, сохраняет номер, поэтому отметка остаётся верной;
- запись переноса (taken.json): в какой вкладке Konsole место сессии и как её
  открыть, когда она не работает.

Состояние нигде не хранится, а выводится: «работает» — есть в реестре; «в
пути» — в реестре нет, но процесс из отметки жив (закрывается или
запускается) либо её называет в командной строке Claude, которого в реестре
ещё нет; «закрыта» — ничего из этого.

Открыть сессию здесь можно, только если claim ответил «mine».
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .claude_args import DROP_REQUIRED_VALUE, VALUE_FLAGS, VARIADIC_FLAGS, split_flags
from .common import LOG, FileLock, Paths, atomic_write_json
from .procfs import ClaudeSession, ProcFS, live_sessions, looks_like_claude

# Сколько помнить забранную сессию, которая больше не работает.
KEEP_CLOSED = 7 * 86400


class ClaimError(RuntimeError):
    """Отметку запуска поставить не удалось: кто держит сессию, неизвестно."""


def mark(paths: Paths, sid: str, proc: ProcFS, pid: int | None = None, replace=()) -> int | None:
    """Записать отметку: сессию держит процесс pid (по умолчанию — этот).
    Возвращает номер живого процесса, который держит её уже (тогда отметка не
    пишется), или None. Живой держит, даже если в реестре у него другая сессия.
    replace — процессы, чью отметку можно переписать: та же копия Claude
    (обёртка и сам Claude). Открывать сессию по одной отметке нельзя — см. claim.
    ClaimError — отметку не прочитать или не записать."""
    try:
        return _mark(paths, sid, proc, os.getpid() if pid is None else pid, replace)
    except OSError as exc:
        raise ClaimError(f"не удалось узнать, кто держит сессию {sid}: {exc}") from exc


def _mark(paths: Paths, sid: str, proc: ProcFS, pid: int, replace) -> int | None:
    folder = _marks_dir(paths)
    guard = FileLock(folder / f"{sid}.lock")  # дескриптор не наследуется (PEP 446)
    if not guard.acquire(timeout=5):
        raise ClaimError(f"не удалось узнать, кто держит сессию {sid}: отметка занята")
    try:
        marker = folder / f"{sid}.json"
        try:
            holder = _mark_holder(json.loads(marker.read_text()), proc)
            if holder is not None and holder != pid and holder not in replace:
                return holder
        except FileNotFoundError:
            pass
        except _BAD as exc:            # запись отметки атомарна: такой файл остался от сбоя питания, не от живого
            LOG.warning("отметка %s повреждена, заменяю: %s", marker, exc)
        mine = proc.stat(pid)
        if mine is None:
            raise ClaimError(f"процесса {pid}, который должен держать сессию {sid}, уже нет")
        atomic_write_json(marker, {"pid": pid, "start": mine.start, "at": time.time(), "boot_id": proc.boot_id()})
        return None
    finally:
        guard.release()


@dataclass(frozen=True)
class SessionState:
    """Что с сессией. kind: running — работает; double — открыта дважды или вторая
    копия запускается; moving — закрывается или запускается; mine — держит тот,
    кто спросил, и больше никто; closed — никто. pid — процесс, который держит."""
    kind: str
    session: ClaudeSession | None = None   # работающая копия (только running)
    pid: int | None = None


@dataclass(frozen=True)
class Place:
    """Вкладка Konsole, за которой числится сессия: процесс её оболочки."""
    boot_id: str
    shell_pid: int
    shell_start: str


@dataclass
class Record:
    """Запись переноса: место сессии и всё, чтобы открыть её, когда она не работает."""
    session_id: str
    cwd: str
    flags: list[str] = field(default_factory=list)
    name: str = ""
    title: str = ""
    seen: float = 0.0       # когда сессию последний раз видели работающей
    taken_at: float = 0.0
    place: Place | None = None


@dataclass
class Guest:
    """Сессия, которая записывается в свою прежнюю вкладку, хотя живёт не в ней."""
    session: ClaudeSession
    shell_pid: int
    title: str
    taken_at: float
    flags: list[str] | None = None   # None — взять из командной строки процесса


def _marks_dir(paths: Paths) -> Path:
    return paths.state_dir / "session-locks"


def _mark_holder(data: dict, proc: ProcFS) -> int | None:
    """Процесс из отметки, если он жив и это тот самый процесс. OSError — процесс
    есть, но сведения о нём не читаются: ответить нельзя."""
    boot, now = data.get("boot_id"), proc.boot_id()
    if boot != now and None not in (boot, now) and "unknown" not in (boot, now):   # unknown: ProcFS не прочитал
        return None
    pid = int(data["pid"])
    st = proc.stat(pid)
    if st is None:
        try:
            os.stat(proc.root / str(pid))
        except (FileNotFoundError, ProcessLookupError):
            return None
        raise OSError(f"сведения о процессе {pid} не читаются")
    return pid if st.start == str(data.get("start")) and st.state not in ("Z", "X") else None


def _parse(sid: str, d: dict) -> Record:
    p = d.get("place")
    return Record(session_id=sid, cwd=str(d["cwd"]), flags=[str(f) for f in d.get("flags") or []],
                  name=str(d.get("name") or ""), title=str(d.get("title") or ""),
                  seen=float(d.get("seen") or 0), taken_at=float(d.get("taken_at") or 0),
                  place=Place(str(p["boot_id"]), int(p["shell_pid"]), str(p["shell_start"])) if p else None)


_BAD = (ValueError, KeyError, TypeError, AttributeError)


def read_records(paths: Paths, strict: bool = False) -> dict[str, Record]:
    """strict — для тех, кто потом запишет файл заново: не прочитав, переписывать
    его нельзя, поэтому OSError уходит наверх."""
    try:
        raw = json.loads(paths.taken_file.read_text())["sessions"].items()
    except FileNotFoundError:
        return {}
    except (OSError, *_BAD) as exc:
        if strict and isinstance(exc, OSError):
            raise
        LOG.warning("записи переноса: повреждённый файл %s не учтён: %s", paths.taken_file, exc)
        return {}
    out = {}
    for sid, d in raw:
        try:
            out[sid] = _parse(sid, d)
        except _BAD as exc:
            LOG.warning("записи переноса: запись %s не разобрана: %s", sid, exc)
    return out


def _keep_damaged(paths: Paths) -> None:
    """Повреждённый файл записей не затирается: в нём может быть единственная
    память о закрытой сессии. Его копия откладывается рядом. Файл, который
    нельзя прочитать, нельзя и переписать: OSError уходит наверх."""
    try:
        for sid, d in json.loads(paths.taken_file.read_text())["sessions"].items():
            _parse(sid, d)
        return
    except FileNotFoundError:
        return
    except _BAD:
        pass
    aside = paths.taken_file.with_name(f"{paths.taken_file.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(paths.taken_file, aside)
    with open(aside, "rb") as fh:     # копия должна пережить сбой питания раньше, чем файл заменят
        os.fsync(fh.fileno())
    LOG.warning("записи переноса: файл %s повреждён, его копия отложена в %s", paths.taken_file, aside)


def _write_records(paths: Paths, records: dict[str, Record]) -> None:
    _keep_damaged(paths)
    atomic_write_json(paths.taken_file, {"version": 1, "sessions": {
        sid: {k: v for k, v in asdict(r).items() if k != "session_id"} for sid, r in records.items()}})


def save_record(paths: Paths, record: Record, drop=()) -> None:
    """Записать (или заменить) запись переноса; drop — записи, которые она
    заменяет (прежний идентификатор той же сессии). Вызывать под restore.lock."""
    records = {sid: r for sid, r in read_records(paths, strict=True).items() if sid not in drop}
    records[record.session_id] = record
    _write_records(paths, records)


SESSION_ARGS = ("--resume", "-r", "--session-id")


def named_session(argv: list[str]) -> str | None:
    """Сессия, названная в командной строке Claude (--resume ID или название).
    Значения других ключей и текст запроса после «--» сессию не называют;
    --fork-session открывает новую сессию, а не эту."""
    found, i = None, 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            break
        if arg == "--fork-session":
            return None
        name, eq, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        short = re.fullmatch(r"-[pc]*r(.*)", arg, re.S)          # слитно: -rID, -pr ID
        if short:
            name, eq, value = "-r", short[1], short[1]
        if name in SESSION_ARGS:
            if eq:
                found = value or found
            elif i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                found = argv[i + 1]
                i += 1
        elif not eq and name in VALUE_FLAGS | DROP_REQUIRED_VALUE:
            i += 1                                       # значение ключа, даже если похоже на ключ
        elif not eq and name in VARIADIC_FLAGS:
            while i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                i += 1
        i += 1
    return found


class Sessions:
    """Одно чтение реестра Claude, отметок запуска, записей переноса и командных
    строк. Само не обновляется: чтобы узнать, что изменилось, его создают заново."""

    def __init__(self, paths: Paths, proc: ProcFS, strict: bool = False):
        """strict — для тех, кто перепишет записи переноса: не прочитались — OSError."""
        self.paths, self.proc = paths, proc
        self.unreadable: list[int] = []      # работающие Claude, чья сессия неизвестна (см. live_sessions)
        self.live = live_sessions(paths.sessions_dir, proc, self.unreadable)
        self.ppid = proc.ppid_map()
        self._argv = {pid: proc.cmdline(pid) for pid in self.ppid}
        self.boot_id = proc.boot_id()
        self.records = read_records(paths, strict)
        self._live_ids = {s.session_id for s in self.live}
        self._holders = self._read_marks()
        self._starting: dict[str, list[int]] = {}
        self._hidden: dict[str, list[int]] = {}
        self._read_argv()
        # Запись принадлежит сессии с тем же идентификатором, а если такой нет —
        # сессии, которую держит процесс из отметки: идентификатор меняется и
        # внутри одного процесса (/clear), такое видно в истории снимков.
        self._record_by_pid: dict[int, Record] = {}
        for s in self.live:
            if s.session_id in self.records:
                self._record_by_pid[s.pid] = self.records[s.session_id]
        for sid, rec in self.records.items():
            own = None if sid in self._live_ids else self._held_by(self._holders.get(sid))
            if own:
                self._record_by_pid.setdefault(own.pid, rec)

    def _is_claude(self, pid: int) -> bool:
        return looks_like_claude(self._argv.get(pid, []))

    def _read_marks(self) -> dict[str, int]:
        holders = {}
        for path in _marks_dir(self.paths).glob("*.json"):
            try:
                pid = _mark_holder(json.loads(path.read_text()), self.proc)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            if pid is not None:
                holders[path.name[:-len(".json")]] = pid
        return holders

    def _read_argv(self) -> None:
        """Процессы Claude, которых нет в реестре, по сессии из их командной
        строки. Так видна копия, открытая вручную (claude --resume ID): в реестр
        она попадает не сразу, а пока ждёт ответа о доверии к папке — не меньше
        15 секунд (замерено). Если под процессом уже работает какая-то сессия, он
        записывается в _hidden: это или обёртка над нею, или названная сессия,
        которая закрывается, а под ней — запущенный ею Claude. Различить их
        нельзя, поэтому названную сессию, если её самой в реестре нет, открывать
        нельзя тоже."""
        registered = {s.pid for s in self.live}
        # Claude открывает сессию и по названию: название — это все сессии с ним.
        by_name: dict[str, set[str]] = {}
        for sid, name in [(s.session_id, s.name) for s in self.live] + [(r.session_id, r.name) for r in self.records.values()]:
            if name:
                by_name.setdefault(name, set()).add(sid)
        for pid in self.ppid:
            if pid in registered:
                continue
            named = named_session(self._argv[pid]) if self._is_claude(pid) else None
            if not named:
                continue
            found = self._starting if self._held_by(pid) is None else self._hidden
            for sid in sorted(by_name.get(named, set()) | {named}):
                found.setdefault(sid, []).append(pid)

    def state(self, sid: str, me: int | None = None, name: str | None = None) -> SessionState:
        """Что с сессией для процесса me (None — для постороннего). name — её
        название, если оно известно спросившему: копию открывают и по нему."""
        copies = [s for s in self.live if s.session_id == sid]
        keys = [key for key in (sid, name) if key]
        starting = [pid for key in keys for pid in self._starting.get(key, [])]
        hidden = [pid for key in keys for pid in self._hidden.get(key, [])]
        holder = self._holders.get(sid)
        if len(copies) > 1 or (copies and starting):
            return SessionState("double", pid=copies[0].pid)
        if copies:
            return SessionState("running", copies[0], copies[0].pid)
        if starting or hidden:
            return SessionState("moving", pid=(starting + hidden)[0])
        if holder is not None:
            return SessionState("mine" if holder == me else "moving", pid=holder)
        return SessionState("closed")

    def also_named_by(self, session: ClaudeSession) -> list[int]:
        """Процессы Claude, из-за которых после закрытия этой сессии claim всё равно
        откажет: назвали её (или тёзку) в командной строке, а сами — не её обёртки."""
        own = self.chain(session)
        return [pid for key in (session.session_id, session.name) if key for pid in self._hidden.get(key, []) if pid not in own]

    def open_ids(self) -> set[str]:
        """Что нельзя открывать второй раз: всё, чему state без названия не отвечает
        «closed». Копию, открытую по названию, видно, только если название известно
        реестру или записям переноса; остальное проверит claim."""
        return self._live_ids | set(self._starting) | set(self._hidden) | set(self._holders)

    def chain(self, session: ClaudeSession) -> list[int]:
        """Процесс сессии и обёртки над ним, снизу вверх: похожие на Claude подряд,
        до первого непохожего. За ним — уже чужой Claude (его команда нас запустила)."""
        chain = [session.pid]
        for pid in self.ancestors(session.pid)[1:]:
            if not self._is_claude(pid):
                break
            chain.append(pid)
        return chain

    def flags(self, session: ClaudeSession) -> tuple[list[str], list[str]] | None:
        """Ключи запуска — переносимые и имена теряющихся — из командной строки,
        которую набрал человек: верхней в цепочке. None — прочитать её не успели
        (или следующую над ней: вдруг это обёртка, и ключи у неё)."""
        top = self.chain(session)[-1]
        argv = self._argv.get(top)
        return split_flags(argv, session.cwd) if argv and self._argv.get(self.ppid.get(top)) != [] else None

    def ancestors(self, pid: int) -> list[int]:
        """Процесс и его предки, снизу вверх."""
        chain = []
        while pid > 1 and len(chain) < 256:
            chain.append(pid)
            pid = self.ppid.get(pid, 0)
        return chain

    def _held_by(self, holder: int | None) -> ClaudeSession | None:
        """Сессия, которую держит процесс: он сам; если держатель — Claude, то
        Claude под ним через одни обёртки Claude; если держатель — запускающий
        скрипт, то первый Claude под ним (между ними бывает, например, timeout).
        Claude, запущенный командой сессии (под её оболочкой), — другая сессия."""
        if holder is None:
            return None
        holder_is_claude = self._is_claude(holder)
        found = []
        for s in self.live:
            chain = self.ancestors(s.pid)
            if holder in chain:
                i = chain.index(holder)
                between = [self._is_claude(p) for p in chain[1:i]]
                # Под Claude — только его обёртки; под запускающим скриптом — первый Claude.
                if all(between) if holder_is_claude else not any(between):
                    found.append((i, s))
        return min(found, key=lambda x: x[0])[1] if found else None

    def record_of(self, session: ClaudeSession) -> Record | None:
        return self._record_by_pid.get(session.pid)

    def moving(self) -> dict[str, int]:
        """Сессии в пути — для показа и для их мест в снимке: идентификатор →
        процесс. Уже, чем open_ids: если держатель работает с другой сессией
        (/clear), прежняя не «в пути», её запись перешла к новой."""
        out = {sid: pid for sid, pid in self._holders.items()
               if sid not in self._live_ids and self._held_by(pid) is None}
        for sid, pids in self._starting.items():
            if sid not in self._live_ids:
                out.setdefault(sid, pids[0])
        return out

    def closed(self) -> list[Record]:
        """Забранные сессии, которые сейчас не работают; недавние раньше."""
        busy = {r.session_id for r in self._record_by_pid.values()} | set(self.moving())
        return sorted((r for sid, r in self.records.items() if sid not in busy), key=lambda r: -r.seen)

    def place_of(self, session: ClaudeSession) -> Place | None:
        """Вкладка сессии: предок, чей родитель — Konsole (D-Bus не нужен), а
        для сессии вне Konsole — место из её записи."""
        chain = self.ancestors(session.pid)
        for pid, parent in zip(chain, chain[1:]):
            if self.proc.comm(parent) == "konsole":
                st = self.proc.stat(pid)
                return Place(self.boot_id, pid, st.start) if st else None
        rec = self.record_of(session)
        return rec.place if rec else None

    def _open_tab(self, place: Place | None) -> bool:
        if place is None or place.boot_id != self.boot_id:
            return False
        st = self.proc.stat(place.shell_pid)
        return bool(st) and st.start == place.shell_start

    def guests(self) -> list[Guest]:
        """Забранные сессии, чья прежняя вкладка ещё открыта."""
        out = []
        for s in self.live:
            rec = self.record_of(s)
            if rec and s.kind == "interactive" and self._open_tab(rec.place):
                out.append(Guest(s, rec.place.shell_pid, rec.title, rec.taken_at))
        for sid, pid in self.moving().items():
            rec = self.records.get(sid)
            if rec and self._open_tab(rec.place):
                out.append(Guest(ClaudeSession(pid=pid, session_id=sid, cwd=rec.cwd, name=rec.name, status="moving",
                                               kind="interactive"), rec.place.shell_pid, rec.title, rec.taken_at,
                                 list(rec.flags)))
        return out


def running_ids(paths: Paths, proc: ProcFS) -> set[str]:
    """Сессии, которые есть в реестре. Дешевле, чем Sessions, и вопрос уже, чем
    open_ids: сессия в пути сюда не входит — она ещё может не открыться."""
    return {s.session_id for s in live_sessions(paths.sessions_dir, proc)}


def claim(paths: Paths, proc: ProcFS, sid: str, name: str | None = None) -> SessionState:
    """Поставить отметку от имени этого процесса и посмотреть заново, чья сессия.
    Открывать её можно, только если ответ — mine. Повторный вызов — перепроверка.
    ClaimError — узнать не удалось, открывать нельзя."""
    holder = mark(paths, sid, proc)
    for attempt in range(3):
        if attempt:
            time.sleep(0.05)     # Claude мог как раз дописывать свою запись; после паузы читаем всё заново
        state = Sessions(paths, proc).state(sid, me=os.getpid(), name=name)
        if state.kind == "closed":   # держатель, не отдавший отметку, завершился, пока мы читали
            return SessionState("moving", pid=holder)
        if state.kind != "mine":
            return state
        # Реестр — ещё раз и последним: копия, в командной строке которой сессии нет
        # (claude -c), видна только там и могла появиться, пока читалось остальное.
        unreadable: list[int] = []
        for s in live_sessions(paths.sessions_dir, proc, unreadable):
            if s.session_id == sid:
                return SessionState("running", s, s.pid)
        if not unreadable:
            return state
    raise ClaimError(f"не прочитать, какую сессию ведёт Claude (процесс {unreadable[0]})" if unreadable[0] else
                     "не прочитать список работающих сессий Claude")


def prune_marks(paths: Paths, proc: ProcFS, now: float) -> None:
    """Удалить отметки запуска, чей процесс давно завершился: иначе их
    становится всё больше, а читаются они при каждом снимке."""
    for path in _marks_dir(paths).glob("*.json"):
        guard = FileLock(path.with_suffix(".lock"))
        if not guard.acquire():
            continue
        try:
            data = json.loads(path.read_text())
            if _mark_holder(data, proc) is None and now - float(data.get("at") or 0) > KEEP_CLOSED:
                path.unlink()
        except (OSError, *_BAD):
            pass
        finally:
            guard.release()


def refresh_records(paths: Paths, proc: ProcFS, native: set[str], now: float | None = None,
                    look: Sessions | None = None) -> None:
    """Обновить записи переноса по тому, что видно сейчас (вызывает save под
    restore.lock). native — сессии, которые живут во вкладках Konsole обычным
    образом: их место известно и без записи."""
    now = time.time() if now is None else now
    prune_marks(paths, proc, now)
    look = look or Sessions(paths, proc)
    if not look.records:
        return
    by_record = {look.record_of(s).session_id: s for s in look.live if look.record_of(s)}
    moving = look.moving()
    out: dict[str, Record] = {}
    for sid, rec in look.records.items():
        s = by_record.get(sid)
        if s and s.session_id in native:
            LOG.info("перенос: сессия %s снова во вкладке Konsole, запись не нужна", s.session_id)
            continue
        if s:
            rec.seen, rec.name, rec.cwd = now, s.name or rec.name, s.cwd or rec.cwd
            # Флаги — как у работающей копии: иначе закрытая сессия открылась бы
            # с ключами, которые с тех пор сняли.
            flags = look.flags(s)
            rec.flags = flags[0] if flags else rec.flags
            if s.session_id != sid:
                LOG.info("перенос: у процесса %s новая сессия %s вместо %s", s.pid, s.session_id, sid)
                rec.session_id = s.session_id
                try:
                    mark(paths, s.session_id, proc, pid=look._holders.get(sid, s.pid))
                except ClaimError as exc:
                    LOG.warning("перенос: %s", exc)
        elif sid in moving:
            rec.seen = now
        elif now - rec.seen > KEEP_CLOSED:
            LOG.info("перенос: сессия %s не работает больше недели, запись удалена", sid)
            continue
        out[rec.session_id] = rec
    _write_records(paths, out)
