"""Report the display settings of a raster layer that GeoLens doesn't keep.

A raster map layer is published with GeoLens's default display: band 1 in
grey, bands 1 to 3 as red, green and blue, or the file's own colour table.
Several bands of integers wider than a byte are drawn from 0 to the type's
maximum, which QGIS's default stretch doesn't do.
"""

from __future__ import annotations

from qgis.core import (
    QgsContrastEnhancement,
    QgsPalettedRasterRenderer,
    QgsSingleBandGrayRenderer,
)

from ...i18n import tr
from .loss import LossLog
from .units import enum_name

_WIDE_INTEGERS = {"UInt16", "Int16", "UInt32", "Int32"}


def _user_range(renderer) -> bool:
    origin = getattr(renderer, "minMaxOrigin", None)
    if origin is None:
        return False
    limits = origin().limits()
    return getattr(limits, "name", "") in {"NotSet", "None_"}


def _file_palette(layer, renderer) -> bool:
    """Whether the paletted renderer shows band 1 in the file's colour table."""
    table = layer.dataProvider().colorTable(1)
    if renderer.band() != 1 or not table:
        return False

    def classes(items):
        return [(item.value, item.color.name(), item.color.alpha()) for item in items]

    file_classes = QgsPalettedRasterRenderer.colorTableToClassData(table)
    return classes(renderer.classes()) == classes(file_classes)


def _stretched(layer, renderer) -> bool:
    """Whether QGIS stretches bands that GeoLens draws 0 to the type's maximum."""
    plain = QgsContrastEnhancement.ContrastEnhancementAlgorithm.NoEnhancement
    return any(
        band > 0
        and enhancement is not None
        and enum_name(layer.dataProvider().dataType(band)) in _WIDE_INTEGERS
        and enhancement.contrastEnhancementAlgorithm() != plain
        for band, enhancement in (
            (renderer.redBand(), renderer.redContrastEnhancement()),
            (renderer.greenBand(), renderer.greenContrastEnhancement()),
            (renderer.blueBand(), renderer.blueContrastEnhancement()),
        )
    )


def _transparent_values(renderer) -> bool:
    values = renderer.rasterTransparency() if renderer is not None else None
    return values is not None and bool(
        values.transparentSingleValuePixelList()
        or values.transparentThreeValuePixelList()
    )


def _other_alpha_band(layer, renderer) -> bool:
    """Whether the transparency band isn't the file's own, which GeoLens uses."""
    provider = layer.dataProvider()
    own = next(
        (
            band
            for band in range(1, provider.bandCount() + 1)
            if enum_name(provider.colorInterpretation(band)) == "AlphaBand"
        ),
        0,
    )
    return max(renderer.alphaBand(), 0) != own


def color_adjustments(layer) -> list[str]:
    """The colour changes QGIS makes to a raster layer after its renderer."""
    found = []
    brightness = layer.brightnessFilter()
    if brightness is not None and (
        brightness.brightness() or brightness.contrast() or brightness.gamma() != 1
    ):
        found.append(tr("brightness, contrast or gamma"))
    hue = layer.hueSaturationFilter()
    if hue is not None and (
        hue.saturation()
        or getattr(hue.grayscaleMode(), "value", hue.grayscaleMode())
        or hue.colorizeOn()
    ):
        found.append(tr("saturation or colourize"))
    return found


def raster_losses(layer, losses: LossLog) -> None:
    """Add a `raster_style` loss for each display setting the default drops."""
    renderer = layer.renderer()
    kind = renderer.type() if renderer is not None else "none"
    dropped: list[str] = []
    if kind == "multibandcolor":
        bands = (renderer.redBand(), renderer.greenBand(), renderer.blueBand())
        if bands != (1, 2, 3):
            shown = ",".join(str(band) if band > 0 else tr("none") for band in bands)
            dropped.append(tr("band combination {bands}").format(bands=shown))
    elif kind == "singlebandgray":
        band = renderer.inputBand()
        if band != 1:
            dropped.append(tr("band {band}").format(band=band))
        elif layer.bandCount() >= 3:
            dropped.append(tr("band 1 in grey"))
        if renderer.gradient() == QgsSingleBandGrayRenderer.Gradient.WhiteToBlack:
            dropped.append(tr("white to black"))
    elif kind != "paletted" or not _file_palette(layer, renderer):
        names = {
            "singlebandpseudocolor": tr("colour ramp"),
            "paletted": tr("palette"),
            "hillshade": tr("hillshade"),
            "contour": tr("contours"),
            "singlecolor": tr("single colour"),
            "none": tr("none"),
        }
        dropped.append(names.get(kind, kind))
    if kind in {"multibandcolor", "singlebandgray"} and _user_range(renderer):
        dropped.append(tr("value range"))
    elif kind == "multibandcolor" and _stretched(layer, renderer):
        dropped.append(tr("contrast stretch (GeoLens draws 0 to the type's maximum)"))
    dropped += color_adjustments(layer)
    if kind in {"multibandcolor", "singlebandgray", "paletted"} and _other_alpha_band(
        layer, renderer
    ):
        dropped.append(tr("transparency band"))
    if _transparent_values(renderer):
        dropped.append(tr("transparent pixel values"))
    if dropped:
        losses.add("raster_style", "renderer", ", ".join(dropped))
