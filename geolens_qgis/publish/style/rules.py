"""Flatten a QGIS rule-based renderer into conditions MapLibre can evaluate.

A QGIS filter has three values: true, false and NULL, and a rule draws only
where its filter is true. Each filter therefore becomes two MapLibre
conditions, one that holds where QGIS says true and one where it says false,
so `NOT` and ELSE rules keep their NULL behaviour.

Every matching rule draws, a later one on top of an earlier one; an ELSE rule
draws when none of its non-ELSE siblings matched. A switched-off rule still
counts as matched, and a rule without a symbol counts as matched only when
one of its children does. Scale ranges decide only what draws: a rule out of
scale still counts as matched.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from qgis.core import QgsExpression

_NUMBER = re.compile(r"\s*[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?\s*", re.ASCII)
# QMetaType ids of the string, boolean and integer field types.
_STRING_TYPE = 10
_BOOL_TYPE = 1
INTEGER_TYPES = {2, 3, 4, 5, 32, 33, 35, 36}
# Operators that compare a field with a value, and their negations.
_COMPARISONS = {
    "boEQ": ("==", "!="),
    "boNE": ("!=", "=="),
    "boLT": ("<", ">="),
    "boLE": ("<=", ">"),
    "boGT": (">", "<="),
    "boGE": (">=", "<"),
}
# The operator with its operands swapped, for a value written before the field.
_SWAPPED = {"boLT": "boGT", "boLE": "boGE", "boGT": "boLT", "boGE": "boLE"}


class _Unknown:
    """A condition the translator can't express."""

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()


class NotRepresentable(Exception):
    """A filter outside the subset MapLibre conditions can carry."""


def all_of(*terms):
    """MapLibre `all`; False wins over an unknown term, an unknown over the rest."""
    parts: list = []
    unknown = False
    for term in terms:
        if term is False:
            return False
        if term is UNKNOWN:
            unknown = True
        elif term is not True:
            parts.extend(term[1:] if term[0] == "all" else [term])
    if unknown:
        return UNKNOWN
    if not parts:
        return True
    return parts[0] if len(parts) == 1 else ["all", *parts]


def any_of(*terms):
    """MapLibre `any`; True wins over an unknown term, an unknown over the rest."""
    parts: list = []
    unknown = False
    for term in terms:
        if term is True:
            return True
        if term is UNKNOWN:
            unknown = True
        elif term is not False:
            parts.extend(term[1:] if term[0] == "any" else [term])
    if unknown:
        return UNKNOWN
    if not parts:
        return False
    if any(_negates_rest(term, parts) for term in parts):
        return True
    return parts[0] if len(parts) == 1 else ["any", *parts]


def not_of(term):
    if term is UNKNOWN:
        return UNKNOWN
    return not term if isinstance(term, bool) else ["!", term]


def _negates_rest(term, parts) -> bool:
    """Whether `term` is "none of these" and every one of them is in `parts`.

    That is the shape an ELSE rule takes beside the rules it is the else of, and
    together they cover every feature.
    """
    negated = term[1:] if term[0] == "all" else [term]
    return all(
        isinstance(item, list) and item[0] == "!" and item[1] in parts
        for item in negated
    )


def _op_name(node, prefix: str) -> str:
    """The name of a node's operator, read from its class for PyQt5 and PyQt6 alike."""
    cls = type(node)
    op = node.op()
    for name in dir(cls):
        if name.startswith(prefix) and getattr(cls, name) == op:
            return name
    return str(op)


def _is_null(value) -> bool:
    return value is None or bool(getattr(value, "isNull", lambda: False)())


class _Translator:
    """Translate the parse tree of one QGIS filter."""

    def __init__(self, layer):
        self.fields = layer.fields()
        # What the last filter translated only approximately.
        self.notes: list[str] = []

    def conditions(self, text: str) -> tuple[Any, Any]:
        """Return the conditions under which a filter is true and false."""
        self.notes = []
        if not text.strip():
            return True, False
        expression = QgsExpression(text)
        if expression.hasParserError():
            raise NotRepresentable(expression.parserErrorString())
        # The root node belongs to `expression`, which must outlive the walk.
        return self._node(expression.rootNode())

    def _node(self, node) -> tuple[Any, Any]:
        kind = type(node).__name__
        if kind == "QgsExpressionNodeBinaryOperator":
            return self._binary(node)
        if kind == "QgsExpressionNodeUnaryOperator":
            if _op_name(node, "uo") != "uoNot":
                raise NotRepresentable("a negative number used as a condition")
            true, false = self._node(node.operand())
            return false, true
        if kind == "QgsExpressionNodeInOperator":
            return self._in(node)
        if kind == "QgsExpressionNodeLiteral":
            value = node.value()
            if _is_null(value):
                return False, False
            if isinstance(value, bool):
                return value, not value
        raise NotRepresentable(f"{node.dump()} is outside the supported filters")

    def _binary(self, node) -> tuple[Any, Any]:
        op = _op_name(node, "bo")
        if op in ("boAnd", "boOr"):
            left_true, left_false = self._node(node.opLeft())
            right_true, right_false = self._node(node.opRight())
            if op == "boAnd":
                return (
                    all_of(left_true, right_true),
                    any_of(left_false, right_false),
                )
            return any_of(left_true, right_true), all_of(left_false, right_false)
        left, right = node.opLeft(), node.opRight()
        if type(left).__name__ != "QgsExpressionNodeColumnRef":
            left, right = right, left
            op = _SWAPPED.get(op, op)
        if op not in _COMPARISONS and op not in ("boIs", "boIsNot"):
            raise NotRepresentable(f"the operator in {node.dump()}")
        column = self._column(left, node)
        value = self._literal(right, node)
        get = ["get", column]
        if value is None:
            # `= NULL` is NULL for every feature; IS NULL tests for it.
            if op == "boIs":
                return ["==", get, None], ["!=", get, None]
            if op == "boIsNot":
                return ["!=", get, None], ["==", get, None]
            return False, False
        value = self._coerce(column, value, op, node)
        if op in ("boEQ", "boNE", "boIs", "boIsNot"):
            self._note_decimal(column)
        if op in ("boIs", "boIsNot"):
            # IS compares like = but treats NULL as a value, so it never yields NULL.
            same, different = ["==", get, value], ["!=", get, value]
            return (same, different) if op == "boIs" else (different, same)
        holds, fails = _COMPARISONS[op]
        not_null = ["!=", get, None]
        # A comparison with NULL is NULL, so each side also needs a value.
        true = (
            [holds, get, value]
            if holds == "=="
            else all_of(not_null, [holds, get, value])
        )
        false = (
            [fails, get, value]
            if fails == "=="
            else all_of(not_null, [fails, get, value])
        )
        return true, false

    def _in(self, node) -> tuple[Any, Any]:
        column = self._column(node.node(), node)
        values = []
        for item in node.list().list():
            value = self._literal(item, node)
            if value is None:
                raise NotRepresentable(f"NULL in the list of {node.dump()}")
            values.append(self._coerce(column, value, "boEQ", node))
        self._note_decimal(column)
        get = ["get", column]
        listed = ["in", get, ["literal", values]]
        unlisted = all_of(["!=", get, None], ["!", listed])
        return (unlisted, listed) if node.isNotIn() else (listed, unlisted)

    def _note_decimal(self, column: str) -> None:
        """Note equality on a decimal field: QGIS allows a rounding tolerance."""
        field = self.fields.field(column)
        kind = field.type()
        if field.isNumeric() and getattr(kind, "value", kind) not in INTEGER_TYPES:
            note = (
                f"equality on decimal field {column} is exact, without QGIS's tolerance"
            )
            if note not in self.notes:
                self.notes.append(note)

    def _column(self, node, whole) -> str:
        if type(node).__name__ != "QgsExpressionNodeColumnRef":
            raise NotRepresentable(f"{whole.dump()} doesn't compare a field")
        name = node.name()
        if name not in self.fields.names():
            raise NotRepresentable(f"{name} is not a field of the layer")
        return name

    def _literal(self, node, whole):
        if type(node).__name__ == "QgsExpressionNodeUnaryOperator":
            # A negative number is a minus sign before a literal.
            if _op_name(node, "uo") == "uoMinus":
                value = self._literal(node.operand(), whole)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return -value
        elif type(node).__name__ == "QgsExpressionNodeLiteral":
            value = node.value()
            if _is_null(value):
                return None
            if isinstance(value, (str, int, float, bool)):
                return value
        raise NotRepresentable(f"{whole.dump()} doesn't compare with a value")

    def _coerce(self, column: str, value, op: str, whole):
        """Give a value the field's type, as QGIS converts it before comparing."""
        field = self.fields.field(column)
        kind = field.type()
        kind = getattr(kind, "value", kind)
        if field.isNumeric() and not isinstance(value, bool):
            if isinstance(value, (int, float)):
                return value
            # QGIS reads a decimal number with optional exponent and surrounding
            # spaces; anything else, such as 1_000, it compares as text.
            number = float(value) if _NUMBER.fullmatch(value) else math.nan
            if math.isfinite(number):
                return int(number) if number.is_integer() else number
        elif kind == _STRING_TYPE and isinstance(value, str):
            return value
        elif kind == _BOOL_TYPE and isinstance(value, bool) and op in ("boEQ", "boNE"):
            return value
        raise NotRepresentable(f"{whole.dump()} compares {column} with another type")


@dataclass
class Leaf:
    """A rule that draws a symbol, with where it draws in MapLibre terms."""

    rule: Any
    path: str
    when: Any
    depth: int
    scale: tuple[float, float]


@dataclass
class Flattened:
    leaves: list[Leaf] = field(default_factory=list)
    # The paths of rules whose own filter couldn't be translated, with the reason.
    problems: dict[str, str] = field(default_factory=dict)
    # The paths of rules whose filter translated only approximately, with why.
    approximations: dict[str, str] = field(default_factory=dict)
    # The paths of rules with a symbol that no scale shows.
    never_visible: list[str] = field(default_factory=list)
    # The layer's own scale range, which every leaf's range lies within.
    base: tuple[float, float] = (0.0, 0.0)


def _narrow(outer, minimum: float, maximum: float):
    """Intersect a scale range with another; 0 is no limit, None no scale at all.

    A range shows scales from its maximum denominator (most zoomed in) to its
    minimum (most zoomed out).
    """
    if outer is None:
        return None
    low = [s for s in (outer[0], minimum) if s > 0]
    high = [s for s in (outer[1], maximum) if s > 0]
    result = (min(low) if low else 0.0, max(high) if high else 0.0)
    return None if 0 < result[0] < result[1] else result


class _Flattener:
    """Walk a rule tree.

    A recursive closure would be a reference cycle that keeps rule wrappers
    alive after their layer is deleted, and SIP can then return a stale wrapper
    of the wrong type for a new QGIS object at the same address.
    """

    def __init__(self, layer):
        self.translator = _Translator(layer)
        self.result = Flattened()

    def own(self, rule, path: str):
        try:
            condition = self.translator.conditions(rule.filterExpression())[0]
        except NotRepresentable as error:
            self.result.problems[path] = str(error)
            return UNKNOWN
        if self.translator.notes:
            self.result.approximations[path] = "; ".join(self.translator.notes)
        return condition

    def visit(
        self, rule, path: str, outer, condition, depth: int, scale, needed=False
    ) -> Any:
        """Record the rule's leaves; return when it counts as matched.

        The result is relative to the parent having matched, and complete only
        when `needed`, that is when an ELSE rule depends on it.
        """
        if rule.dependsOnScale():
            scale = _narrow(scale, rule.minimumScale(), rule.maximumScale())
        matched = all_of(outer, condition)
        if rule.symbol() is not None and scale is None:
            self.result.never_visible.append(path)
        elif rule.symbol() is not None:
            self.result.leaves.append(Leaf(rule, path, matched, depth, scale))
        children = rule.children()
        has_else = any(child.isElse() and child.active() for child in children)
        # A rule without a symbol counts as matched when one of its children does.
        through_children = needed and rule.symbol() is None
        child_needed = has_else or through_children
        siblings, elses = [], []
        for index, child in enumerate(children):
            if child.isElse() or not (child.active() or child_needed):
                continue
            child_path = f"{path}.rules[{index}]" if path else f"rules[{index}]"
            own_condition = self.own(child, child_path)
            if not child.active():
                # A switched-off rule still counts as matched, so it keeps ELSE
                # rules off its features.
                siblings.append(own_condition)
                continue
            siblings.append(
                self.visit(
                    child,
                    child_path,
                    matched,
                    own_condition,
                    depth + 1,
                    scale,
                    child_needed,
                )
            )
        otherwise = all_of(*[not_of(term) for term in siblings])
        for index, child in enumerate(children):
            if child.isElse() and child.active():
                child_path = f"{path}.rules[{index}]" if path else f"rules[{index}]"
                elses.append(
                    self.visit(
                        child,
                        child_path,
                        matched,
                        otherwise,
                        depth + 1,
                        scale,
                        through_children,
                    )
                )
        if rule.symbol() is not None:
            return condition
        return all_of(condition, any_of(*siblings, *elses))


def flatten(renderer, layer) -> Flattened:
    """List the rules that draw, in the order QGIS draws them.

    A rule draws before its children, and its children before its ELSE
    children, so a later leaf covers an earlier one.
    """
    walker = _Flattener(layer)
    base = (0.0, 0.0)
    if layer.hasScaleBasedVisibility():
        base = _narrow(base, layer.minimumScale(), layer.maximumScale()) or base
    walker.result.base = base
    root = renderer.rootRule()
    walker.visit(root, "", True, walker.own(root, "rules"), 0, base)
    return walker.result


@dataclass
class Categories:
    """A rule tree that is one equality per rule on one field."""

    column: str
    # (rule, value, path) for each non-ELSE rule, in order.
    rules: list[tuple[Any, Any, str]]
    otherwise: tuple[Any, str] | None


def as_categories(renderer, layer) -> tuple[Categories | None, str]:
    """Read a flat tree of one-field equality rules, or say why it isn't one.

    At most one ELSE rule; a switched-off rule counts when an ELSE rule would
    otherwise draw its features.
    """
    root = renderer.rootRule()
    if root.filterExpression().strip() or root.symbol() is not None:
        return None, "a filter or symbol on the root rule"
    children = root.children()
    if any(child.children() for child in children):
        return None, "nested rules"
    elses = [
        (child, f"rules[{i}]")
        for i, child in enumerate(children)
        if child.isElse() and child.active()
    ]
    if len(elses) > 1:
        return None, f"{len(elses)} ELSE rules"
    translator = _Translator(layer)
    column, rules = None, []
    for index, child in enumerate(children):
        if child.isElse() or (not child.active() and not elses):
            continue
        if child.active() and child.symbol() is None:
            # Draws nothing and, with no children, doesn't hold off an ELSE rule.
            continue
        equality = _equality(translator, child.filterExpression())
        if equality is None or column not in (None, equality[0]):
            return None, "filters other than one equality on one field"
        column = equality[0]
        rules.append((child, equality[1], f"rules[{index}]"))
    if column is None:
        return None, "no equality rules"
    otherwise = elses[0] if elses and elses[0][0].symbol() is not None else None
    return Categories(column, rules, otherwise), ""


def _equality(translator: _Translator, text: str) -> tuple[str, Any] | None:
    """The field and value of a `"field" = value` filter, else None."""
    expression = QgsExpression(text)
    node = expression.rootNode()
    if (
        expression.hasParserError()
        or type(node).__name__ != "QgsExpressionNodeBinaryOperator"
        or _op_name(node, "bo") != "boEQ"
    ):
        return None
    try:
        true, _ = translator.conditions(text)
    except NotRepresentable:
        return None
    if not isinstance(true, list) or true[0] != "==":
        return None
    return true[1][1], true[2]
