"""Rule-based renderers against real QGIS, checked against what QGIS draws."""

import gc
import itertools

import pytest

pytest.importorskip("pytest_qgis")

from qgis.core import (  # noqa: E402
    QgsExpression,
    QgsExpressionContext,
    QgsFeature,
    QgsGeometry,
    QgsMapRendererSequentialJob,
    QgsMapSettings,
    QgsMarkerSymbol,
    QgsPointXY,
    QgsRectangle,
    QgsRuleBasedRenderer,
)
from qgis.PyQt.QtCore import QSize  # noqa: E402
from qgis.PyQt.QtGui import QColor  # noqa: E402

from geolens_qgis.publish.style.loss import analyze_code  # noqa: E402
from test_style_renderers import convert, loss, make_layer  # noqa: E402

RED, BLUE, GREEN, GOLD = "#e41a1c", "#377eb8", "#4daf4a", "#ffd700"
WHITE = "#ffffff"
FIELDS = (("kind", "s"), ("value", "i"))
KINDS = ("a", "b", None)
VALUES = (5, 20, None)


@pytest.fixture(autouse=True)
def _qgis(real_qgis, qgis_app):
    return qgis_app


def dot(color):
    return QgsMarkerSymbol.createSimple(
        {"name": "circle", "size": "20", "color": color, "outline_style": "no"}
    )


def rule(parent, expression="", color=None, active=True, scales=(0, 0), label=""):
    """Add a rule; `scales` is (minimum, maximum) scale, as on a layer."""
    child = QgsRuleBasedRenderer.Rule(
        dot(color) if color else None, scales[1], scales[0], expression, label
    )
    child.setActive(active)
    parent.appendChild(child)
    return child


def rule_layer(build, rows=()):
    layer = make_layer("Point", FIELDS, rows)
    root = QgsRuleBasedRenderer.Rule(None)
    build(root)
    layer.setRenderer(QgsRuleBasedRenderer(root))
    return layer


def _type(value):
    if isinstance(value, bool):
        return "boolean"
    return "number" if isinstance(value, (int, float)) else type(value).__name__


def evaluate(expression, properties):
    """Evaluate the MapLibre expressions the converter writes, as MapLibre does."""
    if not isinstance(expression, list):
        return expression
    op, *args = expression
    value = [lambda a=a: evaluate(a, properties) for a in args]
    if op == "get":
        return properties.get(args[0])
    if op == "literal":
        return args[0]
    if op == "all":
        return all(v() for v in value)
    if op == "any":
        return any(v() for v in value)
    if op == "!":
        return not value[0]()
    if op in ("==", "!="):
        left, right = value[0](), value[1]()
        same = _type(left) == _type(right) and left == right
        return same if op == "==" else not same
    if op in ("<", "<=", ">", ">="):
        left, right = value[0](), value[1]()
        # MapLibre fails the whole expression on anything but two numbers or strings.
        assert type(left) in (int, float, str) and type(right) in (int, float, str)
        return {
            "<": left < right,
            "<=": left <= right,
            ">": left > right,
            ">=": left >= right,
        }[op]
    if op == "in":
        return value[0]() in value[1]()
    if op == "case":
        for condition, output in zip(args[:-1:2], args[1:-1:2]):
            if evaluate(condition, properties):
                return evaluate(output, properties)
        return evaluate(args[-1], properties)
    if op == "match":
        subject = value[0]()
        for label, output in zip(args[1:-1:2], args[2:-1:2]):
            # MapLibre refuses any label but a string or an integer.
            for item in label if isinstance(label, list) else [label]:
                assert isinstance(item, str) or float(item).is_integer(), label
            if subject in (label if isinstance(label, list) else [label]):
                return output
        return args[-1]
    raise AssertionError(f"unexpected operator {op}")


def drawn_by_geolens(entry, properties):
    """The colour GeoLens draws a feature in, or white when its filter hides it."""
    if entry["filter"] is not None and not evaluate(entry["filter"], properties):
        return WHITE
    return evaluate(entry["paint"]["circle-color"], properties)


def drawn_by_qgis(build, kind, value):
    """Render one feature with the rules and read the colour QGIS draws it in."""
    layer = make_layer("Point", FIELDS, [(kind, value)])
    feature = next(layer.getFeatures())
    layer.dataProvider().changeGeometryValues(
        {feature.id(): QgsGeometry.fromPointXY(QgsPointXY(0, 0))}
    )
    root = QgsRuleBasedRenderer.Rule(None)
    build(root)
    layer.setRenderer(QgsRuleBasedRenderer(root))
    settings = QgsMapSettings()
    settings.setLayers([layer])
    settings.setOutputSize(QSize(50, 50))
    settings.setExtent(QgsRectangle(-1, -1, 1, 1))
    settings.setBackgroundColor(QColor(WHITE))
    settings.setDestinationCrs(layer.crs())
    job = QgsMapRendererSequentialJob(settings)
    job.start()
    job.waitForFinished()
    return QColor(job.renderedImage().pixel(25, 25)).name()


def assert_draws_like_qgis(build):
    entry, losses = convert(rule_layer(build))
    for kind, value in itertools.product(KINDS, VALUES):
        properties = {"kind": kind, "value": value}
        assert drawn_by_geolens(entry, properties) == drawn_by_qgis(
            build, kind, value
        ), properties
    return entry, losses


# Collapsing to categories


def test_equality_rules_with_an_else_rule_collapse_to_categories():
    def build(root):
        rule(root, "\"kind\" = 'a'", RED, label="Type A")
        rule(root, "'b' = \"kind\"", BLUE)
        rule(root, "ELSE", GREEN)

    entry, losses = assert_draws_like_qgis(build)
    assert entry["style_config"] == {
        "mode": "categorical",
        "column": "kind",
        "categories": [
            {"value": "a", "label": "Type A", "color": RED},
            {"value": "b", "label": "b", "color": BLUE},
        ],
    }
    assert entry["paint"]["circle-color"] == [
        "case",
        ["==", ["get", "kind"], None],
        GREEN,
        ["match", ["get", "kind"], "a", RED, "b", BLUE, GREEN],
    ]
    assert entry["filter"] is None
    assert losses == []


def test_equality_rules_without_an_else_rule_draw_only_their_values():
    entry, losses = assert_draws_like_qgis(
        lambda root: (
            rule(root, '"value" = 5', RED),
            rule(root, "\"value\" = '20'", BLUE),
        )
    )
    assert entry["style_config"]["column"] == "value"
    assert [c["value"] for c in entry["style_config"]["categories"]] == [5, 20]
    assert entry["filter"] == ["any", ["in", ["get", "value"], ["literal", [5, 20]]]]
    assert losses == []


def test_a_switched_off_rule_keeps_the_else_rule_off_its_value():
    entry, losses = assert_draws_like_qgis(
        lambda root: (
            rule(root, "\"kind\" = 'a'", RED, active=False),
            rule(root, "\"kind\" = 'b'", BLUE),
            rule(root, "ELSE", GREEN),
        )
    )
    assert entry["style_config"]["mode"] == "categorical"
    assert entry["filter"] == ["all", ["!=", ["get", "kind"], "a"]]
    assert losses == []


def test_a_switched_off_rule_keeps_the_else_rule_off_a_case_too():
    entry, _ = assert_draws_like_qgis(
        lambda root: (
            rule(root, '"value" > 10', RED, active=False),
            rule(root, "\"kind\" = 'b'", BLUE),
            rule(root, "ELSE", GREEN),
        )
    )
    assert entry["style_config"] is None


def test_a_switched_off_grandchild_keeps_the_else_rule_off_its_features():
    def build(root):
        group = rule(root, "\"kind\" = 'a'")
        inner = rule(group, "TRUE")
        rule(inner, '"value" > 10', RED, active=False)
        rule(root, "ELSE", BLUE)

    assert_draws_like_qgis(build)


def test_two_else_rules_are_not_collapsed():
    entry, losses = assert_draws_like_qgis(
        lambda root: (
            rule(root, "\"kind\" = 'a'", RED),
            rule(root, "ELSE", GREEN),
            rule(root, "ELSE", BLUE),
        )
    )
    assert entry["style_config"] is None
    # The second ELSE rule is drawn over the first.
    assert entry["paint"]["circle-color"] == [
        "case",
        ["==", ["get", "kind"], "a"],
        RED,
        BLUE,
    ]
    assert entry["filter"] is None
    assert losses == [
        loss("rule_style", "renderer", "drawn as one colour expression: 2 ELSE rules")
    ]
    assert analyze_code(losses[0]["kind"], losses[0]["path"]) == "A060"


def test_equality_rules_whose_symbols_differ_keep_a_case_the_legend_reads():
    def build(root):
        rule(root, "\"kind\" = 'a'", RED)
        big = rule(root, "\"kind\" = 'b'", BLUE)
        big.symbol().setSize(30)

    entry, losses = assert_draws_like_qgis(build)
    assert entry["style_config"] is None
    assert entry["paint"]["circle-color"] == [
        "case",
        ["==", ["get", "kind"], "a"],
        RED,
        ["==", ["get", "kind"], "b"],
        BLUE,
        "#cccccc",
    ]
    assert losses == [
        loss(
            "rule_style",
            "renderer",
            "drawn as one colour expression: symbols that differ in more than colour",
        )
    ]


# Rule trees that need a case expression


def test_nested_rules_draw_like_qgis():
    def build(root):
        big = rule(root, '"value" > 10')
        rule(big, "\"kind\" = 'a'", RED)
        rule(big, "ELSE", GREEN)
        rule(root, '"kind" IS NULL OR "kind" IN (\'b\')', GOLD)
        rule(root, "ELSE", BLUE)

    entry, losses = assert_draws_like_qgis(build)
    assert entry["style_config"] is None
    assert losses == [
        loss(
            "rule_style",
            "renderer",
            "drawn as one colour expression: nested rules; "
            "the legend lists no rule classes",
        )
    ]


def test_overlapping_rules_take_the_colour_drawn_on_top():
    entry, _ = assert_draws_like_qgis(
        lambda root: (
            rule(root, '"value" >= 5', RED),
            rule(root, 'NOT "value" < 10 AND "kind" <> \'b\'', BLUE),
            rule(root, "\"kind\" NOT IN ('a')", GOLD, active=False),
        )
    )
    assert entry["paint"]["circle-color"][0] == "case"


def test_a_scale_range_every_rule_shares_moves_to_the_layer():
    entry, losses = convert(
        rule_layer(
            lambda root: (
                rule(root, "\"kind\" = 'a'", RED, scales=(100000, 5000)),
                rule(root, "\"kind\" = 'b'", BLUE, scales=(100000, 5000)),
            )
        )
    )
    assert entry["style_config"]["mode"] == "categorical"
    assert (entry["min_zoom"], entry["max_zoom"]) == (11.5, 15.9)
    assert losses == []


def test_a_parent_scale_range_narrows_the_layer_range():
    def build(root):
        group = rule(root, "", scales=(100000, 0))
        rule(group, "\"kind\" = 'a'", RED)

    layer = rule_layer(build)
    layer.setScaleBasedVisibility(True)
    layer.setMinimumScale(500000)
    layer.setMaximumScale(5000)
    entry, losses = convert(layer)
    assert (entry["min_zoom"], entry["max_zoom"]) == (11.5, 15.9)
    assert [item["kind"] for item in losses] == ["rule_style"]


def test_rules_with_their_own_zoom_ranges_are_drawn_at_every_zoom():
    entry, losses = convert(
        rule_layer(
            lambda root: (
                rule(root, "\"kind\" = 'a'", RED, scales=(100000, 5000)),
                rule(root, "\"kind\" = 'b'", BLUE),
            )
        )
    )
    assert (entry["min_zoom"], entry["max_zoom"]) == (None, None)
    assert entry["paint"]["circle-color"] == [
        "case",
        ["==", ["get", "kind"], "a"],
        RED,
        ["==", ["get", "kind"], "b"],
        BLUE,
        "#cccccc",
    ]
    assert losses == [
        loss(
            "rule_style",
            "renderer.rules[0]",
            "zoom range dropped: drawn at every zoom",
        ),
        loss(
            "rule_style",
            "renderer",
            "drawn as one colour expression: rules with their own zoom ranges",
        ),
    ]


def test_a_filter_outside_the_subset_is_reported_and_drawn_with_the_fallback():
    entry, losses = convert(
        rule_layer(
            lambda root: (
                rule(root, "\"kind\" = 'a'", RED),
                rule(root, 'length("kind") > 3', BLUE),
            )
        )
    )
    assert entry["paint"]["circle-color"] == [
        "case",
        ["==", ["get", "kind"], "a"],
        RED,
        BLUE,
    ]
    assert entry["filter"] is None
    assert losses == [
        loss(
            "rule_style",
            "renderer.rules[1]",
            "filter not representable: length(kind) > 3 doesn't compare a field",
        ),
        loss(
            "rule_style",
            "renderer",
            "drawn as one colour expression: filters other than one equality on "
            "one field; filters that can't be translated; "
            "features no rule matches are drawn with the fallback colour",
        ),
    ]


@pytest.mark.parametrize("text", ["2_0", "2,0", "inf", "0x14", "\u0662\u0660"])
def test_a_number_qgis_would_compare_as_text_is_not_translated(text):
    _, losses = convert(
        rule_layer(
            lambda root: (
                rule(root, '"value" = 5', RED),
                rule(root, f"\"value\" = '{text}'", BLUE),
            )
        )
    )
    assert losses[0]["path"].endswith("renderer.rules[1]")
    assert losses[0]["detail"].startswith("filter not representable")


def test_a_rule_tree_without_symbols_falls_back_to_the_unsupported_row():
    entry, losses = convert(rule_layer(lambda root: rule(root, "\"kind\" = 'a'")))
    assert losses == [loss("symbol_style", "renderer", "RuleRenderer without symbols")]
    assert analyze_code(losses[0]["kind"], losses[0]["path"]) == "A061"


def test_a_conversion_leaves_no_cycle_holding_rules():
    # A rule wrapper that outlives its layer can come back from SIP as the
    # wrong type for a new symbol at the same address.
    gc.collect()
    gc.set_debug(gc.DEBUG_SAVEALL)
    try:
        _, losses = convert(rule_layer(lambda root: rule(root, '"value" > 5', RED)))
        gc.collect()
        kept = [type(item).__name__ for item in gc.garbage]
    finally:
        gc.set_debug(0)
        gc.garbage.clear()
    assert [item["kind"] for item in losses] == ["rule_style"]
    assert "Rule" not in kept
    assert "Leaf" not in kept


def test_a_fractional_value_is_an_equality_test_not_a_match_label():
    layer = make_layer("Point", (("value", "d"),))
    root = QgsRuleBasedRenderer.Rule(None)
    rule(root, '"value" = 1.5', RED)
    rule(root, '"value" = 2', BLUE)
    rule(root, "ELSE", GREEN)
    layer.setRenderer(QgsRuleBasedRenderer(root))
    entry, losses = convert(layer)
    assert entry["style_config"]["mode"] == "categorical"
    color = entry["paint"]["circle-color"]
    assert color == [
        "case",
        ["==", ["get", "value"], 1.5],
        RED,
        ["==", ["get", "value"], 2],
        BLUE,
        GREEN,
    ]
    for value, expected in ((1.5, RED), (2.0, BLUE), (3.25, GREEN), (None, GREEN)):
        assert evaluate(color, {"value": value}) == expected
    exact = "equality on decimal field value is exact, without QGIS's tolerance"
    assert losses == [
        loss("rule_style", "renderer.rules[0]", exact),
        loss("rule_style", "renderer.rules[1]", exact),
    ]
    assert analyze_code(losses[0]["kind"], losses[0]["path"]) == "A060"


def test_a_negated_equality_on_a_decimal_field_is_reported():
    layer = make_layer("Point", (("value", "d"),))
    root = QgsRuleBasedRenderer.Rule(None)
    rule(root, 'NOT "value" = 1', RED)
    layer.setRenderer(QgsRuleBasedRenderer(root))
    _, losses = convert(layer)
    assert (
        loss(
            "rule_style",
            "renderer.rules[0]",
            "equality on decimal field value is exact, without QGIS's tolerance",
        )
        in losses
    )


def test_rules_that_are_all_switched_off_draw_nothing():
    entry, losses = assert_draws_like_qgis(
        lambda root: rule(root, "\"kind\" = 'a'", RED, active=False)
    )
    assert entry["filter"] == ["any"]
    assert RED not in str(entry["paint"])
    assert losses == [
        loss("rule_style", "renderer", "every rule is switched off: nothing is drawn")
    ]


def test_children_of_an_else_rule_draw_over_it_and_under_a_later_else():
    def build(root):
        first = rule(root, "ELSE", GREEN)
        rule(first, "", RED)
        rule(root, "ELSE", BLUE)

    assert_draws_like_qgis(build)


def test_the_later_rule_wins_for_one_number_written_two_ways():
    entry, _ = assert_draws_like_qgis(
        lambda root: (
            rule(root, '"value" = 20', RED),
            rule(root, '"value" = 20.0', BLUE),
            rule(root, "ELSE", GREEN),
            rule(root, "ELSE", GOLD),
        )
    )
    assert entry["paint"]["circle-color"][1:3] == [["==", ["get", "value"], 20], BLUE]


def test_a_rule_no_zoom_shows_is_not_drawn():
    def build(root):
        group = rule(root, "", scales=(50000, 20000))
        rule(group, "\"kind\" = 'a'", RED, scales=(5000, 1000))
        rule(root, "\"kind\" = 'b'", BLUE)

    entry, losses = assert_draws_like_qgis(build)
    assert RED not in str(entry["paint"])
    assert (
        loss(
            "rule_style",
            "renderer.rules[0].rules[0]",
            "zoom range outside its parents' or the layer's: never drawn",
        )
        in losses
    )
    assert not [item for item in losses if "zoom range dropped" in item["detail"]]


def test_a_rule_no_zoom_shows_still_keeps_the_else_rule_off_its_features():
    # A minimum scale below the maximum is a range QGIS shows at no scale.
    entry, _ = assert_draws_like_qgis(
        lambda root: (
            rule(root, "\"kind\" = 'a'", RED, scales=(1000, 50000)),
            rule(root, "ELSE", BLUE),
        )
    )
    assert entry["filter"] == ["!", ["==", ["get", "kind"], "a"]]


def test_a_rule_range_outside_the_layer_range_draws_nothing():
    layer = rule_layer(lambda root: rule(root, "", RED, scales=(50000, 20000)))
    layer.setScaleBasedVisibility(True)
    layer.setMinimumScale(5000)
    layer.setMaximumScale(1000)
    entry, losses = convert(layer)
    assert entry["filter"] == ["any"]
    assert entry["min_zoom"] <= entry["max_zoom"]
    assert losses == [
        loss(
            "rule_style",
            "renderer.rules[0]",
            "zoom range outside its parents' or the layer's: never drawn",
        ),
        loss(
            "rule_style", "renderer", "no rule is drawn at any zoom: nothing is drawn"
        ),
    ]


# The filter translator, against QGIS's own evaluation


@pytest.mark.parametrize(
    "expression",
    [
        '"value" = 5',
        '"value" <> 5',
        '"value" < 20',
        '"value" <= 5',
        '"value" > 5',
        '"value" >= 20',
        '10 < "value"',
        '-1 < "value"',
        "\"value\" = '20'",
        "\"kind\" = 'a'",
        "\"kind\" <> 'a'",
        "\"kind\" IN ('a', 'b')",
        "\"kind\" NOT IN ('a')",
        '"value" IS NULL',
        '"value" IS NOT NULL',
        "\"kind\" IS 'a'",
        '"kind" = \'a\' AND "value" > 5',
        '"kind" = \'a\' OR "value" > 5',
        'NOT "value" > 5',
        'NOT ("value" > 5 OR "kind" = \'b\')',
        'NOT ("value" > 5 AND "kind" = \'b\')',
        'NOT ("kind" = \'a\' AND NOT "value" > 5)',
        "\"value\" = ' 20 '",
        "\"value\" = '2e1'",
        "\"value\" < '+1E1'",
        '"value" = NULL',
        "TRUE",
        "FALSE",
        "NULL",
        "",
    ],
)
def test_a_filter_holds_where_qgis_says_true(expression):
    entry, losses = convert(
        rule_layer(lambda root: (rule(root, expression, RED), rule(root, "ELSE", BLUE)))
    )
    assert [item["kind"] for item in losses] in ([], ["rule_style"])
    assert not [
        item for item in losses if item["detail"].startswith("filter not representable")
    ]
    parsed = QgsExpression(expression or "TRUE")
    layer = make_layer("Point", FIELDS)
    for kind, value in itertools.product(KINDS, VALUES):
        feature = QgsFeature(layer.fields())
        feature.setAttributes([kind, value])
        context = QgsExpressionContext()
        context.setFeature(feature)
        result = parsed.evaluate(context)
        expected = RED if result is not None and bool(result) else BLUE
        properties = {"kind": kind, "value": value}
        assert drawn_by_geolens(entry, properties) == expected, properties


LEGEND = "the legend lists no rule classes"


@pytest.mark.parametrize(
    "rules, worded",
    [
        (['"value" >= 10 AND "value" < 20', '"value" >= 20'], True),
        (["\"kind\" IN ('a', 'b')", '"value" > 10'], True),
        (["\"kind\" <> 'a'", '"value" <= 10'], True),
        (['"kind" = \'a\' OR "value" > 10', '"value" < 5'], False),
        (["\"kind\" NOT IN ('a')", '"value" < 5'], False),
        (['"kind" IS NULL', '"value" < 5'], False),
    ],
)
def test_the_rule_legend_warning_names_only_rules_geolens_cant_word(rules, worded):
    layer = rule_layer(
        lambda root: [
            rule(root, text, color) for text, color in zip(rules, (RED, BLUE))
        ]
    )
    for rule_legends, warned in ((False, True), (True, not worded)):
        _, losses = convert(layer, rule_legends=rule_legends)
        details = " ".join(item.get("detail", "") for item in losses)
        assert (LEGEND in details) is warned, (rule_legends, details)


KIND, VALUE = ["get", "kind"], ["get", "value"]


@pytest.mark.parametrize(
    "condition, worded",
    [
        (["all", ["!=", VALUE, None], [">=", VALUE, 10], ["<", VALUE, 20]], True),
        ([">", 10, VALUE], True),
        (["in", KIND, ["literal", ["a", "b"]]], True),
        (["!=", KIND, None], True),
        (["all", ["==", KIND, "a"], [">", KIND, "b"]], False),
        (["all", [">", VALUE, 1], [">=", VALUE, 2]], False),
        (["in", KIND, ["literal", ["a", None]]], False),
        (["in", KIND, ["literal", [True]]], False),
        (["in", KIND, ["literal", []]], False),
        (["==", KIND, None], False),
        (["==", KIND, True], False),
        (["any", ["==", KIND, "a"], ["==", KIND, "b"]], False),
        (["!", ["in", KIND, ["literal", ["a"]]]], False),
        (["all"], False),
    ],
)
def test_the_rules_geolens_legends_word(condition, worded):
    from geolens_qgis.publish.style.renderers import _legend_words

    assert _legend_words(condition) is worded


def test_labels_inherit_the_shared_rule_zooms():
    from test_style_labels import labelled, settings

    layer = rule_layer(lambda root: rule(root, "", RED, scales=(100000, 5000)))
    entry, _ = convert(labelled(layer, settings(field="kind")))
    config = entry["label_config"]
    assert (config["minZoom"], config["maxZoom"]) == (11.5, 15.9)
