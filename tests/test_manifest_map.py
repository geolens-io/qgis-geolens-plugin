"""The map a publish manifest builds: groups, basemap, rasters and skipped layers."""

import json
from pathlib import Path

import pytest

pytest.importorskip("pytest_qgis")

import jsonschema  # noqa: E402
from qgis.core import (  # noqa: E402
    QgsBookmark,
    QgsColorRampShader,
    QgsContrastEnhancement,
    QgsCoordinateReferenceSystem,
    QgsPalettedRasterRenderer,
    QgsProject,
    QgsRasterLayer,
    QgsRasterShader,
    QgsRectangle,
    QgsReferencedRectangle,
    QgsSimpleMarkerSymbolLayer,
    QgsSimpleMarkerSymbolLayerBase,
    QgsSingleBandPseudoColorRenderer,
    QgsVectorLayer,
    QgsVectorTileLayer,
)
from qgis.gui import QgsMapCanvas  # noqa: E402
from qgis.PyQt.QtGui import QColor, QPainter  # noqa: E402
from test_publish_dialog import (  # noqa: E402
    FakeServer,
    capabilities,
    codes,
    make_dialog,  # noqa: F401  # a fixture used by the tests below
    point_layer,
    run_analyze,
)

from geolens_qgis.publish.analyze import loss_messages  # noqa: E402
from geolens_qgis.publish.export import RASTER, VECTOR  # noqa: E402
from geolens_qgis.publish.manifest import (  # noqa: E402
    LayerChoice,
    Sharing,
    Skipped,
    draft,
    map_view,
    one_line,
)

SCHEMA = json.loads(
    (Path(__file__).parent / "fixtures" / "publish_manifest_v2.schema.json").read_text()
)
OSM = "type=xyz&url=https://tile.openstreetmap.org/%7Bz%7D/%7Bx%7D/%7By%7D.png&zmax=19"
DATASET_ID = "4f1c2b9e-8d7a-4e6f-9a3b-2c1d0e9f8a7b"
POSITRON = (
    "type=xyz&url=https://tiles.openfreemap.org/planet"
    "&styleUrl=https://tiles.openfreemap.org/styles/positron&zmax=14"
)


@pytest.fixture(autouse=True)
def _project(real_qgis, qgis_app):
    QgsProject.instance().clear()
    yield QgsProject.instance()
    QgsProject.instance().clear()


def vector(name):
    return QgsVectorLayer("Point?crs=epsg:4326&field=name:string", name, "memory")


def add(layer, parent=None):
    QgsProject.instance().addMapLayer(layer, False)
    (parent or QgsProject.instance().layerTreeRoot()).addLayer(layer)
    return layer


def geotiff(path, bands=1, data_type="Byte", palette=None):
    from osgeo import gdal, osr

    gdal.UseExceptions()
    dataset = gdal.GetDriverByName("GTiff").Create(
        str(path), 8, 8, bands, gdal.GetDataTypeByName(data_type)
    )
    dataset.SetGeoTransform((0, 1, 0, 8, 0, -1))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    dataset.SetProjection(srs.ExportToWkt())
    for band in range(1, bands + 1):
        dataset.GetRasterBand(band).Fill(band * 40)
    if palette:
        table = gdal.ColorTable()
        for value, colour in palette.items():
            table.SetColorEntry(value, colour)
        dataset.GetRasterBand(1).SetColorTable(table)
    dataset = None
    return QgsRasterLayer(str(path), path.stem)


def colour_ramp(layer):
    ramp = QgsColorRampShader(0, 255)
    ramp.setColorRampItemList(
        [
            QgsColorRampShader.ColorRampItem(0, QColor("#0000ff")),
            QgsColorRampShader.ColorRampItem(255, QColor("#ff0000")),
        ]
    )
    shader = QgsRasterShader()
    shader.setRasterShaderFunction(ramp)
    renderer = QgsSingleBandPseudoColorRenderer(layer.dataProvider(), 1, shader)
    layer.setRenderer(renderer)
    return layer


def build(
    layers, *, kinds=None, references=None, styling="replace_if_unedited", **kwargs
):
    """The manifest's map for `layers`, top to bottom, and the draft.

    `references` maps a layer loaded from GeoLens to its dataset id.
    """
    kinds, references = kinds or {}, references or {}
    choices = [
        LayerChoice(
            layer=layer,
            key=layer.name(),
            kind=None if layer in references else kinds.get(layer, VECTOR),
            dataset_id=references.get(layer),
        )
        for layer in layers
    ]
    result = draft(
        choices,
        map_key="map-1",
        name="Parks",
        summary="",
        sharing=Sharing(level="private", changed=True),
        styling=styling,
        client={"id": "geolens-qgis", "version": "test"},
        **kwargs,
    )
    jsonschema.validate(result.manifest, SCHEMA)
    return result.manifest["maps"][0], result


def names(map_entry):
    return [layer["display_name"] for layer in map_entry["layers"]]


def builder(layer_entry):
    return (layer_entry.get("style_config") or {}).get("builder") or {}


def losses(map_entry):
    return (map_entry.get("loss_report") or {}).get("items") or []


# Layer order


def test_layers_are_sent_top_first_as_qgis_draws_them(tmp_path):
    root = QgsProject.instance().layerTreeRoot()
    roads = add(vector("roads"))
    group = root.addGroup("Parks")
    parks = add(vector("parks"), group)
    playgrounds = add(vector("playgrounds"), group)
    dem = add(colour_ramp(geotiff(tmp_path / "dem.tif")))
    add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    # The order the layers are chosen in doesn't decide the map's order.
    entry, _ = build(
        [dem, playgrounds, roads, parks],
        kinds={dem: RASTER},
        basemaps=["openstreetmap"],
    )
    assert names(entry) == ["roads", "parks", "playgrounds", "dem"]
    assert [builder(layer).get("folder_group_name") for layer in entry["layers"]] == [
        None,
        "Parks",
        "Parks",
        None,
    ]
    assert entry["basemap_style"] == "openstreetmap"
    assert [item["path"] for item in losses(entry)] == ["dem"]


def test_a_custom_layer_order_is_followed_because_qgis_draws_it():
    root = QgsProject.instance().layerTreeRoot()
    first = add(vector("first"))
    second = add(vector("second"), root.addGroup("Middle"))
    third = add(vector("third"))
    root.setCustomLayerOrder([third, first, second])
    root.setHasCustomLayerOrder(True)
    entry, _ = build([first, second, third])
    assert names(entry) == ["third", "first", "second"]
    assert names(entry) == [layer.name() for layer in root.layerOrder()]
    root.setHasCustomLayerOrder(False)
    entry, _ = build([first, second, third])
    assert names(entry) == ["first", "second", "third"]


# Groups


def test_the_top_level_group_becomes_the_folder_and_deeper_groups_fold_into_it():
    root = QgsProject.instance().layerTreeRoot()
    parks = root.addGroup("Parks")
    trails = parks.addGroup("Trails")
    loose = add(vector("loose"))
    playgrounds = add(vector("playgrounds"), parks)
    paths = add(vector("paths"), trails)
    rivers = add(vector("rivers"), root.addGroup("Water"))
    entry, result = build([loose, playgrounds, paths, rivers])
    by_name = {layer["display_name"]: layer for layer in entry["layers"]}
    assert builder(by_name["loose"]) == {}
    folder = builder(by_name["playgrounds"])
    assert folder["folder_group_name"] == "Parks"
    assert builder(by_name["paths"]) == folder
    assert builder(by_name["rivers"])["folder_group_name"] == "Water"
    assert builder(by_name["rivers"])["folder_group_id"] != folder["folder_group_id"]
    index = entry["layers"].index(by_name["paths"])
    folded = 'group "Trails" is folded into folder "Parks"'
    assert [item for item in losses(entry) if item["kind"] == "nested groups"] == [
        {"path": "paths", "kind": "nested groups", "detail": folded}
    ]
    assert result.losses["paths"] == [
        {"path": f"layers[{index}].group", "kind": "nested_group", "detail": folded}
    ]
    assert entry["loss_report"]["summary"]["nested groups"] == 1


def test_a_grouped_raster_is_placed_in_its_folder(tmp_path):
    terrain = QgsProject.instance().layerTreeRoot().addGroup("Terrain")
    dem = add(geotiff(tmp_path / "dem.tif"), terrain)
    entry, _ = build([dem], kinds={dem: RASTER})
    assert builder(entry["layers"][0])["folder_group_name"] == "Terrain"
    assert set(entry["layers"][0]["style_config"]) == {"builder"}


def test_a_folder_keeps_its_id_when_groups_move_or_are_added():
    root = QgsProject.instance().layerTreeRoot()
    parks = add(vector("parks"), root.addGroup("Parks"))
    rivers = add(vector("rivers"), root.addGroup("Water"))
    entry, _ = build([parks, rivers])
    before = {layer["display_name"]: builder(layer) for layer in entry["layers"]}
    root.insertGroup(0, "Roads")
    water = root.findGroup("Water")
    root.insertChildNode(0, water.clone())
    root.removeChildNode(water)
    entry, _ = build([parks, rivers])
    after = {layer["display_name"]: builder(layer) for layer in entry["layers"]}
    assert after == before


def test_groups_with_the_same_name_are_different_folders():
    root = QgsProject.instance().layerTreeRoot()
    first = add(vector("first"), root.addGroup("Parks"))
    second = add(vector("second"), root.addGroup("Parks"))
    entry, _ = build([first, second])
    ids = [builder(layer)["folder_group_id"] for layer in entry["layers"]]
    assert len(set(ids)) == 2


def test_same_named_folders_keep_their_ids_when_groups_and_layers_move(tmp_path):
    project = QgsProject.instance()
    root = project.layerTreeRoot()
    north = root.addGroup("Parks")
    south = root.addGroup("Parks")
    add(vector("paths"), north.addGroup("Trails"))
    add(vector("lakes"), north)
    add(vector("trees"), south)
    path = str(tmp_path / "parks.qgz")
    assert project.write(path)

    def folder_ids():
        entry, _ = build(list(project.mapLayers().values()))
        return {
            layer["display_name"]: builder(layer)["folder_group_id"]
            for layer in entry["layers"]
        }

    before = folder_ids()
    assert project.read(path)
    root = project.layerTreeRoot()
    north, south = root.children()
    lakes = north.children()[1]
    north.insertChildNode(0, lakes.clone())
    north.removeChildNode(lakes)
    root.insertChildNode(0, south.clone())
    root.removeChildNode(south)
    assert folder_ids() == before


def test_an_empty_same_named_group_does_not_change_a_folder_id():
    root = QgsProject.instance().layerTreeRoot()
    parks = add(vector("parks"), root.addGroup("Parks"))
    before, _ = build([parks])
    root.insertGroup(0, "Parks")
    after, _ = build([parks])
    assert builder(after["layers"][0]) == builder(before["layers"][0])


def test_names_with_line_breaks_are_one_line_in_the_loss_report():
    root = QgsProject.instance().layerTreeRoot()
    inner = root.addGroup("Parks\nand\trec").addGroup("Trails\r\nnorth")
    paths = add(vector("paths"), inner)
    entry, _ = build(
        [paths], skipped=[Skipped("mesh-id", "Sea\nbed", "unsupported_layer", "a\nb")]
    )
    assert losses(entry) == [
        {
            "path": "paths",
            "kind": "nested groups",
            "detail": 'group "Trails north" is folded into folder "Parks and rec"',
        },
        {"path": "Sea bed", "kind": "not published", "detail": "a b"},
    ]


def test_one_line_drops_control_characters_but_keeps_other_text():
    assert one_line("Parks\x01\x7f\tand\u00a0rec\u200d Zürich") == (
        "Parks and rec\u200d Zürich"
    )


# Basemap


def test_a_basemap_the_server_offers_is_sent_by_its_id():
    parks = add(vector("parks"))
    osm = add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    entry, result = build([parks], basemaps=["openfreemap-positron", "openstreetmap"])
    assert entry["basemap_style"] == "openstreetmap"
    assert losses(entry) == []
    assert result.basemap_layer.id() == osm.id()


def test_a_vector_tile_basemap_matches_by_its_style():
    parks = add(vector("parks"))
    add(QgsVectorTileLayer(POSITRON, "Positron"))
    entry, _ = build([parks], basemaps=["openfreemap-positron", "openstreetmap"])
    assert entry["basemap_style"] == "openfreemap-positron"


def test_custom_tiles_in_a_known_style_are_not_that_basemap():
    parks = add(vector("parks"))
    tiles = "&url=https://tiles.example.org/%7Bz%7D/%7Bx%7D/%7By%7D.pbf"
    add(QgsVectorTileLayer(POSITRON + tiles, "Our tiles"))
    entry, _ = build([parks], basemaps=["openfreemap-positron"])
    assert "basemap_style" not in entry
    assert [item["kind"] for item in losses(entry)] == ["basemap"]


def test_an_existing_map_gets_the_basemap_only_once_it_changes_in_qgis():
    parks = add(vector("parks"))
    add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    offered = ["openfreemap-positron", "openstreetmap"]
    # GeoLens would count a basemap sent again as an edit, and keep the
    # map's styling; a map published before the basemap was recorded is
    # left as it is.
    for before, sent in (
        ("openstreetmap", False),
        (None, False),
        ("", True),
        ("openfreemap-positron", True),
    ):
        entry, result = build(
            [parks], basemaps=offered, new_map=False, basemap_before=before
        )
        assert ("basemap_style" in entry) is sent, before
        assert result.basemap_id == "openstreetmap"
    entry, _ = build([parks], basemaps=offered, new_map=True, basemap_before=None)
    assert entry["basemap_style"] == "openstreetmap"


def test_the_replace_policy_sends_the_basemap_to_an_existing_map():
    parks = add(vector("parks"))
    add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    entry, _ = build(
        [parks],
        basemaps=["openstreetmap"],
        new_map=False,
        basemap_before="openstreetmap",
        styling="replace",
    )
    assert entry["basemap_style"] == "openstreetmap"


def test_a_project_without_a_basemap_records_none():
    parks = add(vector("parks"))
    _, result = build([parks], basemaps=["openstreetmap"])
    assert result.basemap_id == ""
    _, result = build([parks])
    assert result.basemap_id is None


def test_the_lowest_visible_tile_layer_is_the_basemap():
    parks = add(vector("parks"))
    osm = add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    hidden = add(QgsVectorTileLayer(POSITRON, "Positron"))
    root = QgsProject.instance().layerTreeRoot()
    root.findLayer(hidden.id()).setItemVisibilityChecked(False)
    entry, result = build([parks], basemaps=["openfreemap-positron", "openstreetmap"])
    assert result.basemap_layer.id() == osm.id()
    assert entry["basemap_style"] == "openstreetmap"
    assert losses(entry) == []


@pytest.mark.parametrize("new_map", [True, False])
@pytest.mark.parametrize(
    "change, detail",
    [
        (lambda b: b.brightnessFilter().setBrightness(40), "brightness, contrast or"),
        (lambda b: b.brightnessFilter().setContrast(40), "brightness, contrast or"),
        (lambda b: b.brightnessFilter().setGamma(2), "brightness, contrast or"),
        (lambda b: b.hueSaturationFilter().setSaturation(-100), "saturation or"),
    ],
)
def test_display_settings_of_a_matched_basemap_are_reported(change, detail, new_map):
    parks = add(vector("parks"))
    osm = add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    change(osm)
    entry, result = build(
        [parks],
        basemaps=["openstreetmap"],
        new_map=new_map,
        basemap_before="openstreetmap",
    )
    assert result.basemap_id == "openstreetmap"
    assert entry.get("basemap_style") == ("openstreetmap" if new_map else None)
    (item,) = losses(entry)
    assert item["kind"] == "basemap" and detail in item["detail"]
    (row,) = loss_messages(result.basemap_losses, osm.name(), osm.id())
    assert row.message.startswith("The basemap is published without its display")
    assert row.fix == "Reset these settings in QGIS, or accept"


@pytest.mark.parametrize(
    "url",
    [
        "https://tile.openstreetmap.fr/osmfr/{z}/{x}/{y}.png",
        "https://openstreetmap.example.com/{z}/{x}/{y}.png",
        "https://tile.openstreetmap.org.example.com/{z}/{x}/{y}.png",
        "https://example.com/tile.openstreetmap.org/{z}/{x}/{y}.png",
    ],
)
def test_a_lookalike_openstreetmap_host_is_not_the_server_basemap(url):
    parks = add(vector("parks"))
    source = "type=xyz&url=" + url.replace("{", "%7B").replace("}", "%7D")
    add(QgsRasterLayer(source, "Lookalike", "wms"))
    entry, _ = build([parks], basemaps=["openstreetmap"])
    assert "basemap_style" not in entry
    assert [item["kind"] for item in losses(entry)] == ["basemap"]


@pytest.mark.parametrize("new_map", [True, False])
def test_a_basemap_the_server_lacks_is_reported_not_swapped(new_map):
    parks = add(vector("parks"))
    add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    entry, result = build([parks], basemaps=["openfreemap-positron"], new_map=new_map)
    assert "basemap_style" not in entry
    item = {
        "path": "basemap_style",
        "kind": "basemap",
        "detail": "This server does not offer the project's basemap. "
        + (
            "The new map uses the server default."
            if new_map
            else "The existing map keeps its basemap."
        ),
    }
    assert losses(entry) == [{**item, "path": "OpenStreetMap"}]
    assert result.basemap_losses == [item]


@pytest.mark.parametrize("new_map", [True, False])
def test_a_hidden_basemap_is_reported(new_map):
    parks = add(vector("parks"))
    osm = add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    QgsProject.instance().layerTreeRoot().findLayer(osm.id()).setItemVisibilityChecked(
        False
    )
    entry, _ = build([parks], basemaps=["openstreetmap"], new_map=new_map)
    assert "basemap_style" not in entry
    assert [item["kind"] for item in losses(entry)] == ["basemap"]
    assert ("server default" if new_map else "keeps its basemap") in losses(entry)[0][
        "detail"
    ]
    assert "hidden" in losses(entry)[0]["detail"]


def test_a_tile_layer_above_the_data_is_not_the_basemap():
    add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    parks = add(vector("parks"))
    entry, result = build([parks], basemaps=["openstreetmap"])
    assert "basemap_style" not in entry
    assert result.basemap_layer is None
    assert losses(entry) == []


def test_a_tile_layer_loaded_from_geolens_is_a_map_layer_not_the_basemap():
    parks = add(vector("parks"))
    tiles = add(QgsRasterLayer(OSM, "elevation", "wms"))
    entry, result = build(
        [parks, tiles], references={tiles: DATASET_ID}, basemaps=["openstreetmap"]
    )
    assert "basemap_style" not in entry
    assert result.basemap_layer is None
    assert entry["layers"][1]["dataset_id"] == DATASET_ID


# Skipped layers and raster styling


def test_layers_left_out_are_listed_in_the_loss_report_but_not_the_basemap():
    parks = add(vector("parks"))
    osm = add(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    skipped = [
        Skipped("mesh-id", "Seabed", "unsupported_layer", "a mesh layer"),
        Skipped(osm.id(), osm.name(), "external_layer", "tiles"),
    ]
    entry, _ = build([parks], basemaps=["openstreetmap"], skipped=skipped)
    assert losses(entry) == [
        {"path": "Seabed", "kind": "not published", "detail": "a mesh layer"}
    ]


def test_a_raster_in_default_colours_loses_nothing(tmp_path):
    rgb = add(geotiff(tmp_path / "photo.tif", bands=3))
    entry, result = build([rgb], kinds={rgb: RASTER})
    assert losses(entry) == []
    assert result.losses == {}


def test_a_raster_drawn_with_its_own_colour_table_loses_nothing(tmp_path):
    palette = {0: (0, 0, 0, 255), 40: (255, 0, 0, 255), 80: (0, 255, 0, 128)}
    land = add(geotiff(tmp_path / "land.tif", palette=palette))
    assert land.renderer().type() == "paletted"
    entry, _ = build([land], kinds={land: RASTER})
    assert losses(entry) == []
    classes = land.renderer().classes()
    classes[1] = QgsPalettedRasterRenderer.Class(
        classes[1].value, QColor("#0000ff"), classes[1].label
    )
    land.setRenderer(QgsPalettedRasterRenderer(land.dataProvider(), 1, classes))
    entry, _ = build([land], kinds={land: RASTER})
    assert [item["detail"] for item in losses(entry)] == ["palette"]


def test_two_bands_and_a_stretch_geolens_skips_are_reported(tmp_path):
    two = add(geotiff(tmp_path / "two.tif", bands=2))
    wide = add(geotiff(tmp_path / "wide.tif", bands=3, data_type="UInt16"))
    entry, _ = build([two, wide], kinds={two: RASTER, wide: RASTER})
    assert [item["detail"] for item in losses(entry)] == [
        "band combination 1,2,none",
        "contrast stretch (GeoLens draws 0 to the type's maximum)",
    ]


def test_wide_integer_bands_without_a_stretch_report_none(tmp_path):
    wide = add(geotiff(tmp_path / "wide.tif", bands=3, data_type="UInt16"))
    wide.setContrastEnhancement(
        QgsContrastEnhancement.ContrastEnhancementAlgorithm.NoEnhancement
    )
    entry, _ = build([wide], kinds={wide: RASTER})
    assert losses(entry) == []


def test_raster_styling_geolens_does_not_keep_is_reported(tmp_path):
    dem = add(colour_ramp(geotiff(tmp_path / "dem.tif")))
    dem.brightnessFilter().setContrast(20)
    rgb = add(geotiff(tmp_path / "photo.tif", bands=3))
    rgb.renderer().setRedBand(3)
    rgb.renderer().setBlueBand(1)
    entry, result = build([dem, rgb], kinds={dem: RASTER, rgb: RASTER})
    assert losses(entry) == [
        {
            "path": "dem",
            "kind": "raster display",
            "detail": "colour ramp, brightness, contrast or gamma",
        },
        {
            "path": "photo",
            "kind": "raster display",
            "detail": "band combination 3,2,1",
        },
    ]
    assert set(result.losses) == {"dem", "photo"}


# The dialog


def test_analyze_sends_the_matched_basemap_and_lists_no_skip_for_it(make_dialog):
    # A new layer goes on top, so the basemap is added first.
    osm = QgsRasterLayer(OSM, "OpenStreetMap", "wms")
    QgsProject.instance().addMapLayer(osm)
    point_layer("parks")
    server = FakeServer(capabilities(basemaps=[{"id": "openstreetmap", "name": "OSM"}]))
    dialog, server = make_dialog(server)
    run_analyze(dialog)
    assert server.manifests[-1]["maps"][0]["basemap_style"] == "openstreetmap"
    assert "A030" not in codes(dialog)


def test_analyze_warns_once_about_a_basemap_the_server_lacks(make_dialog):
    # A new layer goes on top, so the basemap is added first.
    osm = QgsRasterLayer(OSM, "OpenStreetMap", "wms")
    QgsProject.instance().addMapLayer(osm)
    point_layer("parks")
    dialog, server = make_dialog()
    run_analyze(dialog)
    rows = [m for m in dialog.messages if m.layer_id == osm.id()]
    assert [(m.code, m.fix) for m in rows] == [
        ("A060", "Use a basemap this server offers, or accept")
    ]
    assert "basemap_style" not in server.manifests[-1]["maps"][0]


def test_analyze_sends_the_map_top_first(make_dialog):
    # A new layer goes on top.
    point_layer("parks")
    point_layer("rivers")
    dialog, server = make_dialog()
    run_analyze(dialog)
    assert names(server.manifests[-1]["maps"][0]) == ["rivers", "parks"]


def test_analyze_says_a_filtered_layer_publishes_only_its_matching_features(
    make_dialog,
):
    parks = point_layer("parks")
    parks.setSubsetString("\"name\" = 'parks'")
    point_layer("rivers")
    dialog, _ = make_dialog()
    run_analyze(dialog)
    rows = [m for m in dialog.messages if m.code == "A035"]
    assert [(m.severity, m.layer, m.message) for m in rows] == [
        (
            "info",
            "parks",
            "Only the features matching this layer's filter are published.",
        )
    ]


def test_a_grey_raster_on_another_band_inverted_and_ranged_is_reported(tmp_path):
    from qgis.core import QgsContrastEnhancement, QgsSingleBandGrayRenderer

    grey = add(geotiff(tmp_path / "scan.tif", bands=2))
    renderer = QgsSingleBandGrayRenderer(grey.dataProvider(), 2)
    renderer.setGradient(QgsSingleBandGrayRenderer.Gradient.WhiteToBlack)
    enhancement = QgsContrastEnhancement(grey.dataProvider().dataType(2))
    renderer.setContrastEnhancement(enhancement)
    origin = renderer.minMaxOrigin()
    origin.setLimits(origin.limits().__class__.NotSet)
    renderer.setMinMaxOrigin(origin)
    grey.setRenderer(renderer)
    entry, _ = build([grey], kinds={grey: RASTER})
    assert losses(entry) == [
        {
            "path": "scan",
            "kind": "raster display",
            "detail": "band 2, white to black, value range",
        }
    ]


def test_map_notes_name_the_layer_and_say_each_problem_once():
    parks = add(vector("parks"))
    symbol = parks.renderer().symbol()
    square = QgsSimpleMarkerSymbolLayer(QgsSimpleMarkerSymbolLayerBase.Shape.Square)
    symbol.changeSymbolLayer(0, square)
    parks.setBlendMode(QPainter.CompositionMode.CompositionMode_Multiply)
    entry, result = build([parks])
    (note,) = losses(entry)
    assert (note["path"], note["kind"]) == ("parks", "symbols")
    assert "Square" in note["detail"] and "blend mode" in note["detail"]
    assert entry["loss_report"]["summary"] == {"symbols": 1}
    (items,) = result.losses.values()
    assert len(items) == 2
    (row,) = loss_messages(items, parks.name(), parks.id())
    assert "Square" in row.message and "blend mode" in row.message


def test_a_turned_bookmark_opens_turned():
    bookmark = QgsBookmark()
    bookmark.setName("Turned")
    bookmark.setExtent(
        QgsReferencedRectangle(
            QgsRectangle(1, 2, 3, 4), QgsCoordinateReferenceSystem("EPSG:4326")
        )
    )
    manager = QgsProject.instance().bookmarkManager()
    manager.addBookmark(bookmark)
    bookmark.setRotation(30)
    manager.addBookmark(bookmark)
    entry, _ = build([add(vector("parks"))])
    level, turned = entry["bookmarks"]
    assert "bearing" not in level
    assert turned["bearing"] == -30


def test_a_canvas_off_the_edge_of_the_world_sends_no_view():
    canvas = QgsMapCanvas()
    canvas.resize(400, 400)
    crs = QgsCoordinateReferenceSystem("EPSG:4326")
    canvas.setDestinationCrs(crs)
    canvas.setExtent(QgsRectangle(200, 10, 210, 20))
    assert map_view(canvas, QgsProject.instance()) is None
    canvas.setExtent(QgsRectangle(100, 10, 110, 20))
    assert map_view(canvas, QgsProject.instance())["center"][0] == 105
