"""Turn a QGIS feature renderer into GeoLens paint, style_config and a layer filter."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from qgis.core import (
    QgsExpression,
    QgsFeatureRequest,
    QgsRenderContext,
    QgsSimpleMarkerSymbolLayerBase,
)
from qgis.PyQt.QtCore import Qt

from .loss import LossLog
from .ramps import HEATMAP_SAMPLES, heatmap_color_expression, nearest_ramp
from .rules import INTEGER_TYPES, UNKNOWN, any_of, as_categories, flatten
from .symbols import (
    COLOR_PROPERTY,
    SIZE_PROPERTY,
    SymbolStyle,
    convert_symbol,
    hidden_style,
    symbol_kind,
)
from .units import enum_name, to_pixels

FALLBACK_COLOR = "#cccccc"
DEFAULT_HEATMAP_RAMP = "YlOrRd"
# A ramp this far (mean channel value, 0-255) from every named ramp is a custom one.
RAMP_MATCH_TOLERANCE = 6
_METHODS = {
    "EqualInterval": "equal_interval",
    "Quantile": "quantile",
    "Jenks": "jenks",
    "StdDev": "std_dev",
}


@dataclass
class RenderedStyle:
    paint: dict[str, Any] = field(default_factory=dict)
    layout: dict[str, Any] = field(default_factory=dict)
    style_config: dict[str, Any] | None = None
    filter: list | None = None
    # A scale range (minimum, maximum denominator; 0 is no limit) the whole style
    # shares, which narrows the layer's own.
    scale_range: tuple[float, float] = (0.0, 0.0)


def _json_value(value):
    """Return a category value as a JSON scalar; dates become ISO text."""
    if isinstance(value, bool):
        # MapLibre `match` labels are strings or numbers.
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return value
    if hasattr(value, "toString"):
        return value.toString(Qt.DateFormat.ISODate)
    return str(value)


def _is_null(value) -> bool:
    return value is None or bool(getattr(value, "isNull", lambda: False)())


def _field_name(layer, expression: str) -> str | None:
    """Return the field a class attribute names, or None for a real expression."""
    name = expression.strip()
    if len(name) > 1 and name[0] == name[-1] == '"':
        name = name[1:-1].replace('""', '"')
    return name if name in layer.fields().names() else None


def _base(style: SymbolStyle) -> RenderedStyle:
    """Paint, layout and builder state of a symbol, with its colour in place."""
    paint = dict(style.paint)
    if style.color is not None:
        paint[COLOR_PROPERTY[style.kind]] = style.color
    config = {"builder": dict(style.builder)} if style.builder else None
    return RenderedStyle(paint, dict(style.layout), config)


def _first_symbol(renderer):
    symbols = renderer.symbols(QgsRenderContext())
    return symbols[0] if symbols else None


def _unsupported(renderer, losses: LossLog, detail: str) -> RenderedStyle:
    """Fall back to a single symbol in the renderer's first symbol."""
    losses.add("symbol_style", "renderer", detail)
    symbol = _first_symbol(renderer) if renderer is not None else None
    if symbol is None:
        return RenderedStyle()
    return _base(convert_symbol(symbol, losses, "renderer.symbol"))


def _single(renderer, losses: LossLog) -> RenderedStyle:
    return _base(convert_symbol(renderer.symbol(), losses, "renderer.symbol"))


@dataclass
class _Class:
    style: SymbolStyle
    label: str
    enabled: bool
    drawable: bool = True

    @property
    def shown(self) -> bool:
        return self.enabled and self.drawable


def _lead(styles: list["_Class"]) -> "_Class":
    """The class whose symbol the layer's shared look comes from."""
    for wanted in (lambda e: e.shown, lambda e: e.drawable):
        found = next((entry for entry in styles if wanted(entry)), None)
        if found:
            return found
    return styles[0]


def _class_styles(
    items, losses: LossLog, where: str, size_varies: bool = False
) -> list[_Class]:
    """Convert every class symbol.

    Classes may differ from the first only in colour, and in size when the
    renderer can vary it.
    """
    classes: list[_Class] = []
    lead = None
    kind = symbol_kind(next(item[0] for item in items if item[0] is not None))
    for index, (symbol, label, enabled) in enumerate(items):
        path = f"{where}[{index}]"
        style = (
            convert_symbol(symbol, losses, path)
            if symbol is not None
            else hidden_style(kind)
        )
        drawable = style.color is not None
        if not drawable:
            # A symbol with nothing to draw is a class that shows nothing.
            style.color, enabled = FALLBACK_COLOR, False
        elif not enabled:
            pass
        elif lead is None:
            lead = style
        elif style.fixed(not size_varies) != lead.fixed(not size_varies):
            losses.add("symbol_style", path, "differs in more than colour")
        classes.append(_Class(style, label, enabled, drawable))
    return classes


def _step(column: str, values: list, breaks: list[float], default) -> list:
    # A step needs at least one stop, so a single class is just its value.
    step: list | str | float = values[0]
    if breaks:
        step = ["step", ["get", column], values[0]]
        for edge, value in zip(breaks, values[1:]):
            step += [edge, value]
    return ["case", ["==", ["get", column], None], default, step]


def _categorized(layer, renderer, losses: LossLog) -> RenderedStyle:
    categories = renderer.categories()
    column = _class_column(layer, renderer, categories, losses)
    if column is None:
        return _first_class(categories, renderer, losses)
    styles = _class_styles(
        [(c.symbol(), c.label(), c.renderState()) for c in categories],
        losses,
        "renderer.categories",
    )
    # QGIS keeps the last class for a repeated value, and a NULL class and an
    # empty-string class are one catch-all for nulls, empty strings and every
    # value no class lists.
    by_value: dict[Any, _Class] = {}
    other = None
    booleans = False
    for category, entry in zip(categories, styles):
        value = category.value()
        if _is_null(value) or value == "":
            other = entry
        else:
            for item in value if isinstance(value, list) else [value]:
                booleans = booleans or isinstance(item, bool)
                by_value[_json_value(item)] = entry
    return _categorical(column, list(by_value.items()), other, styles, booleans)


def _categorical(
    column: str,
    listed: list[tuple[Any, _Class]],
    other: _Class | None,
    styles: list[_Class],
    booleans: bool,
) -> RenderedStyle:
    """Categorical paint, style_config and filter.

    `listed` pairs each value with the class that draws it, and `other` is the
    class of nulls and every value not listed.
    """
    fallback = other.style.color if other else FALLBACK_COLOR
    # Classes a later duplicate shadows draw nothing, so they can't set the shared look.
    winners = {id(entry) for _, entry in listed} | {id(other)}
    result = _base(_lead([e for e in styles if id(e) in winners] or styles).style)
    result_kind = styles[0].style.kind
    pairs = [
        value_color
        for value, entry in listed
        for value_color in (value, entry.style.color)
    ]
    color_expression = ["case", ["==", ["get", column], None], fallback]
    if any(isinstance(v, float) and not v.is_integer() for v, _ in listed):
        # A MapLibre `match` label is a string or an integer, so fractions
        # need equality tests; null reaches the fallback either way.
        color_expression = ["case"]
        for value, entry in listed:
            color_expression += [["==", ["get", column], value], entry.style.color]
        color_expression.append(fallback)
    elif pairs:
        subject = ["get", column]
        if booleans:
            subject = ["to-string", subject]
        color_expression.append(["match", subject, *pairs, fallback])
    else:
        color_expression = fallback
    result.paint[COLOR_PROPERTY[result_kind]] = color_expression
    result.style_config = {
        **(result.style_config or {}),
        "mode": "categorical",
        "column": column,
        "categories": [
            {"value": value, "label": entry.label, "color": entry.style.color}
            for value, entry in listed
        ],
    }
    result.filter = _category_filter(column, listed, other, booleans)
    return result


def _class_column(layer, renderer, classes, losses: LossLog) -> str | None:
    """Return the field a class renderer reads, or None when it can't be drawn as classes."""
    if all(entry.symbol() is None for entry in classes):
        return None
    column = _field_name(layer, renderer.classAttribute())
    if column is None:
        losses.add(
            "computed_fields",
            "renderer.classAttribute",
            renderer.classAttribute(),
        )
    return column


def _first_class(classes, renderer, losses: LossLog) -> RenderedStyle:
    """Draw a class renderer that can't be described as classes with its first symbol."""
    symbol = next((c.symbol() for c in classes if c.symbol() is not None), None)
    if symbol is None:
        return _unsupported(renderer, losses, "no classes")
    return _base(convert_symbol(symbol, losses, "renderer.symbol"))


def _category_filter(column, listed, other, booleans) -> list | None:
    """Show only what QGIS draws.

    The enabled classes are drawn; nulls, empty strings and unlisted values only
    under an enabled catch-all.
    """
    raw = ["get", column]
    value = ["to-string", raw] if booleans else raw
    if other is None or not other.enabled:
        return ["any", ["in", value, ["literal", [v for v, e in listed if e.enabled]]]]
    terms = [["!=", value, v] for v, entry in listed if not entry.enabled]
    return ["all", *terms] if terms else None


def _is_integer_field(layer, name: str) -> bool:
    kind = layer.fields().field(name).type()
    return getattr(kind, "value", kind) in INTEGER_TYPES


def _shift_breaks(
    layer, column: str, edges: list[float], losses: LossLog
) -> list[float]:
    """Move each class edge just past its value.

    QGIS puts an edge value in the lower class and a MapLibre `step` puts it in
    the upper one, so each edge moves up by the smallest step the field holds.
    """
    integer = _is_integer_field(layer, column)
    shifted = []
    for edge in edges:
        if integer and float(edge).is_integer():
            shifted.append(int(edge) + 1)
        elif integer:
            shifted.append(edge)
        else:
            shifted.append(math.nextafter(edge, math.inf))
    if edges and _has_value(layer, column, edges):
        losses.add("symbol_style", "renderer.ranges", "values equal to a class edge")
    return shifted


def _has_value(layer, column: str, values: list[float]) -> bool:
    listed = ", ".join(repr(v) for v in values)
    request = QgsFeatureRequest()
    request.setFilterExpression(
        f"{QgsExpression.quotedColumnRef(column)} IN ({listed})"
    )
    request.setLimit(1)
    return any(True for _ in layer.getFeatures(request))


def _overlaps(configured) -> bool:
    """Whether a value can fall in two ranges and QGIS would not pick the lower.

    QGIS uses the first matching range in configured order. The converter gives
    an edge value to the lower range, so ranges that only touch overlap just
    when the higher one is configured first.
    """
    ordered = sorted(enumerate(configured), key=lambda pair: pair[1].lowerValue())
    reach, owner = -math.inf, -1
    for position, r in ordered:
        if r.lowerValue() < reach or (r.lowerValue() == reach and position < owner):
            return True
        if r.upperValue() >= reach:
            reach, owner = r.upperValue(), position
    return False


def _graduated(layer, renderer, losses: LossLog) -> RenderedStyle:
    ranges = sorted(renderer.ranges(), key=lambda r: r.lowerValue())
    column = _class_column(layer, renderer, ranges, losses)
    if column is None:
        return _first_class(ranges, renderer, losses)
    styles = _class_styles(
        [(r.symbol(), r.label(), r.renderState()) for r in ranges],
        losses,
        "renderer.ranges",
        size_varies=True,
    )
    method = _METHODS.get(renderer.classificationMethod().id(), "manual")
    edges = [r.upperValue() for r in ranges[:-1]]
    if _overlaps(renderer.ranges()):
        # QGIS draws the first matching range; a step expression cannot.
        losses.add(
            "filter_not_representable",
            "renderer.ranges",
            "overlapping ranges (QGIS uses the first match)",
        )
    breaks = _shift_breaks(layer, column, edges, losses)
    kind = styles[0].style.kind
    lead = _lead(styles)
    # Switched-off and empty classes draw nothing, so they don't decide the target.
    shown = [entry for entry in styles if entry.shown] or [lead]
    colors = [entry.style.color for entry in styles]
    shown_sizes = [entry.style.size for entry in shown]
    sized = all(size is not None for size in shown_sizes)
    size_varies = kind in SIZE_PROPERTY and sized and len(set(shown_sizes)) > 1
    color_varies = len({entry.style.color for entry in shown}) > 1
    sizes = [
        entry.style.size if entry.style.size is not None else shown_sizes[0]
        for entry in styles
    ]
    if size_varies and color_varies:
        losses.add("symbol_style", "renderer.ranges", "graduated size+color")
    result = _base(lead.style)
    config: dict[str, Any] = {
        **(result.style_config or {}),
        "mode": "graduated",
        "column": column,
        "breaks": breaks,
        "colors": colors,
        "classCount": len(ranges),
        "method": method,
    }
    if size_varies and not color_varies:
        config["target"] = "radius" if kind == "marker" else "width"
        config["sizes"] = sizes
        config["sizeRange"] = [min(sizes), max(sizes)]
        result.paint[SIZE_PROPERTY[kind]] = _step(column, sizes, breaks, 0)
    else:
        result.paint[COLOR_PROPERTY[kind]] = _step(
            column, colors, breaks, FALLBACK_COLOR
        )
    result.style_config = config
    result.filter = _range_filter(column, ranges, styles)
    return result


def _range_filter(column, ranges, styles) -> list:
    """Show only what the enabled ranges cover.

    QGIS draws nothing outside its ranges, and gives an edge value to the lower
    range, so a range that starts where the previous one ends excludes that edge.
    """
    value = ["get", column]
    spans: list[list] = []
    for index, (r, entry) in enumerate(zip(ranges, styles)):
        if not entry.enabled:
            continue
        joined = index > 0 and ranges[index - 1].upperValue() == r.lowerValue()
        if spans and joined and styles[index - 1].enabled:
            spans[-1][1] = r.upperValue()
        else:
            spans.append([r.lowerValue(), r.upperValue(), ">" if joined else ">="])
    terms = [["all", [op, value, low], ["<=", value, high]] for low, high, op in spans]
    return terms[0] if len(terms) == 1 else ["any", *terms]


def _heatmap(layer, renderer, losses: LossLog) -> RenderedStyle:
    ramp = renderer.colorRamp()
    if ramp is None:
        name, reverse, error, translucent = DEFAULT_HEATMAP_RAMP, False, 0, True
    else:
        colors = [ramp.color(i / (HEATMAP_SAMPLES - 1)) for i in range(HEATMAP_SAMPLES)]
        name, reverse, error = nearest_ramp([color.name() for color in colors])
        translucent = any(color.alpha() < 255 for color in colors)
        # A stepped ramp has no smooth equivalent in the heatmap's interpolation.
        translucent = translucent or bool(getattr(ramp, "isDiscrete", lambda: False)())
    if error > RAMP_MATCH_TOLERANCE or translucent:
        losses.add("symbol_style", "renderer.colorRamp", f"drawn with {name}")
    if renderer.dataDefinedProperties().hasActiveProperties():
        losses.add(
            "computed_fields",
            "renderer",
            "data-defined heatmap radius or maximum",
        )
    if renderer.maximumValue():
        losses.add(
            "symbol_style",
            "renderer.maximumValue",
            "fixed maximum value not carried over",
        )
    radius = to_pixels(
        renderer.radius(), renderer.radiusUnit(), losses, "renderer.radius"
    )
    builder: dict[str, Any] = {"heatmapRamp": name}
    paint: dict[str, Any] = {
        "heatmap-radius": radius,
        "heatmap-color": heatmap_color_expression(name, reverse),
    }
    if reverse:
        builder["heatmapReversed"] = True
    weight = renderer.weightExpression()
    if weight:
        column = _field_name(layer, weight)
        if column is None:
            losses.add("computed_fields", "renderer.weightExpression", weight)
        else:
            builder["heatmapWeightColumn"] = column
            paint["heatmap-weight"] = ["get", column]
    return RenderedStyle(paint, {}, {"render_mode": "heatmap", "builder": builder})


def _cluster(renderer, losses: LossLog) -> RenderedStyle:
    embedded = renderer.embeddedRenderer()
    if embedded is not None and embedded.type() == "singleSymbol":
        result = _single(embedded, losses)
    else:
        kind = embedded.type() if embedded is not None else "none"
        result = _unsupported(embedded, losses, f"cluster embedded {kind}")
    builder = (result.style_config or {}).get("builder", {})
    builder["clusterRadius"] = to_pixels(
        renderer.tolerance(), renderer.toleranceUnit(), losses, "renderer.tolerance"
    )
    symbol = renderer.clusterSymbol()
    drawn = (
        [(i, layer) for i, layer in enumerate(symbol.symbolLayers()) if layer.enabled()]
        if symbol
        else []
    )
    if drawn:
        used = {drawn[0][0]}
        for index, symbol_layer in drawn:
            if symbol_layer.layerType() == "FontMarker":
                used = {drawn[0][0], index}
        for index, symbol_layer in drawn:
            if index not in used:
                losses.add(
                    "symbol_style",
                    f"renderer.clusterSymbol[{index}]",
                    symbol_layer.layerType(),
                )
        drawn = [symbol_layer for _, symbol_layer in drawn]
        builder["clusterColor"] = drawn[0].color().name()
        first = drawn[0]
        if first.layerType() != "SimpleMarker":
            losses.add("symbol_style", "renderer.clusterSymbol", first.layerType())
        elif first.shape() != QgsSimpleMarkerSymbolLayerBase.Shape.Circle:
            losses.add(
                "symbol_style",
                "renderer.clusterSymbol",
                enum_name(first.shape()),
            )
        losses.add(
            "symbol_style",
            "renderer.clusterSymbol",
            "cluster symbol size and outline (GeoLens sizes clusters by count)",
        )
        if symbol.opacity() * drawn[0].color().alphaF() < 1:
            losses.add(
                "symbol_style",
                "renderer.clusterSymbol",
                "cluster symbol transparency",
            )
        for symbol_layer in drawn:
            if symbol_layer.layerType() == "FontMarker":
                builder["clusterTextColor"] = symbol_layer.color().name()
                if symbol.opacity() * symbol_layer.color().alphaF() < 1:
                    losses.add(
                        "symbol_style",
                        "renderer.clusterSymbol",
                        "cluster text transparency",
                    )
    result.style_config = {"render_mode": "cluster", "builder": builder}
    return result


def _extruded(renderer, losses: LossLog) -> RenderedStyle:
    roof = renderer.roofColor()
    losses.add(
        "symbol_style",
        "renderer.extrusion",
        "2.5D walls, shadow and constant extrusion height",
    )
    return RenderedStyle(
        {"fill-color": roof.name(), "fill-opacity": round(roof.alphaF(), 3)}, {}, None
    )


def _rule_path(path: str) -> str:
    return f"renderer.{path}" if path else "renderer.root"


def _rule_based(layer, renderer, losses: LossLog) -> RenderedStyle:
    flat = flatten(renderer, layer)
    for path, reason in flat.problems.items():
        losses.add(
            "rule_style", _rule_path(path), f"filter not representable: {reason}"
        )
    for path, note in flat.approximations.items():
        losses.add("rule_style", _rule_path(path), note)
    for path in flat.never_visible:
        losses.add(
            "rule_style",
            _rule_path(path),
            "zoom range outside its parents' or the layer's: never drawn",
        )
    if not flat.leaves:
        if _first_symbol(renderer) is None:
            return _unsupported(renderer, losses, "RuleRenderer without symbols")
        detail = (
            "no rule is drawn at any zoom"
            if flat.never_visible
            else "every rule is switched off"
        )
        return _hidden(renderer, losses, f"{detail}: nothing is drawn")
    scales = {leaf.scale for leaf in flat.leaves}
    shared = len(scales) == 1
    if not shared:
        for leaf in flat.leaves:
            if leaf.scale != flat.base:
                losses.add(
                    "rule_style",
                    _rule_path(leaf.path),
                    "zoom range dropped: drawn at every zoom",
                )
    categories, reason = as_categories(renderer, layer)
    reasons = [] if categories else [reason]
    if not shared:
        reasons.append("rules with their own zoom ranges")
    if flat.never_visible:
        reasons.append("rules no zoom shows")
    if flat.problems:
        reasons.append("filters that can't be translated")
    result = None
    if not reasons:
        # Symbol losses count only if the rules do become categories.
        trial = LossLog(losses.base_path)
        result = _rule_categories(categories, trial)
        if result is None:
            reasons.append("symbols that differ in more than colour")
        else:
            losses.items += [item for item in trial.items if item not in losses.items]
    if result is None:
        result = _rule_case(renderer, flat, losses, reasons)
    if shared:
        result.scale_range = scales.pop()
    return result


def _hidden(renderer, losses: LossLog, detail: str) -> RenderedStyle:
    """Draw nothing, as QGIS does, and say why."""
    losses.add("rule_style", "renderer", detail)
    style = hidden_style(symbol_kind(_first_symbol(renderer)))
    return RenderedStyle(dict(style.paint), filter=["any"])


def _rule_categories(categories, losses: LossLog) -> RenderedStyle | None:
    """Categorical style from one-field equality rules; None when symbols differ."""
    rules = categories.rules + (
        [(categories.otherwise[0], None, categories.otherwise[1])]
        if categories.otherwise
        else []
    )
    kind = symbol_kind(next(r.symbol() for r, _, _ in rules if r.symbol() is not None))
    classes: list[_Class] = []
    lead = None
    for rule, value, path in rules:
        symbol = rule.symbol()
        style = (
            convert_symbol(symbol, losses, _rule_path(path))
            if symbol is not None
            else hidden_style(kind)
        )
        drawable = style.color is not None
        enabled = rule.active() and drawable
        if not drawable:
            style.color = FALLBACK_COLOR
        elif enabled and lead is None:
            lead = style
        elif enabled and style.fixed(True) != lead.fixed(True):
            return None
        label = rule.label() or ("" if value is None else str(value))
        classes.append(_Class(style, label, enabled, drawable))
    other = classes.pop() if categories.otherwise else None
    # Every matching rule draws, so a later rule for a value covers an earlier one;
    # a switched-off rule only hides its value when no other rule draws it.
    by_value: dict[Any, _Class] = {}
    booleans = False
    for (_, value, _), entry in zip(categories.rules, classes):
        booleans = booleans or isinstance(value, bool)
        key = _json_value(value)
        if entry.enabled or key not in by_value:
            by_value[key] = entry
    styles = classes + ([other] if other else [])
    return _categorical(
        categories.column, list(by_value.items()), other, styles, booleans
    )


def _single_column_equalities(conditions: list) -> bool:
    """Whether every condition tests one field for one string or number."""
    columns = set()
    for condition in conditions:
        if not (
            isinstance(condition, list)
            and condition[0] == "=="
            and isinstance(condition[2], (str, int, float))
            and not isinstance(condition[2], bool)
        ):
            return False
        columns.add(condition[1][1])
    return len(columns) == 1


_FLIPPED = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}


def _is_value(value) -> bool:
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _column(value) -> str | None:
    if isinstance(value, list) and len(value) == 2 and value[0] == "get":
        return value[1] if isinstance(value[1], str) else None
    return None


def _terms(condition) -> list[tuple[str, str]] | None:
    """(column, operator) for each test in `condition`, as the GeoLens legend
    reads a rule: comparisons with a value, `in` lists, `!= null` and an
    `all` of them. None for anything else, such as `any`, `!` or a null test."""
    if not isinstance(condition, list) or not condition:
        return None
    if condition[0] == "all":
        terms = [_terms(part) for part in condition[1:]]
        if not terms or None in terms:
            return None
        return [term for part in terms for term in part]
    if len(condition) != 3:
        return None
    op, left, right = condition
    if op == "!=" and None in (left, right):
        column = _column(left if right is None else right)
        return [(column, "notnull")] if column else None
    if op == "in":
        listed = isinstance(right, list) and len(right) == 2 and right[0] == "literal"
        values = right[1] if listed else None
        column = _column(left)
        if not isinstance(values, list) or not values or not column:
            return None
        return [(column, "in")] if all(map(_is_value, values)) else None
    forward = _column(left)
    column = forward or _column(right)
    if op not in _FLIPPED or not column or not _is_value(right if forward else left):
        return None
    return [(column, op if forward else _FLIPPED[op])]


def _legend_words(condition) -> bool:
    """Whether the GeoLens legend names a class for a rule with `condition`:
    per field one bound each way, or one exact test, and nothing else."""
    terms = _terms(condition)
    if not terms:
        return False
    tested = {column for column, op in terms if op != "notnull"}
    for column in tested:
        ops = [op for name, op in terms if name == column]
        lower = sum(op in (">", ">=") for op in ops)
        upper = sum(op in ("<", "<=") for op in ops)
        exact = sum(op in ("==", "!=", "in") for op in ops)
        if lower > 1 or upper > 1 or exact > 1 or (exact and lower + upper):
            return False
    return True


def _rule_case(renderer, flat, losses: LossLog, reasons: list[str]) -> RenderedStyle:
    """A colour `case` over the rule filters in which the rule drawn on top wins."""
    root = renderer.rootRule()
    drawn = []
    for leaf in flat.leaves:
        style = convert_symbol(leaf.rule.symbol(), losses, _rule_path(leaf.path))
        if style.color is not None and leaf.when is not False:
            drawn.append((leaf, style))
    if not drawn:
        return _hidden(renderer, losses, "no rule's symbol draws anything")
    lead = drawn[0][1]
    result = _base(lead)
    if any(style.fixed(True) != lead.fixed(True) for _, style in drawn[1:]):
        reasons.append("symbols that differ in more than colour")
    # A top-level ELSE rule draws exactly the features no sibling matched, so
    # it is the colour of every feature the other arms leave.
    plain_root = root.symbol() is None and not root.filterExpression().strip()
    top_elses = [
        leaf.path for leaf, _ in drawn if leaf.depth == 1 and leaf.rule.isElse()
    ]
    # Children of an ELSE rule draw over it, so it is then an ordinary arm.
    plain_root = plain_root and not any(
        leaf.path.startswith(f"{path}.") for leaf, _ in drawn for path in top_elses
    )
    elses, arms, unknown = [], [], []
    for leaf, style in drawn:
        if plain_root and leaf.depth == 1 and leaf.rule.isElse():
            elses.append(style)
        elif leaf.when is UNKNOWN:
            unknown.append(style)
        else:
            arms.append((leaf.when, style.color))
    fallback = FALLBACK_COLOR
    if elses:
        fallback = elses[-1].color
    elif unknown:
        fallback = unknown[-1].color
    conditions = [when for when, _ in arms]
    if _single_column_equalities(conditions):
        # Equalities on one field don't overlap, so the arms keep the rule order;
        # the last rule for a value is the one drawn on top.
        colors: dict[Any, tuple[Any, str]] = {}
        for when, color in arms:
            # Reassigning a key keeps its first place; 20 and 20.0 are one key,
            # as they are one value to MapLibre.
            colors[when[2]] = (colors.get(when[2], (when,))[0], color)
        arms = list(colors.values())
    elif arms:
        arms = arms[::-1]
    expression: list = ["case"]
    for when, color in arms:
        if when is True:
            fallback = color
            break
        expression += [when, color]
    if (
        conditions
        and not _single_column_equalities(conditions)
        and not (losses.rule_legends and all(map(_legend_words, expression[1::2])))
    ):
        reasons.append("the legend lists no rule classes")
    result.paint[COLOR_PROPERTY[lead.kind]] = (
        [*expression, fallback] if len(expression) > 1 else fallback
    )
    visible = any_of(*[leaf.when for leaf, _ in drawn])
    result.filter = visible if isinstance(visible, list) else None
    if unknown and not elses:
        reasons.append("features no rule matches are drawn with the fallback colour")
    losses.add(
        "rule_style",
        "renderer",
        "drawn as one colour expression: " + "; ".join(dict.fromkeys(reasons)),
    )
    return result


_RENDERERS = {
    "singleSymbol": lambda layer, renderer, losses: _single(renderer, losses),
    "categorizedSymbol": _categorized,
    "graduatedSymbol": _graduated,
    "heatmapRenderer": _heatmap,
    "pointCluster": lambda layer, renderer, losses: _cluster(renderer, losses),
    "25dRenderer": lambda layer, renderer, losses: _extruded(renderer, losses),
    "RuleRenderer": _rule_based,
}


def convert_renderer(layer, losses: LossLog) -> RenderedStyle:
    """Convert a vector layer's renderer, reporting what GeoLens can't draw."""
    renderer = layer.renderer()
    kind = renderer.type() if renderer is not None else "none"
    convert = _RENDERERS.get(kind)
    if convert is None:
        return _unsupported(renderer, losses, kind)
    style = convert(layer, renderer, losses)
    if renderer.referenceScale() > 0:
        losses.add("symbol_style", "renderer.referenceScale", "reference scale sizing")
    if renderer.usingSymbolLevels():
        losses.add("symbol_style", "renderer.symbolLevels", "symbol levels")
    effect = renderer.paintEffect()
    if effect is not None and effect.enabled():
        losses.add("symbol_style", "renderer.paintEffect", "draw effect")
    return style
