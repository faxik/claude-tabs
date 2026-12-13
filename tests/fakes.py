"""Поддельные /proc и реестр сессий Claude для тестов."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path


class FakeSystem:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proc = self.root / "proc"
        self.sessions = self.root / "claude" / "sessions"
        self.proc.mkdir()
        self.sessions.mkdir(parents=True)
        (self.proc / "self" / "ns").mkdir(parents=True)
        os.symlink("pid:[4026531836]", self.proc / "self" / "ns" / "pid")
        (self.proc / "sys" / "kernel" / "random").mkdir(parents=True)
        (self.proc / "sys" / "kernel" / "random" / "boot_id").write_text("boot-now\n")

    def close(self):
        self.tmp.cleanup()

    def process(self, pid, ppid, argv, cwd="/", start=1000, state="S", comm=None):
        d = self.proc / str(pid)
        d.mkdir()
        rest = [state, str(ppid)] + ["0"] * 17 + [str(start), "0", "0"]
        (d / "stat").write_text(f"{pid} ({os.path.basename(argv[0])[:15]}) " + " ".join(rest) + "\n")
        (d / "comm").write_text((comm or os.path.basename(argv[0]))[:15] + "\n")
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        os.symlink(cwd, d / "cwd")

    def kill(self, pid):
        """Процесс завершился: ни в /proc, ни в реестре его больше нет."""
        shutil.rmtree(self.proc / str(pid), ignore_errors=True)
        (self.sessions / f"{pid}.json").unlink(missing_ok=True)

    def session(self, pid, sid, cwd="/w", start=1000, kind="interactive", status="idle", name=None,
                domain="linux:m:pid:[4026531836]", started_at=1_700_000_000_000):
        data = {"pid": pid, "sessionId": sid, "cwd": cwd, "procStart": str(start), "kind": kind,
                "status": status, "name": name or sid[:6], "pidDomain": domain, "startedAt": started_at}
        (self.sessions / f"{pid}.json").write_text(json.dumps(data))
