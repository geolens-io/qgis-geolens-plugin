"""Raster display differences in published maps."""

import pytest

pytest.importorskip("pytest_qgis")

from qgis.core import QgsSingleBandGrayRenderer  # noqa: E402
from test_manifest_map import geotiff  # noqa: E402

from geolens_qgis.publish.style.loss import LossLog  # noqa: E402
from geolens_qgis.publish.style.raster import raster_losses  # noqa: E402


@pytest.mark.parametrize("bands", [1, 2, 3, 4])
def test_band_one_in_grey_warns_only_when_geolens_draws_rgb(
    real_qgis, qgis_app, tmp_path, bands
):
    layer = geotiff(tmp_path / "scan.tif", bands=bands)
    renderer = QgsSingleBandGrayRenderer(layer.dataProvider(), 1)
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
