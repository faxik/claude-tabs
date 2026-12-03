"""История снимков и выбор снимка для восстановления."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from .common import LOG, Paths, atomic_write_json
from .snapshot import claude_tabs, composition, window_tabs

# Пустое состояние (ни одного окна Konsole) в конце загрузки, длившееся меньше
# этого, считаем следом выхода из сеанса или выключения, а не решением
# человека «закрыть всё». Таймер снимает раз в 2 минуты, так что 10 минут —
# это примерно пять наблюдений подряд без единого окна.
SHORT_EMPTY_SECONDS = 600


@dataclass
class Entry:
    id: str
    first_seen: float
    last_seen: float
    observations: int
    boot_id: str
    key: list
    snapshot: dict
    path: Path | None = field(default=None, repr=False)

    @classmethod
    def from_dict(cls, data: dict, path: Path | None = None) -> "Entry":
        return cls(id=data["id"], first_seen=float(data["first_seen"]), last_seen=float(data["last_seen"]),
                   observations=int(data.get("observations", 1)), boot_id=data.get("boot_id", "unknown"),
                   key=data.get("key", []), snapshot=data["snapshot"], path=path)

    def to_dict(self) -> dict:
        return {"id": self.id, "first_seen": self.first_seen, "last_seen": self.last_seen,
                "observations": self.observations, "boot_id": self.boot_id, "key": self.key,
                "snapshot": self.snapshot}

    @property
    def is_empty(self) -> bool:
        return not any(w["tabs"] for w in self.snapshot.get("windows", []))

    @property
    def duration(self) -> float:
        return self.last_seen - self.first_seen

    def claude_tabs(self) -> list[dict]:
        return claude_tabs(self.snapshot)

    def window_count(self) -> int:
        return sum(1 for w in self.snapshot.get("windows", []) if w["tabs"])

    def tab_count(self) -> int:
        """Вкладок Konsole (поделённая на панели вкладка считается одной)."""
        return sum(len(window_tabs(w)) for w in self.snapshot.get("windows", []))

    def pane_count(self) -> int:
        return sum(len(w["tabs"]) for w in self.snapshot.get("windows", []))


def restorable(entry: Entry, live_ids: set[str]) -> list[dict]:
    """Сессии Claude из снимка, которые сейчас не работают (их и есть смысл открывать)."""
    seen: set[str] = set()
    result = []
    for t in entry.claude_tabs():
        sid = t["session_id"]
        if sid in live_ids or sid in seen:
            continue
        seen.add(sid)
        result.append(t)
    return result


def last_real(boot_entries: list[Entry]) -> Entry | None:
    """Последнее содержательное состояние загрузки.

    Короткий пустой хвост (выход из сеанса закрывает все окна разом)
    пропускается. Долгий пустой хвост означает, что человек сам всё закрыл и
    так работал: тогда предлагать нечего.
    """
    for e in reversed(boot_entries):
        if e.is_empty:
            if e.duration >= SHORT_EMPTY_SECONDS:
                return None
            continue
        return e
    return None


@dataclass
class Pin:
    """Снимок, который человек закрепил командой claude-tabs pin перед
    плановой перезагрузкой. Действует, пока его не восстановили целиком, не
    отклонили, не сняли и не заменили новым закреплением — независимо от того,
    сколько перезагрузок прошло."""
    entry: Entry
    at: float
    boot_id: str


@dataclass
class Choice:
    entry: Entry | None
    restorable: list[dict]
    source: str | None  # "pinned" | "previous-boot" | "current-boot"
    alternatives: list[tuple[Entry, int, str]] = field(default_factory=list)
    # При закреплении: сессии из обычного выбора, которых нет в закреплённом
    # снимке (открытые уже после закрепления), и сама запись, откуда они.
    extra: list[dict] = field(default_factory=list)
    base: Entry | None = None
    pinned_at: float | None = None


def is_resolved(entry: Entry, resolved) -> bool:
    """Снимок считается разобранным (восстановлен или отклонён), только пока
    его не наблюдали заново: если тот же состав снова открыт и таймер обновил
    запись, пометка больше не действует, иначе после следующей аварии эти
    сессии не были бы предложены."""
    if isinstance(resolved, dict):
        mark = resolved.get(entry.id)
        if not mark:
            return False
        return entry.last_seen <= float(mark.get("at", 0)) + 1
    return entry.id in resolved


def _by_boot(entries: list[Entry]) -> dict[str, list[Entry]]:
    groups: dict[str, list[Entry]] = {}
    for e in entries:  # entries уже по времени, порядок загрузок сохраняется
        groups.setdefault(e.boot_id, []).append(e)
    return groups


def choose(entries: list[Entry], live_ids: set[str], current_boot: str,
           resolved, now: float | None = None, pin: Pin | None = None) -> Choice:
    """Какой снимок предложить по умолчанию.

    1. Последнее содержательное состояние самой свежей предыдущей загрузки,
       если там есть неоткрытые сессии и вы его ещё не восстанавливали и не
       отклоняли. Это главный случай: «до перезагрузки было открыто вот это».
    2. Иначе — последнее непустое состояние текущей загрузки, если в нём есть
       неработающие сессии (случай «упала сама Konsole»).
    Более старые неразобранные снимки возвращаются как подсказки, но сами по
    умолчанию не предлагаются.

    Закреплённый снимок (claude-tabs pin) важнее обоих правил: человек сам
    сказал «вот это открыть». Но сессии, открытые уже после закрепления, тоже не
    теряются: всё, что обычный выбор предложил бы сверх закреплённого,
    добавляется к нему (поле extra).
    """
    now = time.time() if now is None else now
    groups = _by_boot(entries)
    order = list(groups)
    previous = [b for b in order if b != current_boot]
    default: Entry | None = None
    source = None
    alternatives: list[tuple[Entry, int, str]] = []

    # Загрузка, где Claude не открывали ни разу (короткая загрузка между двумя
    # авариями, вход без Konsole), прозрачна: смотрим сквозь неё глубже.
    # Останавливает поиск первая загрузка, где Claude был.
    stop = len(previous)
    for i in range(len(previous) - 1, -1, -1):
        boot_entries = groups[previous[i]]
        if not any(e.claude_tabs() for e in boot_entries):
            continue
        stop = i
        e = last_real(boot_entries)
        if e and not is_resolved(e, resolved) and restorable(e, live_ids):
            default, source = e, "previous-boot"
        break
    if previous:
        for b in reversed(previous[:stop][-3:]):
            older = last_real(groups[b])
            if older and not is_resolved(older, resolved) and now - older.last_seen < 7 * 86400:
                n = len(restorable(older, live_ids))
                if n:
                    alternatives.append((older, n, "более ранняя загрузка"))

    current = [e for e in groups.get(current_boot, []) if not e.is_empty]
    if current:
        c0 = current[-1]
        n = len(restorable(c0, live_ids)) if not is_resolved(c0, resolved) else 0
        if n:
            if default is None:
                default, source = c0, "current-boot"
            else:
                alternatives.insert(0, (c0, n, "текущая загрузка"))

    if pin is not None:
        pinned = restorable(pin.entry, live_ids)
        if pinned:
            ids = {t["session_id"] for t in pinned} | {t["session_id"] for t in pin.entry.claude_tabs()}
            extra = [t for t in (restorable(default, live_ids) if default else []) if t["session_id"] not in ids]
            return Choice(pin.entry, pinned + extra, "pinned", alternatives, extra, default, pin.at)

    return Choice(default, restorable(default, live_ids) if default else [], source, alternatives)


class Store:
    def __init__(self, paths: Paths):
        self.paths = paths

    def entries(self) -> list[Entry]:
        result = []
        try:
            files = sorted(self.paths.history_dir.glob("*.json"))
        except OSError:
            files = []
        for path in files:
            try:
                result.append(Entry.from_dict(json.loads(path.read_text()), path))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                LOG.warning("история: повреждённый файл %s пропущен: %s", path.name, exc)
        result.sort(key=lambda e: (e.first_seen, e.id))
        return result

    def get(self, entry_id: str) -> Entry | None:
        for e in self.entries():
            if e.id == entry_id:
                return e
        return None

    def record(self, snapshot: dict) -> tuple[Entry, bool]:
        """Записать наблюдение. Тот же состав в той же загрузке обновляет
        последнюю запись целиком (флаги, папки, состояние, текущая вкладка);
        новый состав создаёт новую запись."""
        key = composition(snapshot)
        entries = self.entries()
        last = entries[-1] if entries else None
        now = snapshot["taken_at"]
        if last and last.boot_id == snapshot["boot_id"] and last.key == key and last.path:
            last.last_seen = now
            last.observations += 1
            last.snapshot = snapshot
            atomic_write_json(last.path, last.to_dict())
            return last, False
        base = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        entry_id, n = base, 1
        while (self.paths.history_dir / f"{entry_id}.json").exists():
            entry_id = f"{base}-{n}"
            n += 1
        entry = Entry(entry_id, now, now, 1, snapshot["boot_id"], key, snapshot,
                      self.paths.history_dir / f"{entry_id}.json")
        atomic_write_json(entry.path, entry.to_dict())
        return entry, True

    def resolved(self) -> dict[str, dict]:
        try:
            data = json.loads(self.paths.resolved_file.read_text())
            return dict(data.get("entries", {}))
        except (OSError, ValueError, AttributeError):
            return {}

    def mark_resolved(self, entry_ids: list[str], how: str) -> None:
        data = self.resolved()
        for eid in entry_ids:
            data[eid] = {"how": how, "at": time.time()}
        atomic_write_json(self.paths.resolved_file, {"entries": data})

    def pinned(self) -> Pin | None:
        try:
            data = json.loads(self.paths.pinned_file.read_text())
            return Pin(Entry.from_dict(data["entry"]), float(data["at"]), str(data.get("boot_id", "unknown")))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.warning("закрепление: повреждённый файл %s не учтён: %s", self.paths.pinned_file, exc)
            return None

    def pin(self, entry: Entry, boot_id: str, now: float | None = None) -> Pin:
        now = time.time() if now is None else now
        atomic_write_json(self.paths.pinned_file, {"entry": entry.to_dict(), "at": now, "boot_id": boot_id})
        return Pin(entry, now, boot_id)

    def unpin(self, why: str, only_at: float | None = None) -> bool:
        """Снять закрепление. only_at — снять, только если это то самое
        закрепление (по времени): уведомление могло висеть, пока человек
        закрепил новое состояние, и отказ от старого не должен стирать новое."""
        if only_at is not None:
            pin = self.pinned()
            if pin is None or abs(pin.at - only_at) > 1e-6:
                LOG.info("закрепление не снято: оно уже заменено новым (%s)", why)
                return False
        try:
            self.paths.pinned_file.unlink()
        except FileNotFoundError:
            return False
        LOG.info("закрепление снято: %s", why)
        return True

    def attempted(self) -> dict[str, dict]:
        """Какие снимки уже восстанавливали: номер → {"at": время, "boot": загрузка}."""
        try:
            data = json.loads(self.paths.attempts_file.read_text())
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}

    def attempted_in_boot(self, entry_id: str, boot_id: str) -> bool:
        """Восстанавливали ли этот снимок в текущей загрузке. Оболочки, открытые
        в прошлой загрузке, погибли вместе с ней, поэтому метка из другой
        загрузки оболочки не отменяет."""
        return self.attempted().get(entry_id, {}).get("boot") == boot_id

    def mark_attempted(self, entry_id: str, boot_id: str) -> None:
        data = self.attempted()
        data[entry_id] = {"at": time.time(), "boot": boot_id}
        atomic_write_json(self.paths.attempts_file, data)

    def prune(self, now: float | None = None, keep_days: int = 14, keep_min: int = 30, keep_boots: int = 5) -> int:
        now = time.time() if now is None else now
        entries = self.entries()
        keep = {e.id for e in entries[-keep_min:]}
        pin = self.pinned()
        if pin:
            keep.add(pin.entry.id)
        keep |= {e.id for e in entries if e.last_seen >= now - keep_days * 86400}
        groups = _by_boot(entries)
        for boot in list(groups)[-keep_boots:]:
            keep.add(groups[boot][-1].id)
            lr = last_real(groups[boot])
            if lr:
                keep.add(lr.id)
        removed = 0
        for e in entries:
            if e.id not in keep and e.path:
                try:
                    e.path.unlink()
                    removed += 1
                except OSError as exc:
                    LOG.warning("история: не удалось удалить %s: %s", e.path, exc)
        try:
            for plan in self.paths.launch_dir.glob("*"):
                if plan.stat().st_mtime < now - 7 * 86400:
                    plan.unlink()
        except OSError:
            pass
        if removed:
            existing = {e.id for e in self.entries()}
            res = {k: v for k, v in self.resolved().items() if k in existing}
            atomic_write_json(self.paths.resolved_file, {"entries": res})
            LOG.debug("история: удалено старых записей: %s", removed)
        return removed
