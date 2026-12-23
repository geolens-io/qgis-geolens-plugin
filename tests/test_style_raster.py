"""Raster display differences in published maps."""

import pytest

pytest.importorskip("pytest_qgis")

from qgis.core import (  # noqa: E402
    QgsContrastEnhancement,
    QgsRasterLayer,
    QgsRasterTransparency,
    QgsSingleBandGrayRenderer,
)
from test_manifest_map import geotiff  # noqa: E402

from geolens_qgis.publish.style.loss import LossLog  # noqa: E402
from geolens_qgis.publish.style.raster import raster_losses  # noqa: E402


@pytest.mark.parametrize("bands", [1, 2, 3, 4])
def test_band_one_in_grey_warns_only_when_geolens_draws_rgb(
    real_qgis, qgis_app, tmp_path, bands
):
    layer = geotiff(tmp_path / "scan.tif", bands=bands)
    renderer = QgsSingleBandGrayRenderer(layer.dataProvider(), 1)
    # The layer properties keep the transparency band when the renderer changes.
    renderer.setAlphaBand(layer.renderer().alphaBand())
    origin = renderer.minMaxOrigin()
    origin.setLimits(type(origin.limits()).MinMax)
    renderer.setMinMaxOrigin(origin)
    layer.setRenderer(renderer)
    losses = LossLog("layers[0].style")
    raster_losses(layer, losses)
    if bands < 3:
        assert not losses.items
    else:
        assert losses.items == [
            {
                "kind": "raster_style",
                "path": "layers[0].style.renderer",
                "detail": "band 1 in grey",
            }
        ]


def details(layer):
    losses = LossLog("layers[0].style")
    raster_losses(layer, losses)
    return [item["detail"] for item in losses.items]


@pytest.mark.parametrize("band", ["Red", "Green", "Blue"])
def test_a_stretch_on_any_one_band_is_reported(real_qgis, qgis_app, tmp_path, band):
    layer = geotiff(tmp_path / "wide.tif", bands=3, data_type="UInt16")
    renderer = layer.renderer()
    for name in ("Red", "Green", "Blue"):
        getattr(renderer, f"set{name}ContrastEnhancement")(None)
    assert details(layer) == []
    stretch = QgsContrastEnhancement(layer.dataProvider().dataType(1))
    stretch.setContrastEnhancementAlgorithm(
        QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum
    )
    getattr(renderer, f"set{band}ContrastEnhancement")(stretch)
    assert details(layer) == [
        "contrast stretch (GeoLens draws 0 to the type's maximum)"
    ]


def test_transparent_pixel_values_are_reported(real_qgis, qgis_app, tmp_path):
    layer = geotiff(tmp_path / "scan.tif")
    before = details(layer)
    values = QgsRasterTransparency()
    values.initializeTransparentPixelList(40)
    layer.renderer().setRasterTransparency(values)
    assert details(layer) == [*before, "transparent pixel values"]


@pytest.mark.parametrize("bands", [1, 2, 3, 4])
def test_a_transparency_band_that_is_not_the_files_own_is_reported(
    real_qgis, qgis_app, tmp_path, bands
):
    path = tmp_path / "scan.tif"
    geotiff(path, bands=bands)
    has_alpha = bands in (2, 4)
    if has_alpha:
        from osgeo import gdal

        dataset = gdal.Open(str(path), gdal.GA_Update)
        dataset.GetRasterBand(bands).SetColorInterpretation(gdal.GCI_AlphaBand)
        dataset = None
    layer = QgsRasterLayer(str(path), "scan")
    assert layer.renderer().alphaBand() == (bands if has_alpha else -1)
    assert details(layer) == []
    for other in (1, -1) if has_alpha else (1,):
        layer.renderer().setAlphaBand(other)
        assert details(layer) == ["transparency band"]


def test_a_transparency_band_on_a_palette_is_reported(real_qgis, qgis_app, tmp_path):
    layer = geotiff(tmp_path / "land.tif", palette={40: (10, 20, 30, 255)})
    assert layer.renderer().type() == "paletted" and details(layer) == []
    layer.renderer().setAlphaBand(1)
    assert details(layer) == ["transparency band"]
