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
from contextlib import contextmanager
from urllib.parse import unquote

from .common import LOG

NAME = "org.freedesktop.Notifications"
PATH = "/org/freedesktop/Notifications"
DBUS = "org.freedesktop.DBus"
CALL, REPLY, ERROR, SIGNAL = 1, 2, 3, 4
# При входе в систему сервер уведомлений может ещё запускаться: шина ждёт его сама.
REPLY_WAIT = 60.0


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
            fields[code] = r.u32() if kind == "u" else r.signature() if kind == "g" else r.string()
        self.member, self.error, self.reply_to = fields.get(3), fields.get(4), fields.get(5)
        self.sender = fields.get(7)
        self.body = Reader(data[body_at:], order)


class Bus:
    """Соединение с шиной D-Bus."""

    def __init__(self, address: str, timeout: float | None = None):
        self.sock = socket.socket(socket.AF_UNIX)
        try:
            self.sock.settimeout(timeout)
            self.sock.connect(_socket_path(address))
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

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)   # иначе поток, ждущий чтения, держал бы соединение
        except OSError:
            pass
        self.sock.close()

    def _fill(self) -> None:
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

    def call(self, destination: str, path: str, interface: str, member: str, signature: str | None = None,
             body: Writer | None = None) -> Reader:
        serial = self.send(CALL, destination=destination, path=path, interface=interface, member=member,
                           signature=signature, body=body)
        while True:
            m = self.read()
            if m.reply_to == serial and m.kind == ERROR:
                raise NotifyError(f"{member}: {m.error}")
            if m.reply_to == serial and m.kind == REPLY:
                return m.body


def _socket_path(address: str) -> str:
    for one in address.split(";"):
        kind, _, rest = one.partition(":")
        params = dict(p.partition("=")[::2] for p in rest.split(","))
        if kind == "unix" and "path" in params:
            return unquote(params["path"])
        if kind == "unix" and "abstract" in params:
            return "\0" + unquote(params["abstract"])
    raise NotifyError(f"непонятный адрес шины D-Bus: {address}")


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
        for rule in (f"type='signal',sender='{NAME}',path='{PATH}',interface='{NAME}'",
                     f"type='signal',sender='{DBUS}',member='NameOwnerChanged',arg0='{NAME}'"):
            bus.call(DBUS, "/org/freedesktop/DBus", DBUS, "AddMatch", "s", Writer().string(rule))
        w = Writer().string("claude-tabs").u32(0).string("utilities-terminal").string(summary).string(body)
        with w.array(4):
            for key, label in buttons:
                w.string(key).string(label)
        with w.array(8):                                   # подсказки: {"urgency": критическая}
            w.align(8).string("urgency").signature("y").data.append(2)
        nid = bus.call(NAME, PATH, NAME, "Notify", "susssasa{sv}i", w.u32(0)).u32()   # 0 — не закрывать по времени
    except (OSError, EOFError, NotifyError) as exc:
        if bus:
            bus.close()
        raise NotifyError(f"уведомление не показано: {exc}") from exc
    LOG.debug("уведомление %s показано", nid)
    try:
        bus.sock.settimeout(None)                          # человек может ответить и через час
        while True:
            m = bus.read()
            if m.kind != SIGNAL:
                continue
            if m.member == "NameOwnerChanged":
                _name, old = m.body.string(), m.body.string()
                if old:
                    LOG.warning("уведомление пропало без ответа: сервер уведомлений завершился")
                    return None
            elif m.member in ("ActionInvoked", "NotificationClosed") and m.body.u32() == nid:
                if m.member == "NotificationClosed":
                    return None
                return m.body.string()
    except (OSError, EOFError) as exc:
        LOG.warning("уведомление пропало без ответа: %s", exc)
        return None
    finally:
        bus.close()
