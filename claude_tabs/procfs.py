"""Чтение /proc и реестра работающих сессий Claude Code (~/.claude/sessions)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .common import LOG


@dataclass
class ProcStat:
    pid: int
    ppid: int
    state: str
    start: str  # поле 22 /proc/<pid>/stat: время старта в тиках от загрузки
    pgrp: int = 0  # поле 5: группа процессов (у конвейера оболочки она общая)


class ProcFS:
    """Тонкая обёртка над /proc; корень подменяется в тестах."""

    def __init__(self, root: str | Path = "/proc"):
        self.root = Path(root)

    def stat(self, pid: int) -> ProcStat | None:
        try:
            data = (self.root / str(pid) / "stat").read_text()
            rest = data.rsplit(")", 1)[1].split()
            return ProcStat(pid=pid, ppid=int(rest[1]), state=rest[0], start=rest[19], pgrp=int(rest[2]))
        except (OSError, IndexError, ValueError):
            return None

    def cmdline(self, pid: int) -> list[str]:
        try:
            raw = (self.root / str(pid) / "cmdline").read_bytes()
        except OSError:
            return []
        # Аргументы завершаются нулевым байтом; пустые аргументы (ssh -i '' host)
        # тоже значимы, поэтому отрезается только последний разделитель.
        if not raw:
            return []
        if raw.endswith(b"\0"):
            raw = raw[:-1]
        return [a.decode("utf-8", "surrogateescape") for a in raw.split(b"\0")]

    def comm(self, pid: int) -> str | None:
        """Имя процесса: у программы — имя запущенного файла, у сценария с #! —
        имя сценария (ядро обрезает до 15 знаков)."""
        try:
            return (self.root / str(pid) / "comm").read_bytes().rstrip(b"\n").decode("utf-8", "surrogateescape")
        except OSError:
            return None

    def exe(self, pid: int) -> str | None:
        return self._link(pid, "exe")

    def fd_target(self, pid: int, fd: int) -> str | None:
        return self._link(pid, f"fd/{fd}")

    def namespace(self, pid: int, kind: str) -> str | None:
        return self._link(pid, f"ns/{kind}")

    def uid(self, pid: int) -> int | None:
        try:
            return (self.root / str(pid)).stat().st_uid
        except OSError:
            return None

    def environ(self, pid: int) -> dict[str, str] | None:
        try:
            raw = (self.root / str(pid) / "environ").read_bytes()
        except OSError:
            return None
        env = {}
        for item in raw.split(b"\0"):
            key, sep, value = item.partition(b"=")
            if sep:
                env[key.decode("utf-8", "surrogateescape")] = value.decode("utf-8", "surrogateescape")
        return env

    def _link(self, pid: int, name: str) -> str | None:
        try:
            return os.readlink(self.root / str(pid) / name)
        except OSError:
            return None

    def cwd(self, pid: int) -> str | None:
        try:
            return os.readlink(self.root / str(pid) / "cwd")
        except OSError:
            return None

    def pids(self) -> list[int]:
        try:
            return [int(n) for n in os.listdir(self.root) if n.isdigit()]
        except OSError:
            return []

    def ppid_map(self) -> dict[int, int]:
        result = {}
        for pid in self.pids():
            st = self.stat(pid)
            if st:
                result[pid] = st.ppid
        return result

    def pid_namespace(self) -> str | None:
        try:
            return os.readlink(self.root / "self" / "ns" / "pid")
        except OSError:
            return None

    def boot_id(self) -> str:
        try:
            return (self.root / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
        except OSError:
            return "unknown"


@dataclass
class ClaudeSession:
    pid: int
    session_id: str
    cwd: str
    name: str | None = None
    status: str | None = None
    kind: str | None = None
    job_id: str | None = None
    started_at: float | None = None
    raw: dict = field(default_factory=dict, repr=False)


def looks_like_claude(argv: list[str]) -> bool:
    """Похож ли процесс на Claude Code: «claude», «…/bin/claude», «…/claude/versions/2.1.335»."""
    if not argv:
        return False
    exe = argv[0]
    return os.path.basename(exe) == "claude" or "/claude/" in exe


def _other_namespace(domain, proc: ProcFS) -> bool:
    own = proc.pid_namespace()
    return bool(own) and isinstance(domain, str) and not domain.endswith(own)


def _may_be_live(path: Path, proc: ProcFS) -> bool:
    """Может ли неразобранная запись реестра принадлежать работающему Claude, а не
    остаться от прежнего процесса с тем же номером."""
    if not (path.stem.isascii() and path.stem.isdigit()) or not looks_like_claude(proc.cmdline(int(path.stem))):
        return False
    try:
        data = json.loads(path.read_text())
        start, domain = data.get("procStart"), data.get("pidDomain")
    except (OSError, ValueError, AttributeError):
        return True
    if _other_namespace(domain, proc):
        return False
    st = proc.stat(int(path.stem))
    return start is None or st is None or str(start) == st.start


def live_sessions(sessions_dir: Path, proc: ProcFS, unreadable: list | None = None) -> list[ClaudeSession]:
    """Сессии Claude Code, чьи процессы действительно живы.

    Живость — не «процесс с таким номером существует», а совпадение времени
    старта процесса (procStart) с /proc: номер мог достаться другому процессу,
    а файлы реестра после аварии остаются лежать до следующего запуска Claude.
    В unreadable попадают процессы Claude, которые живы, но чью запись разобрать
    не удалось (0 — не прочитан весь реестр): какая у них сессия, неизвестно.
    """
    unreadable = [] if unreadable is None else unreadable
    found: list[ClaudeSession] = []
    try:
        files = sorted(sessions_dir / n for n in os.listdir(sessions_dir) if n.endswith(".json"))
    except FileNotFoundError:
        files = []
    except OSError as exc:
        LOG.warning("реестр Claude не прочитан: %s", exc)
        unreadable.append(0)
        files = []
    for path in files:
        try:
            data = json.loads(path.read_text())
            pid = int(data["pid"])
            sid = str(data["sessionId"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.debug("реестр: пропускаю %s: %s", path.name, exc)
            if not isinstance(exc, FileNotFoundError) and _may_be_live(path, proc):
                unreadable.append(int(path.stem))
            continue
        domain = data.get("pidDomain")
        if _other_namespace(domain, proc):
            LOG.debug("реестр: %s из другого пространства процессов (%s), не сужу о нём", path.name, domain)
            continue
        st = proc.stat(pid)
        if st is None:
            LOG.debug("реестр: процесса %s нет, сессия %s не работает", pid, sid)
            continue
        if str(data.get("procStart")) != st.start:
            LOG.debug("реестр: номер %s занят другим процессом (старт %s вместо %s)", pid, st.start, data.get("procStart"))
            continue
        if st.state in ("Z", "X"):
            continue
        if not looks_like_claude(proc.cmdline(pid)):
            LOG.debug("реестр: процесс %s не похож на Claude: %s", pid, proc.cmdline(pid)[:1])
            continue
        started = data.get("startedAt")
        found.append(ClaudeSession(
            pid=pid, session_id=sid, cwd=str(data.get("cwd") or ""),
            name=data.get("name"), status=data.get("status"), kind=data.get("kind"),
            job_id=data.get("jobId"),
            started_at=(started / 1000.0) if isinstance(started, (int, float)) else None,
            raw=data))
    return found
