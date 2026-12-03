"""Командная строка claude-tabs."""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import time

from . import __version__
from .common import (LOG, FileLock, Paths, debug_requested, fmt_time, plural, setup_logging,
                     short_path)
from .konsole import DBusError, KonsoleBus
from .procfs import ProcFS, live_sessions
from .restore import (build_plan, launch, manual_command, plan_claude_tabs, run_tab, settle_check,
                      tab_dir, verify)
from .snapshot import observe
from .store import Store, choose, is_resolved, restorable

STATUS_RU = {"busy": "была занята работой", "idle": "ждала ввода", "waiting": "ждала ответа"}


def _status(tab: dict) -> str:
    s = tab.get("status")
    return STATUS_RU.get(s, s or "?")


def _system_stopping() -> bool:
    """Идёт ли выключение системы или остановка пользовательского менеджера:
    в это время сессии умирают по одной, и снимок был бы обрезанным."""
    for args in (["systemctl", "is-system-running"], ["systemctl", "--user", "is-system-running"]):
        try:
            res = subprocess.run(args, capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if res.stdout.strip() == "stopping":
            LOG.debug("%s → stopping", " ".join(args))
            return True
    return False


def _live_ids(paths: Paths, proc: ProcFS) -> set[str]:
    return {s.session_id for s in live_sessions(paths.sessions_dir, proc)}


# --- команды ---------------------------------------------------------------

def cmd_save(args, paths: Paths) -> int:
    if _system_stopping():
        LOG.info("снимок пропущен: система выключается")
        return 0
    # Одна блокировка на снимок и восстановление: снимок, снятый посреди
    # восстановления, записал бы новые вкладки как пустые оболочки.
    lock = FileLock(paths.restore_lock)
    if not lock.acquire():
        LOG.debug("снимок пропущен: идёт восстановление или другой снимок")
        return 0
    try:
        proc = ProcFS()
        try:
            snap = observe(KonsoleBus(), proc, paths.sessions_dir)
        except DBusError as exc:
            LOG.warning("снимок не записан: %s", exc)
            return 2
        store = Store(paths)
        entry, created = store.record(snap)
        n_claude = len(entry.claude_tabs())
        msg = (f"снимок {entry.id}: окон {entry.window_count()}, вкладок {entry.tab_count()}, "
               f"сессий Claude {n_claude}, вне Konsole {len(snap['outside'])}")
        if created:
            LOG.info("новый состав — %s", msg)
        else:
            LOG.debug("состав прежний — %s (наблюдений %s)", msg, entry.observations)
        store.prune()
        if not args.quiet:
            print(("Записан новый " if created else "Обновлён ") + msg)
        return 0
    finally:
        lock.release()


def cmd_probe(args, paths: Paths) -> int:
    proc = ProcFS()
    try:
        snap = observe(KonsoleBus(), proc, paths.sessions_dir)
    except DBusError as exc:
        print(f"Не удалось опросить Konsole: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=1))
        return 0
    _print_snapshot(snap, live=_live_ids(paths, proc), header="Сейчас открыто (ничего не записано):")
    return 0


def _print_snapshot(snap: dict, live: set[str], header: str, commands: bool = False) -> None:
    print(header)
    for wi, w in enumerate(snap.get("windows", [])):
        if not w["tabs"]:
            continue
        print(f"\nОкно {wi + 1} — текущая вкладка {w.get('current_index', 0) + 1}:")
        for ti, t in enumerate(w["tabs"]):
            if t["kind"] == "claude":
                state = "сейчас открыта" if t["session_id"] in live else "не открыта"
                label = t.get("title") or t.get("name") or ""
                flags = (" " + " ".join(t.get("flags", []))) if t.get("flags") else ""
                extra = " (вторая сессия той же вкладки)" if t.get("extra") else ""
                print(f"  {ti + 1:>2}. Claude «{label}»{extra} — {short_path(t['cwd'])}; {_status(t)}; {state}")
                print(f"      сессия {t['session_id']}{flags}")
                if commands:
                    print(f"      вручную: {manual_command(t)}")
            else:
                fg = f"; на переднем плане было: {t['foreground']}" if t.get("foreground") else ""
                print(f"  {ti + 1:>2}. оболочка — {short_path(t['cwd'])}{fg}")
    outside = snap.get("outside", [])
    if outside:
        print("\nВне вкладок Konsole (сами не открываются):")
        for o in outside:
            if o.get("kind") == "bg":
                how = f"claude respawn {o.get('job_id') or o['session_id']}"
                what = "фоновая сессия"
            else:
                how = f"cd -- {shlex.quote(o['cwd'])} && claude --resume {o['session_id']}"
                what = f"сессия ({o.get('kind') or '?'})"
            state = "сейчас открыта" if o["session_id"] in live else "не открыта"
            print(f"  • {what} «{o.get('name') or ''}» — {short_path(o['cwd'])}; {state}")
            print(f"      {how}")


def cmd_list(args, paths: Paths) -> int:
    proc = ProcFS()
    store = Store(paths)
    entries = store.entries()
    if not entries:
        print("Снимков пока нет. Таймер делает их каждые 2 минуты; сразу снять можно командой «claude-tabs save».")
        return 0
    live = _live_ids(paths, proc)
    boot = proc.boot_id()
    resolved = store.resolved()
    choice = choose(entries, live, boot, set(resolved))
    boot_names: dict[str, str] = {}
    boots = list(dict.fromkeys(e.boot_id for e in entries))
    for i, b in enumerate(reversed(boots)):
        boot_names[b] = "текущая" if b == boot else (f"−{i}" if b != boot else "")
    print("Снимки (новые внизу). «Загрузка»: текущая, −1 — предыдущая, −2 — до неё и так далее.\n")
    print(f"  {'номер':<17} {'когда наблюдался':<36} {'загрузка':<9} {'окон':>4} {'вкладок':>7} {'Claude':>6} {'не открыто':>10}")
    for e in entries[-args.limit:]:
        mark = []
        if choice.entry and e.id == choice.entry.id:
            mark.append("← предлагается по умолчанию")
        if is_resolved(e, resolved):
            mark.append("уже восстановлен" if resolved[e.id].get("how") == "restored" else "отклонён")
        span = f"{fmt_time(e.first_seen)} – {fmt_time(e.last_seen)}"
        print(f"  {e.id:<17} {span:<36} {boot_names.get(e.boot_id, '?'):<9} {e.window_count():>4} "
              f"{e.tab_count():>7} {len(e.claude_tabs()):>6} {len(restorable(e, live)):>10}  {'; '.join(mark)}")
    print("\nПодробно: claude-tabs show <номер>. Восстановить: claude-tabs restore <номер>.")
    return 0


def _resolve_entry(args_id: str | None, paths: Paths, proc: ProcFS, store: Store):
    live = _live_ids(paths, proc)
    if args_id:
        e = store.get(args_id)
        if not e:
            print(f"Снимка {args_id} нет. Список: claude-tabs list", file=sys.stderr)
            return None, live, None
        return e, live, None
    choice = choose(store.entries(), live, proc.boot_id(), store.resolved())
    return choice.entry, live, choice


def cmd_show(args, paths: Paths) -> int:
    proc = ProcFS()
    store = Store(paths)
    entry, live, choice = _resolve_entry(args.id, paths, proc, store)
    if entry is None and not args.id:
        entries = store.entries()
        if not entries:
            print("Снимков пока нет.")
            return 0
        entry = entries[-1]
        print("Восстанавливать по умолчанию нечего; показываю самый свежий снимок.\n")
    if entry is None:
        return 1
    _print_snapshot(entry.snapshot, live, commands=True,
                    header=f"Снимок {entry.id}: наблюдался {fmt_time(entry.first_seen)} – {fmt_time(entry.last_seen)}, "
                           f"{plural(entry.observations, 'раз', 'раза', 'раз')}.")
    return 0


def _print_plan(plan: dict) -> None:
    for wi, w in enumerate(plan["windows"]):
        print(f"\nОкно {wi + 1}:")
        for ti, t in enumerate(w["tabs"]):
            cur = " (будет текущей)" if ti == w["current_index"] else ""
            if t["kind"] == "claude":
                label = t.get("title") or t.get("name") or t["session_id"]
                busy = " — в момент снимка была занята работой, задачу прервало" if t.get("status") == "busy" else ""
                print(f"  {ti + 1:>2}. Claude «{label}» — {short_path(t['cwd'])}{busy}{cur}")
            else:
                print(f"  {ti + 1:>2}. оболочка — {short_path(t['cwd'])}{cur}")
    if plan["skipped"]:
        print("\nПропускаю:")
        for t in plan["skipped"]:
            print(f"  • «{t.get('title') or t.get('name') or t['session_id']}» — {t['reason']}")
    if plan["outside"]:
        print("\nВне Konsole были ещё сессии; они не открываются сами (см. claude-tabs show).")


def do_restore(paths: Paths, entry, yes: bool, dry_run: bool, all_windows: bool, delay: float,
               from_prompt: bool = False) -> int:
    proc = ProcFS()
    store = Store(paths)
    lock = FileLock(paths.restore_lock)
    if not dry_run and not lock.acquire(timeout=15):
        print("Восстановление уже идёт в другом процессе.", file=sys.stderr)
        return 1
    try:
        live = _live_ids(paths, proc)  # перепроверка уже под блокировкой
        plan = build_plan(entry, live, delay=delay, all_windows=all_windows)
        n = len(plan_claude_tabs(plan))
        print(f"Снимок {entry.id} ({fmt_time(entry.last_seen)}): открыть {plural(n, 'сессию', 'сессии', 'сессий')} Claude "
              f"в {plural(len(plan['windows']), 'окне', 'окнах', 'окнах')}.")
        _print_plan(plan)
        if not plan["windows"]:
            print("\nОткрывать нечего: все сессии из снимка уже работают.")
            return 0
        if dry_run:
            print("\nЭто только план (--dry-run); ничего не открыто.")
            return 0
        if not yes:
            if not sys.stdin.isatty():
                print("\nНет терминала для подтверждения; добавьте -y.", file=sys.stderr)
                return 1
            answer = input("\nОткрыть? [Д/н] ").strip().lower()
            if answer not in ("", "д", "да", "y", "yes"):
                print("Отменено.")
                return 1
        LOG.info("восстановление снимка %s по плану %s: окон %s, сессий %s", entry.id, plan["id"], len(plan["windows"]), n)
        try:
            bus = KonsoleBus()
        except DBusError as exc:
            LOG.warning("D-Bus недоступен (%s): окна откроются, но текущая вкладка не будет выбрана", exc)
            bus = None
        print()
        launched = launch(paths, plan, bus)
        result = verify(paths, plan, proc, interactive=sys.stdout.isatty())
        failed = [t for t in plan_claude_tabs(plan) if not result.get(t["session_id"])]
        unsettled = settle_check(paths, plan, launched, bus, proc)
        if unsettled is not None:
            failed += [t for t in unsettled if t not in failed]
        ok = n - len(failed)
        LOG.info("восстановление %s: запущено %s из %s", plan["id"], ok, n)
        print(f"\nЗапущено {ok} из {n}.")
        if not failed and unsettled is not None:
            store.mark_resolved([entry.id], "restored")
        elif unsettled is None:
            print("Итоговую проверку (сидит ли каждая сессия во вкладке нового окна) выполнить не удалось;\n"
                  "снимок остаётся предложенным: claude-tabs restore откроет то, что ещё не работает.")
        else:
            print("Снимок остаётся предложенным: когда причина устранена, «claude-tabs restore» откроет\n"
                  "только то, что ещё не работает.")
        for t in failed:
            print(f"  не запустилась «{t.get('title') or t.get('name') or t['session_id']}»; посмотрите её вкладку или вручную:\n"
                  f"    {manual_command(t)}")
        if from_prompt:
            from .prompt import notify_result
            notify_result(f"Открыто {ok} из {n} сессий Claude." + (" Подробности: claude-tabs status." if failed else ""))
        return 0 if not failed else 3
    finally:
        lock.release()


def cmd_restore(args, paths: Paths) -> int:
    proc = ProcFS()
    store = Store(paths)
    entry, live, choice = _resolve_entry(args.id, paths, proc, store)
    if entry is None:
        if not args.id:
            print("Восстанавливать нечего: в последних снимках нет неоткрытых сессий. Все снимки: claude-tabs list")
        return 0 if not args.id else 1
    if choice and choice.alternatives:
        print("Кроме предложенного, есть и другие неразобранные снимки:")
        for e, n, label in choice.alternatives:
            print(f"  {e.id} ({label}, {fmt_time(e.last_seen)}): не открыто {n}; claude-tabs restore {e.id}")
        print()
    return do_restore(paths, entry, args.yes, args.dry_run, args.all_windows, args.delay)


def cmd_prompt(args, paths: Paths) -> int:
    from .prompt import ask
    if args.wait:
        time.sleep(args.wait)
    lock = FileLock(paths.prompt_lock)
    if not lock.acquire():
        LOG.info("уведомление уже показано другим процессом")
        from .prompt import notify_result
        notify_result("Предложение восстановить вкладки уже показано — оно в списке уведомлений. "
                      "Или в терминале: claude-tabs restore")
        return 0
    try:
        proc = ProcFS()
        store = Store(paths)
        choice = choose(store.entries(), _live_ids(paths, proc), proc.boot_id(), store.resolved())
        if not choice.entry:
            LOG.info("уведомление не нужно: восстанавливать нечего")
            return 0
        LOG.info("предлагаю снимок %s (%s), сессий %s", choice.entry.id, choice.source, len(choice.restorable))
        action = ask(choice)
        if action == "restore":
            return do_restore(paths, choice.entry, yes=True, dry_run=False, all_windows=False,
                              delay=args.delay, from_prompt=True)
        if action == "dismiss":
            store.mark_resolved([choice.entry.id], "dismissed")
            LOG.info("снимок %s отклонён", choice.entry.id)
        return 0
    finally:
        lock.release()


def cmd_dismiss(args, paths: Paths) -> int:
    proc = ProcFS()
    store = Store(paths)
    entry, _live, _c = _resolve_entry(args.id, paths, proc, store)
    if entry is None:
        print("Отклонять нечего.")
        return 0
    store.mark_resolved([entry.id], "dismissed")
    print(f"Снимок {entry.id} больше не будет предлагаться по умолчанию (восстановить его можно явно: claude-tabs restore {entry.id}).")
    return 0


def cmd_debug(args, paths: Paths) -> int:
    if args.state == "on":
        paths.config_dir.mkdir(parents=True, exist_ok=True)
        paths.debug_flag.write_text("включено командой claude-tabs debug on\n")
        print(f"Отладка включена для всех запусков, включая таймер. Подробный журнал: {paths.debug_log}")
    elif args.state == "off":
        try:
            paths.debug_flag.unlink()
        except FileNotFoundError:
            pass
        print("Отладка выключена.")
    else:
        print("Отладка " + ("включена" if paths.debug_flag.exists() else "выключена") + f". Журнал: {paths.debug_log}")
    return 0


def cmd_status(args, paths: Paths) -> int:
    proc = ProcFS()
    store = Store(paths)
    entries = store.entries()
    try:
        timer = subprocess.run(["systemctl", "--user", "is-active", "claude-tabs-save.timer"],
                               capture_output=True, text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        timer = "неизвестно"
    print(f"claude-tabs {__version__}")
    print(f"Таймер снимков: {'работает' if timer == 'active' else timer}")
    if entries:
        last = entries[-1]
        print(f"Последний снимок: {last.id}, обновлён {fmt_time(last.last_seen)}; окон {last.window_count()}, "
              f"сессий Claude {len(last.claude_tabs())}")
    else:
        print("Снимков пока нет.")
    choice = choose(entries, _live_ids(paths, proc), proc.boot_id(), store.resolved())
    if choice.entry:
        print(f"По умолчанию предлагается: {choice.entry.id} — не открыто {len(choice.restorable)}")
    else:
        print("Восстанавливать по умолчанию нечего.")
    print(f"Отладка: {'включена' if paths.debug_flag.exists() else 'выключена'}")
    print(f"Журнал: {paths.log_file}")
    print(f"Подробный журнал (при отладке): {paths.debug_log}")
    print(f"Снимки: {paths.history_dir}")
    return 0


def cmd_run_tab(args, paths: Paths) -> int:
    return run_tab(paths, args.plan, args.tab, ProcFS())


def cmd_tab_dir(args, paths: Paths) -> int:
    d = tab_dir(paths, args.plan, args.tab)
    if d:
        print(d)
        return 0
    return 1


class _Parser(argparse.ArgumentParser):
    """argparse с русскими заголовками и русской справкой по -h."""

    def __init__(self, *a, **kw):
        kw.setdefault("add_help", False)
        super().__init__(*a, **kw)
        self._positionals.title = "команды и аргументы"
        self._optionals.title = "ключи"
        self.add_argument("-h", "--help", action="help", help="показать эту справку")

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"claude-tabs: ошибка: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog="claude-tabs",
        description="Снимки вкладок Konsole с сессиями Claude Code и восстановление их после перезагрузки.",
        epilog="Обычно ничего запускать не нужно: таймер снимает вкладки каждые 2 минуты, а после входа "
               "в систему появится уведомление с кнопкой «Восстановить». Справка по команде: claude-tabs <команда> -h")
    p.add_argument("--debug", action="store_true", help="подробный журнал в терминал и в debug.log")
    p.add_argument("--version", action="version", version=f"claude-tabs {__version__}",
                   help="показать версию")
    sub = p.add_subparsers(dest="command", required=True, metavar="команда", parser_class=_Parser)

    s = sub.add_parser("save", help="снять снимок сейчас (это же делает таймер)")
    s.add_argument("--quiet", action="store_true", help="ничего не печатать (для таймера)")
    s.set_defaults(func=cmd_save, quiet_logging=True)

    s = sub.add_parser("probe", help="показать, что открыто сейчас, ничего не записывая")
    s.add_argument("--json", action="store_true", help="вывести снимок в JSON")
    s.set_defaults(func=cmd_probe)

    s = sub.add_parser("list", help="список снимков")
    s.add_argument("--limit", type=int, default=25, help="сколько последних показать (25)")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="подробности снимка и команды для ручного возобновления")
    s.add_argument("id", nargs="?", help="номер снимка (по умолчанию — предлагаемый)")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("restore", help="открыть вкладки снимка заново")
    s.add_argument("id", nargs="?", help="номер снимка (по умолчанию — предлагаемый)")
    s.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждения")
    s.add_argument("--dry-run", action="store_true", help="только показать план")
    s.add_argument("--all-windows", action="store_true", help="открыть и окна, где нет сессий Claude")
    s.add_argument("--delay", type=float, default=0.8, help="пауза между запусками сессий, с (0.8)")
    s.set_defaults(func=cmd_restore)

    s = sub.add_parser("prompt", help="уведомление «восстановить?» (запускается при входе)")
    s.add_argument("--wait", type=float, default=0, help="подождать столько секунд перед проверкой")
    s.add_argument("--delay", type=float, default=0.8, help="пауза между запусками сессий, с")
    s.set_defaults(func=cmd_prompt)

    s = sub.add_parser("dismiss", help="больше не предлагать снимок по умолчанию")
    s.add_argument("id", nargs="?")
    s.set_defaults(func=cmd_dismiss)

    s = sub.add_parser("debug", help="включить или выключить отладку для всех запусков")
    s.add_argument("state", nargs="?", choices=["on", "off", "status"], default="status")
    s.set_defaults(func=cmd_debug)

    s = sub.add_parser("status", help="состояние таймера, снимков и журналов")
    s.set_defaults(func=cmd_status)

    return p


def build_internal_parser() -> argparse.ArgumentParser:
    """Служебные команды помощника вкладки; в общей справке их нет."""
    p = _Parser(prog="claude-tabs")
    p.add_argument("--debug", action="store_true")
    sub = p.add_subparsers(dest="command", required=True, parser_class=_Parser)
    s = sub.add_parser("run-tab")
    s.add_argument("plan")
    s.add_argument("tab")
    s.set_defaults(func=cmd_run_tab)
    s = sub.add_parser("tab-dir")
    s.add_argument("plan")
    s.add_argument("tab")
    s.set_defaults(func=cmd_tab_dir, quiet_logging=True)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    internal = any(a in ("run-tab", "tab-dir") for a in argv[:2])
    parser = build_internal_parser() if internal else build_parser()
    args = parser.parse_args(argv)
    paths = Paths.from_env()
    debug = debug_requested(paths, args.debug)
    quiet = getattr(args, "quiet", False) or getattr(args, "quiet_logging", False) and not debug
    setup_logging(paths, debug, quiet=bool(quiet))
    LOG.debug("запуск: %s", sys.argv)
    try:
        return args.func(args, paths)
    except KeyboardInterrupt:
        return 130
    except Exception:  # noqa: BLE001 — всё неожиданное в журнал, а не молча
        LOG.exception("необработанная ошибка в команде %s", args.command)
        return 70
