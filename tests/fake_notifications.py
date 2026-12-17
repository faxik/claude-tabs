"""Своя шина D-Bus (настоящий dbus-daemon) и на ней поддельный сервер уведомлений.

dbus-daemon проверяет каждое сообщение и отключает того, кто послал неверное, поэтому
он же и свидетель, что claude_tabs.notifier говорит на настоящем D-Bus."""
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from claude_tabs.notifier import CALL, NAME, PATH, REPLY, ERROR, SIGNAL, Bus, Writer

CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:path={path}</listen>
  <policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy>
</busconfig>
"""
NID = 42


def available() -> bool:
    return bool(shutil.which("dbus-daemon"))


class FakeNotifications:
    """react(server) вызывается, когда уведомление показано: в нём сервер отвечает
    за человека — click(), close() или quit(). before — то же, но до ответа на вызов.
    on_caps — то же, но до ответа на вопрос о возможностях.
    refuse — ответить ошибкой, malformed — таким ответом (вид, тело), silent — слать посторонние
    сигналы вместо ответа, caps — что сервер умеет."""

    def __init__(self, react=None, refuse=False, serve=True, before=None, on_caps=None, malformed=None, silent=False,
                 caps=("body", "actions")):
        self.react, self.refuse, self.serve, self.before, self.on_caps = react, refuse, serve, before, on_caps
        self.malformed, self.silent, self.caps = malformed, silent, caps
        self.client = None                # имя того, кто попросил показать уведомление
        self.shown: list[dict] = []

    def __enter__(self):
        self.bus = None
        try:
            return self._start()
        except BaseException:
            self.__exit__()           # иначе dbus-daemon пережил бы упавший тест
            raise

    def _start(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = Path(self.tmp.name) / "bus.conf"
        config.write_text(CONFIG.format(path=Path(self.tmp.name) / "bus"))
        self.daemon = subprocess.Popen(["dbus-daemon", f"--config-file={config}", "--nofork", "--print-address=1"],
                                       stdout=subprocess.PIPE, text=True)
        self.address = self.daemon.stdout.readline().strip()
        if self.serve:
            self.bus = Bus(self.address, timeout=10)
            self.own()
            self.bus.wait_forever()
            threading.Thread(target=self._loop, daemon=True).start()
        return self

    def __exit__(self, *exc):
        if self.bus:
            self.bus.close()
        self.daemon.terminate()
        self.daemon.wait()
        self.daemon.stdout.close()
        self.tmp.cleanup()

    def _loop(self):
        try:
            while True:
                m = self.bus.read()
                if m.kind == CALL and m.member == "GetCapabilities":
                    if self.on_caps:
                        self.on_caps(self)
                    w = Writer()
                    with w.array(4):
                        for cap in self.caps:
                            w.string(cap)
                    self.bus.send(REPLY, destination=m.sender, reply_to=m.serial, signature="as", body=w)
                if m.kind != CALL or m.member != "Notify":
                    continue
                self.client = m.sender
                while self.silent:
                    self.close(nid=7)
                    time.sleep(0.02)
                if self.malformed:
                    signature, reply = self.malformed
                    self.bus.send(REPLY, destination=m.sender, reply_to=m.serial, signature=signature, body=reply)
                    continue
                if self.refuse:
                    self.bus.send(ERROR, destination=m.sender, reply_to=m.serial, error="org.example.Refused")
                    continue
                r = m.body
                app, _replaces, icon, summary, body = r.string(), r.u32(), r.string(), r.string(), r.string()
                self.shown.append({"app": app, "icon": icon, "summary": summary, "body": body, "actions": r.strings()})
                if self.before:
                    self.before(self)
                self.bus.send(REPLY, destination=m.sender, reply_to=m.serial, signature="u", body=Writer().u32(NID))
                if self.react:
                    self.react(self)
        except (OSError, EOFError):
            pass

    def own(self, bus=None):
        (bus or self.bus).call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName", "su",
                               Writer().string(NAME).u32(0))

    def release(self):
        self.bus.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "ReleaseName", "s",
                      Writer().string(NAME))

    def _signal(self, member, signature, body):
        self.bus.send(SIGNAL, path=PATH, interface=NAME, member=member, signature=signature, body=body)

    def click(self, key: str, nid: int = NID):
        self._signal("ActionInvoked", "us", Writer().u32(nid).string(key))

    def close(self, nid: int = NID):
        self._signal("NotificationClosed", "uu", Writer().u32(nid).u32(2))

    def quit(self):
        """Сервер уведомлений завершился, не ответив (перезапуск Plasma)."""
        self.bus.close()
