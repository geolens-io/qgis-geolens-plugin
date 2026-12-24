"""Labels against real QGIS layers, checked against the shared style fixtures."""

import json
from pathlib import Path

import pytest

pytest.importorskip("pytest_qgis")

import jsonschema  # noqa: E402
from qgis.core import (  # noqa: E402
    Qgis,
    QgsAbstractVectorLayerLabeling,
    QgsFeature,
    QgsField,
    QgsPalLayerSettings,
    QgsProject,
    QgsProperty,
    QgsReadWriteContext,
    QgsRuleBasedLabeling,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtCore import QVariant  # noqa: E402
from qgis.PyQt.QtGui import QColor, QFont, QFontDatabase  # noqa: E402
from qgis.PyQt.QtXml import QDomDocument  # noqa: E402

from geolens_qgis.publish.style.layer import convert_layer  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
SCHEMA = json.loads((FIXTURES / "publish_manifest_v2.schema.json").read_text())
LAYER_SCHEMA = {
    "$schema": SCHEMA["$schema"],
    "$defs": SCHEMA["$defs"],
    "$ref": "#/$defs/layer",
}
CASES = {
    case["id"]: case
    for case in json.loads((FIXTURES / "geolens-style-fixtures.json").read_text())[
        "cases"
    ]
}
PATH = "layers[0].style"


@pytest.fixture(autouse=True)
def _qgis(real_qgis, qgis_app):
    return qgis_app


def make_layer(geometry="Point", field="name"):
    layer = QgsVectorLayer(f"{geometry}?crs=epsg:4326", "parks", "memory")
    layer.dataProvider().addAttributes([QgsField(field, QVariant.String)])
    layer.updateFields()
    layer.dataProvider().addFeature(QgsFeature(layer.fields()))
    return layer


def settings(field="name", size=12, color="#1f2937", halo=None, **attributes):
    found = QgsPalLayerSettings()
    found.fieldName = field
    text_format = QgsTextFormat()
    text_format.setSize(size)
    text_format.setSizeUnit(Qgis.RenderUnit.Pixels)
    text_format.setColor(QColor(color))
    if halo:
        buffer = QgsTextBufferSettings()
        buffer.setEnabled(True)
        buffer.setColor(QColor(halo[0]))
        buffer.setSize(halo[1])
        buffer.setSizeUnit(Qgis.RenderUnit.Pixels)
        text_format.setBuffer(buffer)
    found.setFormat(text_format)
    for name, value in attributes.items():
        setattr(found, name, value)
    return found


def labelled(layer, label_settings):
    layer.setLabeling(QgsVectorLayerSimpleLabeling(label_settings))
    layer.setLabelsEnabled(True)
    return layer


def convert(layer):
    entry, losses = convert_layer(layer, key="parks", dataset_key="qgis-1")
    jsonschema.validate(entry, LAYER_SCHEMA)
    return entry, losses


def label_losses(losses):
    return [item for item in losses if item["kind"] == "label_style"]


def test_point_labels_above_the_point_match_the_shared_fixture():
    layer = labelled(
        make_layer(),
        settings(halo=("#ffffff", 1.5), placement=Qgis.LabelPlacement.AroundPoint),
    )
    entry, losses = convert(layer)
    assert entry["label_config"] == CASES["point_label_halo"]["layer"]["label_config"]
    assert label_losses(losses) == []


def test_line_labels_along_the_line_match_the_shared_fixture():
    layer = labelled(
        make_layer("LineString", "street"),
        settings(
            "street",
            size=11,
            color="#374151",
            halo=("#ffffff", 1),
            placement=Qgis.LabelPlacement.Line,
        ),
    )
    entry, losses = convert(layer)
    expected = CASES["line_label_along_line"]["layer"]["label_config"]
    assert entry["label_config"] == expected
    assert label_losses(losses) == []


def test_a_label_scale_range_becomes_its_zoom_range():
    # Zoom 13 is 1:36,112; the fixture shows labels from zoom 13 only.
    layer = labelled(
        make_layer("Polygon"),
        settings(scaleVisibility=True, minimumScale=36112, maximumScale=0),
    )
    entry, _ = convert(layer)
    expected = CASES["polygon_zoom_limits"]["layer"]["label_config"]
    assert {k: entry["label_config"][k] for k in expected} == expected
    assert "maxZoom" not in entry["label_config"]


def test_labels_without_a_halo_ask_for_none():
    entry, _ = convert(labelled(make_layer("Polygon"), settings()))
    assert entry["label_config"]["haloWidth"] == 0
    assert "haloColor" not in entry["label_config"]


def test_a_quoted_field_expression_labels_with_the_field():
    layer = labelled(make_layer(), settings(field='"name"', isExpression=True))
    entry, losses = convert(layer)
    assert entry["label_config"]["column"] == "name"
    assert label_losses(losses) == []


@pytest.mark.parametrize("quoted", [True, False])
def test_a_field_name_with_outer_spaces_labels_with_the_field(quoted):
    layer = make_layer()
    assert layer.startEditing()
    assert layer.renameAttribute(layer.fields().indexOf("name"), " name ")
    assert layer.commitChanges()
    field = '" name "' if quoted else " name "
    entry, losses = convert(labelled(layer, settings(field=field, isExpression=quoted)))
    assert entry["label_config"]["column"] == " name "
    assert label_losses(losses) == []


def test_expression_labels_publish_no_labels_and_say_so():
    layer = labelled(
        make_layer(), settings(field="upper(\"name\") || '!'", isExpression=True)
    )
    entry, losses = convert(layer)
    assert "label_config" not in entry
    assert label_losses(losses) == [
        {
            "path": f"{PATH}.labeling.fieldName",
            "kind": "label_style",
            "detail": "labels built from an expression are not published "
            "(GeoLens labels name a field)",
        }
    ]


def test_rule_based_labels_publish_no_labels_and_say_so():
    layer = make_layer()
    root = QgsRuleBasedLabeling.Rule(None)
    root.appendChild(QgsRuleBasedLabeling.Rule(settings()))
    layer.setLabeling(QgsRuleBasedLabeling(root))
    layer.setLabelsEnabled(True)
    entry, losses = convert(layer)
    assert "label_config" not in entry
    assert label_losses(losses) == [
        {
            "path": f"{PATH}.labeling",
            "kind": "label_style",
            "detail": "rule-based labels are not published",
        }
    ]


def test_labels_switched_off_publish_nothing_and_lose_nothing():
    layer = labelled(make_layer(), settings())
    layer.setLabelsEnabled(False)
    entry, losses = convert(layer)
    assert "label_config" not in entry
    assert label_losses(losses) == []


def test_settings_geolens_cant_draw_are_listed_in_one_loss():
    label_settings = settings(
        halo=("#ffffff", 1),
        placement=Qgis.LabelPlacement.OverPoint,
        quadOffset=Qgis.LabelQuadrantPosition.Right,
        angleOffset=30,
        wrapChar=";",
    )
    text_format = label_settings.format()
    background = text_format.background()
    background.setEnabled(True)
    text_format.setBackground(background)
    text_format.setCapitalization(Qgis.Capitalization.AllUppercase)
    label_settings.setFormat(text_format)
    label_settings.dataDefinedProperties().setProperty(
        QgsPalLayerSettings.Property.Size, QgsProperty.fromField("name")
    )
    entry, losses = convert(labelled(make_layer(), label_settings))
    assert entry["label_config"]["textAnchor"] == "left"
    assert entry["label_config"]["textOffset"] == [0, 0]
    assert label_losses(losses) == [
        {
            "path": f"{PATH}.labeling",
            "kind": "label_style",
            "detail": "label background, letter case, rotation, line wrapping, "
            "data-defined properties",
        }
    ]


@pytest.mark.parametrize("style", ["bold", "italic"])
def test_bold_and_italic_labels_are_reported(style):
    label_settings = settings()
    text_format = label_settings.format()
    font = text_format.font()
    getattr(font, f"set{style.title()}")(True)
    text_format.setFont(font)
    label_settings.setFormat(text_format)
    _, losses = convert(labelled(make_layer(), label_settings))
    assert [item["detail"] for item in label_losses(losses)] == [f"label {style}"]


def test_html_label_formatting_is_reported():
    label_settings = settings()
    text_format = label_settings.format()
    text_format.setAllowHtmlFormatting(True)
    label_settings.setFormat(text_format)
    _, losses = convert(labelled(make_layer(), label_settings))
    assert [item["detail"] for item in label_losses(losses)] == [
        "label HTML formatting"
    ]


def with_font(family):
    label_settings = settings()
    text_format = label_settings.format()
    text_format.setFont(QFont(family))
    label_settings.setFormat(text_format)
    return label_settings


def reopened(label_settings):
    """The settings as a saved project gives them back."""
    context = QgsReadWriteContext()
    found = QgsPalLayerSettings()
    found.readXml(label_settings.writeXml(QDomDocument(), context), context)
    return found


@pytest.mark.parametrize("saved", [False, True])
def test_a_chosen_label_font_is_reported(saved):
    label_settings = with_font("Font Nobody Has")
    if saved:
        # QGIS then uses another font here, but the project still names this one.
        label_settings = reopened(label_settings)
    _, losses = convert(labelled(make_layer(), label_settings))
    assert [item["detail"] for item in label_losses(losses)] == ["label font"]


def font_families():
    try:
        return QFontDatabase.families()
    except TypeError:
        # Qt 5 has no static call.
        return QFontDatabase().families()


def with_replaced_font():
    """Settings read with Open Sans and then given another installed font."""
    label_settings = reopened(with_font("Open Sans"))
    text_format = label_settings.format()
    installed = next(
        family
        for family in font_families()
        if family not in ("Open Sans", QgsTextFormat().font().family())
    )
    text_format.setFont(QFont(installed))
    label_settings.setFormat(text_format)
    # QGIS still names the old font.
    assert label_settings.format().resolvedFontFamily() == "Open Sans"
    return label_settings


def test_a_font_that_replaces_the_default_is_reported():
    _, losses = convert(labelled(make_layer(), with_replaced_font()))
    assert [item["detail"] for item in label_losses(losses)] == ["label font"]


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize(
    "default", ["new labels", "Open Sans", "project", "replaced", "script"]
)
def test_the_default_label_font_is_not_reported(default, saved):
    layer = make_layer()
    project = QgsProject.instance()
    project.clear()
    project.addMapLayer(layer)
    if default == "new labels":
        found = QgsAbstractVectorLayerLabeling.defaultSettingsForLayer(layer)
        found.fieldName = "name"
    elif default == "project":
        found = with_font("Font Nobody Has")
        project.styleSettings().setDefaultTextFormat(found.format())
    elif default == "replaced":
        found = with_replaced_font()
        project.styleSettings().setDefaultTextFormat(found.format())
    else:
        found = settings()
    if default == "Open Sans":
        # QGIS's own default, in a project that has since got another one.
        found = with_font(default)
        other = with_font("Font Nobody Has").format()
        project.styleSettings().setDefaultTextFormat(other)
    _, losses = convert(labelled(layer, reopened(found) if saved else found))
    project.clear()
    assert not [i for i in label_losses(losses) if "font" in i["detail"]]


def test_a_label_size_in_map_units_is_kept_as_pixels_and_said():
    label_settings = settings(size=20)
    text_format = label_settings.format()
    text_format.setSizeUnit(Qgis.RenderUnit.MapUnits)
    label_settings.setFormat(text_format)
    entry, losses = convert(labelled(make_layer(), label_settings))
    assert entry["label_config"]["fontSize"] == 20
    assert label_losses(losses) == [
        {
            "path": f"{PATH}.labeling.format.size",
            "kind": "label_style",
            "detail": "MapUnits kept as pixels",
        }
    ]


def test_polygon_labels_along_the_outline_are_drawn_at_the_centre_and_said():
    layer = labelled(
        make_layer("Polygon"), settings(placement=Qgis.LabelPlacement.PerimeterCurved)
    )
    entry, losses = convert(layer)
    assert "placement" not in entry["label_config"]
    assert label_losses(losses) == [
        {
            "path": f"{PATH}.labeling",
            "kind": "label_style",
            "detail": "label placement along the outline (drawn at the centre)",
        }
    ]


def test_a_label_scale_range_with_only_a_zoomed_in_limit_sets_max_zoom():
    layer = labelled(
        make_layer(),
        settings(scaleVisibility=True, minimumScale=0, maximumScale=36112),
    )
    entry, _ = convert(layer)
    assert entry["label_config"]["maxZoom"] == 13
    assert "minZoom" not in entry["label_config"]


def test_an_empty_label_scale_range_publishes_no_labels_and_says_so():
    # The zoomed-out limit is below the zoomed-in one, so QGIS draws no labels.
    layer = labelled(
        make_layer(),
        settings(scaleVisibility=True, minimumScale=1000, maximumScale=100000),
    )
    entry, losses = convert(layer)
    assert "label_config" not in entry
    assert label_losses(losses) == [
        {
            "path": f"{PATH}.labeling.scaleVisibility",
            "kind": "label_style",
            "detail": "the label scale range is empty, so QGIS draws no labels "
            "and none are published",
        }
    ]


def test_translucent_label_text_keeps_its_opacity():
    label_settings = settings()
    text_format = label_settings.format()
    text_format.setOpacity(0.5)
    label_settings.setFormat(text_format)
    entry, _ = convert(labelled(make_layer(), label_settings))
    assert entry["label_config"]["textOpacity"] == 0.5


def test_label_overlap_is_allowed_or_reported():
    free = settings()
    free.placementSettings().setOverlapHandling(
        Qgis.LabelOverlapHandling.AllowOverlapAtNoCost
    )
    entry, losses = convert(labelled(make_layer(), free))
    assert entry["label_config"]["allowOverlap"] is True
    assert label_losses(losses) == []
    needed = settings()
    needed.placementSettings().setOverlapHandling(
        Qgis.LabelOverlapHandling.AllowOverlapIfRequired
    )
    entry, losses = convert(labelled(make_layer(), needed))
    assert "allowOverlap" not in entry["label_config"]
    assert label_losses(losses) == [
        {
            "path": f"{PATH}.labeling",
            "kind": "label_style",
            "detail": "label overlap only where needed",
        }
    ]


def test_oversized_label_lengths_are_limited_after_unit_conversion():
    labels = settings(size=390, halo=("#ffffff", 6))
    text = labels.format()
    text.setSizeUnit(Qgis.RenderUnit.Points)
    buffer = text.buffer()
    buffer.setSizeUnit(Qgis.RenderUnit.Millimeters)
    text.setBuffer(buffer)
    labels.setFormat(text)
    entry, losses = convert(labelled(make_layer(), labels))
    assert entry["label_config"]["haloWidth"] == 20
    assert entry["label_config"]["fontSize"] == 512
    assert {item["path"] for item in label_losses(losses)} == {
        f"{PATH}.labeling.format.size",
        f"{PATH}.labeling.format.buffer",
    }


def test_label_lengths_at_the_limits_are_kept_without_warning():
    labels = settings(size=512, halo=("#ffffff", 20))
    entry, losses = convert(labelled(make_layer(), labels))
    assert entry["label_config"]["haloWidth"] == 20
    assert entry["label_config"]["fontSize"] == 512
    assert not label_losses(losses)


def test_label_size_that_rounds_to_zero_is_omitted_with_a_warning():
    entry, losses = convert(labelled(make_layer(), settings(size=0.001)))
    assert "label_config" not in entry
    assert label_losses(losses)[0]["path"] == f"{PATH}.labeling.format.size"


def test_negative_halo_is_omitted_without_losing_the_text():
    labels = settings(halo=("#ffffff", -1))
    entry, losses = convert(labelled(make_layer(), labels))
    assert entry["label_config"]["haloWidth"] == 0
    assert label_losses(losses)[0]["path"] == f"{PATH}.labeling.format.buffer"


def test_a_label_field_too_long_for_geolens_is_omitted_with_a_warning():
    field = "a" * 256
    entry, losses = convert(labelled(make_layer(field=field), settings(field=field)))
    assert "label_config" not in entry
    assert label_losses(losses)[0]["path"] == f"{PATH}.labeling.fieldName.length"


@pytest.mark.parametrize(
    ("scales", "expected"),
    [
        (None, (11.5, 15.9)),
        ((500000, 36112), (11.5, 13)),
        ((36112, 1000), (13, 15.9)),
    ],
)
def test_label_zooms_intersect_the_layer_range(scales, expected):
    labels = settings()
    if scales:
        labels.scaleVisibility = True
        labels.minimumScale, labels.maximumScale = scales
    layer = labelled(make_layer(), labels)
    layer.setScaleBasedVisibility(True)
    layer.setMinimumScale(100000)
    layer.setMaximumScale(5000)
    entry, losses = convert(layer)
    assert (entry["min_zoom"], entry["max_zoom"]) == (11.5, 15.9)
    config = entry["label_config"]
    assert (config["minZoom"], config["maxZoom"]) == expected
    assert not label_losses(losses)


@pytest.mark.parametrize("minimum,maximum", [(1000, 0), (0, 500000), (5000, 0)])
def test_labels_without_a_visible_layer_zoom_are_omitted(minimum, maximum):
    layer = labelled(
        make_layer(),
        settings(scaleVisibility=True, minimumScale=minimum, maximumScale=maximum),
    )
    layer.setScaleBasedVisibility(True)
    layer.setMinimumScale(100000)
    layer.setMaximumScale(5000)
    entry, losses = convert(layer)
    assert "label_config" not in entry
    assert label_losses(losses)[0]["path"] == f"{PATH}.labeling.scaleVisibility"


def test_heatmap_labels_are_omitted_with_a_warning():
    from qgis.core import QgsHeatmapRenderer

    layer = labelled(make_layer(), settings())
    layer.setRenderer(QgsHeatmapRenderer())
    entry, losses = convert(layer)
    assert entry["style_config"]["render_mode"] == "heatmap"
    assert "label_config" not in entry
    assert label_losses(losses)[0]["detail"] == "heatmap labels are not published"


@pytest.mark.parametrize("minimum,maximum", [(1000, 5000), (2, 1), (0, 5e9)])
def test_layers_with_no_visible_zoom_omit_labels(minimum, maximum):
    layer = labelled(make_layer(), settings())
    layer.setScaleBasedVisibility(True)
    layer.setMinimumScale(minimum)
    layer.setMaximumScale(maximum)
    entry, losses = convert(layer)
    assert "label_config" not in entry
    assert label_losses(losses)[0]["path"] == f"{PATH}.labeling.scaleVisibility"
