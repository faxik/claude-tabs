"""Ведёт себя как живая сессия Claude Code: пишет файл в реестр сессий
($CLAUDE_CONFIG_DIR/sessions/<pid>.json), записывает свои аргументы и папку
в $CLAUDE_TABS_TEST_LOG и ждёт, пока её не завершат."""
import json
import os
import signal
import sys
import time
from pathlib import Path

args = sys.argv[1:]
sid = args[args.index("--resume") + 1] if "--resume" in args else "none"
reg = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "sessions"
reg.mkdir(parents=True, exist_ok=True)
pid = os.getpid()
start = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[19]
entry = reg / f"{pid}.json"
entry.write_text(json.dumps({"pid": pid, "sessionId": sid, "cwd": os.getcwd(), "procStart": start,
                             "kind": "interactive", "status": "idle",
                             "name": os.environ.get("CLAUDE_TABS_STUB_NAME") or f"stub-{sid}"}))


def twins() -> list[int]:
    """Другие живые заглушки той же сессии: их быть не должно."""
    out = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit() and int(d.name) != pid:
            try:
                argv = (d / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if any(a.endswith(b"stub_claude.py") for a in argv) and sid.encode() in argv:
                out.append(int(d.name))
    return out


log = os.environ.get("CLAUDE_TABS_TEST_LOG")
if log:
    Path(log, f"{sid}.json").write_text(json.dumps({"args": args, "cwd": os.getcwd(), "twins": twins()}))


def bye(*_):
    entry.unlink(missing_ok=True)
    # Настоящий Claude убирает запись из реестра раньше, чем завершается (замерено: на 1,4 с).
    time.sleep(float(os.environ.get("CLAUDE_TABS_STUB_SLOW") or 0))
    sys.exit(0)


signal.signal(signal.SIGTERM, bye)
signal.signal(signal.SIGHUP, bye)
print(f"[заглушка claude] сессия {sid}, папка {os.getcwd()}", flush=True)
while True:
    time.sleep(3600)
