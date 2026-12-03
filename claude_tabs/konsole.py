"""Разговор с Konsole по D-Bus через qdbus6.

Используются только «безопасные» методы: чтение списка окон и вкладок,
номеров процессов, профиля и заголовка, переключение текущей вкладки.
Методы, печатающие текст во вкладку (runCommand, sendText), в Konsole 25.12
по умолчанию отключены для вызовов по D-Bus (настройка
EnableSecuritySensitiveDBusAPI), и программа на них не опирается.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import time

from .common import LOG

PREFIX = "org.kde.konsole-"


class DBusError(RuntimeError):
    pass


def find_qdbus() -> str | None:
    for name in ("qdbus6", "qdbus-qt6", "qdbus"):
        path = shutil.which(name)
        if path:
            return path
    return None


class KonsoleBus:
    def __init__(self, qdbus: str | None = None, timeout: float = 5.0, runner=subprocess.run):
        self.qdbus = qdbus or find_qdbus()
        if not self.qdbus:
            raise DBusError("не найдена программа qdbus6 (пакет qt6-tools или qdbus-qt6)")
        self.timeout = timeout
        self.runner = runner

    def call(self, *args: str) -> str:
        cmd = [self.qdbus, *args]
        try:
            res = self.runner(cmd, capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise DBusError(f"нет ответа за {self.timeout:g} с: {' '.join(args) or 'список служб'}") from exc
        except OSError as exc:
            raise DBusError(f"не удалось запустить {self.qdbus}: {exc}") from exc
        shown = (res.stdout.strip() or res.stderr.strip()).replace("\n", " ")
        LOG.debug("D-Bus %s → код %s: %s", " ".join(args) or "(список служб)", res.returncode, shown[:300])
        if res.returncode != 0:
            raise DBusError(f"{' '.join(args) or 'список служб'}: {res.stderr.strip() or 'ошибка'}")
        return res.stdout

    def services(self) -> list[str]:
        out = self.call()
        return sorted({s.strip() for s in out.split() if s.strip().startswith(PREFIX)})

    def windows(self, service: str) -> list[str]:
        out = self.call(service)
        paths = [l.strip() for l in out.splitlines() if re.fullmatch(r"/Windows/\d+", l.strip())]
        return sorted(paths, key=lambda p: int(p.rsplit("/", 1)[1]))

    def session_list(self, service: str, window: str) -> list[str]:
        return self.call(service, window, "org.kde.konsole.Window.sessionList").split()

    def current_session(self, service: str, window: str) -> str:
        return self.call(service, window, "org.kde.konsole.Window.currentSession").strip()

    def set_current_session(self, service: str, window: str, session: str) -> None:
        self.call(service, window, "org.kde.konsole.Window.setCurrentSession", str(session))

    def _session(self, service: str, session: str, method: str, *args: str) -> str:
        return self.call(service, f"/Sessions/{session}", f"org.kde.konsole.Session.{method}", *args).strip()

    def session_info(self, service: str, session: str) -> dict:
        try:
            shell_pid = int(self._session(service, session, "processId"))
            fg_pid = int(self._session(service, session, "foregroundProcessId"))
        except ValueError as exc:
            raise DBusError(f"вкладка {session}: непонятный номер процесса") from exc
        return {
            "konsole_session": str(session),
            "shell_pid": shell_pid,
            "fg_pid": fg_pid,
            "profile": self._session(service, session, "profile"),
            "title": self._session(service, session, "title", "1"),
        }

    def wait_for_window(self, pid: int, timeout: float = 20.0) -> tuple[str, str] | None:
        """Дождаться, пока только что запущенный «konsole --separate» поднимет окно."""
        service = f"{PREFIX}{pid}"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                wins = self.windows(service)
                if wins:
                    return service, wins[0]
            except DBusError:
                pass
            time.sleep(0.2)
        return None
