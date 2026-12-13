def claim_session(paths: Paths, sid: str, proc: ProcFS, my_pid: int | None = None) -> int | None:
    """Записать отметку запуска сессии. Возвращает номер процесса, который уже
    запускает её (тогда отметка не пишется), или None."""
    from .common import FileLock
    my_pid = os.getpid() if my_pid is None else my_pid
    folder = paths.state_dir / "session-locks"
    guard = FileLock(folder / f"{sid}.lock")  # дескриптор не наследуется (PEP 446)
    guard.acquire(timeout=5)
    try:
        marker = folder / f"{sid}.json"
        try:
            old = json.loads(marker.read_text())
            st = proc.stat(int(old["pid"]))
            if int(old["pid"]) != my_pid and st and st.start == str(old.get("start")) and st.state not in ("Z", "X"):
                return int(old["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        mine = proc.stat(my_pid)
        atomic_write_json(marker, {"pid": my_pid, "start": mine.start if mine else None, "at": time.time()})
        return None
    finally:
        guard.release()
