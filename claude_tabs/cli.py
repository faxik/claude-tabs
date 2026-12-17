"""Командная строка claude-tabs."""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import time

from . import __version__
from .common import (LOG, FileLock, Paths, debug_requested, fmt_time, plain, plural, setup_logging,
                     short_path)
from .konsole import DBusError, KonsoleBus
from .procfs import ProcFS
from .programs import EXAMPLE, annotate, load_rules, program_line, read_machine_id
from .restore import (build_plan, launch, manual_command, plan_claude_tabs, program_argv, run_tab,
                      settle_check, tab_dir, verify)
from .layout import leaves
from .sessions import Sessions, refresh_records, running_ids
from .snapshot import claude_tabs, observe, window_tabs
from .store import Store, choose, is_resolved, restorable

STATUS_RU = {"busy": "была занята работой", "idle": "ждала ввода", "waiting": "ждала ответа",
             "moving": "переходила в другой терминал"}
# Сколько ждать restore.lock: перенос (claude-tabs take) держит его, пока
# закрывается прежняя копия сессии: до 30 секунд, и ещё до 13 на отметки и tmux.
LOCK_WAIT = 60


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
    """Сессии, которые нельзя открывать второй раз: работающие и те, что как
    раз закрываются или запускаются в другом терминале."""
    return Sessions(paths, proc).open_ids()


def _tab_name(t: dict) -> str:
    return plain(t.get("title") or t.get("name") or t["session_id"])


def _observe(paths: Paths, proc: ProcFS, look: Sessions | None = None) -> dict:
    """Что открыто сейчас; забранные в другой терминал сессии — в своих прежних вкладках."""
    look = look or Sessions(paths, proc)
    return observe(KonsoleBus(), look, guests=look.guests())


def _annotate(snap: dict, proc: ProcFS, paths: Paths, rules=None):
    """Дописать в снимок программы панелей по правилам. Ошибка здесь не должна
    срывать снимок сессий Claude: она пишется в журнал, снимок — без программ."""
    try:
        rules = rules if rules is not None else load_rules(paths.config_dir)
        annotate(snap, proc, rules)
        return rules
    except Exception:  # noqa: BLE001
        LOG.exception("программы панелей не разобраны; снимок записан без них")
        return None


def _show_template(items) -> str:
    """Шаблон команды для показа: подстановки — как есть, табуляция — \\t."""
    return " ".join(x if x in ("{argv}", "{args}") else shlex.quote(x) for x in items).replace("\t", "\\t")


def _plan_programs(plan: dict) -> list[str]:
    """Что запустится — сами команды запуска (у tmux это не та строка, что была в панели)."""
    return [shlex.join(t["command"]) for w in plan["windows"] for t in w["tabs"] if t.get("command")]


def _plan_consent(plan: dict) -> set:
    """Программы, названные в уведомлении: (папка, команда). Кнопка запускает только их."""
    return {(t["cwd"], tuple(t["command"])) for w in plan["windows"] for t in w["tabs"] if t.get("command")}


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
        look = Sessions(paths, proc)
        try:
            snap = _observe(paths, proc, look)
        except DBusError as exc:
            LOG.warning("снимок не записан: %s", exc)
            return 2
        _annotate(snap, proc, paths)
        store = Store(paths)
        entry, created = store.record(snap)
        try:
            refresh_records(paths, proc, {t["session_id"] for t in claude_tabs(snap) if not t.get("away")}, look=look)
        except OSError as exc:  # снимок уже записан; записи обновит следующий
            LOG.warning("записи переноса не обновлены: %s", exc)
        n_claude = len(entry.claude_tabs())
        msg = (f"снимок {entry.id}: окон {entry.window_count()}, вкладок {entry.tab_count()}, "
               f"панелей {entry.pane_count()}, сессий Claude {n_claude}, вне Konsole {len(snap['outside'])}")
        pin = store.pinned()
        # Снять закрепление можно, только когда его сессии действительно работают:
        # застрявшая на запуске (в пути) ещё может не открыться.
        if pin and pin.boot_id != snap["boot_id"] and not restorable(pin.entry, running_ids(paths, proc)):
            store.unpin(f"после перезагрузки все сессии закреплённого снимка {pin.entry.id} снова работают")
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
        snap = _observe(paths, proc)
    except DBusError as exc:
        print(f"Не удалось опросить Konsole: {exc}", file=sys.stderr)
        return 2
    _annotate(snap, proc, paths)
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=1))
        return 0
    _print_snapshot(snap, Sessions(paths, proc), header="Сейчас открыто (ничего не записано):")
    return 0


def _open_state(t: dict, look: Sessions) -> tuple[str, str]:
    """Открыта ли сессия сейчас и что с ней можно сделать: «take», «manual» или ничего.
    claude --resume для открытой или запускающейся сессии создал бы вторую копию."""
    st = look.state(t["session_id"], name=t.get("name"))
    if st.kind == "closed":
        if look.unreadable:
            return "среди открытых не видна, но запись одного из работающих Claude не прочиталась", ""
        return "не открыта", "manual"
    if st.kind == "double":
        return "открыта дважды, закройте одну из копий", ""
    if st.kind == "running":
        return "сейчас открыта" + (" в другом терминале" if t.get("away") else ""), "take"
    if any(s.pid == st.pid for s in look.live):   # держатель сам есть в реестре — значит, с другой сессией (/clear)
        return f"не открыта; в её прежнем процессе ({st.pid}) теперь другой разговор", "manual"
    return f"открывается или закрывается (процесс {st.pid})", ""


def _pane_lines(t: dict, look: Sessions, commands: bool) -> list[str]:
    if t["kind"] == "claude":
        state, action = _open_state(t, look)
        label = plain(t.get("title") or t.get("name") or "")
        flags = (" " + " ".join(t.get("flags", []))) if t.get("flags") else ""
        extra = " (вторая сессия той же панели)" if t.get("extra") else ""
        lines = [f"Claude «{label}»{extra} — {short_path(t['cwd'])}; {_status(t)}; {state}",
                 f"    сессия {t['session_id']}{flags}"]
        if commands and action:
            lines.append("    забрать в этот терминал: claude-tabs take" if action == "take"
                         else f"    вручную: {manual_command(t)}")
        return lines
    prog = t.get("program")
    if prog:
        verdict = (f"не вернётся: {prog['refused']}" if prog.get("refused")
                   else f"вернётся по правилу {prog['rule']}")
        return [f"оболочка — {short_path(t['cwd'])}; на переднем плане: {program_line(prog)} — {verdict}"]
    fg = f"; на переднем плане было: {t['foreground']}" if t.get("foreground") else ""
    return [f"оболочка — {short_path(t['cwd'])}{fg}"]


def _print_group(num: int, panes: list, describe, current=None) -> None:
    """Вкладка: одна панель — одной строкой, несколько — заголовок и панели под ним."""
    if len(panes) == 1:
        lines = describe(panes[0])
        mark = " (текущая)" if panes[0] is current else ""
        print(f"  {num:>2}. {lines[0]}{mark}")
        for extra in lines[1:]:
            print(f"      {extra}")
        return
    print(f"  {num:>2}. вкладка, поделённая на {plural(len(panes), 'панель', 'панели', 'панелей')}:")
    for p in panes:
        lines = describe(p)
        mark = " (текущая)" if p is current else ""
        print(f"      – {lines[0]}{mark}")
        for extra in lines[1:]:
            print(f"        {extra}")


def _print_snapshot(snap: dict, look: Sessions, header: str, commands: bool = False) -> None:
    print(header)
    for wi, w in enumerate(snap.get("windows", [])):
        if not w["tabs"]:
            continue
        cur_i = w.get("current_index", 0)
        current = w["tabs"][cur_i] if 0 <= cur_i < len(w["tabs"]) else None
        groups = window_tabs(w)
        split = "" if w.get("layout") else " (деление экрана в этом снимке не записано)"
        print(f"\nОкно {wi + 1}: {plural(len(groups), 'вкладка', 'вкладки', 'вкладок')}{split}")
        for gi, g in enumerate(groups):
            _print_group(gi + 1, g, lambda t: _pane_lines(t, look, commands), current)
    outside = snap.get("outside", [])
    if outside:
        print("\nВне вкладок Konsole (сами не открываются):")
        for o in outside:
            state, action = _open_state(o, look)
            if o.get("kind") == "bg":
                how = f"claude respawn {o.get('job_id') or o['session_id']}"
                what = "фоновая сессия"
            else:
                how = {"take": "claude-tabs take", "": "второй раз её не открывайте",
                       "manual": f"cd -- {shlex.quote(o['cwd'])} && claude --resume {o['session_id']}"}[action]
                what = f"сессия ({o.get('kind') or '?'})"
            print(f"  • {what} «{plain(o.get('name'))}» — {short_path(o['cwd'])}; {state}")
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
    choice = choose(entries, live, boot, resolved, pin=store.pinned())
    boot_names: dict[str, str] = {}
    boots = list(dict.fromkeys(e.boot_id for e in entries))
    for i, b in enumerate(reversed(boots)):
        boot_names[b] = "текущая" if b == boot else (f"−{i}" if b != boot else "")
    print("Снимки (новые внизу). «Загрузка»: текущая, −1 — предыдущая, −2 — до неё и так далее.\n")
    print(f"  {'номер':<17} {'когда наблюдался':<36} {'загрузка':<9} {'окон':>4} {'вкладок':>7} {'панелей':>7} {'Claude':>6} {'не открыто':>10}")
    pin = store.pinned()
    for e in entries[-args.limit:]:
        mark = []
        if choice.entry and e.id == choice.entry.id:
            mark.append("← предлагается по умолчанию")
        if pin and e.id == pin.entry.id:
            mark.append(f"закреплён вами {fmt_time(pin.at)}")
        if is_resolved(e, resolved):
            mark.append("уже восстановлен" if resolved[e.id].get("how") == "restored" else "отклонён")
        span = f"{fmt_time(e.first_seen)} – {fmt_time(e.last_seen)}"
        print(f"  {e.id:<17} {span:<36} {boot_names.get(e.boot_id, '?'):<9} {e.window_count():>4} "
              f"{e.tab_count():>7} {e.pane_count():>7} {len(e.claude_tabs()):>6} {len(restorable(e, live)):>10}  {'; '.join(mark)}")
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
    choice = choose(store.entries(), live, proc.boot_id(), store.resolved(), pin=store.pinned())
    return choice.entry, live, choice


def cmd_show(args, paths: Paths) -> int:
    proc = ProcFS()
    store = Store(paths)
    entry, _live, _choice = _resolve_entry(args.id, paths, proc, store)
    if entry is None and not args.id:
        entries = store.entries()
        if not entries:
            print("Снимков пока нет.")
            return 0
        entry = entries[-1]
        print("Восстанавливать по умолчанию нечего; показываю самый свежий снимок.\n")
    if entry is None:
        return 1
    _print_snapshot(entry.snapshot, Sessions(paths, proc), commands=True,
                    header=f"Снимок {entry.id}: наблюдался {fmt_time(entry.first_seen)} – {fmt_time(entry.last_seen)}, "
                           f"{plural(entry.observations, 'раз', 'раза', 'раз')}.")
    return 0


def _plan_pane(t: dict) -> list[str]:
    if t["kind"] == "claude":
        label = t.get("title") or t.get("name") or t["session_id"]
        busy = " — в момент снимка была занята работой, задачу прервало" if t.get("status") == "busy" else ""
        late = " (открыта после закрепления)" if t.get("after_pin") else ""
        return [f"Claude «{label}» — {short_path(t['cwd'])}{late}{busy}"]
    if t.get("command"):
        return [f"оболочка — {short_path(t['cwd'])}; запущу: {shlex.join(t['command'])} (правило {t.get('program_rule')})"]
    if t.get("program_why"):
        return [f"оболочка — {short_path(t['cwd'])}; {t.get('program_line')} не запускаю: {t['program_why']}"]
    return [f"оболочка — {short_path(t['cwd'])}"]


def _print_plan(plan: dict) -> None:
    for wi, w in enumerate(plan["windows"]):
        layout = w.get("layout") if w.get("layout") is not None else list(range(len(w["tabs"])))
        cur_i = w.get("current_index", 0)
        current = w["tabs"][cur_i] if 0 <= cur_i < len(w["tabs"]) else None
        print(f"\nОкно {wi + 1}: {plural(len(layout), 'вкладка', 'вкладки', 'вкладок')}")
        for k, tree in enumerate(layout):
            _print_group(k + 1, [w["tabs"][i] for i in leaves(tree)], _plan_pane, current)
        if w.get("shells_dropped"):
            print(f"  оболочки ({w['shells_dropped']}) не открываю: {w['shells_reason']}")
        if w.get("layout_exact") is False:
            print("  порядок панелей внутри некоторых вкладок этого окна восстановлен по догадке: в момент снимка\n"
                  "  Konsole не подтвердил, какая сессия в какой панели (состав вкладок при этом верный)")
    if plan["skipped"]:
        print("\nПропускаю:")
        for t in plan["skipped"]:
            print(f"  • «{t.get('title') or t.get('name') or t['session_id']}» — {t['reason']}")
    if plan["outside"]:
        print("\nВне Konsole были ещё сессии; они не открываются сами (см. claude-tabs show).")


def _alive_windows(bus, proc: ProcFS) -> set:
    """Окна Konsole, открытые сейчас: (служба, окно, время старта процесса Konsole)."""
    alive = set()
    for service in bus.services():
        try:
            st = proc.stat(int(service.rsplit("-", 1)[1]))
        except ValueError:
            st = None
        for window in bus.windows(service):
            alive.add((service, window, st.start if st else None))
    return alive


def do_restore(paths: Paths, entry, yes: bool, dry_run: bool, all_windows: bool, delay: float,
               from_prompt: bool = False, choice=None, programs: bool = True, consent: set | None = None) -> int:
    proc = ProcFS()
    store = Store(paths)
    lock = FileLock(paths.restore_lock)
    if not dry_run and not lock.acquire(timeout=LOCK_WAIT):
        print("Сейчас идёт другое восстановление или перенос сессии; повторите через минуту.", file=sys.stderr)
        if from_prompt:
            from .prompt import notify_result
            notify_result("Вкладки не открыты: сейчас идёт другое восстановление или перенос сессии. "
                          "Повторить: claude-tabs restore")
        return 1
    try:
        live = _live_ids(paths, proc)  # перепроверка уже под блокировкой
        boot = proc.boot_id()
        pinned = choice is not None and choice.source == "pinned" and choice.entry is entry
        alive: set = set()
        if entry.boot_id == boot:
            # Снимок этой же загрузки (упала Konsole, вышли из сеанса без
            # перезагрузки): оболочки окон, которые ещё открыты, не дублируем.
            try:
                alive = _alive_windows(KonsoleBus(), proc)
            except DBusError as exc:
                LOG.warning("не удалось узнать, какие окна Konsole открыты (%s): оболочки будут открыты все", exc)
        plan = build_plan(entry, live, delay=delay, all_windows=all_windows, current_boot=boot,
                          alive_windows=alive, skip_shells=store.attempted_in_boot(entry.id, boot),
                          extra=choice.extra if pinned else None,
                          rules=load_rules(paths.config_dir) if programs else None,
                          machine_id=read_machine_id(), programs=programs, consent=consent)
        n = len(plan_claude_tabs(plan))
        progs = _plan_programs(plan)
        what = f"закреплённый вами {fmt_time(choice.pinned_at)} снимок" if pinned else "снимок"
        print(f"{what[0].upper() + what[1:]} {entry.id} ({fmt_time(entry.last_seen)}): открыть "
              f"{plural(n, 'сессию', 'сессии', 'сессий')} Claude в {plural(len(plan['windows']), 'окне', 'окнах', 'окнах')}"
              + (f" и запустить {plural(len(progs), 'программу', 'программы', 'программ')} в оболочках." if progs else "."))
        _print_plan(plan)
        if not plan["windows"]:
            idle = {t["session_id"] for t in plan["skipped"]} - running_ids(paths, proc)
            print("\nОткрывать нечего: " + ("все сессии из снимка открыты или заняты другими процессами. Подробнее: "
                  f"claude-tabs show {entry.id}" if idle else "все сессии из снимка уже работают."))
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
            LOG.warning("D-Bus недоступен (%s): окна откроются, но деление экрана не соберётся "
                        "и текущая вкладка не будет выбрана", exc)
            bus = None
        print()
        launched = launch(paths, plan, bus, proc=proc)
        if bus is None or any(info.get("service") for info in launched):
            store.mark_attempted(entry.id, boot)
        result = verify(paths, plan, proc, interactive=sys.stdout.isatty())
        failed = [t for t in plan_claude_tabs(plan) if not result.get(t["session_id"])]
        unsettled = settle_check(paths, plan, launched, bus, proc)
        if unsettled is not None:
            failed += [t for t in unsettled if t not in failed]
        # Снимки, которые будут считаться восстановленными; при закреплении — и тот, что под ним.
        done = [entry] + ([choice.base] if pinned and choice.base else [])
        # Занятую сессию план пропустил, но она могла только запускаться и не открыться.
        seen = running_ids(paths, proc) | {t["session_id"] for t in plan_claude_tabs(plan)}
        pending = {t["session_id"]: t for e in done for t in e.claude_tabs() if t["session_id"] not in seen}
        ok = n - len(failed)
        LOG.info("восстановление %s: запущено %s из %s", plan["id"], ok, n)
        print(f"\nЗапущено {ok} из {n}.")
        for info in launched:
            for problem in info.get("problems", []):
                print(f"  окно {info['window'] + 1}: {problem}.")
        if not failed and not pending and unsettled is not None:
            store.mark_resolved([e.id for e in done], "restored")
            pin = store.pinned()
            if pinned:
                store.unpin(f"снимок {entry.id} восстановлен целиком", only_at=choice.pinned_at)
            elif pin and pin.entry.id == entry.id:
                store.unpin(f"снимок {entry.id} восстановлен целиком")
        elif unsettled is None:
            print("Итоговую проверку (сидит ли каждая сессия в своей панели нового окна) выполнить не удалось.\n"
                  f"Снимок остаётся предложенным; открыть то, что ещё не работает: claude-tabs restore {entry.id}")
        else:
            # Закрепление при частичном сбое остаётся и по-прежнему включает
            # сессии, открытые после него, поэтому повтор — без номера.
            retry = "claude-tabs restore" if pinned else f"claude-tabs restore {entry.id}"
            print("Снимок остаётся предложенным. Когда причина устранена, откройте недостающее командой\n"
                  f"  {retry}\n"
                  "(откроется только то, что ещё не работает; оболочки второй раз не открываются).")
        for t in pending.values():
            print(f"  «{_tab_name(t)}» я не открывал: она была занята другим процессом, и среди работающих её пока нет.")
        look = Sessions(paths, proc) if failed else None
        for t in failed:
            state, action = _open_state(t, look)
            if action == "manual":
                print(f"  не запустилась «{_tab_name(t)}»; посмотрите её вкладку или вручную:\n"
                      f"    {manual_command(t)}")
            elif action == "take":
                print(f"  «{_tab_name(t)}» открыта, но в свою новую вкладку не попала или попала слишком поздно. "
                      "Второй раз её не открывайте; найти и забрать: claude-tabs take")
            else:
                print(f"  «{_tab_name(t)}»: {state}. Посмотрите её вкладку: Claude может ждать там ответа, например о "
                      "доверии к папке. Второй раз её не открывайте.")
        if from_prompt:
            from .prompt import notify_result
            notify_result(f"Открыто {ok} из {n} сессий Claude." + (" Подробности: claude-tabs status." if failed or pending else ""))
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
    return do_restore(paths, entry, args.yes, args.dry_run, args.all_windows, args.delay, choice=choice,
                      programs=not args.no_programs)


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
        choice = choose(store.entries(), _live_ids(paths, proc), proc.boot_id(), store.resolved(), pin=store.pinned())
        if not choice.entry:
            LOG.info("уведомление не нужно: восстанавливать нечего")
            return 0
        LOG.info("предлагаю снимок %s (%s), сессий %s", choice.entry.id, choice.source, len(choice.restorable))
        # Кнопка «Восстановить» запускает без плана, поэтому программы, которые
        # запустятся, названы в самом уведомлении. Окна здесь считаются закрытыми:
        # восстановление может открыть меньше названного, но не больше.
        try:
            shown = build_plan(
                choice.entry, _live_ids(paths, proc), current_boot=proc.boot_id(),
                skip_shells=store.attempted_in_boot(choice.entry.id, proc.boot_id()),
                extra=choice.extra if choice.source == "pinned" else None,
                rules=load_rules(paths.config_dir), machine_id=read_machine_id())
            progs, consent = _plan_programs(shown), _plan_consent(shown)
        except Exception:  # noqa: BLE001 — без списка программ они не запускаются (см. ниже)
            LOG.exception("список программ для уведомления не составлен")
            progs, consent = None, None
        action = ask(choice, programs=progs or [])
        if action == "restore":
            return do_restore(paths, choice.entry, yes=True, dry_run=False, all_windows=False,
                              delay=args.delay, from_prompt=True, choice=choice, programs=progs is not None,
                              consent=consent)
        if action == "dismiss":
            store.mark_resolved([choice.entry.id] + ([choice.base.id] if choice.base else []), "dismissed")
            if choice.source == "pinned":
                store.unpin("отклонено в уведомлении", only_at=choice.pinned_at)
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
    store.mark_resolved([entry.id] + ([_c.base.id] if _c and _c.source == "pinned" and _c.base else []), "dismissed")
    pin = store.pinned()
    if pin and pin.entry.id == entry.id:
        if store.unpin("отклонено командой dismiss", only_at=_c.pinned_at if _c and _c.source == "pinned" else None):
            print("Закрепление снято.")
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
              f"вкладок {last.tab_count()}, панелей {last.pane_count()}, сессий Claude {len(last.claude_tabs())}")
    else:
        print("Снимков пока нет.")
    pin = store.pinned()
    if pin:
        print(f"Закреплено вами {fmt_time(pin.at)}: снимок {pin.entry.id}, сессий Claude {len(pin.entry.claude_tabs())} "
              f"(снять: claude-tabs pin --cancel)")
    choice = choose(entries, _live_ids(paths, proc), proc.boot_id(), store.resolved(), pin=pin)
    if choice.entry:
        what = "закреплённый снимок " if choice.source == "pinned" else ""
        more = f", из них открытых после закрепления {len(choice.extra)}" if choice.extra else ""
        print(f"По умолчанию предлагается {what}{choice.entry.id} — не открыто {len(choice.restorable)}{more}")
    else:
        print("Восстанавливать по умолчанию нечего.")
    print(f"Отладка: {'включена' if paths.debug_flag.exists() else 'выключена'}")
    print(f"Журнал: {paths.log_file}")
    print(f"Подробный журнал (при отладке): {paths.debug_log}")
    print(f"Снимки: {paths.history_dir}")
    return 0


def cmd_pin(args, paths: Paths) -> int:
    store = Store(paths)
    if args.cancel:
        if store.unpin("снято командой pin --cancel"):
            print("Закрепление снято: после перезагрузки будет предложено последнее состояние, как обычно.")
        else:
            print("Ничего не закреплено.")
        return 0
    lock = FileLock(paths.restore_lock)
    if not lock.acquire(timeout=LOCK_WAIT):
        print("Сейчас идёт восстановление, перенос сессии или снимок; повторите через минуту.", file=sys.stderr)
        return 1
    try:
        proc = ProcFS()
        try:
            snap = _observe(paths, proc)
        except DBusError as exc:
            print(f"Не удалось опросить Konsole, ничего не закреплено: {exc}", file=sys.stderr)
            return 2
        _annotate(snap, proc, paths)
        if not claude_tabs(snap):
            print("Закреплять нечего: ни в одной вкладке Konsole сейчас не работает Claude.")
            return 1
        entry, _created = store.record(snap)
        old = store.pinned()
        pin = store.pin(entry, proc.boot_id())
    finally:
        lock.release()
    tabs = entry.claude_tabs()
    LOG.info("закреплён снимок %s: сессий Claude %s", entry.id, len(tabs))
    print(f"Закреплено {plural(len(tabs), 'сессия', 'сессии', 'сессий')} Claude: окон {entry.window_count()}, "
          f"вкладок {entry.tab_count()}, панелей {entry.pane_count()} (снимок {entry.id}, {fmt_time(pin.at)}).")
    if old and old.entry.id != entry.id:
        print(f"Прежнее закрепление ({fmt_time(old.at)}) заменено этим.")
    busy = [t for t in tabs if t.get("status") == "busy"]
    if busy:
        print("\nСейчас заняты работой (если перезагрузиться, не дождавшись, прервётся их текущая задача; "
              "сама сессия восстановится):")
        for t in busy:
            print(f"  • «{t.get('title') or t.get('name') or t['session_id']}» — {short_path(t['cwd'])}")
    print("\nТеперь из сессий можно выходить: после перезагрузки (или следующего входа в систему) будут предложены\n"
          "именно эти вкладки, а также сессии, открытые уже после закрепления. Закрепление действует, пока его\n"
          "не восстановят целиком или не отклонят; снять вручную: claude-tabs pin --cancel.")
    return 0


def cmd_programs(args, paths: Paths) -> int:
    if args.example:
        print(EXAMPLE, end="")
        return 0
    rules = load_rules(paths.config_dir)
    exists = rules.user_file.exists()
    print(f"Ваш файл правил: {rules.user_file}" + ("" if exists else
          f" (его нет; образец: claude-tabs programs --example > {shlex.quote(str(rules.user_file))})"))
    if rules.fatal:
        print(f"\n{rules.fatal[0].upper()}{rules.fatal[1:]}.")
    else:
        print("\nПравила (решает первое подходящее; ваши раньше встроенных):")
        for r in rules.rules:
            state = (f"С ОШИБКОЙ — только запрещает: {r.broken}" if r.broken
                     else ("включено" if r.enabled else "выключено"))
            print(f"  [{r.name}] — {r.source}; программы: {', '.join(r.programs)}; {state}")
            if not r.broken and r.enabled:
                shown = "та же командная строка" if r.restore == ("{argv}",) else _show_template(r.restore)
                print(f"      запуск: {shown}" + (f"; захват: {_show_template(r.capture)}" if r.capture else ""))
    proc = ProcFS()
    try:
        snap = _observe(paths, proc)
    except DBusError as exc:
        print(f"\nОткрытые панели не проверены: Konsole не ответил ({exc}).")
        return 0 if not rules.fatal else 1
    _annotate(snap, proc, paths, rules)
    progs, others = [], {}
    for w in snap.get("windows", []):
        for t in w["tabs"]:
            if t["kind"] != "shell":
                continue
            if t.get("program"):
                progs.append(t)
            elif t.get("foreground"):
                name = t["foreground"].split()[0].rsplit("/", 1)[-1]
                others[name] = others.get(name, 0) + 1
    print("\nСейчас в панелях Konsole:")
    if not progs and not others:
        print("  программ на переднем плане нет (только оболочки и Claude).")
    for t in progs:
        p = t["program"]
        verdict = (f"не вернётся: {p['refused']}" if p.get("refused")
                   else f"вернётся: {shlex.join(p['command'])} (правило {p['rule']})")
        print(f"  • {short_path(t['cwd'])}: {program_line(p)} — {verdict}")
    if others:
        listed = ", ".join(f"{n} ({c})" if c > 1 else n for n, c in sorted(others.items()))
        print(f"  Без правил (вернутся пустой оболочкой): {listed}.")
    return 0 if not rules.fatal else 1


def cmd_take(args, paths: Paths) -> int:
    from . import take
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("claude-tabs take забирает сессию в тот терминал, где набран; здесь терминала нет.", file=sys.stderr)
        return 1
    try:
        bus = KonsoleBus()
    except DBusError as exc:
        LOG.info("D-Bus недоступен: %s", exc)
        bus = None
    return take.run(paths, ProcFS(), bus)


def cmd_run_tab(args, paths: Paths) -> int:
    return run_tab(paths, args.plan, args.tab, ProcFS(), programs=args.programs)


def cmd_program_argv(args, paths: Paths) -> int:
    return program_argv(paths, args.plan, args.tab)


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
    s.add_argument("--no-programs", action="store_true",
                   help="не запускать программы из правил (ssh, vim, tmux…) — только оболочки")
    s.set_defaults(func=cmd_restore)

    s = sub.add_parser("take", help="забрать работающую сессию Claude в этот терминал (например, по SSH) или вернуть обратно")
    s.set_defaults(func=cmd_take)

    s = sub.add_parser("prompt", help="уведомление «восстановить?» (запускается при входе)")
    s.add_argument("--wait", type=float, default=0, help="подождать столько секунд перед проверкой")
    s.add_argument("--delay", type=float, default=0.8, help="пауза между запусками сессий, с")
    s.set_defaults(func=cmd_prompt)

    s = sub.add_parser("pin", help="закрепить то, что открыто сейчас: после перезагрузки предложить именно это")
    s.add_argument("--cancel", action="store_true", help="снять закрепление")
    s.set_defaults(func=cmd_pin)

    s = sub.add_parser("dismiss", help="больше не предлагать снимок по умолчанию")
    s.add_argument("id", nargs="?")
    s.set_defaults(func=cmd_dismiss)

    s = sub.add_parser("debug", help="включить или выключить отладку для всех запусков")
    s.add_argument("state", nargs="?", choices=["on", "off", "status"], default="status")
    s.set_defaults(func=cmd_debug)

    s = sub.add_parser("programs", help="правила для программ во вкладках (ssh, vim, tmux…) и что вернётся сейчас")
    s.add_argument("--example", action="store_true", help="напечатать образец файла правил")
    s.set_defaults(func=cmd_programs)

    s = sub.add_parser("status", help="состояние таймера, снимков и журналов")
    s.set_defaults(func=cmd_status)

    return p


def build_internal_parser() -> argparse.ArgumentParser:
    """Служебные команды помощника вкладки; в общей справке их нет."""
    p = _Parser(prog="claude-tabs")
    p.add_argument("--debug", action="store_true")
    sub = p.add_subparsers(dest="command", required=True, parser_class=_Parser)
    s = sub.add_parser("run-tab")
    s.add_argument("--programs", action="store_true")
    s.add_argument("plan")
    s.add_argument("tab")
    s.set_defaults(func=cmd_run_tab)
    s = sub.add_parser("program-argv")
    s.add_argument("plan")
    s.add_argument("tab")
    s.set_defaults(func=cmd_program_argv, quiet_logging=True)
    s = sub.add_parser("tab-dir")
    s.add_argument("plan")
    s.add_argument("tab")
    s.set_defaults(func=cmd_tab_dir, quiet_logging=True)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # Командные строки программ могут содержать байты не из UTF-8: печатаются
    # как есть, а не роняют команду.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="surrogateescape")
        except (AttributeError, ValueError):
            pass
    internal = any(a in ("run-tab", "tab-dir", "program-argv") for a in argv[:2])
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
