"""Turn a QGIS layer's labelling into a GeoLens `label_config`."""

from __future__ import annotations

from math import isfinite
from typing import Any

from qgis.core import QgsStyle, QgsTextFormat

from ...i18n import tr
from .loss import LossLog
from .units import enum_name, scale_to_zoom, to_pixels

DEFAULT_MAX_ZOOM = 22
MAX_FONT_SIZE = 512
MAX_HALO_WIDTH = 20
MAX_COLUMN_LENGTH = 255
# Where a label sits around its point, as a MapLibre text anchor: the label's
# side that touches the point.
_QUADRANT_ANCHORS = {
    "AboveLeft": "bottom-right",
    "Above": "bottom",
    "AboveRight": "bottom-left",
    "Left": "right",
    "Over": "center",
    "Right": "left",
    "BelowLeft": "top-right",
    "Below": "top",
    "BelowRight": "top-left",
}
_ALONG_LINE = {"Line", "Curved", "PerimeterCurved"}


def _column(layer, settings) -> str | None:
    """The field the labels show, or None when they show an expression."""
    name = settings.fieldName or ""
    if settings.isExpression:
        name = name.strip()
        if len(name) > 1 and name[0] == name[-1] == '"':
            name = name[1:-1].replace('""', '"')
        else:
            return None
    return name if name in layer.fields().names() else None


def _geometry(layer) -> str:
    name = enum_name(layer.geometryType())
    if name.startswith("Line"):
        return "line"
    if name.startswith("Polygon"):
        return "polygon"
    return "point"


def _opacity(item) -> float:
    return round(item.opacity() * item.color().alphaF(), 3)


def _zooms(settings, entry: dict) -> dict[str, float] | None:
    # GeoLens draws labels on a separate layer with its own zoom limits.
    low = entry["min_zoom"] or 0
    high = entry["max_zoom"] if entry["max_zoom"] is not None else DEFAULT_MAX_ZOOM
    if settings.scaleVisibility:
        if settings.minimumScale > 0:
            low = max(low, scale_to_zoom(settings.minimumScale))
        if settings.maximumScale > 0:
            high = min(high, scale_to_zoom(settings.maximumScale))
    if entry["filter"] == ["any"] or low >= high:
        return None
    bounds = {}
    if low > 0:
        bounds["minZoom"] = low
    if high != DEFAULT_MAX_ZOOM or entry["max_zoom"] is not None:
        bounds["maxZoom"] = high
    return bounds


def _font_size(text_format, losses: LossLog) -> float | None:
    path = "labeling.format.size"
    size = to_pixels(
        text_format.size(), text_format.sizeUnit(), losses, path, kind="label_style"
    )
    if not isfinite(size) or size <= 0:
        losses.add("label_style", path, tr("invalid font size, labels omitted"))
        return None
    if size > MAX_FONT_SIZE:
        losses.add(
            "label_style",
            path,
            tr("font size limited to {limit} pixels").format(limit=MAX_FONT_SIZE),
        )
        return MAX_FONT_SIZE
    return size


def _halo_width(buffer, losses: LossLog) -> float:
    path = "labeling.format.buffer"
    width = to_pixels(
        buffer.size(), buffer.sizeUnit(), losses, path, kind="label_style"
    )
    if not isfinite(width) or width < 0:
        losses.add("label_style", path, tr("invalid halo width, halo omitted"))
        return 0
    if width > MAX_HALO_WIDTH:
        losses.add(
            "label_style",
            path,
            tr("halo width limited to {limit} pixels").format(limit=MAX_HALO_WIDTH),
        )
        return MAX_HALO_WIDTH
    return width


def _placement(settings, geometry: str, config: dict, dropped: list) -> None:
    placement = enum_name(settings.placement)
    if geometry == "line":
        config["placement"] = "line"
        if placement not in _ALONG_LINE:
            dropped.append(tr("horizontal placement (drawn along the line)"))
    elif geometry == "polygon":
        if placement in _ALONG_LINE:
            dropped.append(tr("placement along the outline (drawn at the centre)"))
        elif placement == "OutsidePolygons":
            dropped.append(tr("placement outside the polygon (drawn at the centre)"))
    elif placement == "OverPoint":
        config["textAnchor"] = _QUADRANT_ANCHORS.get(
            enum_name(settings.quadOffset), "center"
        )
        config["textOffset"] = [0, 0]
    else:
        # QGIS picks a free spot around the point; above it, clear of a
        # marker, is the one GeoLens can draw.
        config["textAnchor"] = "bottom"
        config["textOffset"] = [0, -0.8]
    if placement == "OverPoint" and (settings.xOffset or settings.yOffset):
        dropped.append(tr("offset"))


def _font_family(text_format) -> str:
    # QGIS swaps a font this computer lacks and keeps the name asked for.
    return text_format.resolvedFontFamily() or text_format.font().family()


def _default_font(layer, text_format) -> bool:
    """Whether the labels use a font nobody chose: QGIS's own default, the one
    set for this project or profile, or the application's."""
    chosen = QgsStyle.defaultTextFormatForProject(layer.project())
    defaults = {
        "Open Sans",
        _font_family(chosen),
        chosen.font().family(),
        _font_family(QgsTextFormat()),
    }
    # A font set on a format that had another one leaves the old name behind.
    return (
        _font_family(text_format) in defaults
        and text_format.font().family() in defaults
    )


def _dropped_format(layer, text_format, settings, dropped: list) -> None:
    if not _default_font(layer, text_format):
        dropped.append(tr("font"))
    font = text_format.font()
    if font.bold() or text_format.forcedBold():
        dropped.append(tr("bold"))
    if font.italic() or text_format.forcedItalic():
        dropped.append(tr("italic"))
    if text_format.background().enabled():
        dropped.append(tr("background"))
    if text_format.shadow().enabled():
        dropped.append(tr("shadow"))
    if enum_name(text_format.capitalization()) != "MixedCase":
        dropped.append(tr("letter case"))
    if text_format.allowHtmlFormatting():
        dropped.append(tr("HTML formatting"))
    if settings.formatNumbers:
        dropped.append(tr("number format"))
    if settings.angleOffset:
        dropped.append(tr("rotation"))
    if settings.wrapChar or settings.autoWrapLength:
        dropped.append(tr("line wrapping"))
    if settings.dataDefinedProperties().hasActiveProperties():
        dropped.append(tr("data-defined properties"))


def label_config(layer, losses: LossLog, entry: dict) -> dict[str, Any] | None:
    """The layer's labels as a `label_config`, or None when it shows none.

    GeoLens labels show one field. Expression labels, rule-based labels
    and heatmap labels are omitted. Settings GeoLens
    can't show are reported as `label_style` losses.
    """
    labeling = layer.labeling()
    if not layer.labelsEnabled() or labeling is None:
        return None
    if labeling.type() != "simple":
        losses.add(
            "label_style",
            "labeling",
            (
                tr("rule-based labels are not published")
                if labeling.type() == "rule-based"
                else tr("{kind} labels are not published").format(kind=labeling.type())
            ),
        )
        return None
    settings = labeling.settings()
    if not settings.drawLabels:
        return None
    if (entry["style_config"] or {}).get("render_mode") == "heatmap":
        losses.add("label_style", "labeling", tr("heatmap labels are not published"))
        return None
    if settings.scaleVisibility and 0 < settings.minimumScale < settings.maximumScale:
        # The zoomed-out limit is below the zoomed-in one: QGIS draws no labels.
        losses.add(
            "label_style",
            "labeling.scaleVisibility",
            tr(
                "the label scale range is empty, so QGIS draws no labels "
                "and none are published"
            ),
        )
        return None
    zooms = _zooms(settings, entry)
    if zooms is None:
        losses.add(
            "label_style",
            "labeling.scaleVisibility",
            tr("no visible zoom range for labels"),
        )
        return None
    column = _column(layer, settings)
    if column is None:
        losses.add(
            "label_style",
            "labeling.fieldName",
            tr(
                "labels built from an expression are not published "
                "(GeoLens labels name a field)"
            ),
        )
        return None
    if len(column) > MAX_COLUMN_LENGTH:
        losses.add(
            "label_style",
            "labeling.fieldName.length",
            tr("field name exceeds {limit} characters, labels omitted").format(
                limit=MAX_COLUMN_LENGTH
            ),
        )
        return None
    text_format = settings.format()
    size = _font_size(text_format, losses)
    if size is None:
        return None
    config: dict[str, Any] = {
        **zooms,
        "column": column,
        "fontSize": size,
        "textColor": text_format.color().name(),
    }
    if _opacity(text_format) < 1:
        config["textOpacity"] = _opacity(text_format)
    dropped: list[str] = []
    buffer = text_format.buffer()
    if buffer.enabled():
        config["haloColor"] = buffer.color().name()
        config["haloWidth"] = _halo_width(buffer, losses)
        if _opacity(buffer) < 1:
            dropped.append(tr("halo transparency"))
    else:
        # GeoLens draws a halo unless the width says none.
        config["haloWidth"] = 0
    _placement(settings, _geometry(layer), config, dropped)
    overlap = enum_name(settings.placementSettings().overlapHandling())
    if overlap == "AllowOverlapAtNoCost":
        config["allowOverlap"] = True
    elif overlap == "AllowOverlapIfRequired":
        dropped.append(tr("overlap only where needed"))
    _dropped_format(layer, text_format, settings, dropped)
    if dropped:
        losses.add(
            "label_style",
            "labeling",
            tr("label {settings}").format(settings=", ".join(dropped)),
        )
    return config
