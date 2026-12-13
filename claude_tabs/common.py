"""Пути, журнал, блокировки и надёжная запись файлов."""
from __future__ import annotations

import fcntl
import json
import logging
import logging.handlers
import os
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger("claude_tabs")
TRUTHY = {"1", "true", "yes", "on", "да"}


@dataclass(frozen=True)
class Paths:
    """Все места на диске, с которыми работает программа.

    Переменные окружения позволяют подменить их в тестах и при отладке:
    CLAUDE_CONFIG_DIR (как у самого Claude Code), CLAUDE_TABS_STATE_DIR,
    CLAUDE_TABS_CONFIG_DIR.
    """

    claude_dir: Path
    state_dir: Path
    config_dir: Path

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Paths":
        env = dict(os.environ) if env is None else env
        home = Path(env.get("HOME") or Path.home())
        claude = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
        state = env.get("CLAUDE_TABS_STATE_DIR") or (
            Path(env.get("XDG_STATE_HOME") or home / ".local" / "state") / "claude-tabs")
        config = env.get("CLAUDE_TABS_CONFIG_DIR") or (
            Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "claude-tabs")
        return cls(claude, Path(state), Path(config))

    @property
    def sessions_dir(self) -> Path:
        return self.claude_dir / "sessions"

    @property
    def history_dir(self) -> Path:
        return self.state_dir / "history"

    @property
    def launch_dir(self) -> Path:
        return self.state_dir / "launch"

    @property
    def resolved_file(self) -> Path:
        return self.state_dir / "resolved.json"

    @property
    def pinned_file(self) -> Path:
        """Снимок, закреплённый командой claude-tabs pin (полная копия записи)."""
        return self.state_dir / "pinned.json"

    @property
    def taken_file(self) -> Path:
        """Сессии, забранные в другой терминал (claude-tabs take): место и как открыть."""
        return self.state_dir / "taken.json"

    @property
    def attempts_file(self) -> Path:
        """Какие снимки уже восстанавливали хотя бы раз (чтобы не открывать оболочки повторно)."""
        return self.state_dir / "attempts.json"

    @property
    def restore_lock(self) -> Path:
        return self.state_dir / "restore.lock"

    @property
    def save_lock(self) -> Path:
        return self.state_dir / "save.lock"

    @property
    def prompt_lock(self) -> Path:
        return self.state_dir / "prompt.lock"

    @property
    def log_file(self) -> Path:
        return self.state_dir / "claude-tabs.log"

    @property
    def debug_log(self) -> Path:
        return self.state_dir / "debug.log"

    @property
    def debug_flag(self) -> Path:
        return self.config_dir / "debug"


def debug_requested(paths: Paths, cli_flag: bool) -> bool:
    """Отладка включается ключом --debug, переменной CLAUDE_TABS_DEBUG=1
    или файлом-флагом (его создаёт команда «claude-tabs debug on»)."""
    env = os.environ.get("CLAUDE_TABS_DEBUG", "").strip().lower()
    return cli_flag or env in TRUTHY or paths.debug_flag.exists()


def setup_logging(paths: Paths, debug: bool, quiet: bool = False) -> None:
    LOG.setLevel(logging.DEBUG)
    LOG.propagate = False
    for handler in list(LOG.handlers):
        LOG.removeHandler(handler)
    fmt = logging.Formatter("%(asctime)s [%(process)d] %(levelname)s %(message)s")
    try:
        paths.state_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            paths.log_file, maxBytes=1_000_000, backupCount=2, encoding="utf-8", errors="backslashreplace")
        fh.setLevel(logging.INFO)
        fh.setFormatter(fmt)
        LOG.addHandler(fh)
        if debug:
            dh = logging.handlers.RotatingFileHandler(
                paths.debug_log, maxBytes=5_000_000, backupCount=2, encoding="utf-8", errors="backslashreplace")
            dh.setLevel(logging.DEBUG)
            dh.setFormatter(fmt)
            LOG.addHandler(dh)
    except OSError as exc:  # журнал не должен ронять основную работу
        print(f"claude-tabs: журнал недоступен: {exc}", file=sys.stderr)
    sh = logging.StreamHandler(sys.stderr)
    if debug:
        sh.setLevel(logging.DEBUG)
        sh.setFormatter(logging.Formatter("[отладка] %(message)s"))
    else:
        sh.setLevel(logging.ERROR if quiet else logging.WARNING)
        sh.setFormatter(logging.Formatter("claude-tabs: %(message)s"))
    LOG.addHandler(sh)


def dump_json(data) -> str:
    """JSON для записи на диск. Аргументы процессов читаются из /proc с
    surrogateescape: байт не из UTF-8 (имя файла из архива Windows) становится
    «суррогатом», которого в UTF-8 нет, и обычная запись падала бы — вместе со
    всем снимком. Такой текст пишется с экранированием \\uXXXX (только ASCII) и
    при чтении json.loads возвращает те же суррогаты, то есть исходные байты."""
    text = json.dumps(data, ensure_ascii=False, indent=1)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(data, ensure_ascii=True, indent=1)
    return text


def atomic_write_json(path: Path, data) -> None:
    """Записать файл так, чтобы он пережил аварийное выключение.

    Пишем во временный файл рядом, сбрасываем его на диск (fsync), атомарно
    подменяем, затем сбрасываем запись каталога. Без последнего шага паника
    ядра сразу после rename может оставить старую версию или пустоту.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(dump_json(data))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


class FileLock:
    """Исключающая блокировка на файле (flock). Снимается и при гибели процесса."""

    def __init__(self, path: Path):
        self.path = path
        self.fd: int | None = None

    def acquire(self, blocking: bool = False, timeout: float | None = None) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                if deadline is None or time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(0.2)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()

    @staticmethod
    def held(path: Path) -> bool:
        """Держит ли блокировку кто-то другой прямо сейчас."""
        try:
            fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)


def fmt_time(ts: float | None) -> str:
    if not ts:
        return "—"
    lt = time.localtime(ts)
    if time.strftime("%Y%m%d", lt) == time.strftime("%Y%m%d"):
        return time.strftime("сегодня %H:%M", lt)
    return time.strftime("%d.%m.%Y %H:%M", lt)


def plain(text: str | None) -> str:
    """Текст, который можно показать в терминале: без управляющих символов
    (названия сессий Claude составляет по тексту разговора, и они не должны
    управлять терминалом); переводы строки и табуляции — пробелы."""
    out = []
    for ch in text or "":
        if ch in "\n\r\t":
            out.append(" ")
        elif not unicodedata.category(ch).startswith("C"):
            out.append(ch)
    return " ".join("".join(out).split())


def text_width(text: str) -> int:
    """Сколько знакомест займёт текст в терминале."""
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def fit(text: str, width: int) -> str:
    """Обрезать или дополнить пробелами ровно до width знакомест."""
    if text_width(text) > width:
        cut = ""
        for ch in text:
            if text_width(cut + ch) > width - 1:
                break
            cut += ch
        text = cut.rstrip() + "…"
    return text + " " * (width - text_width(text))


def short_path(path: str | None) -> str:
    if not path:
        return "?"
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~" + path[len(home):]
    return path


def plural(n: int, one: str, few: str, many: str) -> str:
    """Русское согласование числа: 1 сессия, 2 сессии, 5 сессий."""
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        word = one
    elif 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        word = few
    else:
        word = many
    return f"{n} {word}"
