"""Уведомление с кнопками: показать и дождаться ответа.

Почему не notify-send. Ubuntu держит его под правилом AppArmor
(/etc/apparmor.d/notify-send): показать уведомление можно, а узнать, умеет ли сервер
кнопки, и получить ответ — нельзя. notify-send тогда показывает уведомление без кнопок
и ждёт вечно. Почему не gdbus и не qdbus6: Plasma закрывает уведомление с кнопками,
как только отключится тот, кто его послал, а они отключаются сразу после вызова.

Поэтому здесь одно соединение с сеансовой шиной D-Bus от показа до ответа и ровно
столько её протокола, сколько для этого нужно.
"""
from __future__ import annotations

import os
import socket
import struct
import time
from collections import deque
from contextlib import contextmanager
from urllib.parse import unquote

from .common import LOG

NAME = "org.freedesktop.Notifications"
PATH = "/org/freedesktop/Notifications"
DBUS = "org.freedesktop.DBus"
CALL, REPLY, ERROR, SIGNAL = 1, 2, 3, 4
# Срок на показ, целиком. При входе в систему сервер уведомлений может ещё
# запускаться: шина ждёт его сама.
REPLY_WAIT = 60.0
# Ответ не того вида, что обещан протоколом, разобрать нельзя.
_MALFORMED = (struct.error, IndexError, ValueError)


class NotifyError(RuntimeError):
    """Уведомление показать не удалось."""


class Writer:
    """Тело сообщения D-Bus; всё выравнивается от его начала."""

    def __init__(self):
        self.data = bytearray()

    def align(self, n: int) -> Writer:
        self.data += b"\0" * (-len(self.data) % n)
        return self

    def u32(self, value: int) -> Writer:
        self.align(4).data.extend(struct.pack("<I", value))
        return self

    def string(self, value: str) -> Writer:
        # D-Bus принимает только верный UTF-8 без нулей, а имя файла может быть любым.
        raw = value.encode("utf-8", "replace").replace(b"\0", b"?")
        self.u32(len(raw)).data.extend(raw + b"\0")
        return self

    def signature(self, value: str) -> Writer:
        self.data += bytes([len(value)]) + value.encode() + b"\0"
        return self

    @contextmanager
    def array(self, align: int):
        self.u32(0)
        at = len(self.data)
        self.align(align)
        start = len(self.data)
        yield self
        self.data[at - 4:at] = struct.pack("<I", len(self.data) - start)


class Reader:
    def __init__(self, data: bytes, order: str, pos: int = 0):
        self.data, self.order, self.pos = data, order, pos

    def align(self, n: int) -> None:
        self.pos += -self.pos % n

    def u32(self) -> int:
        self.align(4)
        self.pos += 4
        return struct.unpack_from(self.order + "I", self.data, self.pos - 4)[0]

    def string(self) -> str:
        n = self.u32()
        self.pos += n + 1
        return self.data[self.pos - n - 1:self.pos - 1].decode("utf-8", "replace")

    def strings(self) -> list[str]:
        end = self.u32() + self.pos
        out = []
        while self.pos < end:
            out.append(self.string())
        return out

    def signature(self) -> str:
        n = self.data[self.pos]
        self.pos += n + 2
        return self.data[self.pos - n - 1:self.pos - 1].decode()


class Message:
    def __init__(self, data: bytes, order: str, body_at: int, fields_end: int):
        self.kind, self.serial = data[1], struct.unpack_from(order + "I", data, 8)[0]
        fields: dict[int, object] = {}
        r = Reader(data, order, 16)
        while r.pos < fields_end:
            r.align(8)
            code = data[r.pos]
            r.pos += 1
            kind = r.signature()
            if kind not in ("s", "o", "g", "u"):
                break                       # длины незнакомого поля не узнать; без нужных полей сообщение не подойдёт
            fields[code] = r.u32() if kind == "u" else r.signature() if kind == "g" else r.string()
        self.interface, self.member = fields.get(2), fields.get(3)
        self.error, self.reply_to, self.sender = fields.get(4), fields.get(5), fields.get(7)
        self.signature = fields.get(8, "")
        self.body = Reader(data[body_at:], order)


class Bus:
    """Соединение с шиной D-Bus. timeout — срок на всё, пока его не снимет wait_forever."""

    def __init__(self, address: str, timeout: float | None = None):
        self.deadline = None if timeout is None else time.monotonic() + timeout
        self.signals: deque[Message] = deque()    # пришли, пока ждали ответа на вызов
        self.sock = _connect(address, self._left)
        try:
            self.buf, self.serial = b"", 0
            self.sock.sendall(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
            while b"\r\n" not in self.buf:
                self._fill()
            if not self.buf.startswith(b"OK "):
                raise NotifyError(f"шина D-Bus не приняла соединение: {self.buf[:80]!r}")
            self.buf = b""
            self.sock.sendall(b"BEGIN\r\n")
            self.call(DBUS, "/org/freedesktop/DBus", DBUS, "Hello")
        except BaseException:
            self.close()
            raise

    def wait_forever(self) -> None:
        self.deadline = None
        self.sock.settimeout(None)

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)   # иначе поток, ждущий чтения, держал бы соединение
        except OSError:
            pass
        self.sock.close()

    def _left(self) -> float | None:
        """Сколько осталось до срока; он общий, и поток чужих сообщений его не продлевает."""
        if self.deadline is None:
            return None
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("шина D-Bus не ответила вовремя")
        return left

    def _fill(self) -> None:
        self.sock.settimeout(self._left())
        data = self.sock.recv(65536)
        if not data:
            raise EOFError("шина D-Bus закрыла соединение")
        self.buf += data

    def send(self, kind: int, *, path=None, interface=None, member=None, error=None, reply_to=None,
             destination=None, signature=None, body: Writer | None = None) -> int:
        self.serial += 1
        payload = bytes(body.data) if body else b""
        w = Writer()
        w.data += struct.pack("<cBBBII", b"l", kind, 0, 1, len(payload), self.serial)
        with w.array(8):
            for code, sig, value in ((1, "o", path), (2, "s", interface), (3, "s", member), (4, "s", error),
                                     (5, "u", reply_to), (6, "s", destination), (8, "g", signature)):
                if value is not None:
                    w.align(8).data.append(code)
                    w.signature(sig)
                    {"u": w.u32, "g": w.signature}.get(sig, w.string)(value)
        self.sock.settimeout(self._left())
        self.sock.sendall(bytes(w.align(8).data) + payload)
        return self.serial

    def read(self) -> Message:
        while len(self.buf) < 16:
            self._fill()
        order = "<" if self.buf[:1] == b"l" else ">"
        body_len, _serial, fields_len = struct.unpack_from(order + "III", self.buf, 4)
        fields_end = 16 + fields_len
        body_at = fields_end + -fields_end % 8
        while len(self.buf) < body_at + body_len:
            self._fill()
        data, self.buf = self.buf[:body_at + body_len], self.buf[body_at + body_len:]
        return Message(data, order, body_at, fields_end)

    def next_signal(self) -> Message:
        while not self.signals:
            m = self.read()
            if m.kind == SIGNAL:
                self.signals.append(m)
        return self.signals.popleft()

    def call(self, destination: str, path: str, interface: str, member: str, signature: str | None = None,
             body: Writer | None = None) -> Message:
        serial = self.send(CALL, destination=destination, path=path, interface=interface, member=member,
                           signature=signature, body=body)
        while True:
            m = self.read()
            if m.reply_to == serial and m.kind == ERROR:
                raise NotifyError(f"{member}: {m.error}")
            if m.reply_to == serial and m.kind == REPLY:
                return m
            if m.kind == SIGNAL:
                self.signals.append(m)


def _connect(address: str, left) -> socket.socket:
    """В адресе шины бывает несколько мест через «;»: подходит первое, где отвечают."""
    failure: Exception = NotifyError(f"непонятный адрес шины D-Bus: {address}")
    for path in _socket_paths(address):
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.settimeout(left())
            sock.connect(path)
            return sock
        except OSError as exc:
            sock.close()
            failure = exc
    raise failure


def _socket_paths(address: str) -> list[str]:
    paths = []
    for one in address.split(";"):
        kind, _, rest = one.partition(":")
        params = dict(p.partition("=")[::2] for p in rest.split(","))
        if kind == "unix" and "path" in params:
            paths.append(unquote(params["path"]))
        elif kind == "unix" and "abstract" in params:
            paths.append("\0" + unquote(params["abstract"]))
    return paths


def _session_bus() -> str:
    # CLAUDE_TABS_NOTIFY_BUS — только для сквозной проверки: своя шина вместо настоящих уведомлений.
    return (os.environ.get("CLAUDE_TABS_NOTIFY_BUS") or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
            or f"unix:path=/run/user/{os.getuid()}/bus")


def ask_with_buttons(summary: str, body: str, buttons: list[tuple[str, str]], *, address: str | None = None) -> str | None:
    """Показать срочное уведомление (Plasma держит его, пока не ответят) и вернуть
    имя нажатой кнопки или None, если его закрыли без выбора. buttons — пары
    (имя, надпись). Если показать не удалось — NotifyError."""
    bus = None
    try:
        bus = Bus(address or _session_bus(), REPLY_WAIT)
        # Без кнопок такое уведомление висело бы, не давая ни ответить, ни узнать команду.
        caps = bus.call(NAME, PATH, NAME, "GetCapabilities")
        if caps.signature != "as" or not caps.sender or "actions" not in caps.body.strings():
            raise NotifyError("сервер уведомлений не умеет показывать кнопки")
        # Дальше — только с тем соединением, которое ответило: имя NAME могло перейти к другому серверу.
        server = caps.sender
        for rule in (f"type='signal',sender='{server}',path='{PATH}',interface='{NAME}'",
                     f"type='signal',sender='{DBUS}',member='NameOwnerChanged',arg0='{server}'",
                     f"type='signal',sender='{DBUS}',member='NameOwnerChanged',arg0='{NAME}'"):
            bus.call(DBUS, "/org/freedesktop/DBus", DBUS, "AddMatch", "s", Writer().string(rule))
        w = Writer().string("claude-tabs").u32(0).string("utilities-terminal").string(summary).string(body)
        with w.array(4):
            for key, label in buttons:
                w.string(key).string(label)
        with w.array(8):                                   # подсказки: {"urgency": критическая}
            w.align(8).string("urgency").signature("y").data.append(2)
        reply = bus.call(server, PATH, NAME, "Notify", "susssasa{sv}i", w.u32(0))   # 0 — не закрывать по времени
        nid = reply.body.u32() if reply.signature == "u" else 0
        if not nid:
            raise NotifyError("непонятный ответ сервера уведомлений")
    except (OSError, EOFError, NotifyError, *_MALFORMED) as exc:
        if bus:
            bus.close()
        raise NotifyError(f"уведомление не показано: {exc}") from exc
    LOG.debug("уведомление %s показано", nid)
    try:
        bus.wait_forever()                                 # человек может ответить и через час
        while True:
            # Сигнал, посланный прямо нам, шина доставит от кого угодно, поэтому смотрим на отправителя.
            m = bus.next_signal()
            if (m.sender, m.member, m.signature) == (DBUS, "NameOwnerChanged", "sss"):
                _name, old = m.body.string(), m.body.string()
                if old == server:
                    LOG.warning("уведомление пропало без ответа: сервер уведомлений завершился")
                    return None
            elif (m.sender, m.interface) == (server, NAME) and (m.member, m.signature) in (
                    ("ActionInvoked", "us"), ("NotificationClosed", "uu")):
                if m.body.u32() == nid:
                    return m.body.string() if m.member == "ActionInvoked" else None
    except (OSError, EOFError, *_MALFORMED) as exc:
        LOG.warning("уведомление пропало без ответа: %s", exc)
        return None
    finally:
        bus.close()
