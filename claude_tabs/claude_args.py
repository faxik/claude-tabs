"""Командная строка Claude Code: какие ключи запуска переносятся, а какие теряются."""
from __future__ import annotations

import os
import re

# Флаги запуска, которые переносятся при возобновлении. Всё остальное
# отбрасывается: позиционные аргументы (стартовый запрос — его нельзя
# отправить повторно), выбор сессии (--resume, --continue, --session-id,
# --fork-session, --name), а также любые незнакомые флаги.
BOOL_FLAGS = {
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--chrome", "--no-chrome", "--ide", "--strict-mcp-config", "--verbose",
}
VALUE_FLAGS = {"--permission-mode", "--model", "--effort", "--agent", "--fallback-model",
               "--settings", "--plugin-dir"}
VARIADIC_FLAGS = {"--add-dir", "--mcp-config", "--allowedTools", "--allowed-tools",
                  "--disallowedTools", "--disallowed-tools"}
PATH_FLAGS = {"--add-dir", "--plugin-dir", "--mcp-config", "--settings"}
# Флаги, которые не переносятся, но берут значение: значение отбрасывается
# вместе с ними, иначе текст вроде «--dangerously-skip-permissions» в значении
# прочитался бы как флаг.
DROP_REQUIRED_VALUE = {"--session-id", "--name", "-n", "--system-prompt", "--append-system-prompt",
                       "--system-prompt-file", "--append-system-prompt-file", "--output-format",
                       "--input-format", "--max-turns", "--tools", "--betas", "--setting-sources",
                       "--json-schema", "--permission-prompt-tool", "--max-budget-usd", "--agents",
                       "--environment", "--plugin-url", "--remote-control-session-name-prefix"}
# Выбор и имя сессии: при возобновлении их заменяет --resume, терять нечего.
OPTION_RE = re.compile(r"--?[A-Za-z][\w-]*")   # имя ключа, а не текст запроса, начатый с «-»
SESSION_FLAGS = {"--resume", "-r", "--continue", "-c", "--session-id", "--fork-session", "--name", "-n"}
DROP_OPTIONAL_VALUE = {"--resume", "-r", "--worktree", "-w", "--from-pr", "--teleport", "--cloud",
                       "--remote-control", "--debug"}


def _absolute(value: str, cwd: str) -> str:
    """Относительный путь в флаге делаем абсолютным относительно папки запуска."""
    if not value or value.startswith(("{", "[", "/")) or not cwd:
        return value
    return os.path.normpath(os.path.join(cwd, value))


def filter_flags(argv: list[str], cwd: str) -> list[str]:
    """Оставить только переносимые флаги из командной строки процесса Claude."""
    return split_flags(argv, cwd)[0]


def split_flags(argv: list[str], cwd: str) -> tuple[list[str], list[str]]:
    """Переносимые флаги и имена тех, что потеряются (без значений: в них
    бывают секреты). Стартовый запрос и выбор сессии потерей не считаются."""
    out: list[str] = []
    lost: list[str] = []
    args = argv[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break  # дальше только позиционные аргументы (текст запроса)
        if arg.startswith("--") and "=" in arg:
            name, _, inline = arg.partition("=")
        else:
            name, inline = arg, None
        if name in BOOL_FLAGS and inline is None:
            out.append(name)
            i += 1
            continue
        if name in VALUE_FLAGS or name in VARIADIC_FLAGS:
            i += 1
            values: list[str] = []
            if inline is not None:
                values = [inline]
            elif name in VARIADIC_FLAGS:
                while i < len(args) and not args[i].startswith("-"):
                    values.append(args[i])
                    i += 1
            elif i < len(args):
                values = [args[i]]
                i += 1
            if not values:
                continue
            if name in PATH_FLAGS:
                values = [_absolute(v, cwd) for v in values]
            if name in VARIADIC_FLAGS:
                out.append(name)
                out.extend(values)
            else:
                out.extend([name, values[0]])
            continue
        if OPTION_RE.fullmatch(name) and name not in SESSION_FLAGS and name not in lost:
            lost.append(name)
        if inline is None and name in DROP_REQUIRED_VALUE:
            i += 2  # флаг и его значение, каким бы оно ни было
            continue
        if inline is None and name in DROP_OPTIONAL_VALUE:
            i += 2 if i + 1 < len(args) and not args[i + 1].startswith("-") else 1
            continue
        i += 1  # позиционный аргумент, выбор сессии или незнакомый флаг — не переносим
    return out, lost
