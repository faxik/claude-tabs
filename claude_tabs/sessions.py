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
запускается); «закрыта» — ни того, ни другого.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .common import LOG, FileLock, Paths, atomic_write_json
from .procfs import ClaudeSession, ProcFS, live_sessions, looks_like_claude

# Сколько помнить забранную сессию, которая больше не работает.
KEEP_CLOSED = 7 * 86400


class ClaimError(RuntimeError):
    """Отметку запуска поставить не удалось: кто держит сессию, неизвестно."""


def claim_session(paths: Paths, sid: str, proc: ProcFS, my_pid: int | None = None, replace=()) -> int | None:
    """Записать отметку запуска сессии. Возвращает номер процесса, который уже
    запускает её (тогда отметка не пишется), или None. replace — процессы,
    чью отметку можно переписать: та же копия Claude (обёртка и сам Claude)."""
    my_pid = os.getpid() if my_pid is None else my_pid
    folder = _marks_dir(paths)
    guard = FileLock(folder / f"{sid}.lock")  # дескриптор не наследуется (PEP 446)
    if not guard.acquire(timeout=5):
        raise ClaimError(f"не удалось узнать, кто держит сессию {sid}: отметка занята")
    try:
        marker = folder / f"{sid}.json"
        try:
            holder = _mark_holder(json.loads(marker.read_text()), proc)
            if holder is not None and holder != my_pid and holder not in replace:
                return holder
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        mine = proc.stat(my_pid)
        atomic_write_json(marker, {"pid": my_pid, "start": mine.start if mine else None, "at": time.time(),
                                   "boot_id": proc.boot_id()})
        return None
    finally:
        guard.release()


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
    """Процесс из отметки, если он жив и это тот самый процесс."""
    boot = data.get("boot_id")
    if boot is not None and boot != proc.boot_id():
        return None
    pid = int(data["pid"])
    st = proc.stat(pid)
    return pid if st and st.start == str(data.get("start")) and st.state not in ("Z", "X") else None


def _parse(sid: str, d: dict) -> Record:
    p = d.get("place")
    return Record(session_id=sid, cwd=str(d["cwd"]), flags=[str(f) for f in d.get("flags") or []],
                  name=str(d.get("name") or ""), title=str(d.get("title") or ""),
                  seen=float(d.get("seen") or 0), taken_at=float(d.get("taken_at") or 0),
                  place=Place(str(p["boot_id"]), int(p["shell_pid"]), str(p["shell_start"])) if p else None)


_BAD = (ValueError, KeyError, TypeError, AttributeError)


def read_records(paths: Paths) -> dict[str, Record]:
    try:
        raw = json.loads(paths.taken_file.read_text())["sessions"].items()
    except FileNotFoundError:
        return {}
    except (OSError, *_BAD) as exc:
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
    records = {sid: r for sid, r in read_records(paths).items() if sid not in drop}
    records[record.session_id] = record
    _write_records(paths, records)


SESSION_ARGS = ("--resume", "-r", "--session-id")


def named_session(argv: list[str]) -> str | None:
    """Сессия, названная в командной строке Claude (--resume ID или название).
    Значения других ключей и текст запроса после «--» сессию не называют;
    --fork-session открывает новую сессию, а не эту."""
    from .snapshot import DROP_REQUIRED_VALUE, VALUE_FLAGS, VARIADIC_FLAGS   # snapshot зависит от этого модуля
    found, i = None, 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            break
        if arg == "--fork-session":
            return None
        name, eq, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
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
    """Одно чтение реестра Claude, отметок запуска и записей переноса."""

    def __init__(self, paths: Paths, proc: ProcFS):
        self.paths, self.proc = paths, proc
        self.live = live_sessions(paths.sessions_dir, proc)
        self.ppid = proc.ppid_map()
        self.boot_id = proc.boot_id()
        self.records = read_records(paths)
        self._live_ids = {s.session_id for s in self.live}
        self._holders = self._read_marks()
        self._starting = self._read_argv()
        # Запись принадлежит сессии с тем же идентификатором, а если такой нет —
        # сессии, которую держит процесс из отметки: идентификатор меняется и
        # внутри одного процесса (/clear), такое видно в истории снимков.
        self._record_by_pid: dict[int, Record] = {}
        for sid, rec in self.records.items():
            own = next((s for s in self.live if s.session_id == sid), None) or self._held_by(self._holders.get(sid))
            if own:
                self._record_by_pid.setdefault(own.pid, rec)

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

    def _read_argv(self) -> dict[str, list[int]]:
        """Процессы Claude, которых нет в реестре, по сессии из их командной
        строки. Так видна копия, открытая вручную (claude --resume ID): в реестр
        она попадает не сразу, а пока ждёт ответа о доверии к папке — не меньше
        15 секунд (замерено). Обёртка над работающей сессией сюда не входит."""
        registered = {s.pid for s in self.live}
        # Claude открывает сессию и по названию: название — это все сессии с ним.
        by_name: dict[str, set[str]] = {}
        for sid, name in [(s.session_id, s.name) for s in self.live] + [(r.session_id, r.name) for r in self.records.values()]:
            if name:
                by_name.setdefault(name, set()).add(sid)
        out: dict[str, list[int]] = {}
        for pid in self.ppid:
            if pid in registered:
                continue
            argv = self.proc.cmdline(pid)
            named = named_session(argv) if looks_like_claude(argv) else None
            if named and self._held_by(pid) is None:
                for sid in sorted(by_name.get(named, set()) | {named}):
                    out.setdefault(sid, []).append(pid)
        return out

    def started(self, sid: str) -> list[int]:
        """Процессы Claude с этой сессией в командной строке, которых нет в реестре."""
        return list(self._starting.get(sid, []))

    def top_claude(self, session: ClaudeSession) -> int:
        """Самый верхний процесс этого Claude: над ним бывает обёртка."""
        return self.claude_chain(session)[-1]

    def claude_chain(self, session: ClaudeSession) -> list[int]:
        """Процесс сессии и обёртки над ним, снизу вверх."""
        chain = [session.pid]
        for pid in self.ancestors(session.pid)[1:]:
            if not looks_like_claude(self.proc.cmdline(pid)):
                break
            chain.append(pid)
        return chain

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
        holder_is_claude = looks_like_claude(self.proc.cmdline(holder))
        found = []
        for s in self.live:
            chain = self.ancestors(s.pid)
            if holder in chain:
                i = chain.index(holder)
                between = [looks_like_claude(self.proc.cmdline(p)) for p in chain[1:i]]
                # Под Claude — только его обёртки; под запускающим скриптом — первый Claude.
                if all(between) if holder_is_claude else not any(between):
                    found.append((i, s))
        return min(found, key=lambda x: x[0])[1] if found else None

    def record_of(self, session: ClaudeSession) -> Record | None:
        return self._record_by_pid.get(session.pid)

    def moving(self) -> dict[str, int]:
        """Сессии в пути: идентификатор → процесс, который её закрывает или запускает."""
        out = {sid: pid for sid, pid in self._holders.items()
               if sid not in self._live_ids and self._held_by(pid) is None}
        for sid, pids in self._starting.items():
            if sid not in self._live_ids:
                out.setdefault(sid, pids[0])
        return out

    def open_ids(self) -> set[str]:
        """Что нельзя открывать второй раз: работающие сессии и сессии в пути."""
        return self._live_ids | set(self.moving())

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
    from .snapshot import filter_flags   # snapshot сам зависит от этого модуля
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
            rec.flags = filter_flags(proc.cmdline(look.top_claude(s)), s.cwd)
            if s.session_id != sid:
                LOG.info("перенос: у процесса %s новая сессия %s вместо %s", s.pid, s.session_id, sid)
                rec.session_id = s.session_id
                try:
                    claim_session(paths, s.session_id, proc, my_pid=look._holders.get(sid, s.pid))
                except ClaimError as exc:
                    LOG.warning("перенос: %s", exc)
        elif sid in moving:
            rec.seen = now
        elif now - rec.seen > KEEP_CLOSED:
            LOG.info("перенос: сессия %s не работает больше недели, запись удалена", sid)
            continue
        out[rec.session_id] = rec
    _write_records(paths, out)
