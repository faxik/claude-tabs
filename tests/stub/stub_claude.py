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
                             "kind": "interactive", "status": "idle", "name": f"stub-{sid}"}))
log = os.environ.get("CLAUDE_TABS_TEST_LOG")
if log:
    Path(log, f"{sid}.json").write_text(json.dumps({"args": args, "cwd": os.getcwd()}))


def bye(*_):
    entry.unlink(missing_ok=True)
    sys.exit(0)


signal.signal(signal.SIGTERM, bye)
signal.signal(signal.SIGHUP, bye)
print(f"[заглушка claude] сессия {sid}, папка {os.getcwd()}", flush=True)
while True:
    time.sleep(3600)
