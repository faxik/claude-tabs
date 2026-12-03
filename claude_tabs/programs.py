"""Правила для программ во вкладках, кроме Claude: что запустить снова после
перезагрузки и как (docs/design.md, «Третья итерация»).

Правило применяется один раз — при снимке, пока программа жива: проверяется её
процесс, разбираются аргументы, проверяются файлы, выполняется захват. В снимок
пишется итог — готовая команда или причина отказа — вместе с именем и
отпечатком правила. План восстановления запускает команду, только если и сейчас
за эту программу решает то же правило с тем же отпечатком."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import stat as stat_mod
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .common import LOG
from .procfs import ProcFS, looks_like_claude

BUILTIN_FILE = Path(__file__).with_name("programs.toml")
RULE_KEYS = frozenset({"programs", "exe", "args", "restore", "capture", "capture_env", "enabled"})
ARGS_KEYS = frozenset({"short", "long", "values", "min", "max", "order", "files", "paths"})
# Версия логики проверки: входит в отпечаток правила, поэтому решения, принятые
# старой (более мягкой) проверкой, после обновления не исполняются.
CHECK_VERSION = 2
MAX_ARGS = 64
MAX_ARGV_BYTES = 4096
CAPTURE_TIMEOUT = 2.0
CAPTURE_BUDGET = 5.0
CAPTURE_MAX_BYTES = 65536
CAPTURED_MAX = 200
CAPTURED_PUNCT = frozenset(" _.,@%+=:/-")
TEMP_DIRS = ("/tmp", "/var/tmp", "/dev", "/proc", "/sys", "/run")
COMM_LEN = 15  # ядро обрезает имя процесса до 15 знаков
PLACEHOLDER_RE = re.compile(r"\{(argv|args|captured)\}")
SHORT_RE = re.compile(r"(?:[A-Za-z0-9]:?)*")
LONG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*=?")
ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LINE_NUMBER_RE = re.compile(r"\+\d*")


class RuleError(ValueError):
    """Ошибка в правиле или отказ разбора аргументов (текст — для человека)."""


@dataclass(frozen=True)
class ArgSpec:
    any: bool = False
    flags: frozenset = frozenset()
    valued: frozenset = frozenset()
    long_flags: frozenset = frozenset()
    long_valued: frozenset = frozenset()
    values: tuple = ()          # ((имя ключа без дефисов, (образцы, …)), …)
    min: int = 0
    max: int | None = 0         # None — сколько угодно
    order: str = "any"
    files: bool = False
    paths: frozenset = frozenset()  # ключи, чьё значение — путь к файлу


@dataclass
class Rule:
    name: str
    source: str
    programs: tuple
    fingerprint: str
    enabled: bool = True
    broken: str | None = None   # правило с ошибкой не запускает, а только запрещает
    exe: tuple | None = None
    args: ArgSpec = field(default_factory=ArgSpec)
    restore: tuple = ("{argv}",)
    capture: tuple | None = None
    capture_env: tuple = ()


@dataclass
class RuleSet:
    rules: list
    errors: list
    fatal: str | None
    user_file: Path

    def match(self, names) -> Rule | None:
        """Первое правило, под чьи programs подошла программа. Решает оно, в том
        числе отказом: следующему правилу программа не передаётся. Отключённое
        правило (enabled = false) пропускается; правило с ошибкой — запрещает."""
        names = [n for n in names if n]
        for rule in self.rules:
            if not rule.enabled and not rule.broken:
                continue
            if any(_name_matches(n, p) for n in names for p in rule.programs):
                return rule
        return None

    def by_name(self, name: str) -> Rule | None:
        return next((r for r in self.rules if r.name == name), None)


def _name_matches(name: str, program: str) -> bool:
    return name == program or (len(name) == COMM_LEN and program.startswith(name))


# --- загрузка ----------------------------------------------------------------

def load_rules(config_dir, builtin_file: Path = BUILTIN_FILE) -> RuleSet:
    """Встроенные правила, затем пользовательские. Никогда не поднимает
    исключений: ошибка в правилах не должна срывать снимки и Claude. Всё
    непредвиденное (число в 5000 цифр, вложенность глубже стека — tomllib
    отвечает на них ValueError и RecursionError) — как испорченный файл:
    программы не запускаются."""
    try:
        return _load_rules(config_dir, builtin_file)
    except Exception as exc:  # noqa: BLE001
        msg = (f"правила программ не загружены ({type(exc).__name__}: {exc}); "
               f"программы не запускаются (Claude и снимки работают как обычно)")
        LOG.error(msg)
        return RuleSet([], [msg], msg, Path(config_dir) / "programs.toml")


def _load_rules(config_dir, builtin_file: Path) -> RuleSet:
    user_file = Path(config_dir) / "programs.toml"
    try:
        builtin = tomllib.loads(Path(builtin_file).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        msg = f"встроенные правила ({builtin_file}) не прочитаны: {exc}; программы не запускаются"
        LOG.error(msg)
        return RuleSet([], [msg], msg, user_file)
    try:
        user = tomllib.loads(user_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        user = {}
    except Exception as exc:  # noqa: BLE001 — и ValueError, RecursionError из tomllib
        # Не «пользовательских правил нет», а «ни одного»: иначе испорченный файл
        # молча вернул бы встроенное правило, которое человек отключил.
        msg = (f"файл правил {user_file} не прочитан ({exc}); пока он с ошибкой, "
               f"программы не запускаются (Claude и снимки работают как обычно)")
        LOG.warning(msg)
        return RuleSet([], [msg], msg, user_file)
    rules, errors = [], []
    for name in list(user) + [n for n in builtin if n not in user]:
        raw = user[name] if name in user else builtin[name]
        if name in user and name in builtin:
            source = "встроенное, изменено вами"
        else:
            source = "ваше" if name in user else "встроенное"
        fp = ""
        try:
            if name in user and name in builtin:
                raw = _merge(builtin[name], user[name])
            fp = _fingerprint(name, raw)
            rules.append(_build(name, raw, source, fp))
        except Exception as exc:  # noqa: BLE001 — RuleError и всё непредвиденное
            msg = f"правило [{name}] ({source}) отброшено: {exc}"
            errors.append(msg)
            LOG.warning(msg)
            names = _names_of(name, raw)
            if names is None:
                # Отброшенное правило запрещает свои программы; если из programs не
                # понять, какие это, запрет мог бы не сработать — значит, не запускать ничего.
                fatal = (f"правило [{name}] ({source}): в programs не понять, какие программы оно "
                         f"запрещает; пока это так, программы не запускаются")
                LOG.warning(fatal)
                return RuleSet([], errors + [fatal], fatal, user_file)
            rules.append(Rule(name=name, source=source, programs=names, fingerprint=fp,
                              enabled=False, broken=str(exc)))
    return RuleSet(rules, errors, None, user_file)


def _merge(base, mine):
    if not isinstance(base, dict) or not isinstance(mine, dict):
        return mine
    merged = dict(base)
    for key, value in mine.items():
        if key == "args" and isinstance(value, dict) and isinstance(base.get("args"), dict):
            merged["args"] = {**base["args"], **value}
        else:
            merged[key] = value
    return merged


def _fingerprint(name: str, raw) -> str:
    text = json.dumps([CHECK_VERSION, name, raw], sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _names_of(name: str, raw) -> tuple | None:
    """Имена, которые запрещает отброшенное правило: всё, что в programs похоже на
    имя (последняя часть пути), а без programs — имя правила. None — programs есть,
    но имён в нём не найти."""
    progs = raw.get("programs") if isinstance(raw, dict) else None
    if progs is None:
        return (name,)
    items = [progs] if isinstance(progs, str) else progs if isinstance(progs, list) else []
    found = tuple(dict.fromkeys(os.path.basename(p) for p in items if isinstance(p, str) and os.path.basename(p)))
    return found or None


def _clean(text: str, what: str, allow_tab: bool = False) -> str:
    if any((ord(ch) < 32 and not (allow_tab and ch == "\t")) or ord(ch) == 127 for ch in text):
        raise RuleError(f"{what}: управляющий символ в строке")
    return text


def _str_list(value, what: str, *, allow_empty_list=False, allow_empty_items=False, allow_tab=False) -> tuple:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise RuleError(f"{what}: ожидался список строк")
    if not value and not allow_empty_list:
        raise RuleError(f"{what}: пустой список")
    if not allow_empty_items and any(not v for v in value):
        raise RuleError(f"{what}: пустая строка в списке")
    return tuple(_clean(v, what, allow_tab) for v in value)


def _int(value, what: str) -> int:
    if type(value) is not int or value < 0:
        raise RuleError(f"{what}: ожидалось целое число не меньше нуля")
    return value


def _build(name: str, raw, source: str, fp: str) -> Rule:
    if not isinstance(raw, dict):
        raise RuleError("ожидалась таблица с ключами")
    unknown = sorted(set(raw) - RULE_KEYS)
    if unknown:
        raise RuleError(f"неизвестный ключ {unknown[0]} (допустимы: {', '.join(sorted(RULE_KEYS))})")
    programs = _str_list(raw.get("programs", [name]), "programs")
    if any("/" in p for p in programs):
        raise RuleError("programs: имя программы без пути (последняя часть)")
    exe = _str_list(raw["exe"], "exe") if "exe" in raw else None
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise RuleError("enabled: ожидалось true или false")
    args = _build_args(raw.get("args"))
    restore = _str_list(raw.get("restore", ["{argv}"]), "restore", allow_empty_items=True)
    if not restore[0]:
        raise RuleError("restore: первый элемент — программа, он не может быть пустым")
    for el in restore:
        for m in PLACEHOLDER_RE.finditer(el):
            if m.group(1) in ("argv", "args") and el != m.group(0):
                raise RuleError("restore: {argv} и {args} пишутся только отдельным элементом")
    # Табуляция допустима: ответ захвата — строки «номер процесса<TAB>значение».
    capture = _str_list(raw["capture"], "capture", allow_tab=True) if "capture" in raw else None
    uses = any("{captured}" in el for el in restore)
    if uses and not capture:
        raise RuleError("restore использует {captured}, но capture не задан")
    if capture and not uses:
        raise RuleError("capture задан, но {captured} в restore не используется")
    capture_env = _str_list(raw.get("capture_env", []), "capture_env", allow_empty_list=True)
    if any(not ENV_RE.fullmatch(v) for v in capture_env):
        raise RuleError("capture_env: имена переменных окружения")
    return Rule(name=name, source=source, programs=programs, fingerprint=fp, enabled=enabled, exe=exe,
                args=args, restore=restore, capture=capture, capture_env=capture_env)


def _build_args(value) -> ArgSpec:
    if value is None:
        return ArgSpec()          # только запуск без аргументов
    if value == "any":
        return ArgSpec(any=True)
    if not isinstance(value, dict):
        raise RuleError('args: "any" или таблица [имя.args]')
    unknown = sorted(set(value) - ARGS_KEYS)
    if unknown:
        raise RuleError(f"args: неизвестный ключ {unknown[0]} (допустимы: {', '.join(sorted(ARGS_KEYS))})")
    short = value.get("short", "")
    if not isinstance(short, str) or not SHORT_RE.fullmatch(short):
        raise RuleError("args.short: буквы и цифры, двоеточие после буквы — ключ со значением")
    flags, valued = set(), set()
    for i, ch in enumerate(short):
        if ch == ":":
            continue
        (valued if short[i + 1:i + 2] == ":" else flags).add(ch)
    longs = _str_list(value.get("long", []), "args.long", allow_empty_list=True)
    if any(not LONG_RE.fullmatch(x) for x in longs):
        raise RuleError("args.long: имена длинных ключей без дефисов, со знаком = — со значением")
    long_valued = {x[:-1] for x in longs if x.endswith("=")}
    long_flags = {x for x in longs if not x.endswith("=")}
    values = value.get("values", {})
    if not isinstance(values, dict):
        raise RuleError("args.values: ожидалась таблица «ключ = [образцы]»")
    vals = []
    for key, pats in values.items():
        if key not in valued and key not in long_valued:
            raise RuleError(f"args.values: ключа со значением {key} нет в short/long")
        vals.append((key, _str_list(pats, f"args.values.{key}")))
    lo = _int(value.get("min", 0), "args.min")
    hi = _int(value["max"], "args.max") if "max" in value else None
    if hi is not None and hi < lo:
        raise RuleError("args.max меньше args.min")
    order = value.get("order", "any")
    if order not in ("any", "first"):
        raise RuleError('args.order: "any" или "first"')
    files = value.get("files", False)
    if not isinstance(files, bool):
        raise RuleError("args.files: ожидалось true или false")
    paths = _str_list(value.get("paths", []), "args.paths", allow_empty_list=True)
    for key in paths:
        if key not in valued and key not in long_valued:
            raise RuleError(f"args.paths: ключа со значением {key} нет в short/long")
    return ArgSpec(False, frozenset(flags), frozenset(valued), frozenset(long_flags), frozenset(long_valued),
                   tuple(vals), lo, hi, order, files, frozenset(paths))


# --- разбор аргументов ---------------------------------------------------------

def parse_args(args: list[str], spec: ArgSpec) -> tuple[list, list]:
    """Свой разбор вместо модуля getopt: тот зависит от окружения (POSIXLY_CORRECT
    меняет порядок разбора) и не сообщает, какие аргументы стояли после «--».
    Возвращает ([(ключ, значение|None)], [(позиционный аргумент, после «--»)])."""
    opts, pos = [], []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        i += 1
        if a == "--":
            pos.extend((x, True) for x in args[i:])
            break
        if a.startswith("--"):
            name, eq, val = a[2:].partition("=")
            if name in spec.long_valued:
                if not eq:
                    if i >= n:
                        raise RuleError(f"ключу --{name} не хватает значения")
                    val, i = args[i], i + 1
                opts.append((name, val))
            elif name in spec.long_flags and not eq:
                opts.append((name, None))
            else:
                raise RuleError(f"ключ --{name} правилом не разрешён")
            continue
        if a.startswith("-") and a != "-":
            j = 1
            while j < len(a):
                ch = a[j]
                j += 1
                if ch in spec.valued:
                    val = a[j:]
                    if not val:
                        if i >= n:
                            raise RuleError(f"ключу -{ch} не хватает значения")
                        val, i = args[i], i + 1
                    opts.append((ch, val))
                    break
                if ch in spec.flags:
                    opts.append((ch, None))
                    continue
                raise RuleError(f"ключ -{ch} правилом не разрешён")
            continue
        pos.append((a, False))
        if spec.order == "first":
            pos.extend((x, False) for x in args[i:])
            break
    return opts, pos


def check_args(argv: list[str], spec: ArgSpec) -> tuple[str | None, list]:
    """(причина отказа или None, позиционные аргументы для проверки файлов)."""
    why, pos, _ = check_args_full(argv, spec)
    return why, pos


def check_args_full(argv: list[str], spec: ArgSpec) -> tuple[str | None, list, list]:
    """То же и значения ключей-путей (args.paths) для проверки временных папок."""
    if spec.any:
        return None, [], []
    try:
        opts, pos = parse_args(argv[1:], spec)
    except RuleError as exc:
        return str(exc), [], []
    allowed = dict(spec.values)
    for key, val in opts:
        pats = allowed.get(key)
        if pats is None:
            continue
        shown = f"-{key}" if len(key) == 1 else f"--{key}"
        if any(ch.isspace() for ch in val) or not any(
                fnmatch.fnmatchcase(val.casefold(), p.casefold()) for p in pats):
            return f"значение {shown} {val} правилом не разрешено", [], []
    if len(pos) < spec.min:
        return "не хватает аргументов", [], []
    if spec.max is not None and len(pos) > spec.max:
        extra = shlex.join(t for t, _ in pos[spec.max:])
        return f"лишние аргументы ({extra}): правило разрешает не больше {spec.max}", [], []
    return None, pos, [val for key, val in opts if key in spec.paths]


def _temp_list(env: dict | None, temp_dirs) -> list[str]:
    temps = list(temp_dirs)
    tmpdir = (env or {}).get("TMPDIR")
    if tmpdir and os.path.isabs(tmpdir):
        temps.append(tmpdir)
    return [os.path.realpath(t) for t in temps]


def _in_temp(tok: str, real: str, temps: list[str]) -> str | None:
    for t in temps:
        if real == t or real.startswith(t.rstrip("/") + "/"):
            return f"{tok} лежит во временной или служебной папке ({t}); после перезагрузки его может не быть"
    return None


def check_paths(values: list[str], shell_cwd: str | None, env: dict | None, temp_dirs=TEMP_DIRS) -> str | None:
    """Пути в значениях ключей (ssh -i, -I, -S) и в argv[0] со слешем: из
    временной папки после перезагрузки загрузилось бы то, что туда успели
    положить, — поэтому такие не повторяются."""
    temps = _temp_list(env, temp_dirs)
    for tok in values:
        path = tok if os.path.isabs(tok) else os.path.join(shell_cwd or "/", tok)
        why = _in_temp(tok, os.path.realpath(path), temps)
        if why:
            return why
    return None


def check_files(pos: list, shell_cwd: str | None, prog_cwd: str | None, env: dict | None,
                temp_dirs=TEMP_DIRS) -> str | None:
    """Позиционные аргументы — имена файлов: временные, служебные, не обычные
    файлы, стандартный ввод и адреса не повторяются."""
    temps = _temp_list(env, temp_dirs)
    for tok, after_dd in pos:
        if not after_dd and tok.startswith("+"):
            if LINE_NUMBER_RE.fullmatch(tok):
                continue
            return f"«{tok}» — команда редактора, а не имя файла"
        if tok == "-":
            return "чтение со стандартного ввода («-»)"
        if "://" in tok:
            return f"«{tok}» — адрес, а не файл"
        if os.path.isabs(tok):
            path = tok
        else:
            if not shell_cwd:
                return "неизвестна папка оболочки"
            if prog_cwd != shell_cwd:
                return "папки программы и оболочки разошлись: непонятно, от какой отсчитывать имена файлов"
            path = os.path.join(shell_cwd, tok)
        real = os.path.realpath(path)
        why = _in_temp(tok, real, temps)
        if why:
            return why
        try:
            st = os.stat(real)
        except FileNotFoundError:
            continue            # новый, ещё не записанный файл
        except OSError as exc:
            return f"{tok}: проверить не удалось ({exc.strerror})"
        if not (stat_mod.S_ISREG(st.st_mode) or stat_mod.S_ISDIR(st.st_mode)):
            return f"{tok} — не обычный файл"
    return None


def substitute(template, argv: list[str], captured: str | None) -> list[str]:
    """Один проход: вставленные значения повторно не разбираются."""
    out = []
    for el in template:
        if el == "{argv}":
            out.extend(argv)
        elif el == "{args}":
            out.extend(argv[1:])
        else:
            out.append(PLACEHOLDER_RE.sub(lambda m: captured if m.group(1) == "captured" else m.group(0), el))
    return out


def valid_captured(value: str) -> bool:
    """Без обрезки и исправлений: обрезанное имя — другое имя. Без «#»: tmux
    выполняет #(…) в имени сеанса (проверено опытом 03.12.2026)."""
    return 0 < len(value) <= CAPTURED_MAX and all(ch.isalnum() or ch in CAPTURED_PUNCT for ch in value)


# --- снимок ----------------------------------------------------------------------

def read_machine_id(path: str = "/etc/machine-id") -> str | None:
    try:
        return Path(path).read_text().strip() or None
    except OSError:
        return None


def _live_exe(exe: str) -> str:
    # После обновления пакета работающий файл заменён: ядро дописывает « (deleted)»,
    # а повтор найдёт по тому же пути новую версию — её и сравниваем.
    return exe.removesuffix(" (deleted)")


def same_program(argv0: str, exe: str | None, cwd: str | None, env: dict) -> bool:
    """Повтор запустит argv[0] так же, как оболочка: по PATH программы или по пути от
    папки запуска. Это должен быть тот самый файл, что работает сейчас
    (/proc/<pid>/exe): иначе проверялся один исполняемый файл, а запустится другой
    (процесс ssh с argv[0] «/bin/sh» вернулся бы как «/bin/sh host»)."""
    if not exe:
        return False
    if "/" in argv0:
        found = os.path.join(cwd or "/", argv0)
    else:
        # Относительные и пустые элементы PATH оболочка отсчитывала от папки запуска,
        # а не от папки, где работает claude-tabs.
        path = os.pathsep.join(os.path.join(cwd or "/", d) for d in env.get("PATH", os.defpath).split(os.pathsep))
        found = shutil.which(argv0, path=path)
    return bool(found) and os.path.realpath(found) == os.path.realpath(_live_exe(exe))


def inspect_pane(tab: dict, proc: ProcFS, rules: RuleSet, temp_dirs=TEMP_DIRS) -> dict | None:
    """Программа переднего плана панели-оболочки: запись для снимка или None,
    если ни одно правило к ней не относится (тогда её аргументы не хранятся)."""
    fg, sh = tab.get("fg_pid"), tab.get("shell_pid")
    if not fg or not sh or fg == sh:
        return None
    argv = proc.cmdline(fg)
    if not argv:
        return None
    comm = proc.comm(fg)
    names = sorted({os.path.basename(argv[0]), *([comm] if comm else [])})
    rule = rules.match(names)
    if rule is None:
        return None
    rec = {"rule": rule.name, "fingerprint": rule.fingerprint, "names": names}

    def refuse(why: str) -> dict:
        rec["refused"] = why
        return rec

    if len(argv) > MAX_ARGS or sum(len(os.fsencode(a)) + 1 for a in argv) > MAX_ARGV_BYTES:
        return refuse("слишком длинная командная строка")
    rec["argv"] = argv
    if rule.broken:
        return refuse(f"правило [{rule.name}] с ошибкой: {rule.broken}")
    if any(ord(ch) < 32 or ord(ch) == 127 for a in argv for ch in a):
        return refuse("в аргументах есть управляющие символы")
    if looks_like_claude(argv) or "claude" in names:
        # Сессии Claude возвращаются своим путём, с защитой от второго экземпляра;
        # правило программ повторило бы claude --resume мимо неё.
        return refuse("это Claude: сессии Claude возвращаются отдельно")
    st0 = proc.stat(fg)
    if st0 is None or st0.ppid != sh:
        return refuse("программа запущена не прямо из оболочки панели (через su, sudo, другую программу)")
    tty = proc.fd_target(sh, 0)
    # Ввод — терминал панели; вывод — терминал или /dev/null: настоящий ssh после входа
    # (ControlMaster/ControlPersist) сам подменяет свой вывод на /dev/null, держа терминал
    # в копиях дескрипторов (замерено 03.12.2026), и строгая проверка отвергала бы его всегда.
    if (not tty or proc.fd_target(fg, 0) != tty
            or any(proc.fd_target(fg, fd) not in (tty, "/dev/null") for fd in (1, 2))):
        return refuse("ввод или вывод программы не терминал панели (конвейер или перенаправление)")
    # Конвейер «ssh h | tee log»: соседи по конвейеру — дети той же оболочки в той же группе
    # процессов. Свои дети программы не в счёт (ssh -J держит в своей группе вспомогательный ssh).
    if any(p != fg and s is not None and s.pgrp == fg and s.ppid == sh
           for p in proc.pids() for s in [proc.stat(p)]):
        return refuse("программа — часть конвейера (… | …)")
    if proc.uid(fg) != proc.uid(sh) or any(proc.namespace(fg, k) != proc.namespace(sh, k) for k in ("mnt", "net")):
        return refuse("программа работает от другого пользователя или в другом пространстве имён")
    env_fg, env_sh = proc.environ(fg) or {}, proc.environ(sh) or {}
    if env_fg.get("LD_PRELOAD") != env_sh.get("LD_PRELOAD"):
        return refuse("программа запущена через обёртку (LD_PRELOAD: torsocks, proxychains и т. п.)")
    exe = proc.exe(fg)
    rec["exe"] = exe
    if rule.exe and not any(fnmatch.fnmatchcase(os.path.basename(_live_exe(exe or "")), p) for p in rule.exe):
        return refuse(f"исполняемый файл {exe} не тот, что ждёт правило ({', '.join(rule.exe)})")
    shell_cwd = proc.cwd(sh)
    if not same_program(argv[0], exe, shell_cwd, env_fg):
        return refuse(f"по имени {argv[0]} повтор нашёл бы не тот файл, что работает сейчас ({exe})")
    why, pos, path_values = check_args_full(argv, rule.args)
    if why:
        return refuse(why)
    why = check_paths(path_values + ([argv[0]] if "/" in argv[0] else []), shell_cwd, env_fg, temp_dirs)
    if why:
        return refuse(why)
    if rule.args.files:
        why = check_files(pos, shell_cwd, proc.cwd(fg), env_fg, temp_dirs)
        if why:
            return refuse(why)
    st1 = proc.stat(fg)
    if proc.cmdline(fg) != argv or st1 is None or st1.start != st0.start or st1.ppid != sh:
        return refuse("процесс сменился во время проверки")
    if rule.capture:
        rec["_capture"] = {"pid": fg, "env": {k: env_fg[k] for k in rule.capture_env if k in env_fg}}
    else:
        rec["command"] = substitute(rule.restore, argv, None)
    return rec


def run_capture(argv: list[str], env_extra: dict, timeout: float) -> tuple[list | None, str | None]:
    """Команда захвата: без оболочки, ввод закрыт, своя группа процессов (по
    истечении времени убивается вся), ответ не длиннее CAPTURE_MAX_BYTES —
    длиннее значит отказ, а не разбор обрезка."""
    env = dict(os.environ)
    env.update(env_extra)
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env=env, start_new_session=True)
    except OSError as exc:
        return None, f"не запустить {argv[0]}: {exc.strerror}"
    deadline = time.monotonic() + timeout
    buf = bytearray()
    try:
        fd = p.stdout.fileno()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None, f"нет ответа за {timeout:g} с"
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > CAPTURE_MAX_BYTES:
                return None, "слишком длинный ответ"
        try:
            code = p.wait(timeout=max(0.05, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return None, "не завершилась вовремя"
        if code != 0:
            return None, f"завершилась с кодом {code}"
        return buf.decode("utf-8", "surrogateescape").splitlines(), None
    finally:
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.wait()
        p.stdout.close()


def annotate(snapshot: dict, proc: ProcFS, rules: RuleSet | None, *, machine_id: str | None = None,
             temp_dirs=TEMP_DIRS, capture=run_capture, budget: float = CAPTURE_BUDGET) -> None:
    """Дописать в снимок программы панелей-оболочек (поле program). Захват —
    не больше раза на правило и набор переменных за снимок, в общем бюджете."""
    snapshot["machine_id"] = machine_id if machine_id is not None else read_machine_id()
    if rules is None or rules.fatal:
        return
    pending = []
    for w in snapshot.get("windows", []):
        for t in w.get("tabs", []):
            if t.get("kind") != "shell":
                continue
            rec = inspect_pane(t, proc, rules, temp_dirs)
            if rec is None:
                continue
            t["program"] = rec
            if "_capture" in rec:
                pending.append(rec)
    groups: dict = {}
    for rec in pending:
        key = (rec["rule"], tuple(sorted(rec["_capture"]["env"].items())))
        groups.setdefault(key, []).append(rec)
    started = time.monotonic()
    for (name, env), recs in groups.items():
        rule = rules.by_name(name)
        left = budget - (time.monotonic() - started)
        if left <= 0:
            lines, err = None, "не хватило времени на захват"
        else:
            lines, err = capture(list(rule.capture), dict(env), min(CAPTURE_TIMEOUT, left))
        for rec in recs:
            pid = rec.pop("_capture")["pid"]
            if lines is None:
                rec["refused"] = f"захват ({shlex.join(rule.capture)}) не удался: {err}"
                continue
            found = [v for k, sep, v in (line.partition("\t") for line in lines) if sep and k == str(pid)]
            if len(found) != 1:
                rec["refused"] = ("захват не назвал значения для этой панели" if not found
                                  else "захват назвал для этой панели несколько значений")
                continue
            if not valid_captured(found[0]):
                rec["refused"] = (f"захваченное значение «{found[0][:60]}» недопустимо: разрешены буквы, цифры, "
                                  f"пробел и _.,@%+=:/-, не длиннее {CAPTURED_MAX}")
                continue
            rec["captured"] = found[0]
            rec["command"] = substitute(rule.restore, rec["argv"], found[0])


# --- план ------------------------------------------------------------------------

def plan_command(prog: dict, rules: RuleSet | None, *, machine_id: str | None, snapshot_machine: str | None,
                 enabled: bool = True) -> tuple[list | None, str | None]:
    """(команда, None) или (None, причина), почему программа панели не запускается."""
    if not enabled:
        return None, "программы отключены ключом --no-programs"
    if prog.get("refused"):
        return None, prog["refused"]
    if rules is None:
        return None, "правила программ не загружены"
    if rules.fatal:
        return None, rules.fatal
    if snapshot_machine != machine_id:
        return None, "снимок сделан на другой машине"
    rule = rules.match(prog.get("names") or [])
    if (rule is None or rule.broken or rule.name != prog.get("rule")
            or rule.fingerprint != prog.get("fingerprint")):
        return None, ("правило для этой программы изменилось после снимка (или обновился claude-tabs); "
                      "запустить можно вручную, строка выше")
    cmd = prog.get("command")
    if not (isinstance(cmd, list) and cmd and all(isinstance(a, str) for a in cmd) and cmd[0]):
        return None, "в снимке нет готовой команды"
    return cmd, None


def program_line(prog: dict) -> str:
    argv = prog.get("argv")
    return shlex.join(argv) if argv else " / ".join(prog.get("names") or [])


EXAMPLE = """# ~/.config/claude-tabs/programs.toml — какие программы во вкладках Konsole
# запускать снова после перезагрузки. Правило применяется при снимке (раз в 2
# минуты), поэтому новое правило действует со следующего снимка. Проверить:
# claude-tabs programs. Подробно: README, раздел «Другие программы».

# Отключить встроенное правило:
# [tmux]
# enabled = false

# Добавить разрешённый параметр -o к встроенному правилу ssh. Остальные ключи правила
# остаются, но список values для -o заменяется целиком — перечислите все нужные
# (встроенный список — в claude_tabs/programs.toml):
# [ssh.args]
# values = { o = ["Port=*", "User=*", "ServerAliveInterval=*", "StrictHostKeyChecking=*"] }

# Простое правило: htop без аргументов (без таблицы args — только запуск без аргументов).
# [htop]

# Программа с любыми аргументами — на вашу ответственность: повторится как было.
# [btop]
# args = "any"

# Просмотр файлов: less с ключами -N -S и именами файлов (временные не повторяются).
# [less]
# args = { short = "NSRi", files = true }

# Запуск другой командой: вместо записанной строки — своя.
# [mc]
# restore = ["mc", "--nosubshell"]
"""
