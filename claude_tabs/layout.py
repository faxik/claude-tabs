"""Деление экрана Konsole: разбор дерева панелей, сопоставление панелей и
сессий, подготовка дерева к восстановлению.

Дерево вкладки в снимке и в плане — это либо лист (ключ панели), либо узел
{"o": "h" | "v", "sizes": [целые проценты] | None, "c": [дети]}. «h» — панели
слева направо, «v» — сверху вниз. В снимке ключ листа — номер сессии Konsole
(konsole_session), в плане — номер панели в плоском списке плана.
"""
from __future__ import annotations

import re

_NODE = re.compile(r"\((\d+)\)([\[{])")
_NUM = re.compile(r"\d+")
# Доля меньше этой — панель практически скрыта (например, соседняя развёрнута
# на всю вкладку): такие пропорции не сохраняем, Konsole поделит поровну.
MIN_SHARE = 3


class LayoutError(ValueError):
    pass


def parse_hierarchy(text: str) -> dict:
    """Разобрать строку Window.viewHierarchy одной вкладки.

    «(0){11|(24)[30|66|62]}» → {"id": 0, "o": "v", "c": [11, {"id": 24, "o": "h",
    "c": [30, 66, 62]}]}: в скобках — номер разделителя, «[ ]» — слева направо,
    «{ }» — сверху вниз, числа — номера видов (не номера сессий)."""
    text = text.strip()
    pos = 0

    def node() -> dict:
        nonlocal pos
        m = _NODE.match(text, pos)
        if not m:
            raise LayoutError(f"не разобрать дерево панелей {text!r} у позиции {pos}")
        nid, bracket = int(m.group(1)), m.group(2)
        close = "]" if bracket == "[" else "}"
        pos = m.end()
        kids: list = []
        while True:
            if pos >= len(text):
                raise LayoutError(f"дерево панелей оборвано: {text!r}")
            if text[pos] == "(":
                kids.append(node())
            else:
                m2 = _NUM.match(text, pos)
                if not m2:
                    raise LayoutError(f"не разобрать дерево панелей {text!r} у позиции {pos}")
                kids.append(int(m2.group(0)))
                pos = m2.end()
            if pos >= len(text):
                raise LayoutError(f"дерево панелей оборвано: {text!r}")
            ch = text[pos]
            pos += 1
            if ch == close:
                return {"id": nid, "o": "h" if bracket == "[" else "v", "c": kids}
            if ch != "|":
                raise LayoutError(f"неожиданный символ {ch!r} в дереве панелей {text!r}")

    tree = node()
    if pos != len(text):
        raise LayoutError(f"лишнее в конце дерева панелей: {text!r}")
    return tree


def leaves(tree) -> list:
    if not isinstance(tree, dict):
        return [tree]
    return [x for c in tree["c"] for x in leaves(c)]


def shape(tree) -> str:
    """Форма дерева без номеров: для сравнения «то ли собралось»."""
    if not isinstance(tree, dict):
        return "L"
    return tree["o"] + "(" + ",".join(shape(c) for c in tree["c"]) + ")"


def unwrap(tree):
    """Разделитель с единственным потомком — это просто потомок (так бывает у
    верхнего разделителя вкладки без деления)."""
    while isinstance(tree, dict) and len(tree["c"]) == 1:
        tree = tree["c"][0]
    return tree


def map_leaves(tree, fn):
    if not isinstance(tree, dict):
        return fn(tree)
    return {**tree, "c": [map_leaves(c, fn) for c in tree["c"]]}


def pair_window(trees: list[dict], sessions: list[str]) -> tuple[list, bool]:
    """Какая сессия Konsole в какой панели.

    Konsole сообщает дерево видов (viewHierarchy) и список сессий по вкладкам
    (sessionList), но не связь между ними. Вид создаётся в момент создания
    сессии, номера видов выдаются возрастающим счётчиком, номер новой сессии
    больше номеров всех живых, поэтому в окне k-й по возрастанию вид принадлежит
    k-й по возрастанию сессии. Проверка: для каждой вкладки набор сессий по
    сопоставлению должен совпасть с её отрезком sessionList (Konsole перечисляет
    сессии вкладка за вкладкой). Если для какой-то вкладки не совпал, панели
    именно этой вкладки ставятся в порядке sessionList, а второй результат —
    False (состав вкладок при этом верный, неточным может быть только
    расположение внутри такой вкладки; остальные сопоставлены точно).

    Возвращает деревья вкладок с листьями — номерами сессий (строки)."""
    counts = [len(leaves(t)) for t in trees]
    if sum(counts) != len(sessions):
        raise LayoutError(f"панелей в дереве {sum(counts)}, сессий в списке {len(sessions)}")
    views = sorted(v for t in trees for v in leaves(t))
    try:
        sids = sorted(int(s) for s in sessions)
    except ValueError as exc:
        raise LayoutError(f"непонятный номер сессии в {sessions!r}") from exc
    if len(set(views)) != len(views) or len(set(sids)) != len(sids):
        raise LayoutError("повтор номера вида или сессии")
    by_view = {v: str(s) for v, s in zip(views, sids)}
    segments, pos = [], 0
    for n in counts:
        segments.append(sessions[pos:pos + n])
        pos += n
    out, exact = [], True
    for t, seg in zip(trees, segments):
        if {by_view[v] for v in leaves(t)} == set(seg):
            mapped = map_leaves(t, lambda v: by_view[v])
        else:
            exact = False
            it = iter(seg)
            mapped = map_leaves(t, lambda v: next(it))
        out.append(mapped)
    return out, exact


def normalize_percents(values) -> list[int] | None:
    """Доли → целые проценты с суммой ровно 100, каждый не меньше 1 (так их
    принимает Konsole). None — если долей нет, их меньше двух или какая-то
    доля меньше MIN_SHARE процентов."""
    if values is None:
        return None
    try:
        vals = [float(v) for v in values]
    except (TypeError, ValueError):
        return None
    total = sum(vals)
    if len(vals) < 2 or total <= 0 or any(v * 100 / total < MIN_SHARE for v in vals):
        return None
    exact = [v * 100 / total for v in vals]
    result = [int(x) for x in exact]
    rest = 100 - sum(result)
    order = sorted(range(len(vals)), key=lambda i: exact[i] - result[i], reverse=True)
    for i in range(rest):
        result[order[i % len(order)]] += 1
    return result


def prune(tree, mapping: dict):
    """Оставить в дереве только листья из mapping (ключ → новый лист).

    Пропавшие листья удаляются; разделитель с одним потомком заменяется
    потомком; потомок той же ориентации, что родитель, вливается в родителя
    (Konsole сделал бы так же сам); доли оставшихся детей пересчитываются до
    суммы 100. Возвращает None, если не осталось ничего."""
    if not isinstance(tree, dict):
        return mapping.get(tree)
    orig = tree.get("sizes")
    kids, weights = [], []
    for i, child in enumerate(tree["c"]):
        p = prune(child, mapping)
        if p is None:
            continue
        kids.append(p)
        weights.append(orig[i] if orig and i < len(orig) else None)
    if not kids:
        return None
    if len(kids) == 1:
        return kids[0]
    flat, flat_w = [], []
    for k, w in zip(kids, weights):
        if isinstance(k, dict) and k["o"] == tree["o"]:
            ks = k.get("sizes")
            for j, gc in enumerate(k["c"]):
                flat.append(gc)
                flat_w.append(w * ks[j] / 100 if w is not None and ks else None)
        else:
            flat.append(k)
            flat_w.append(w)
    sizes = normalize_percents(flat_w) if all(w is not None for w in flat_w) else None
    return {"o": tree["o"], "sizes": sizes, "c": flat}


def zip_trees(plan_tree, konsole_tree) -> list[tuple] | None:
    """Пройти дерево плана и дерево Konsole (из parse_hierarchy) одновременно.
    Возвращает пары (узел или лист плана, разделитель или вид Konsole) или
    None, если формы не совпали."""
    konsole_tree = unwrap(konsole_tree)
    if not isinstance(plan_tree, dict):
        return None if isinstance(konsole_tree, dict) else [(plan_tree, konsole_tree)]
    if (not isinstance(konsole_tree, dict) or plan_tree["o"] != konsole_tree["o"]
            or len(plan_tree["c"]) != len(konsole_tree["c"])):
        return None
    pairs = [(plan_tree, konsole_tree)]
    for pc, kc in zip(plan_tree["c"], konsole_tree["c"]):
        sub = zip_trees(pc, kc)
        if sub is None:
            return None
        pairs += sub
    return pairs


def find_parent(tree: dict, view: int) -> tuple[int, int] | None:
    """Разделитель, в котором лежит вид, и его место в нём."""
    for i, child in enumerate(tree["c"]):
        if child == view:
            return tree["id"], i
        if isinstance(child, dict):
            found = find_parent(child, view)
            if found:
                return found
    return None
