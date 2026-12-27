"""What a publish sends of the layers left out, filtered or changed since Analyze."""

import json
import threading
import time
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

import pytest

pytest.importorskip("pytest_qgis")

from qgis.core import (  # noqa: E402
    QgsApplication,
    QgsEditorWidgetSetup,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsTask,
    QgsVectorLayer,
    QgsVectorLayerJoinInfo,
    QgsVectorTileLayer,
)
from qgis.PyQt.QtCore import QMetaType, Qt  # noqa: E402
from qgis.PyQt.QtTest import QTest  # noqa: E402
from dock_tasks import settle as settle_dock  # noqa: E402
from test_dock_ui import (  # noqa: E402
    _row,
    make_dock,  # noqa: F401  # a fixture used by the tests below
)
from test_manifest_map import OSM, geotiff  # noqa: E402
from test_publish_dialog import (  # noqa: E402
    MAP_ID,
    SERVER,
    STAGING,
    GROUP,
    FakeServer,
    capabilities,
    codes,
    make_dialog,  # noqa: F401  # a fixture used by the tests below
    point_layer,
    published,
    run_analyze,
    selected_parks,
    settle,
    tab_titles,
)
from test_publish_task import (  # noqa: E402
    EDITED,
    PublishServer,
    applies,
    publish,
    wait_for,
)

from geolens_qgis.connections import (  # noqa: E402
    SavedConnection,
    save_connection,
)
from geolens_qgis.dialogs import publish_dialog as publish_module  # noqa: E402
from geolens_qgis.publish import analyze, identity  # noqa: E402
from geolens_qgis.publish import run as publish_run  # noqa: E402

UNSHARED = "confidential"


class RecordingServer(PublishServer):
    """A PublishServer that keeps every URL and body it is sent."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sent = []

    def __call__(self, request, timeout=0):
        body = request.data
        if hasattr(body, "read"):
            body = body.read()
            request.data = BytesIO(body)
        self.sent.append(request.full_url.encode() + b"\n" + (body or b""))
        return super().__call__(request, timeout)

    def received(self, text):
        return any(text.lower().encode() in part.lower() for part in self.sent)


def table_layer(name):
    layer = QgsVectorLayer("None?field=name:string", name, "memory")
    feature = QgsFeature(layer.fields())
    feature.setAttributes([name])
    layer.dataProvider().addFeatures([feature])
    QgsProject.instance().addMapLayer(layer)
    return layer


def left_out(kind, tmp_path):
    project = QgsProject.instance()
    if kind == "table":
        return table_layer(UNSHARED)
    if kind in ("raster", "skipped raster"):
        path = tmp_path / f"{UNSHARED}.tif"
        layer = geotiff(path)
        if kind == "skipped raster":
            path.with_name(path.name + ".aux.xml").write_text(
                "<PAMDataset><SRS>EPSG:3857</SRS></PAMDataset>"
            )
        project.addMapLayer(layer)
        return layer
    if kind == "tiles":
        layer = QgsRasterLayer(OSM, UNSHARED, "wms")
        project.addMapLayer(layer)
        return layer
    layer = point_layer(UNSHARED)
    if kind == "grouped":
        root = project.layerTreeRoot()
        node = root.findLayer(layer.id())
        root.addGroup(f"{UNSHARED} group").addChildNode(node.clone())
        root.removeChildNode(node)
    elif kind == "reference":
        layer.setCustomProperty("geolens/dataset_id", f"{UNSHARED}-id")
        layer.setCustomProperty("geolens/server", SERVER)
    elif kind == "published":
        published(layer, "earlier-key")
    return layer


@pytest.mark.parametrize("level", ["private", "public"])
@pytest.mark.parametrize(
    "kind",
    [
        "vector",
        "table",
        "raster",
        "skipped raster",
        "tiles",
        "grouped",
        "reference",
        "published",
    ],
)
def test_nothing_about_an_unticked_layer_is_sent(
    make_dialog, tmp_path, monkeypatch, kind, level
):
    unshared = left_out(kind, tmp_path)
    point_layer("parks")
    server = RecordingServer(capabilities(scope="full"))
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    planned = []
    plan_export = publish_module.plan_export

    def plan(layers, *args):
        planned.extend(layer.id() for layer in layers)
        return plan_export(layers, *args)

    monkeypatch.setattr(publish_module, "plan_export", plan)
    dialog.in_map[unshared.id()].setChecked(False)
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData(level))
    run_analyze(dialog)
    assert planned and unshared.id() not in planned
    assert not any(m.layer_id == unshared.id() for m in dialog.messages)
    publish(dialog)
    first, _second = [m for m in server.manifests if not m["dry_run"]]
    assert first["maps"][0]["visibility"] == level
    assert [d["title"] for d in first["datasets"]] == ["parks"]
    # The ticked layer's name and values are readable in what was sent.
    assert server.received("parks")
    assert not server.received(UNSHARED)


def test_a_layer_unticked_during_the_export_is_not_sent(make_dialog, monkeypatch):
    unshared = point_layer(UNSHARED)
    point_layer("parks")
    server = RecordingServer()
    dialog, _ = make_dialog(server)
    export_task = publish_module.ExportTask

    def untick_after_snapshot(*args):
        task = export_task(*args)
        dialog.in_map[unshared.id()].setChecked(False)
        return task

    monkeypatch.setattr(publish_module, "ExportTask", untick_after_snapshot)
    run_analyze(dialog)
    assert server.uploads == ["job-1"]
    assert not server.received(UNSHARED)


def test_an_unticked_published_layer_does_not_ask_about_replacing(make_dialog):
    point_layer("parks")
    published(point_layer("lakes"), "lakes-key")
    dialog, server = make_dialog()
    (lakes,) = QgsProject.instance().mapLayersByName("lakes")
    dialog.in_map[lakes.id()].setChecked(False)
    dialog.sharing_combo.setCurrentIndex(0)
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CONTINUE
    run_analyze(dialog)
    publish(dialog)
    assert not asked and dialog.jobs.runs


def test_a_skipped_layer_unticked_during_the_export_is_not_named(
    make_dialog, monkeypatch, tmp_path
):
    skipped = left_out("skipped raster", tmp_path)
    point_layer("parks")
    server = RecordingServer()
    dialog, _ = make_dialog(server)
    export_task = publish_module.ExportTask

    def untick_after_plan(*args):
        task = export_task(*args)
        dialog.in_map[skipped.id()].setChecked(False)
        return task

    monkeypatch.setattr(publish_module, "ExportTask", untick_after_plan)
    run_analyze(dialog)
    assert server.manifests and not server.received(UNSHARED)


def join(layer, table, names=None, target="name"):
    info = QgsVectorLayerJoinInfo()
    info.setJoinLayer(table)
    info.setJoinFieldName("name")
    info.setTargetFieldName(target)
    info.setUsingMemoryCache(True)
    if names is not None:
        info.setJoinFieldNamesSubset(names)
    assert layer.addJoin(info)


def owners_table(name="owners", extra="owner", listed=True):
    table = QgsVectorLayer(
        f"None?field=name:string&field={extra}:string", name, "memory"
    )
    feature = QgsFeature(table.fields())
    feature.setAttributes(["parks", UNSHARED])
    table.dataProvider().addFeatures([feature])
    QgsProject.instance().addMapLayer(table, listed)
    return table


def join_rows(dialog):
    return [m for m in dialog.messages if "joined from" in m.message]


@pytest.mark.parametrize("where", ["unticked", "hidden", "not listed", "layer mode"])
def test_analyze_warns_about_fields_joined_from_an_unpublished_table(
    make_dialog, where
):
    parks = point_layer("parks")
    table = owners_table(listed=where != "not listed")
    join(parks, table)
    if where == "hidden":
        hide(table)
    server = RecordingServer()
    layers = [parks] if where == "layer mode" else None
    mode = "layer" if where == "layer mode" else "map"
    dialog, _ = make_dialog(server, mode=mode, layers=layers)
    if where == "unticked":
        dialog.in_map[table.id()].setChecked(False)
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    (row,) = join_rows(dialog)
    assert row.severity == "warning" and row.layer == "parks"
    assert '"owners"' in row.message
    assert "values will be published with this layer" in row.message
    assert "Removing the join" in row.message
    # The joined values do go with the layer, so the warning is true.
    assert server.received(UNSHARED)
    assert len(server.manifests[-1]["datasets"]) == 1
    assert dialog.publish_allowed()


def test_a_joined_table_unticked_during_the_export_is_named(make_dialog, monkeypatch):
    parks, table = point_layer("parks"), owners_table()
    join(parks, table)
    dialog, _ = make_dialog()
    export_task = publish_module.ExportTask

    def untick(*args):
        task = export_task(*args)
        dialog.in_map[table.id()].setChecked(False)
        return task

    monkeypatch.setattr(publish_module, "ExportTask", untick)
    run_analyze(dialog)
    assert [m.layer for m in join_rows(dialog)] == ["parks"]


@pytest.mark.parametrize("case", ["published too", "no fields", "layer unticked"])
def test_a_join_that_gives_nothing_away_has_no_warning(make_dialog, case):
    parks, table = point_layer("parks"), owners_table()
    point_layer("lakes")
    join(parks, table, [] if case == "no fields" else None)
    server = RecordingServer()
    dialog, _ = make_dialog(server)
    if case != "published too":
        dialog.in_map[table.id()].setChecked(False)
    if case == "layer unticked":
        dialog.in_map[parks.id()].setChecked(False)
    run_analyze(dialog)
    assert not join_rows(dialog)
    assert server.received(UNSHARED) == (case == "published too")


def test_a_join_of_a_joined_table_is_named_too(make_dialog):
    parks, owners = point_layer("parks"), owners_table()
    phones = owners_table("phones", "phone")
    join(owners, phones)
    join(parks, owners)
    dialog, _ = make_dialog()
    for table in (owners, phones):
        dialog.in_map[table.id()].setChecked(False)
    run_analyze(dialog)
    named = {
        t for t in ("owners", "phones") for m in join_rows(dialog) if t in m.message
    }
    assert named == {"owners", "phones"} and len(join_rows(dialog)) == 2


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize(
    "change",
    [
        "join",
        "unjoin",
        "other join field",
        "nested join",
        "virtual field",
        "expression",
        "metadata",
    ],
)
def test_a_field_change_after_analyze_needs_a_new_analyze(make_dialog, change, mode):
    parks, owners = point_layer("parks"), owners_table()
    phones = owners_table("phones", "phone")
    field = QgsField("double", parks.fields().at(0).type())
    if change != "join":
        join(parks, owners)
    if change in ("expression", "other join field"):
        parks.addExpressionField("1", field)
    server = RecordingServer()
    dialog, _ = make_dialog(
        server, mode=mode, layers=[parks] if mode == "layer" else None
    )
    if mode == "map":
        for table in (owners, phones):
            dialog.in_map[table.id()].setChecked(False)
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    assert dialog.publish_allowed()
    if change == "join":
        join(parks, owners)
    elif change == "unjoin":
        assert parks.removeJoin(owners.id())
    elif change == "other join field":
        # The fields keep their names, but hold other values.
        assert parks.removeJoin(owners.id())
        join(parks, owners, target="double")
    elif change == "nested join":
        join(owners, phones)
    elif change == "virtual field":
        parks.addExpressionField("name", field)
    elif change == "metadata":
        metadata = parks.metadata()
        metadata.setAbstract("Changed")
        parks.setMetadata(metadata)
    else:
        parks.updateExpressionField(parks.fields().indexOf("double"), "2")
    server.sent.clear()
    dialog.publish()
    settle(dialog)
    assert not server.sent and not dialog.jobs.runs
    assert "Run Analyze again." in dialog.messages[0].message


def test_an_edit_in_a_joined_table_needs_a_new_analyze(make_dialog):
    parks, owners, other = point_layer("parks"), owners_table(), owners_table("other")
    join(parks, owners)
    dialog, _ = make_dialog()
    for table in (owners, other):
        dialog.in_map[table.id()].setChecked(False)
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    assert other.startEditing()
    change_value(other)
    assert dialog.publish_allowed()
    assert owners.startEditing()
    change_value(owners)
    assert not dialog.publish_allowed()
    for table in (owners, other):
        table.rollBack()


@pytest.mark.parametrize("publishing", [False, True])
def test_the_step_after_the_export_starts_outside_its_finish_handlers(
    make_dialog, monkeypatch, publishing
):
    parks = point_layer("parks")
    dialog, _ = make_dialog(mode="layer", layers=[parks])
    dialog.sharing_combo.setCurrentIndex(0)
    if publishing:
        run_analyze(dialog)
    handled, started = [], []
    track = dialog._track

    def track_last(task, publishing=False):
        track(task, publishing=publishing)
        if isinstance(task, publish_module.ExportTask):
            # Connected after the dialog's own handler, so it runs last.
            task.taskCompleted.connect(lambda: handled.append(True))

    def next_step(original):
        def build(*args, **kwargs):
            started.append(bool(handled))
            return original(*args, **kwargs)

        return build

    monkeypatch.setattr(dialog, "_track", track_last)
    owner, name = (
        (publish_module.publish_run, "PublishTask")
        if publishing
        else (publish_module, "DryRunTask")
    )
    monkeypatch.setattr(owner, name, next_step(getattr(owner, name)))
    if publishing:
        dialog.publish()
    else:
        dialog.analyze()
    settle(dialog)
    assert started == [True]


@pytest.mark.parametrize("action", ["cancel", "close", "switch"])
def test_stopping_between_the_export_and_the_check_removes_the_export(
    make_dialog, monkeypatch, action
):
    point_layer("parks")
    dialog, server = make_dialog()
    folders = []
    after_task = dialog._after_task

    def stop(resume, publishing):
        after_task(resume, publishing)
        folder = dialog._export_folder
        if folder is not None:
            assert folder.exists()
            folders.append(folder)
            if action == "cancel":
                dialog.cancel_button.click()
            elif action == "switch":
                dialog._connection_chosen()
            else:
                dialog.done(0)

    monkeypatch.setattr(dialog, "_after_task", stop)
    run_analyze(dialog)
    QTest.qWait(100)
    assert len(folders) == 1 and not folders[0].exists()
    assert not server.uploads and not server.manifests
    if action == "cancel":
        assert dialog.status.text() == "Analyze was cancelled."


def test_a_map_with_every_layer_unticked_sends_nothing(make_dialog):
    layer = point_layer("parks")
    dialog, server = make_dialog()
    dialog.in_map[layer.id()].setChecked(False)
    run_analyze(dialog)
    assert "A036" in codes(dialog)
    assert not server.uploads and not server.manifests


def test_share_as_web_layer_sends_every_listed_layer(make_dialog):
    parks, lakes = point_layer("parks"), table_layer("lakes")
    server = RecordingServer()
    dialog, _ = make_dialog(server, mode="layer", layers=[parks, lakes])
    run_analyze(dialog)
    assert [d["title"] for d in server.manifests[-1]["datasets"]] == ["parks", "lakes"]
    assert len(server.uploads) == 2


def test_an_unticked_published_layer_leaves_the_map_and_keeps_its_dataset(make_dialog):
    project = QgsProject.instance()
    parks, lakes = point_layer("parks"), point_layer("lakes")
    published(parks, "parks-key")
    published(lakes, "lakes-key")
    identity.record_map(project, SERVER, {"manifest_key": "map-key", "map_id": MAP_ID})
    server = RecordingServer(
        prior={"id": MAP_ID, "visibility": "internal", "groups": []},
        dataset_action="update",
    )
    server.details["id-parks-key"] = {"visibility": "internal", "groups": []}
    server.map_messages = [
        {
            "code": "A059",
            "severity": "info",
            "message": 'Layer "Old title" is no longer in the map.',
            "fix": "Open the dataset in GeoLens to delete it.",
            "layer": "lakes-key",
        }
    ]
    dialog, _ = make_dialog(server)
    dialog.in_map[lakes.id()].setChecked(False)
    # Opening the dialog reads the sharing of every dataset it lists.
    server.sent.clear()
    before = identity.layer_entry(lakes, SERVER)
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CONTINUE
    run_analyze(dialog)
    (row,) = [m for m in dialog.messages if m.code == "A059"]
    assert row.layer == "lakes" and row.severity == "info"
    assert "leaves the map" in row.message
    assert "sharing in GeoLens stay as they are" in row.message
    publish(dialog)
    assert asked[0].datasets == ["parks"]
    for manifest in server.manifests:
        assert [d["key"] for d in manifest.get("datasets", ())] in (["parks-key"], [])
        assert [x["key"] for x in manifest["maps"][0]["layers"]] == ["parks-key"]
    assert not server.received("id-lakes-key") and not server.received("lakes")
    assert identity.layer_entry(lakes, SERVER) == before


def test_an_unticked_layer_removed_during_analyze_is_still_named(make_dialog):
    project = QgsProject.instance()
    parks, lakes = point_layer("parks"), point_layer("lakes")
    lakes_id = lakes.id()
    published(parks, "parks-key")
    published(lakes, "lakes-key")
    identity.record_map(project, SERVER, {"manifest_key": "map-key", "map_id": MAP_ID})
    server = PublishServer(
        prior={"id": MAP_ID, "visibility": "internal", "groups": []},
        dataset_action="update",
    )
    server.map_messages = [
        {"code": "A059", "severity": "info", "message": "", "layer": "lakes-key"}
    ]
    dialog, _ = make_dialog(server)
    dialog.in_map[lakes_id].setChecked(False)
    dialog.sharing_combo.setCurrentIndex(1)
    reached, resume = threading.Event(), threading.Event()

    def hold():
        reached.set()
        resume.wait(20)

    server.on_upload = hold
    dialog.analyze()
    try:
        wait_for(reached.is_set)
        project.removeMapLayer(lakes_id)
    finally:
        resume.set()
    settle(dialog)
    (row,) = [m for m in dialog.messages if m.code == "A059"]
    assert (row.layer, row.layer_id) == ("lakes", lakes_id)
    assert "leaves the map" in row.message


def test_a_copy_never_takes_the_dataset_of_an_unticked_layer(make_dialog):
    layers = [point_layer("parks"), point_layer("parks copy")]
    for layer in layers:
        published(layer, "parks-key")
    dialog, server = make_dialog()
    # The first listed of two layers with one key is the one that holds it.
    dialog.in_map[dialog.layers[0].id()].setChecked(False)
    run_analyze(dialog)
    (entry,) = server.manifests[-1]["datasets"]
    assert entry["key"] != "parks-key"


@pytest.mark.parametrize("filtered", [True, False])
def test_analyze_warns_that_a_reference_loses_its_filter(make_dialog, filtered):
    roads = point_layer("roads")
    roads.setCustomProperty("geolens/dataset_id", "roads-id")
    roads.setCustomProperty("geolens/server", SERVER)
    if filtered:
        assert roads.setSubsetString("name = 'roads'")
    dialog, server = make_dialog()
    run_analyze(dialog)
    rows = [m for m in dialog.messages if "whole dataset" in m.message]
    assert len(rows) == filtered
    if filtered:
        assert rows[0].severity == "warning" and rows[0].layer == "roads"
    assert server.manifests[-1]["maps"][0]["layers"][0]["dataset_id"] == "roads-id"


def geojson_layer(tmp_path, name):
    path = tmp_path / f"{name}.geojson"
    path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [1, 2]},
                        "properties": {"name": name},
                    }
                ],
            }
        )
    )
    return QgsVectorLayer(str(path), name, "ogr")


def change_value(layer, value="edited"):
    fid = next(layer.getFeatures()).id()
    assert layer.changeAttributeValue(fid, layer.fields().indexOf("name"), value)


def add_feature(layer):
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["added"])
    feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(3, 4)))
    assert layer.addFeature(feature)


def move_feature(layer):
    fid = next(layer.getFeatures()).id()
    assert layer.changeGeometry(fid, QgsGeometry.fromPointXY(QgsPointXY(5, 6)))


def delete_feature(layer):
    add_feature(layer)
    assert layer.deleteFeature(next(layer.getFeatures()).id())


CHANGES = ["value", "add", "move", "delete", "commit", "undo", "rollback"]


@pytest.mark.parametrize("change", [*CHANGES, "source", "rename", "scale"])
def test_a_change_after_analyze_needs_a_new_analyze(make_dialog, tmp_path, change):
    parks = geojson_layer(tmp_path, "parks")
    QgsProject.instance().addMapLayer(parks)
    other = geojson_layer(tmp_path, "other")
    if change in CHANGES:
        assert parks.startEditing()
    if change in ("commit", "undo", "rollback"):
        change_value(parks)
    dialog, server = make_dialog()
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    assert dialog.publish_allowed()
    uploads = list(server.uploads)
    if change == "value":
        change_value(parks)
    elif change == "add":
        add_feature(parks)
    elif change == "move":
        move_feature(parks)
    elif change == "delete":
        delete_feature(parks)
    elif change == "commit":
        assert parks.commitChanges()
    elif change == "undo":
        parks.undoStack().undo()
    elif change == "rollback":
        assert parks.rollBack()
    elif change == "source":
        parks.setDataSource(other.source(), parks.name(), "ogr")
    elif change == "rename":
        parks.setName("Green space")
        assert dialog.layers_table.item(0, 0).text() == "Green space"
        assert "Green space" in dialog.in_map[parks.id()].accessibleName()
    else:
        parks.setScaleBasedVisibility(True)
        parks.setMinimumScale(50_000)
    dialog.publish()
    settle(dialog)
    assert server.uploads == uploads
    assert all(m["dry_run"] for m in server.manifests)
    assert not dialog.publish_allowed()
    assert "Run Analyze again." in dialog.messages[0].message
    if parks.isEditable():
        parks.rollBack()
    run_analyze(dialog)
    assert dialog.publish_allowed()


def test_a_renewed_vector_tile_token_keeps_analyze(make_dialog):
    url = f"type=xyz&url={SERVER}/tiles/%7Bz%7D/%7Bx%7D/%7By%7D?token="
    layer = QgsVectorTileLayer(url + "one", "roads")
    layer.setCustomProperty("geolens/dataset_id", "roads-id")
    layer.setCustomProperty("geolens/server", SERVER)
    QgsProject.instance().addMapLayer(layer)
    dialog, server = make_dialog()
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    assert dialog.publish_allowed()
    layer.setDataSource(url + "two", layer.name(), layer.providerType())
    assert layer.source().endswith("two")
    assert dialog.publish_allowed()


def test_renewing_a_raster_tile_token_keeps_analyze(make_dock, make_dialog):
    dock, _ = make_dock()
    dock.results.setCurrentItem(_row(dock, "Elevation"))
    dock.add_tiles()
    settle_dock(dock)
    (layer,) = QgsProject.instance().mapLayers().values()
    dialog, _ = make_dialog()
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    assert dialog.publish_allowed()
    sources = []
    layer.dataSourceChanged.connect(lambda: sources.append(layer.source()))
    dock.refresh_timers[layer.id()].timeout.emit()
    settle_dock(dock)
    assert sources and dialog.publish_allowed()
    layer.renderer().setOpacity(0.4)
    layer.styleChanged.emit()
    assert not dialog.publish_allowed()


def test_editing_an_unticked_layer_keeps_analyze(make_dialog, tmp_path):
    point_layer("parks")
    notes = geojson_layer(tmp_path, "notes")
    QgsProject.instance().addMapLayer(notes)
    dialog, _ = make_dialog()
    dialog.sharing_combo.setCurrentIndex(0)
    dialog.in_map[notes.id()].setChecked(False)
    run_analyze(dialog)
    assert notes.startEditing()
    change_value(notes)
    assert dialog.publish_allowed()
    notes.rollBack()


@pytest.mark.parametrize("saved", [True, False])
def test_unsaved_edits_are_sent_and_analyze_says_so(make_dialog, tmp_path, saved):
    parks = geojson_layer(tmp_path, "parks")
    QgsProject.instance().addMapLayer(parks)
    assert parks.startEditing()
    change_value(parks, "draftvalue")
    if saved:
        assert parks.commitChanges()
    server = RecordingServer()
    dialog, _ = make_dialog(server)
    run_analyze(dialog)
    assert server.received("draftvalue")
    rows = [m for m in dialog.messages if "haven't saved in QGIS" in m.message]
    assert len(rows) == (not saved)
    assert all(row.severity == "warning" for row in rows)
    if not saved:
        parks.rollBack()


@pytest.mark.parametrize(
    "step, publishing",
    [
        ("connection check", False),
        ("connection check", True),
        ("export", False),
        ("export", True),
        ("dry run", False),
    ],
)
def test_cancel_clears_a_step_that_never_starts(
    make_dialog, monkeypatch, step, publishing
):
    point_layer("parks")
    dialog, server = make_dialog()
    dialog.sharing_combo.setCurrentIndex(0)
    if publishing:
        run_analyze(dialog)
    release = threading.Event()
    blockers = []

    def block():
        # Every worker thread waits, so the next task stays queued.
        for _ in range(64):
            task = QgsTask.fromFunction("blocker", lambda _task: release.wait(20))
            blockers.append(task)
            QgsApplication.taskManager().addTask(task)

    if step == "connection check":
        block()
    else:
        name = "ExportTask" if step == "export" else "DryRunTask"
        make_task = getattr(publish_module, name)

        def blocked(*args, **kwargs):
            block()
            return make_task(*args, **kwargs)

        monkeypatch.setattr(publish_module, name, blocked)
    sent = len(server.manifests), len(server.uploads)
    try:
        if publishing:
            dialog.publish()
        else:
            dialog.analyze()
        deadline = time.monotonic() + 10
        while not (blockers and dialog._tasks):
            assert time.monotonic() < deadline
            QTest.qWait(20)
        QTest.qWait(200)
        assert dialog.busy and dialog.cancel_button.isVisible()
        dialog.cancel_button.click()
        settle(dialog, timeout=5)
        assert dialog.status.text() == (
            "The publish was cancelled. Nothing was sent."
            if publishing
            else "Analyze was cancelled."
        )
        assert (len(server.manifests), len(server.uploads)) == sent
        assert dialog.analyze_button.isEnabled()
    finally:
        release.set()
        for task in blockers:
            task.cancel()
        QgsApplication.taskManager().cancelAll()
        QTest.qWait(200)
    monkeypatch.undo()
    run_analyze(dialog)
    assert dialog.publish_allowed()


def test_a_deleted_map_is_created_again_with_the_projects_basemap(make_dialog):
    project = QgsProject.instance()
    project.addMapLayer(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    point_layer("parks")
    identity.record_map(
        project,
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "basemap": "openstreetmap"},
    )
    offered = capabilities(basemaps=[{"id": "openstreetmap"}])
    # FakeServer answers 404 for a map it doesn't hold.
    dialog, server = make_dialog(FakeServer(offered))
    run_analyze(dialog)
    assert server.manifests[-1]["maps"][0]["basemap_style"] == "openstreetmap"


def hide(layer, grouped=False):
    root = QgsProject.instance().layerTreeRoot()
    node = root.findLayer(layer.id())
    if not grouped:
        node.setItemVisibilityChecked(False)
        return
    group = root.addGroup("Drafts")
    group.addChildNode(node.clone())
    root.removeChildNode(node)
    group.setItemVisibilityChecked(False)


def listed(dialog):
    return {
        dialog.layers_table.item(row, 0).text()
        for row in range(dialog.layers_table.rowCount())
    }


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("before", [None, SERVER, STAGING])
def test_a_hidden_layer_is_ticked_only_when_published_to_that_server(
    make_dialog, grouped, before
):
    notes, parks = point_layer("notes"), point_layer("parks")
    hide(notes, grouped)
    if before:
        published(notes, "notes-key", before)
    server = RecordingServer()
    dialog, _ = make_dialog(server)
    assert listed(dialog) == {"notes (hidden)", "parks"}
    assert "notes (hidden)" in dialog.in_map[notes.id()].accessibleName()
    assert dialog.in_map[parks.id()].isChecked()
    assert dialog.in_map[notes.id()].isChecked() == (before == SERVER)
    run_analyze(dialog)
    assert server.received("notes") == (before == SERVER)


def test_a_hidden_copy_of_a_published_layer_starts_unticked(make_dialog):
    layers = [point_layer("parks"), point_layer("parks copy")]
    for layer in layers:
        published(layer, "parks-key")
        hide(layer)
    dialog, _ = make_dialog()
    first, copy = dialog.layers
    assert dialog.in_map[first.id()].isChecked()
    assert not dialog.in_map[copy.id()].isChecked()


def test_the_hidden_mark_follows_the_layers_panel(make_dialog):
    parks = point_layer("parks")
    dialog, _ = make_dialog()
    hide(parks)
    assert listed(dialog) == {"parks (hidden)"}
    # Only a default looks at visibility; what is ticked stays ticked.
    assert dialog.in_map[parks.id()].isChecked()
    QgsProject.instance().layerTreeRoot().findLayer(
        parks.id()
    ).setItemVisibilityChecked(True)
    assert listed(dialog) == {"parks"}


def test_another_server_keeps_unticked_layers_out(make_dialog):
    parks, notes = point_layer("parks"), point_layer("notes")
    draft, old = point_layer("draft"), point_layer("old")
    hide(draft)
    hide(old)
    published(old, "old-key", STAGING)
    save_connection(SavedConnection("staging", STAGING, ""))
    dialog, _ = make_dialog()
    dialog.in_map[parks.id()].setChecked(False)
    dialog.in_map[draft.id()].setChecked(True)
    combo = dialog.connection_combo
    combo.setCurrentIndex(combo.findText("staging"))
    settle(dialog)
    ticked = {layer.name() for layer in dialog._included()}
    assert ticked == {"notes", "old"}
    assert notes.id() in dialog.in_map


@pytest.mark.parametrize(
    "level, hidden, text",
    [
        ("public", 1, "1 hidden layer will become public."),
        ("public", 2, "2 hidden layers will become public."),
        ("public", 0, None),
        ("internal", 2, None),
    ],
)
def test_analyze_counts_the_hidden_layers_everyone_will_see(
    make_dialog, level, hidden, text
):
    point_layer("parks")
    layers = [point_layer("one"), point_layer("two"), point_layer("left out")]
    for layer in layers:
        hide(layer)
    dialog, _ = make_dialog(FakeServer(capabilities(scope="full")))
    for layer in layers[:hidden]:
        dialog.in_map[layer.id()].setChecked(True)
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData(level))
    run_analyze(dialog)
    rows = [m for m in dialog.messages if "become public" in m.message]
    assert [row.message for row in rows] == ([text] if text else [])
    assert all(row.severity == "warning" for row in rows)
    assert dialog.publish_allowed()


@pytest.mark.parametrize("hidden", [True, False])
def test_choosing_everyone_after_analyze_checks_hidden_layers_again(
    make_dialog, hidden
):
    parks = point_layer("parks")
    if hidden:
        hide(parks)
    dialog, _ = make_dialog(FakeServer(capabilities(scope="full")))
    dialog.in_map[parks.id()].setChecked(True)
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData("public"))
    assert dialog.publish_allowed() != hidden
    run_analyze(dialog)
    assert dialog.publish_allowed()


@pytest.mark.parametrize("tiles", [False, True])
def test_a_new_basemap_source_after_analyze_needs_a_new_analyze(make_dialog, tiles):
    point_layer("parks")
    base = QgsRasterLayer(OSM, "OpenStreetMap", "wms")
    if tiles:
        base.setCustomProperty("geolens/dataset_id", "imagery-id")
    dialog, server = make_dialog()
    # The dialog has no signals from a basemap added while it is open.
    QgsProject.instance().addMapLayer(base, False)
    QgsProject.instance().layerTreeRoot().addLayer(base)
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    assert dialog.publish_allowed()
    server.manifests.clear()
    base.setDataSource(OSM.replace("tile.open", "a.tile.open"), base.name(), "wms")
    dialog.publish()
    settle(dialog)
    # A GeoLens tile layer's source changes whenever its token renews.
    assert bool(server.manifests) == tiles
    if not tiles:
        assert "Run Analyze again." in dialog.messages[0].message


def test_a_hidden_basemap_is_still_reported(make_dialog):
    osm = QgsRasterLayer(OSM, "OpenStreetMap", "wms")
    QgsProject.instance().addMapLayer(osm)
    hide(osm)
    point_layer("parks")
    offered = capabilities(basemaps=[{"id": "openstreetmap"}])
    dialog, server = make_dialog(FakeServer(offered))
    assert not dialog.in_map[osm.id()].isChecked()
    run_analyze(dialog)
    (row,) = [m for m in dialog.messages if m.layer_id == osm.id()]
    assert "basemap is hidden" in row.message
    assert "basemap_style" not in server.manifests[-1]["maps"][0]


def test_a_hidden_geolens_tile_layer_is_not_called_the_basemap(make_dialog):
    tiles = QgsRasterLayer(OSM, "imagery", "wms")
    tiles.setCustomProperty("geolens/dataset_id", "imagery-id")
    QgsProject.instance().addMapLayer(tiles)
    hide(tiles)
    point_layer("parks")
    dialog, _ = make_dialog()
    run_analyze(dialog)
    assert not [m for m in dialog.messages if "basemap is hidden" in m.message]


def test_a_hidden_layer_everyone_already_sees_is_not_counted(make_dialog):
    parks = point_layer("parks")
    shared = {"visibility": "public", "groups": []}
    identity.record_layer(
        parks,
        SERVER,
        {"manifest_key": "parks-key", "dataset_id": "id-parks-key", "sent": shared},
    )
    hide(parks)
    server = RecordingServer(capabilities(scope="full"))
    server.details["id-parks-key"] = shared
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData("public"))
    run_analyze(dialog)
    assert server.manifests[-1]["datasets"][0]["visibility"] == "public"
    assert not [m for m in dialog.messages if "become public" in m.message]


def test_a_default_tick_is_not_the_users_choice(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    hide(parks)
    save_connection(SavedConnection("staging", STAGING, ""))
    dialog, _ = make_dialog()
    combo = dialog.connection_combo
    first = combo.currentIndex()
    assert dialog.in_map[parks.id()].isChecked()
    combo.setCurrentIndex(combo.findText("staging"))
    settle(dialog)
    assert not dialog.in_map[parks.id()].isChecked()
    combo.setCurrentIndex(first)
    settle(dialog)
    assert dialog.in_map[parks.id()].isChecked()


OTHER_GROUP = "9b2f6a10-3c4d-4e5f-8a6b-7c8d9e0f1a2b"


def as_new_dialog(
    make_dialog,
    now,
    level,
    groups=(),
    names=("parks",),
    map_level=None,
    make_layer=point_layer,
):
    """A dialog, analyzed at `level`, whose published layers are open to `now`
    (visibility, group ids)."""
    layers = [make_layer(name) for name in names]
    document = capabilities(scope="full")
    document["me"]["groups"].append({"id": OTHER_GROUP, "name": "Rangers"})
    server = RecordingServer(
        document,
        dataset_action="update",
        prior={"id": MAP_ID, "visibility": map_level or level, "groups": []},
    )
    known = {f"{name}-key": f"id-{name}-key" for name in names}

    def answer(manifest):
        response = server.answer(manifest)
        for result in response["results"]:
            key = result["dataset_key"]
            if key not in known:
                result["action"] = "create"
                if not manifest["dry_run"]:
                    known[key] = f"ds-{result['job_id']}"
            else:
                result["dataset_id"] = known[key]
                if not manifest["dry_run"]:
                    server.extra[result["job_id"]] = {"dataset_id": known[key]}
        return response

    server.response = answer
    for layer in layers:
        published(layer, f"{layer.name()}-key")
        server.details[f"id-{layer.name()}-key"] = {
            "visibility": now[0],
            "groups": [{"id": g} for g in now[1]],
        }
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData(level))
    for row in range(dialog.groups_list.count()):
        item = dialog.groups_list.item(row)
        ticked = item.data(Qt.ItemDataRole.UserRole) in groups
        item.setCheckState(Qt.CheckState.Checked if ticked else Qt.CheckState.Unchecked)
    dialog.name_edit.setText("Town")
    return dialog, server, layers


def publish_as_new(
    dialog, meanwhile=None, answer=publish_module.WIDEN, how="question", asking=None
):
    """Publish everything as new, through the overwrite question or the box.
    `meanwhile` runs once that is chosen, and `asking` while the dialog asks
    about copies that would open to more people. Returns what it asked: (item,
    who can open it, who could open the copy) for each, or [] for nothing."""
    asked = []

    def prompt(info):
        if meanwhile:
            meanwhile()
        return publish_module.AS_NEW

    def wider(copies):
        asked.append(copies)
        if asking:
            asking()
        return answer

    dialog.overwrite_prompt = prompt
    dialog.wider_prompt = wider
    if how == "box":
        dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    assert dialog.publish_allowed(), codes(dialog)
    if how == "box" and meanwhile:
        meanwhile()
    publish(dialog)
    assert len(asked) < 2
    return asked[0] if asked else []


NOW = {
    "private": "owner and administrators",
    "internal": "your organization",
    "public": "everyone",
}


def selection_dialog(
    open_dialog, *, referenced=False, hidden=False, source=SERVER + "/"
):
    parks, _ = selected_parks()
    parks.setCustomProperty("geolens/server", source)
    parks.setCustomProperty("geolens/dataset_id", "source-id")
    if referenced:
        identity.record_layer(
            parks,
            SERVER,
            {"manifest_key": "link", "dataset_id": "source-id", "reference": True},
        )
    if hidden:
        hide(parks)
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    server = RecordingServer(
        prior={"id": MAP_ID, "name": "Town", "visibility": "internal", "groups": []}
    )
    server.details["source-id"] = {"visibility": "private", "groups": []}
    dialog, _ = open_dialog(server)
    assert dialog.sharing().level == "internal"
    dialog.in_map[parks.id()].setChecked(True)
    dialog.selected_only[parks.id()].setChecked(True)
    return dialog, server, parks


@pytest.mark.parametrize("referenced", [False, True])
@pytest.mark.parametrize("answer", [publish_module.KEEP, publish_module.WIDEN])
@pytest.mark.parametrize(
    "source, target",
    [
        (SERVER + "/", SERVER),
        (SERVER + ":443/", SERVER),
        (SERVER + "/", SERVER + ":443"),
    ],
)
def test_a_selection_needs_consent_to_open_wider_than_its_source(
    make_dialog, referenced, answer, source, target
):
    save_connection(SavedConnection("work", target, ""))
    dialog, server, _ = selection_dialog(
        make_dialog, referenced=referenced, source=source
    )
    asked = publish_as_new(dialog, answer=answer, how="box")
    assert asked == [("parks", NOW["private"], NOW["internal"])]
    assert server.manifests[0]["datasets"][0]["visibility"] == "private"
    (sent,) = applies(server)[0]["datasets"]
    expected = "internal" if answer == publish_module.WIDEN else "private"
    assert sent["visibility"] == expected
    assert sent["key"] != "link"
    first, retry = applies(server)
    assert "datasets" not in retry
    assert all("thumbnail" not in m["maps"][0] for m in (first, retry))


@pytest.mark.parametrize("reference", [True, False])
@pytest.mark.parametrize("change", ["keep", "missing", "narrow"])
def test_reopening_a_selection_finished_after_cancel(
    make_dialog, monkeypatch, reference, change
):
    first, server, parks = selection_dialog(make_dialog, referenced=reference)
    server.details["source-id"]["visibility"] = "internal"
    choose_level(first, "private")
    first.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(first)
    stop_publish(first, server, 1, monkeypatch)
    first.done(0)
    (sent,) = applies(server)[0]["datasets"]
    assert sent["visibility"] == "private"
    target = server.details["ds-job-2"]
    if change == "narrow":
        target["visibility"] = "internal"

    def answer(manifest):
        result = server.answer(manifest)
        if manifest["dry_run"]:
            (dataset,) = result["results"]
            dataset["action"] = "update"
            if change != "missing":
                dataset["dataset_id"] = "ds-job-2"
        return result

    server.response = answer
    dialog, _ = make_dialog(server)
    assert dialog.sharing().level == "internal"
    dialog.selected_only[parks.id()].setChecked(True)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    asked = []
    dialog.wider_prompt = lambda copies: asked.extend(copies) or publish_module.KEEP
    run_analyze(dialog)
    if change == "narrow":
        server.on_upload = lambda: target.update(visibility="private")
    publish(dialog)
    if change != "keep":
        assert not asked and len(applies(server)) == 1
        assert "Who can open the original items changed" in dialog.messages[0].message
        return
    assert [q[1:] for q in asked] == [(NOW["private"], NOW["internal"])]
    (updated,) = applies(server)[1]["datasets"]
    assert updated["key"] == sent["key"]
    assert "visibility" not in updated and "groups" not in updated


@pytest.mark.parametrize("change", ["cancel", "narrow", "skip"])
def test_a_selection_rechecks_its_target_after_a_reference(make_dialog, change):
    parks, second = selected_parks()
    parks.setCustomProperty("geolens/server", SERVER)
    parks.setCustomProperty("geolens/dataset_id", "source-id")
    published(parks, "subset")
    first, server, _ = catalog_dialog(make_dialog, ())
    server.live["subset"] = "id-subset"
    server.details["source-id"] = {"visibility": "internal"}
    first.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(first)
    publish(first)
    first.done(0)
    assert identity.layer_entry(parks, SERVER) == {
        "manifest_key": "subset",
        "dataset_id": "source-id",
        "reference": True,
    }
    server.manifests.clear()

    parks.selectByIds([second])
    target = {"visibility": "internal" if change == "narrow" else "private"}
    server.details["id-subset"] = target
    dialog, _ = make_dialog(server)
    dialog.selected_only[parks.id()].setChecked(True)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    asked = []
    dialog.wider_prompt = lambda copies: asked.extend(copies) or publish_module.CANCEL
    if change == "skip":

        def answer(manifest):
            result = server.answer(manifest)
            if manifest["dry_run"] and "visibility" in manifest["datasets"][0]:
                result["results"][0]["action"] = "skip"
            return result

        server.response = answer
    run_analyze(dialog)
    if change == "narrow":
        server.on_upload = lambda: target.update(visibility="private")
        publish(dialog)
        assert not asked and not applies(server)
        assert "Who can open the original items changed" in dialog.messages[0].message
        return

    if change == "cancel":
        publish(dialog)
        assert not applies(server)
        assert [q[1:] for q in asked] == [(NOW["private"], NOW["internal"])]
    dialog.wider_prompt = lambda copies: publish_module.KEEP
    publish(dialog)
    if change == "skip":
        assert not applies(server) and not dialog.publish_allowed()
        run_analyze(dialog)
        assert "visibility" not in server.manifests[-1]["datasets"][0]
        publish(dialog)
    first, retry = applies(server)
    (sent,) = first["datasets"]
    assert sent["key"] == "subset"
    assert "visibility" not in sent and "groups" not in sent
    assert all("thumbnail" not in m["maps"][0] for m in (first, retry))


@pytest.mark.parametrize(
    "source, target, shared",
    [
        ([GROUP], [OTHER_GROUP], []),
        ([GROUP, OTHER_GROUP], [OTHER_GROUP, "third"], [OTHER_GROUP]),
        ([], [GROUP], []),
        ([GROUP], [], []),
    ],
)
def test_keep_intersects_source_and_subset_groups(make_dialog, source, target, shared):
    dialog, server, parks = selection_dialog(make_dialog)
    published(parks, "subset")
    server.document["me"]["groups"].append({"id": OTHER_GROUP, "name": "Rangers"})
    for key, groups in (("source-id", source), ("id-subset", target)):
        server.details[key] = {
            "visibility": "restricted",
            "groups": [{"id": g} for g in groups] or None,
        }
    server.dataset_action = "update"
    assert go_on(dialog, "internal", publish_module.KEEP)
    first, retry = applies(server)
    (sent,) = first["datasets"]
    assert sent["visibility"] == "private" and sent["groups"] == shared
    assert all("thumbnail" not in m["maps"][0] for m in (first, retry))


@pytest.mark.parametrize("private", ["source-id", "subset-id"])
def test_copying_an_earlier_selection_preserves_both_limits(make_dialog, private):
    dialog, server, parks = selection_dialog(make_dialog)
    identity.record_layer(
        parks, SERVER, {"manifest_key": "subset", "dataset_id": "subset-id"}
    )
    for dataset in ("source-id", "subset-id"):
        level = "private" if dataset == private else "internal"
        server.details[dataset] = {"visibility": level, "groups": []}
    asked = publish_as_new(dialog, answer=publish_module.KEEP)
    assert asked == [("parks", NOW["private"], NOW["internal"])]
    assert applies(server)[0]["datasets"][0]["visibility"] == "private"


def test_cancel_and_retry_a_hidden_selection_with_an_unknown_source(make_dialog):
    dialog, server, _ = selection_dialog(make_dialog, referenced=True, hidden=True)
    del server.details["source-id"]
    asked = publish_as_new(dialog, answer=publish_module.CANCEL)
    assert asked == [("parks (hidden)", "unknown", NOW["internal"])]
    assert server.manifests[0]["datasets"][0]["visibility"] == "private"
    assert not applies(server) and not dialog.jobs.runs
    again = []
    dialog.wider_prompt = lambda copies: again.extend(copies) or publish_module.KEEP
    publish(dialog)
    assert again == asked
    assert applies(server)[0]["datasets"][0]["visibility"] == "private"


def test_a_selection_checks_source_access_again_after_upload(make_dialog):
    dialog, server, _ = selection_dialog(make_dialog, referenced=True)
    server.details["source-id"]["visibility"] = "internal"

    def narrow():
        server.details["source-id"]["visibility"] = "private"

    assert publish_as_new(dialog, uploading(server, narrow)) == []
    assert not applies(server)
    assert "Who can open the original items changed" in dialog.messages[0].message


def test_a_whole_layer_stays_a_reference_without_a_copy_question(make_dialog):
    dialog, server, parks = selection_dialog(make_dialog, referenced=True)
    dialog.selected_only[parks.id()].setChecked(False)
    assert publish_as_new(dialog, how="box") == []
    assert not server.uploads and not server.received("/api/datasets/source-id")
    assert "thumbnail" not in applies(server)[0]["maps"][0]
    (layer,) = applies(server)[0]["maps"][0]["layers"]
    assert layer["dataset_id"] == "source-id"


@pytest.mark.parametrize("answer", [publish_module.WIDEN, publish_module.KEEP])
@pytest.mark.parametrize("how, hidden", [("question", False), ("box", True)])
@pytest.mark.parametrize(
    "now, level, groups, who",
    [
        (("private", []), "public", [], "everyone"),
        (("restricted", [GROUP]), "public", [], "everyone"),
        (("internal", []), "public", [], "everyone"),
        (("private", []), "internal", [], "your organization"),
        (("restricted", [GROUP]), "internal", [], "your organization"),
        (("private", []), "private", [GROUP], "Parks staff"),
        (("restricted", [OTHER_GROUP]), "private", [GROUP], "Parks staff"),
        (("private", []), "private", [], None),
        (("restricted", [GROUP]), "private", [GROUP], None),
        (("restricted", [GROUP, OTHER_GROUP]), "private", [GROUP], None),
        (("internal", []), "internal", [], None),
        (("internal", []), "internal", [GROUP], None),
        (("public", []), "internal", [], None),
        (("public", []), "public", [], None),
    ],
)
def test_a_copy_opens_to_more_people_only_when_the_user_says_so(
    make_dialog, now, level, groups, who, hidden, answer, how
):
    dialog, server, (parks,) = as_new_dialog(make_dialog, now, level, groups)
    if hidden:
        hide(parks)
    asked = publish_as_new(dialog, answer=answer, how=how)
    (sent,) = applies(server)[0]["datasets"]
    assert sent["key"] != "parks-key"
    if who and answer == publish_module.KEEP:
        kept = "private" if now[0] == "restricted" else now[0]
        assert (sent["visibility"], sent.get("groups", [])) == (kept, now[1])
        if not hidden:
            assert all("thumbnail" not in m["maps"][0] for m in applies(server))
    else:
        assert (sent["visibility"], sent.get("groups", [])) == (level, groups)
    # The map is shared at the level chosen, but in none of its groups.
    items = [copy for copy in asked if not copy[0].startswith("Map: ")]
    if who:
        name = "parks (hidden)" if hidden else "parks"
        names = {GROUP: "Parks staff", OTHER_GROUP: "Rangers"}
        before = names[now[1][0]] if now[1] else NOW[now[0]]
        assert items == [(name, before, who)]
    else:
        assert items == []


@pytest.mark.parametrize("how", ["question", "box"])
@pytest.mark.parametrize("answer", [publish_module.WIDEN, publish_module.KEEP])
@pytest.mark.parametrize("map_level", ["internal", "public"])
def test_a_map_copy_opens_to_more_people_only_when_the_user_says_so(
    make_dialog, map_level, answer, how
):
    dialog, server, _ = as_new_dialog(
        make_dialog, ("public", []), "public", map_level=map_level
    )
    asked = publish_as_new(dialog, answer=answer, how=how)
    wider = map_level == "internal"
    assert asked == ([("Map: Town", "your organization", "everyone")] if wider else [])
    kept = wider and answer == publish_module.KEEP
    for manifest in applies(server):
        for sent in manifest.get("maps") or ():
            assert sent["visibility"] == ("internal" if kept else "public")


def test_only_the_included_items_are_asked_about(make_dialog):
    dialog, _, (parks, lakes) = as_new_dialog(
        make_dialog, ("private", []), "public", names=("parks", "lakes")
    )
    dialog.in_map[lakes.id()].setChecked(False)
    point_layer("not in the dialog")
    assert [copy[0] for copy in publish_as_new(dialog)] == ["parks"]


@pytest.mark.parametrize("how", ["question", "box"])
def test_analyze_says_which_copies_stay_shared_like_their_original(make_dialog, how):
    dialog, server, _ = as_new_dialog(make_dialog, ("private", []), "public")
    server.details["id-parks-key"] = {"visibility": "internal", "groups": []}
    if how == "question":
        run_analyze(dialog)
        # An update keeps the narrower sharing by itself.
        assert not any("shared like the original" in m.message for m in dialog.messages)
        return
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    (row,) = [m for m in dialog.messages if "shared like the original" in m.message]
    assert row.layer == "parks"
    assert "(your organization)" in row.message and "(everyone)" in row.message
    assert server.manifests[-1]["datasets"][0]["visibility"] == "internal"


def test_cancelling_the_question_about_copies_publishes_nothing(make_dialog):
    dialog, server, _ = as_new_dialog(make_dialog, ("private", []), "public")
    publish_as_new(dialog, answer=publish_module.CANCEL)
    assert not applies(server) and not dialog.jobs.runs
    assert "Nothing was sent" in dialog.status.text()
    # Publish as new was that question's answer, so it is taken back too.
    assert not dialog.as_new_box.isChecked()
    assert dialog.publish_allowed()
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    publish(dialog)
    assert applies(server)[0]["datasets"][0]["key"] == "parks-key"


@pytest.mark.parametrize("change", ["narrowed in GeoLens", "sharing level"])
def test_the_question_about_copies_shows_the_sharing_of_that_moment(
    make_dialog, change
):
    dialog, server, _ = as_new_dialog(
        make_dialog, ("internal", []), "public", map_level="public"
    )
    combo = dialog.sharing_combo

    def meanwhile():
        server.details["id-parks-key"] = {"visibility": "private", "groups": []}
        if change == "sharing level":
            combo.setCurrentIndex(combo.findData("internal"))

    asked = publish_as_new(dialog, meanwhile)
    level = "internal" if change == "sharing level" else "public"
    assert asked == [("parks", "owner and administrators", NOW[level])]
    assert applies(server)[0]["datasets"][0]["visibility"] == level


@pytest.mark.parametrize("answer", [publish_module.WIDEN, publish_module.KEEP])
def test_an_original_narrowed_while_the_question_is_open_stops_the_copy(
    make_dialog, answer
):
    dialog, server, _ = as_new_dialog(
        make_dialog, ("internal", []), "public", map_level="public"
    )

    def narrow():
        server.details["id-parks-key"] = {"visibility": "private", "groups": []}

    publish_as_new(dialog, answer=answer, asking=narrow)
    assert not applies(server)
    assert "Who can open the original items changed" in dialog.messages[0].message


def fail_detail(server, path, status):
    """`server` answers `path` with `status`, or hangs up without one."""
    answer = type(server).__call__

    def refuse(self, request, timeout=0):
        if urlparse(request.full_url).path == path:
            if status is None:
                raise URLError("connection reset")
            raise HTTPError(request.full_url, status, "", {}, BytesIO(b"{}"))
        return answer(self, request, timeout)

    server.__class__ = type("Refusing", (type(server),), {"__call__": refuse})


def uploading(server, change):
    """A step for the overwrite warning: `change` runs during the uploads."""

    def meanwhile():
        server.on_upload = change

    return meanwhile


PARKS = "/api/datasets/id-parks-key"
TOWN = f"/api/maps/{MAP_ID}"


@pytest.mark.parametrize(
    "now, map_level, change",
    [
        ("internal", "internal", "dataset narrowed"),
        ("internal", "internal", "map narrowed"),
        ("private", "internal", "map narrowed"),
        ("private", "internal", "dataset garbled"),
        ("private", "internal", "map garbled"),
        ("private", "internal", (PARKS, 404)),
        ("private", "internal", (PARKS, 403)),
        ("private", "internal", (PARKS, 503)),
        ("private", "internal", (PARKS, None)),
        ("private", "private", (TOWN, 404)),
    ],
)
def test_a_copy_is_not_sent_when_its_original_changes_during_the_uploads(
    make_dialog, now, map_level, change
):
    dialog, server, (parks,) = as_new_dialog(
        make_dialog, (now, []), "internal", map_level=map_level
    )
    before = identity.layer_entry(parks, SERVER)

    def during():
        if isinstance(change, tuple):
            fail_detail(server, *change)
            return
        detail = {"id": MAP_ID, "visibility": "private", "groups": []}
        if change.endswith("garbled"):
            detail["groups"] = 7
        if change.startswith("map"):
            server.prior = detail
        else:
            server.details["id-parks-key"] = detail

    publish_as_new(dialog, uploading(server, during))
    assert not applies(server)
    (row,) = [m for m in dialog.messages if m.code == "A099"]
    assert "Who can open the original items changed" in row.message
    assert "Nothing was published" in dialog.status.text()
    # The uploads of Analyze and those of the publish.
    assert len(server.uploads) == 2
    assert sorted(server.cancelled) == sorted(server.uploads)
    assert identity.layer_entry(parks, SERVER) == before
    assert not dialog.publish_allowed()


@pytest.mark.parametrize("when", ["warning open", "uploading"])
@pytest.mark.parametrize("path", [PARKS, TOWN])
@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("level", ["internal", "public"])
def test_an_original_hidden_since_analyze_stops_a_copy_nobody_was_warned_about(
    make_dialog, level, status, path, when
):
    dialog, server, _ = as_new_dialog(make_dialog, (level, []), level)

    def hidden():
        fail_detail(server, path, status)

    asked = publish_as_new(
        dialog, uploading(server, hidden) if when == "uploading" else hidden
    )
    assert asked == []
    assert not applies(server)
    (row,) = [m for m in dialog.messages if m.code == "A099"]
    assert "original items changed or couldn't be read" in row.message
    assert sorted(server.cancelled) == sorted(server.uploads)


def while_jobs_run(server, change):
    """`change` runs when the publish first asks about its jobs."""
    answer = type(server).__call__
    changes = [change]

    def poll(self, request, timeout=0):
        if urlparse(request.full_url).path == "/api/jobs/status/" and changes:
            changes.pop()()
        return answer(self, request, timeout)

    server.__class__ = type("Polled", (type(server),), {"__call__": poll})


@pytest.mark.parametrize(
    "now, change",
    [
        ("internal", "narrowed"),
        ("internal", (TOWN, 404)),
        ("internal", (TOWN, 403)),
        ("internal", (PARKS, 404)),
        ("private", (TOWN, 404)),
        ("private", (TOWN, 503)),
    ],
)
def test_a_map_copy_is_not_created_when_an_original_changes_while_jobs_run(
    make_dialog, now, change
):
    dialog, server, (parks,) = as_new_dialog(make_dialog, (now, []), "internal")

    def during():
        if change == "narrowed":
            server.prior = {"id": MAP_ID, "visibility": "private", "groups": []}
        else:
            fail_detail(server, *change)

    while_jobs_run(server, during)
    publish_as_new(dialog)
    # The datasets' apply; no second one creates the map.
    (sent,) = applies(server)
    assert sent["datasets"]
    assert "the new map wasn't created" in dialog.status.text()
    assert "copied data stays" in dialog.status.text()
    # The next publish still makes a new map instead of replacing the old one.
    assert "" in identity.new_items(QgsProject.instance(), SERVER)
    assert identity.layer_entry(parks, SERVER)["manifest_key"] != "parks-key"


def test_a_map_copy_is_created_when_its_originals_stay_the_same(make_dialog):
    dialog, server, _ = as_new_dialog(make_dialog, ("private", []), "internal")
    polled = []
    while_jobs_run(server, lambda: polled.append(1))
    publish_as_new(dialog)
    assert polled and len(applies(server)) == 2
    assert applies(server)[1]["maps"][0]["visibility"] == "internal"


@pytest.mark.parametrize("answers", [True, False])
@pytest.mark.parametrize("when", ["before the datasets", "before the map"])
def test_a_cancel_stops_the_reads_of_the_other_originals(make_dialog, when, answers):
    dialog, server, _ = as_new_dialog(
        make_dialog, ("internal", []), "internal", names=("parks", "lakes", "trails")
    )
    read = []

    def during():
        answer = type(server).__call__

        def cancel_first(self, request, timeout=0):
            path = urlparse(request.full_url).path
            if path.startswith(("/api/datasets/id-", TOWN)):
                read.append(path)
                dialog._publish_task.cancel()
                if not answers:
                    raise URLError("aborted")
            return answer(self, request, timeout)

        server.__class__ = type(
            "Cancelling", (type(server),), {"__call__": cancel_first}
        )
        server.on_upload = None

    if when == "before the map":
        while_jobs_run(server, during)
    publish_as_new(
        dialog, uploading(server, during) if when == "before the datasets" else None
    )
    assert len(read) == 1
    assert len(applies(server)) == (when == "before the map")
    assert "was cancelled" in dialog.status.text()


def test_cancelling_during_the_check_before_the_map_is_a_cancel(make_dialog):
    dialog, server, _ = as_new_dialog(make_dialog, ("internal", []), "internal")

    def during():
        fail_detail(server, TOWN, 404)
        refuse = type(server).__call__

        def cancel_first(self, request, timeout=0):
            if urlparse(request.full_url).path == TOWN:
                dialog._publish_task.cancel()
            return refuse(self, request, timeout)

        server.__class__ = type(
            "Cancelling", (type(server),), {"__call__": cancel_first}
        )

    while_jobs_run(server, during)
    publish_as_new(dialog)
    assert len(applies(server)) == 1
    assert "was cancelled while GeoLens wrote the data" in dialog.status.text()


@pytest.mark.parametrize("when", ["warning open", "uploading"])
@pytest.mark.parametrize("other_narrowed", [False, True])
def test_an_original_that_opens_up_does_not_stop_the_other_copies(
    make_dialog, other_narrowed, when
):
    dialog, server, _ = as_new_dialog(
        make_dialog, ("private", []), "internal", names=("parks", "lakes", "trails")
    )
    server.details["id-trails-key"] = {"visibility": "internal", "groups": []}

    def widened():
        server.details["id-lakes-key"] = {"visibility": "public", "groups": []}
        if other_narrowed:
            server.details["id-trails-key"] = {"visibility": "private", "groups": []}

    asked = publish_as_new(
        dialog, uploading(server, widened) if when == "uploading" else widened
    )
    names = {copy[0] for copy in asked if not copy[0].startswith("Map: ")}
    if when == "uploading":
        assert names == {"lakes", "parks"}
        assert bool(applies(server)) != other_narrowed
    else:
        # The question shows the sharing read once Publish as new was chosen.
        assert names == ({"parks", "trails"} if other_narrowed else {"parks"})
        assert applies(server)


@pytest.mark.parametrize("now", ["private", "internal"])
def test_a_copy_is_sent_when_its_original_stays_the_same(make_dialog, now):
    dialog, server, _ = as_new_dialog(make_dialog, (now, []), "internal")
    reads = []
    asked = publish_as_new(dialog, uploading(server, lambda: reads.append(1)))
    assert [copy[0] for copy in asked] == (["parks"] if now == "private" else [])
    assert reads and applies(server)[0]["datasets"][0]["visibility"] == "internal"


def test_an_unread_original_stops_its_copy(make_dialog):
    dialog, server, _ = as_new_dialog(make_dialog, ("internal", []), "internal")
    publish_as_new(dialog, uploading(server, lambda: fail_detail(server, PARKS, 503)))
    assert not applies(server)
    assert "couldn't be read" in dialog.messages[0].message


@pytest.mark.parametrize("how", ["question", "box"])
@pytest.mark.parametrize("answer", [publish_module.KEEP, publish_module.WIDEN])
def test_a_dataset_deleted_before_analyze_needs_consent_for_a_wider_copy(
    make_dialog, how, answer
):
    dialog, server, _ = as_new_dialog(
        make_dialog, ("private", []), "internal", names=("parks", "lakes")
    )
    fail_detail(server, PARKS, 404)
    asked = publish_as_new(dialog, answer=answer, how=how)
    assert set(asked) == {
        ("parks", "unknown", NOW["internal"]),
        ("lakes", NOW["private"], NOW["internal"]),
    }
    (parks,) = [d for d in applies(server)[0]["datasets"] if d["title"] == "parks"]
    assert parks["key"] != "parks-key"
    expected = "internal" if answer == publish_module.WIDEN else "private"
    assert parks["visibility"] == expected


@pytest.mark.parametrize("known", ["internal", "public"])
@pytest.mark.parametrize("answer", [publish_module.KEEP, publish_module.WIDEN])
def test_last_known_access_does_not_authorize_sharing_copies(
    make_dialog, known, answer
):
    dialog, server, (parks,) = as_new_dialog(make_dialog, ("private", []), "public")
    entry = identity.layer_entry(parks, SERVER)
    identity.record_layer(parks, SERVER, {**entry, "visibility": known})
    project = QgsProject.instance()
    entry = identity.map_entry(project, SERVER)
    identity.record_map(project, SERVER, {**entry, "visibility": known})
    fail_detail(server, PARKS, 404)
    fail_detail(server, TOWN, 404)
    asked = publish_as_new(dialog, answer=answer, how="box")
    before = f"last known access ({NOW[known]})"
    assert asked == [("parks", before, "everyone"), ("Map: Town", before, "everyone")]
    expected = "public" if answer == publish_module.WIDEN else "private"
    first = applies(server)[0]
    assert first["datasets"][0]["visibility"] == expected
    assert first["maps"][0]["visibility"] == expected


@pytest.mark.parametrize("change", ["narrowed", 503])
def test_a_republish_is_sent_when_its_item_changes_during_the_uploads(
    make_dialog, change
):
    dialog, server, _ = as_new_dialog(make_dialog, ("private", []), "internal")
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)

    def during():
        if change == "narrowed":
            server.details["id-parks-key"] = {"visibility": "restricted", "groups": []}
        else:
            fail_detail(server, PARKS, change)

    server.on_upload = during
    publish(dialog)
    assert applies(server)[0]["datasets"][0]["key"] == "parks-key"


def test_a_level_changed_while_the_thumbnail_is_drawn_stops_the_copy(
    make_dialog, monkeypatch
):
    dialog, server, _ = as_new_dialog(make_dialog, ("private", []), "internal")
    combo = dialog.sharing_combo

    def render(_settings, done):
        combo.setCurrentIndex(combo.findData("public"))
        done()

    monkeypatch.setattr(publish_module.thumbnail, "render", render)
    publish_as_new(dialog)
    assert not applies(server) and not dialog.jobs.runs
    assert "Sharing level or groups changed after" in dialog.messages[0].message


def test_continue_ignores_what_a_copy_would_open(make_dialog):
    dialog, server, _ = as_new_dialog(make_dialog, ("internal", []), "internal")
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    server.details["id-parks-key"] = {"visibility": "private", "groups": []}
    publish(dialog)
    assert applies(server)[0]["datasets"][0]["key"] == "parks-key"


def test_the_question_about_copies_lists_every_item_as_written(qgis_app):
    copies = [(f"layer <b>{n}</b>", "your organization", "everyone") for n in range(8)]
    dialog = publish_module.WiderCopiesDialog(copies)
    rows = [
        dialog.items.topLevelItem(i) for i in range(dialog.items.topLevelItemCount())
    ]
    assert [tuple(row.text(c) for c in range(3)) for row in rows] == copies
    assert dialog.keep_button.isDefault() and dialog.choice == publish_module.CANCEL
    dialog.keep_button.click()
    assert dialog.choice == publish_module.KEEP
    dialog.widen_button.click()
    assert dialog.choice == publish_module.WIDEN


def test_the_question_explains_private_copies_when_groups_are_unavailable(qgis_app):
    dialog = publish_module.WiderCopiesDialog(
        [("parks", "restricted (groups unavailable)", "Rangers")],
        groups_unavailable=True,
    )
    assert "only the owner and administrators" in dialog.items.accessibleDescription()
    assert dialog.keep_button.isDefault()
    assert dialog.keep_button.accessibleName() == "Use default sharing"


def test_analyze_says_when_every_layer_is_hidden_and_unticked(make_dialog):
    hide(point_layer("parks"))
    dialog, server = make_dialog()
    run_analyze(dialog)
    (row,) = [m for m in dialog.messages if m.code == "A036"]
    assert "no layer is ticked" in row.message
    assert not server.uploads


class CatalogServer(PublishServer):
    """A server that knows which manifest keys have a dataset, by `live` (key to
    dataset id), and which of those the caller can't see, by `hidden`. It
    refuses entries the way GeoLens does."""

    def __init__(self, live, hidden=(), rasters=(), **kwargs):
        super().__init__(prior={"id": MAP_ID, "visibility": "internal"}, **kwargs)
        self.document["server"]["version"] = "1.38.0"
        self.live = dict(live)
        self.hidden = set(hidden)
        # Keys whose data a publish key may not replace.
        self.rasters = set(rasters)
        self.map_refused = False
        self.map_action = None
        self.map_details = {}
        # Messages added to each entry's, and to the map's.
        self.entry_messages = []
        self.map_messages = []

    def answer(self, manifest):
        response = super().answer(manifest)
        for entry, result in zip(manifest.get("datasets") or (), response["results"]):
            key = entry["key"]
            refusal = None
            if key in self.hidden:
                refusal = ("A050", "This key belongs to a dataset you don't own.")
            elif key in self.rasters:
                refusal = ("A054", "A publish key can't replace raster data.")
            elif key in self.live:
                result["action"] = "update"
                result["dataset_id"] = self.live[key]
                if not manifest["dry_run"]:
                    self.extra[result["job_id"]] = {"dataset_id": self.live[key]}
            elif "publication" not in entry:
                refusal = ("A021", "This entry creates a dataset.")
            if refusal:
                code, text = refusal
                result.update(action="error", job_id=None, dataset_id=None)
                result["messages"] = [
                    {
                        "code": code,
                        "severity": "error",
                        "message": text,
                        "fix": "Send publication.intent with one of the statuses.",
                    }
                ]
            elif self.entry_messages:
                result["messages"] = self.entry_messages
        for entry, result in zip(manifest.get("maps") or (), response["maps"]):
            if manifest["dry_run"] and self.map_action:
                result["action"] = self.map_action
            if result.get("map_id"):
                self.prior = {
                    **(self.prior or {"id": MAP_ID, "visibility": "internal"}),
                    "name": entry["name"],
                    "description": entry.get("description"),
                }
            if self.map_messages:
                result["messages"] = self.map_messages
            if self.map_refused and entry["key"] == "map-key":
                text = "This map key belongs to a map you can't edit."
                result["action"] = "error"
                result["messages"] = [
                    {"code": "A050", "severity": "error", "message": text}
                ]
        return response

    def __call__(self, request, timeout=0):
        path = urlparse(request.full_url).path
        if path == "/api/catalog/collections/":
            # An apply that names a new collection creates it.
            names = ["Parks"]
            for sent in applies(self):
                for entry in sent.get("datasets") or ():
                    name = entry.get("collection", {}).get("name")
                    names += [name] if name and name not in names else []
            rows = [{"id": f"c{i}", "name": n} for i, n in enumerate(names, 1)]
            return BytesIO(json.dumps({"collections": rows}).encode())
        if path.startswith("/api/maps/") and path.split("/")[3] in self.map_details:
            return BytesIO(json.dumps(self.map_details[path.split("/")[3]]).encode())
        if path.startswith("/api/datasets/"):
            dataset_id = path.split("/")[3]
            if dataset_id in self.details:
                return super().__call__(request, timeout)
            shown = {v for k, v in self.live.items() if k not in self.hidden}
            if dataset_id in shown:
                body = {"visibility": "internal", "groups": []}
                return BytesIO(json.dumps(body).encode())
            raise HTTPError(request.full_url, 404, "", {}, BytesIO(b"{}"))
        return super().__call__(request, timeout)


def catalog_dialog(make_dialog, names, mode="map", map_deleted=False, **kwargs):
    """A dialog for `names`, all published before, on a CatalogServer."""
    layers = [point_layer(name) for name in names]
    for layer, name in zip(layers, names):
        published(layer, f"{name}-key")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "name": "Town"},
    )
    server = CatalogServer({f"{n}-key": f"id-{n}-key" for n in names}, **kwargs)
    if map_deleted:
        server.prior = None
        server.map_action = "create"
    dialog, _ = make_dialog(
        server, mode=mode, layers=layers if mode == "layer" else None
    )
    choose_level(dialog, "internal")
    return dialog, server, layers


def choose_level(dialog, level):
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData(level))


def sent_entries(manifest):
    return {entry["key"]: entry for entry in manifest["datasets"]}


NO_LONGER = "no longer exists in GeoLens, so the layer is published as a new dataset"


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize(
    "gone, map_deleted",
    [(("parks",), False), (("parks", "lakes"), False), (("parks", "lakes"), True)],
)
def test_a_layer_whose_dataset_was_deleted_is_published_as_a_new_one(
    make_dialog, gone, map_deleted, mode
):
    dialog, server, layers = catalog_dialog(
        make_dialog, ("parks", "lakes"), mode, map_deleted=map_deleted
    )
    for name in gone:
        del server.live[f"{name}-key"]
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CONTINUE
    run_analyze(dialog)
    assert dialog.publish_allowed(), codes(dialog)
    rows = {m.layer for m in dialog.messages if NO_LONGER in m.message}
    assert rows == set(gone)
    publish(dialog)
    entries = sent_entries(applies(server)[0])
    for name in ("parks", "lakes"):
        assert ("publication" in entries[f"{name}-key"]) == (name in gone)
    # A question comes only where something is replaced, and names only that.
    kept = [n for n in ("parks", "lakes") if n not in gone]
    replaces = bool(kept) or (mode == "map" and not map_deleted)
    assert [info.datasets for info in asked] == ([kept] if replaces else [])
    stored = {
        layer.name(): identity.layer_entry(layer, SERVER)["dataset_id"]
        for layer in layers
    }
    for name in gone:
        assert stored[name].startswith("ds-job-")
    for name in kept:
        assert stored[name] == f"id-{name}-key"


@pytest.mark.parametrize("mode", ["map", "layer"])
def test_a_dataset_the_user_lost_access_to_is_never_copied(make_dialog, mode):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks", "lakes"), mode)
    server.hidden.add("parks-key")
    run_analyze(dialog)
    assert not dialog.publish_allowed()
    (row,) = [m for m in dialog.messages if m.layer == "parks"]
    assert "belongs to someone else now" in row.message
    assert "no copy is made" in row.message
    assert not any(NO_LONGER in m.message for m in dialog.messages)


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize("change", ["deleted", "back"])
def test_a_dataset_deleted_or_back_since_analyze_stops_the_publish(
    make_dialog, change, mode
):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks", "lakes"), mode)
    if change == "back":
        del server.live["parks-key"]
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    if change == "back":
        server.live["parks-key"] = "id-parks-key"
    else:
        del server.live["parks-key"]
    publish(dialog)
    assert not applies(server)
    (row,) = dialog.messages
    assert "after Analyze" in row.message and "Run Analyze again" in row.message
    assert not dialog.publish_allowed()
    run_analyze(dialog)
    publish(dialog)
    assert applies(server)


def test_a_dataset_deleted_during_the_uploads_says_to_analyze_again(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    server.on_upload = lambda: server.live.clear()
    publish(dialog)
    (row,) = [m for m in dialog.messages if m.code == "A021"]
    assert "publication.intent" not in row.message + row.fix
    assert "Run Analyze again" in row.fix
    server.on_upload = None
    run_analyze(dialog)
    assert dialog.publish_allowed()


def test_a_failed_read_at_publish_does_not_count_as_a_deletion(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    fail_detail(server, "/api/datasets/id-parks-key", 503)
    publish(dialog)
    assert "publication" not in applies(server)[0]["datasets"][0]


def run_fix(dialog, code):
    (row,) = [i for i, m in enumerate(dialog.messages) if m.code == code]
    dialog.messages_table.setCurrentCell(row, 0)
    assert dialog.fix_button.isEnabled()
    dialog.fix_button.click()
    settle(dialog)


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize("why", ["changed raster", "someone else's"])
def test_a_refused_layer_is_published_as_a_new_dataset_by_its_fix(
    make_dialog, mode, why
):
    dialog, server, (parks, lakes) = catalog_dialog(
        make_dialog, ("parks", "lakes"), mode
    )
    if why == "changed raster":
        server.rasters.add("parks-key")
    else:
        server.hidden.add("parks-key")
        entry = identity.layer_entry(parks, SERVER)
        identity.record_layer(parks, SERVER, {**entry, "visibility": "internal"})
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    assert not dialog.publish_allowed()
    run_fix(dialog, "A054" if why == "changed raster" else "A050")
    assert dialog.publish_allowed(), codes(dialog)
    warnings = [
        "This layer is published as a new dataset. The dataset published "
        "before stays in GeoLens."
    ]
    expected_prompts = []
    if why == "someone else's":
        warnings.append(
            "The original's groups are unavailable. By default, only the owner "
            "and administrators can open the new copy. Publish asks before "
            "sharing it with more people (your organization)."
        )
        before = f"last known access ({NOW['internal']})"
        expected_prompts.append([("parks", before, NOW["internal"])])
    rows = [m for m in dialog.messages if m.layer == "parks"]
    assert sorted(m.message for m in rows) == sorted(warnings)
    assert all(m.code == "A035" and m.severity == analyze.WARNING for m in rows)
    draft = sent_entries(server.manifests[-1])
    (new_key,) = set(draft) - {"lakes-key"}
    expected_level = "private" if why == "someone else's" else "internal"
    assert draft[new_key]["visibility"] == expected_level
    assert draft[new_key]["groups"] == []
    asked = []
    dialog.wider_prompt = lambda copies: asked.append(copies) or publish_module.WIDEN
    publish(dialog)
    assert asked == expected_prompts
    entries = sent_entries(applies(server)[0])
    assert set(entries) == {new_key, "lakes-key"}
    assert new_key != "parks-key" and "publication" in entries[new_key]
    assert entries[new_key]["visibility"] == "internal"
    assert entries[new_key]["groups"] == []
    stored = identity.layer_entry(parks, SERVER)
    assert stored["manifest_key"] == new_key
    assert stored["dataset_id"] != "id-parks-key"
    assert identity.layer_entry(lakes, SERVER)["dataset_id"] == "id-lakes-key"
    # From here on the layer updates the new dataset.
    server.live[new_key] = stored["dataset_id"]
    run_analyze(dialog)
    assert set(sent_entries(server.manifests[-1])) == {new_key, "lakes-key"}
    assert not any(m.layer == "parks" for m in dialog.messages)


@pytest.mark.parametrize("visible", [True, False])
def test_a_transferred_dataset_distinguishes_unavailable_groups_from_last_access(
    make_dialog, visible
):
    document = capabilities(scope="full")
    document["me"]["groups"].append({"id": OTHER_GROUP, "name": "Rangers"})
    dialog, server, (parks,) = catalog_dialog(
        make_dialog, ("parks",), "layer", document=document, hidden={"parks-key"}
    )
    entry = identity.layer_entry(parks, SERVER)
    identity.record_layer(
        parks,
        SERVER,
        {**entry, "visibility": "restricted", "sent": {"groups": [GROUP]}},
    )
    if visible:
        server.details[entry["dataset_id"]] = {
            "visibility": "restricted",
            "groups": None,
        }
    choose_level(dialog, "private")
    for row in range(dialog.groups_list.count()):
        item = dialog.groups_list.item(row)
        selected = item.data(Qt.ItemDataRole.UserRole) == OTHER_GROUP
        item.setCheckState(
            Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked
        )
    run_analyze(dialog)
    run_fix(dialog, "A050")
    asked = []
    dialog.wider_prompt = lambda copies: asked.append(copies) or publish_module.KEEP
    warnings = [m.message for m in dialog.messages if m.code == "A035"]
    publish(dialog)
    before = (
        "restricted (groups unavailable)"
        if visible
        else "last known access (Parks staff)"
    )
    assert asked == [[("parks", before, "Rangers")]]
    assert any("only the owner and administrators" in text for text in warnings)
    (sent,) = applies(server)[0]["datasets"]
    assert sent["key"] != "parks-key"
    assert sent["visibility"] == "private"
    assert sent["groups"] == []


@pytest.mark.parametrize("answer", [publish_module.WIDEN, publish_module.KEEP])
@pytest.mark.parametrize("fixed", ["A054", "A050"])
def test_a_fixed_item_opens_to_more_people_only_when_the_user_says_so(
    make_dialog, fixed, answer
):
    """A054 makes a new dataset for one layer, A050 here a new map."""
    dialog, server, _ = catalog_dialog(make_dialog, ("parks", "lakes"))
    choose_level(dialog, "public")
    if fixed == "A054":
        server.rasters.add("parks-key")
    else:
        server.map_refused = True
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    asked = []
    dialog.wider_prompt = lambda copies: asked.append(copies) or answer
    run_analyze(dialog)
    run_fix(dialog, fixed)
    publish(dialog)
    label = "parks" if fixed == "A054" else "Map: Town"
    assert asked == [[(label, "your organization", "everyone")]]
    first = applies(server)[0]
    if fixed == "A054":
        (sent,) = [e for e in first["datasets"] if e["title"] == "parks"]
    else:
        (sent,) = first["maps"]
    assert sent["key"] not in ("parks-key", "map-key")
    wide = answer == publish_module.WIDEN
    assert sent["visibility"] == ("public" if wide else "internal")


@pytest.mark.parametrize("explicit", [False, True])
def test_reopening_a_copy_does_not_grant_prefilled_map_groups(make_dialog, explicit):
    first, server, _ = as_new_dialog(
        make_dialog, ("private", []), "private", [GROUP], map_level="internal"
    )
    assert publish_as_new(first, answer=publish_module.KEEP)
    first.done(0)
    assert applies(server)[0]["datasets"][0]["groups"] == []
    assert applies(server)[1]["maps"][0]["groups"] == [GROUP]
    server.prior.update(visibility="restricted", groups=[{"id": GROUP}])
    dialog, _ = make_dialog(server)
    assert dialog.chosen_groups() == [GROUP]
    if explicit:
        item = dialog.groups_list.item(0)
        item.setCheckState(Qt.CheckState.Unchecked)
        item.setCheckState(Qt.CheckState.Checked)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    assert ("A056" in codes(dialog)) != explicit
    publish(dialog)
    for manifest in server.manifests[-3:-1]:
        (dataset,) = manifest["datasets"]
        assert dataset.get("groups", []) == ([GROUP] if explicit else [])
        if not explicit:
            assert "thumbnail" not in manifest["maps"][0]


@pytest.mark.parametrize("changed", [False, True])
def test_a_copy_kept_like_its_original_is_not_widened_by_the_next_publish(
    make_dialog, changed
):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",))
    choose_level(dialog, "public")
    dialog.wider_prompt = lambda copies: publish_module.KEEP
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    publish(dialog)
    entry = identity.layer_entry(parks, SERVER)
    server.live[entry["manifest_key"]] = entry["dataset_id"]
    before = len(applies(server))
    if changed:
        # Choosing the level again is a new wish.
        choose_level(dialog, "internal")
        choose_level(dialog, "public")
    run_analyze(dialog)
    rows = [m for m in dialog.messages if m.code == "A056"]
    assert bool(rows) != changed
    publish(dialog)
    sent = applies(server)[before]
    for entry in (*sent["datasets"], *sent["maps"]):
        assert entry.get("visibility", "internal") == (
            "public" if changed else "internal"
        )


def test_a_fix_followed_by_publish_as_new_makes_one_copy(make_dialog):
    dialog, server, (parks, lakes) = catalog_dialog(make_dialog, ("parks", "lakes"))
    server.rasters.add("parks-key")
    dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
    run_analyze(dialog)
    run_fix(dialog, "A054")
    publish(dialog)
    stored = [identity.layer_entry(layer, SERVER) for layer in (parks, lakes)]
    server.live.update({e["manifest_key"]: e["dataset_id"] for e in stored})
    run_analyze(dialog)
    keys = set(sent_entries(server.manifests[-1]))
    assert keys == {entry["manifest_key"] for entry in stored}


def test_a_layer_refused_by_the_publish_itself_has_the_same_fix(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks", "lakes"), "layer")
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    server.rasters.add("parks-key")
    publish(dialog)
    run_fix(dialog, "A054")
    assert dialog.publish_allowed(), codes(dialog)


def test_a_map_someone_else_owns_is_published_as_a_new_one_by_its_fix(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    server.map_refused = True
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    assert not dialog.publish_allowed()
    run_fix(dialog, "A050")
    assert dialog.publish_allowed(), codes(dialog)
    assert any("makes a new map" in m.message for m in dialog.messages)
    publish(dialog)
    sent = applies(server)[-1]["maps"][0]["key"]
    assert sent != "map-key"
    assert identity.map_entry(QgsProject.instance(), SERVER)["manifest_key"] == sent


def test_a_copy_does_not_take_over_the_dataset_its_original_gave_up(make_dialog):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",), "layer")
    copy = parks.clone()
    fresh = {}
    keys, copies = identity.assign_keys(
        [parks, copy], SERVER, fresh, unlinked={parks.id()}
    )
    assert "parks-key" not in keys.values() and len(set(keys.values())) == 2
    assert copies == {copy.id()}


def test_the_question_names_the_map_as_geolens_does(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    server.prior = {"id": MAP_ID, "visibility": "internal", "name": "Renamed there"}
    dialog.name_edit.setText("First draft")
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CANCEL
    run_analyze(dialog)
    dialog.name_edit.setText("  Typed here  ")
    dialog.publish()
    (info,), text = asked, summary_of(asked)
    assert (info.map_name, info.new_name) == ("Renamed there", "Typed here")
    assert 'Map: Renamed there, which will be called "Typed here"' in text
    dialog.name_edit.setText("Renamed there")
    dialog.publish()
    assert not asked[1].new_name
    assert not applies(server)


def edit_name_during_export(dialog, monkeypatch, name):
    export_task = publish_module.ExportTask

    def edit_during_export(*args):
        task = export_task(*args)
        monkeypatch.setattr(publish_module, "ExportTask", export_task)
        dialog.name_edit.setText(name)
        return task

    monkeypatch.setattr(publish_module, "ExportTask", edit_during_export)


@pytest.mark.parametrize(
    "typed, expected, catalog",
    [("   ", "Map", "QGIS project"), ("x" * 510, "x" * 255, "x" * 500)],
    ids=["blank", "long"],
)
def test_a_name_edited_during_export_is_saved_for_next_time(
    make_dialog, monkeypatch, typed, expected, catalog
):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CONTINUE
    run_analyze(dialog)
    dialog.name_edit.setText(typed)
    edit_name_during_export(dialog, monkeypatch, "Next draft")
    publish(dialog)
    first, retry = applies(server)
    assert "datasets" not in retry
    for sent in (first, retry):
        (entry,) = sent["maps"]
        assert entry["name"] == expected
        assert entry["key"] == "map-key"
        assert entry["layers"][0]["dataset_key"] == "parks-key"
        assert sent["catalog"]["title"] == catalog
    assert asked[0].new_name == expected
    assert dialog.jobs.tree.topLevelItem(0).text(0) == f"{expected} (work)"
    assert dialog.result_card.card.title == expected
    project = QgsProject.instance()
    assert identity.map_entry(project, SERVER)["name"] == expected
    assert identity.remembered_details(project, SERVER)["name"] == typed
    assert dialog.name_edit.text() == "Next draft"


def summary_of(asked):
    return publish_module.OverwriteDialog(asked[0], "GeoLens").summary.text()


def test_a_deleted_map_is_created_and_the_question_says_so(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",), map_deleted=True)
    dialog.name_edit.setText("Atlas")
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CONTINUE
    run_analyze(dialog)
    dialog.name_edit.setText("Town")
    assert any(
        "map this project was published to no longer exists" in m.message
        for m in dialog.messages
    )
    publish(dialog)
    text = summary_of(asked)
    assert "Map: Town" not in text and "It creates a new map: Town" in text
    assert applies(server)


@pytest.mark.parametrize("change", ["deleted", "back"])
def test_a_map_deleted_or_back_since_analyze_stops_the_publish(make_dialog, change):
    dialog, server, _ = catalog_dialog(
        make_dialog, ("parks",), map_deleted=change == "back"
    )
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    server.prior = (
        {"id": MAP_ID, "visibility": "internal"} if change == "back" else None
    )
    publish(dialog)
    assert not applies(server)
    assert "Run Analyze again" in dialog.messages[0].message


@pytest.mark.parametrize("datasets", [2, 60])
def test_the_compare_list_leaves_the_question_readable(qgis_app, datasets):
    names = [f"A layer with a rather long name {i}" for i in range(datasets)]
    info = publish_module.compare.Overwrite(
        map_name="Town",
        datasets=names,
        styling="replace_if_unedited",
        changes=[(publish_module.compare.REPLACED, name) for name in names],
    )
    dialog = publish_module.OverwriteDialog(info, "GeoLens")
    dialog.show()
    dialog.compare_button.setChecked(True)
    # As on a screen with no room for more.
    dialog.resize(420, 10)
    for _ in range(3):
        QgsApplication.processEvents()
    for label in (dialog.as_new_note,):
        assert label.height() >= label.heightForWidth(label.width())
    # The items scroll once they need more room than the dialog gives them.
    full = dialog.summary.heightForWidth(dialog.summary.width())
    assert dialog.summary.height() >= full
    assert dialog.scroll.height() >= min(full, publish_module.SUMMARY_HEIGHT)
    assert dialog.changes.height() >= publish_module.CHANGES_HEIGHT
    dialog.close()


@pytest.mark.parametrize("raster", [True, False])
def test_a_file_too_large_names_both_sizes_and_fitting_advice(
    make_dialog, tmp_path, raster
):
    if raster:
        QgsProject.instance().addMapLayer(geotiff(tmp_path / "trails.tif"))
    else:
        point_layer("trails")
    document = capabilities()
    document["upload"]["max_file_size_bytes"] = 200
    dialog, _ = make_dialog(FakeServer(document=document))
    run_analyze(dialog)
    (row,) = [m for m in dialog.messages if m.code == "A010"]
    assert row.message.endswith("The server accepts 200 bytes at most.")
    size = row.message.removeprefix("The file to upload is ").split(". The")[0]
    assert size.endswith(("bytes", "KiB")) and size != "200 bytes"
    assert ("raster" in row.fix) == raster and ("features" in row.fix) != raster


def fill(dialog, **fields):
    dialog.name_edit.setText(fields.get("name", "Town"))
    dialog.summary_edit.setPlainText(fields.get("description", ""))
    dialog.tags_edit.setText(fields.get("tags", ""))
    dialog.collection_combo.setCurrentText(fields.get("collection", ""))


TYPED = {
    "name": "Town",
    "description": "For the council",
    "tags": "alpha, c-only",
    "collection": "Brand new",
}


def without_upload(entry):
    entry = json.loads(json.dumps(entry))
    entry.pop("publication", None)
    entry["sources"][0].pop("uri")
    return entry


@pytest.mark.parametrize("mode", ["map", "layer"])
def test_a_reopened_dialog_repeats_what_was_published(make_dialog, tmp_path, mode):
    # A publish key may replace no raster, so an entry that changes by itself
    # stops the publish of one that didn't change.
    raster = geotiff(tmp_path / "terrain.tif")
    QgsProject.instance().addMapLayer(raster)
    layers = [raster] if mode == "layer" else None
    server = CatalogServer({})
    if mode == "map":
        notes = point_layer("notes")
    dialog, _ = make_dialog(server, mode=mode, layers=layers)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    fill(dialog, **TYPED)
    choose_level(dialog, "internal")
    if mode == "map":
        dialog.in_map[notes.id()].setChecked(False)
    run_analyze(dialog)
    publish(dialog)
    (first,) = applies(server)[0]["datasets"]
    server.live[first["key"]] = identity.layer_entry(raster, SERVER)["dataset_id"]
    server.prior = {
        "id": MAP_ID,
        "visibility": "internal",
        "name": "Town",
        "description": "For the council",
    }
    again, _ = make_dialog(server, mode=mode, layers=layers)
    assert again._fields() == TYPED
    if mode == "map":
        assert [layer.name() for layer in again._included()] == ["terrain"]
    run_analyze(again)
    (second,) = server.manifests[-1]["datasets"]
    assert without_upload(second) == without_upload(first)


def test_a_map_renamed_in_geolens_keeps_that_name(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    assert dialog.name_edit.text() == "Town"
    server.prior = {
        "id": MAP_ID,
        "visibility": "internal",
        "name": "Renamed there",
        "description": "Written there",
    }
    again, _ = make_dialog(server)
    assert again.name_edit.text() == "Renamed there"
    assert again.summary_edit.toPlainText() == "Written there"
    run_analyze(again)
    (entry,) = server.manifests[-1]["maps"]
    assert (entry["name"], entry["description"]) == ("Renamed there", "Written there")


def test_a_name_typed_before_the_server_answers_stays(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    server.prior = {"id": MAP_ID, "visibility": "internal", "name": "Renamed there"}
    # Read again, as when the dialog opens, with a name typed meanwhile.
    dialog._connection_chosen()
    dialog.name_edit.setText("Typed meanwhile")
    settle(dialog)
    assert dialog.name_edit.text() == "Typed meanwhile"


def test_each_server_shows_its_own_fields(make_dialog):
    QgsProject.instance().setTitle("Project title")
    save_connection(SavedConnection("staging", STAGING, ""))
    parks, _lakes = point_layer("parks"), point_layer("lakes")
    server = CatalogServer({})
    dialog, _ = make_dialog(server)
    combo = dialog.connection_combo

    def switch(name):
        combo.setCurrentIndex(combo.findText(name))
        settle(dialog)

    fill(dialog, **TYPED)
    dialog.in_map[parks.id()].setChecked(False)
    choose_level(dialog, "internal")
    run_analyze(dialog)
    publish(dialog)
    assert dialog.result_card is not None
    first = combo.currentText()
    switch("staging")
    # Nothing was published there: the project's own values, and nothing said
    # about the other server.
    project_values = {
        "name": "Project title",
        "description": "",
        "tags": "",
        "collection": "",
    }
    assert dialog._fields() == project_values
    assert "Result" not in tab_titles(dialog) and "Messages" not in tab_titles(dialog)
    dialog.tags_edit.setText("b-only")
    switch(first)
    assert dialog._fields() == TYPED
    dialog.tags_edit.setText("not used yet")
    switch("staging")
    assert dialog._fields() == {**project_values, "tags": "b-only"}
    switch(first)
    assert dialog._fields() == {**TYPED, "tags": "not used yet"}
    assert not dialog.in_map[parks.id()].isChecked()


def test_a_publish_that_ends_on_another_server_is_not_shown_here(make_dialog):
    save_connection(SavedConnection("staging", STAGING, ""))
    point_layer("parks")
    server = CatalogServer({})
    dialog, _ = make_dialog(server)
    fill(dialog, **TYPED)
    choose_level(dialog, "internal")
    run_analyze(dialog)
    server.stuck.add("job-2")
    dialog.publish()
    wait_for(lambda: dialog.jobs.runs and dialog.jobs.runs[0].jobs)
    combo = dialog.connection_combo
    combo.setCurrentIndex(combo.findText("staging"))
    server.stuck.clear()
    wait_for(lambda: dialog.jobs.runs[0].status != "running")
    settle(dialog)
    assert dialog.result_card is None
    assert "ended. See GeoLens Jobs" in dialog.status.text()
    assert dialog.tags_edit.text() == ""
    combo.setCurrentIndex(combo.findText("work"))
    settle(dialog)
    assert dialog._fields() == TYPED


def test_a_failed_upload_keeps_the_other_servers_draft(make_dialog):
    save_connection(SavedConnection("staging", STAGING, ""))
    point_layer("parks")
    dialog, server = make_dialog(CatalogServer({}))
    fill(dialog, **TYPED)
    choose_level(dialog, "internal")
    run_analyze(dialog)
    reached, resume = threading.Event(), threading.Event()

    def fail_upload():
        reached.set()
        resume.wait(20)  # test-wait: switch servers before the upload fails
        raise URLError("connection reset")

    server.on_upload = fail_upload
    dialog.publish()
    combo = dialog.connection_combo
    try:
        wait_for(reached.is_set)
        combo.setCurrentIndex(combo.findText("staging"))
    finally:
        resume.set()
    settle(dialog)
    assert not applies(server)
    assert not identity.remembered_details(QgsProject.instance(), SERVER)
    assert dialog.tags_edit.text() == ""
    combo.setCurrentIndex(combo.findText("work"))
    settle(dialog)
    assert dialog._fields() == TYPED


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize("during", ["stay", "away", "back"])
def test_edits_during_publish_stay_in_the_dialog(make_dialog, mode, during):
    save_connection(SavedConnection("staging", STAGING, ""))
    parks = point_layer("parks")
    layers = [parks] if mode == "layer" else None
    dialog, server = make_dialog(CatalogServer({}), mode=mode, layers=layers)
    fill(dialog, **TYPED)
    choose_level(dialog, "internal")
    run_analyze(dialog)
    server.stuck.add("job-2")
    dialog.publish()
    combo = dialog.connection_combo
    # Clearing a field restores its pre-publish value, but is still an edit.
    later = {**TYPED, "tags": "later", "description": "", "collection": "Parks"}
    try:
        wait_for(lambda: dialog.jobs.runs and dialog.jobs.runs[0].jobs)
        fill(dialog, **later)
        if during != "stay":
            combo.setCurrentIndex(combo.findText("staging"))
            if during == "back":
                combo.setCurrentIndex(combo.findText("work"))
    finally:
        server.stuck.clear()
    settle(dialog)
    combo.setCurrentIndex(combo.findText("staging"))
    settle(dialog)
    assert dialog.tags_edit.text() == ""
    combo.setCurrentIndex(combo.findText("work"))
    settle(dialog)
    assert dialog._fields() == later
    again, _ = make_dialog(server, mode=mode, layers=layers)
    assert again._fields() == TYPED


def interrupt_layer_copy(dialog, server, *, away, partial):
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    reached, resume = threading.Event(), threading.Event()
    answer = server.response

    def during_apply(manifest):
        if not manifest["dry_run"]:
            reached.set()
            resume.wait(20)  # test-wait: choose the server shown at completion
            if not partial:
                dialog._publish_task.cancel()
        return answer(manifest)

    server.response = during_apply
    if partial:
        server.job_status["job-4"] = "failed"
    combo = dialog.connection_combo
    dialog.publish()
    try:
        wait_for(reached.is_set)
        if away:
            combo.setCurrentIndex(combo.findText("staging"))
    finally:
        resume.set()
    settle(dialog)
    outcome = dialog.jobs.runs[0].outcome
    server.response = answer
    assert outcome.took_something
    assert outcome.datasets[-1].state == (
        publish_run.FAILED if partial else publish_run.PENDING
    )


@pytest.mark.parametrize("away", [True, False])
@pytest.mark.parametrize("partial", [False, True])
def test_a_layer_copy_keeps_details_missing_from_the_project(
    make_dialog, away, partial
):
    save_connection(SavedConnection("staging", STAGING, ""))
    names = ("parks", "lakes") if partial else ("parks",)
    dialog, server, layers = catalog_dialog(make_dialog, names, mode="layer")
    expected = {**TYPED, "name": ""} if partial else TYPED
    fill(dialog, **expected)
    interrupt_layer_copy(dialog, server, away=away, partial=partial)
    combo = dialog.connection_combo
    remembered = [
        identity.layer_entry(layer, SERVER).get("details") for layer in layers
    ]
    assert sum(bool(details) for details in remembered) == (1 if partial else 0)
    combo.setCurrentIndex(combo.findText("staging"))
    settle(dialog)
    assert dialog.tags_edit.text() == ""
    combo.setCurrentIndex(combo.findText("work"))
    settle(dialog)
    assert dialog._fields() == expected


@pytest.mark.parametrize("switch", ["stay", "during", "after"])
def test_a_partial_copy_retries_explicitly_cleared_fields(make_dialog, switch):
    save_connection(SavedConnection("staging", STAGING, ""))
    dialog, server, layers = catalog_dialog(make_dialog, ("parks", "lakes"), "layer")
    for layer in layers:
        details = {
            "tags": "old",
            "description": "Old description",
            "collection": {"id": "c1"},
            "collection_name": "Parks",
            "of": publish_module.layer_words(layer),
        }
        entry = identity.layer_entry(layer, SERVER)
        identity.record_layer(layer, SERVER, {**entry, "details": details})
    dialog._connection_chosen()
    settle(dialog)
    assert dialog.tags_edit.text() == "old"
    fill(dialog, name="")
    interrupt_layer_copy(dialog, server, away=switch == "during", partial=True)
    for layer in layers:
        entry = identity.layer_entry(layer, SERVER)
        server.live[entry["manifest_key"]] = entry["dataset_id"]
    combo = dialog.connection_combo
    if switch == "after":
        combo.setCurrentIndex(combo.findText("staging"))
        settle(dialog)
    combo.setCurrentIndex(combo.findText("work"))
    settle(dialog)

    # A new dialog has no draft. Its untouched mixed fields keep each layer's values.
    fresh, _ = make_dialog(server, mode="layer", layers=layers)
    run_analyze(fresh)
    own = [told(entry)[1:] for entry in server.manifests[-1]["datasets"]]
    assert (None, None, None) in own
    assert ("Old description", ["old"], {"id": "c1"}) in own
    fresh.done(0)

    go_on(dialog, "internal", publish_module.KEEP)
    _, retry = applies(server)
    retried = [told(entry)[1:] for entry in retry["datasets"]]
    assert retried == [(None, None, None)] * 2


@pytest.mark.parametrize(
    "case",
    ["during", "after", "stay", "untouched", "revert", "copy export", "copy cancelled"],
)
def test_a_cancelled_update_keeps_the_unwritten_map_draft(
    make_dialog, monkeypatch, case
):
    save_connection(SavedConnection("staging", STAGING, ""))
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    project = QgsProject.instance()
    previous = {"name": "Town", "description": ""}
    identity.remember_details(project, SERVER, previous)
    server.prior.update(name="Town online", description="Online description")
    dialog._connection_chosen()
    settle(dialog)
    expected = (
        previous
        if case == "revert"
        else {
            "name": "Proposed plan",
            "description": "For review",
        }
    )
    if case != "untouched":
        fill(dialog, **expected)
    copy = case in ("copy export", "copy cancelled")
    choice = publish_module.AS_NEW if copy else publish_module.CONTINUE
    dialog.overwrite_prompt = lambda info: choice
    run_analyze(dialog)
    if case == "copy export":
        edit_name_during_export(dialog, monkeypatch, "Town online")
    server.stuck.add("job-2")
    dialog.publish()
    combo = dialog.connection_combo
    try:
        wait_for(lambda: dialog.jobs.runs and dialog.jobs.runs[0].jobs)
        if case == "during":
            combo.setCurrentIndex(combo.findText("staging"))
        dialog.cancel_running()
        settle(dialog)
    finally:
        server.stuck.clear()
    outcome = dialog.jobs.runs[0].outcome
    assert outcome.cancelled and outcome.took_something and not outcome.map_written
    if case == "copy cancelled":
        dialog.name_edit.setText("Town online")
    if copy:
        expected["name"] = "Town online"
    if case == "untouched":
        expected = {"name": "Renamed online", "description": "Edited online"}
        server.prior.update(expected)
    if case != "stay":
        combo.setCurrentIndex(combo.findText("staging"))
        settle(dialog)
        combo.setCurrentIndex(combo.findText("work"))
        settle(dialog)
    run_analyze(dialog)
    (entry,) = server.manifests[-1]["maps"]
    assert {key: entry.get(key, "") for key in expected} == expected
    remembered = identity.remembered_details(project, SERVER)
    if copy:
        assert identity.map_entry(project, SERVER)["map_id"] == MAP_ID
        assert entry["key"] == applies(server)[0]["maps"][0]["key"] != "map-key"
        assert remembered["name"] == "Proposed plan"
    else:
        assert {key: remembered[key] for key in previous} == previous


def test_a_collection_renamed_in_geolens_is_still_the_one_sent(make_dialog):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",))
    identity.remember_details(
        QgsProject.instance(),
        SERVER,
        {"collection": {"id": "c1"}, "collection_name": "Old name"},
    )
    again, _ = make_dialog(server)
    assert again.collection_combo.currentText() == "Parks"
    assert again.collection() == {"id": "c1"}
    again.collection_combo.setCurrentText("Another")
    assert again.collection() == {"name": "Another"}


@pytest.mark.parametrize("mode", ["map", "layer"])
def test_publish_as_new_is_there_when_publish_is_off(make_dialog, mode):
    dialog, server, layers = catalog_dialog(make_dialog, ("parks", "lakes"), mode)
    server.rasters.update(server.live)
    run_analyze(dialog)
    assert not dialog.publish_allowed()
    assert dialog.as_new_box.isEnabled() and not dialog.as_new_box.isChecked()
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    assert dialog.publish_allowed(), codes(dialog)
    new = [m.message for m in dialog.messages if "new" in m.message]
    assert len(new) == 1 and "published before stay in GeoLens" in new[0]
    asked = []
    dialog.overwrite_prompt = asked.append
    publish(dialog)
    assert asked == []
    keys = set(sent_entries(applies(server)[0]))
    assert len(keys) == 2 and not keys & set(server.live)
    # The next publish updates the new items.
    assert not dialog.as_new_box.isChecked()
    assert {identity.layer_entry(x, SERVER)["manifest_key"] for x in layers} == keys


@pytest.mark.parametrize("how", ["question", "box", "map fix"])
@pytest.mark.parametrize(
    "end", ["upload refused", "answer lost", "cancelled", "job failed", "dialog closed"]
)
def test_an_unfinished_publish_as_new_goes_on_with_the_same_new_items(
    make_dialog, tmp_path, how, end
):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",))
    project = QgsProject.instance()
    answers = {"question": publish_module.AS_NEW}
    dialog.overwrite_prompt = lambda info: answers.get(how, publish_module.CONTINUE)
    if how == "box":
        dialog.as_new_box.setChecked(True)
    if how == "map fix":
        server.map_refused = True
    run_analyze(dialog)
    if how == "map fix":
        run_fix(dialog, "A050")
        server.map_refused = False
    assert dialog.publish_allowed(), codes(dialog)
    project.setDirty(False)
    sound = type(server)
    if end == "upload refused":
        fail_detail(server, "/api/ingest/upload", 503)
        fail_detail(server, "/api/ingest/upload/presign", 503)
    elif end == "answer lost":
        # Only a conditional create can safely reuse a key with no reply.
        server.document["publish_create_only"] = True

        def hang_up():
            def lose(self, request, timeout=0):
                answer = sound.__call__(self, request, timeout)
                if applies(self):
                    raise URLError("connection reset")
                return answer

            server.__class__ = type("Lost", (sound,), {"__call__": lose})

        server.on_upload = hang_up
    elif end == "job failed":
        server.job_status["job-2"] = "failed"
    else:
        server.stuck.update({"job-2", "job-3"})
    dialog.publish()
    if end in ("cancelled", "dialog closed"):
        wait_for(lambda: dialog.jobs.runs and dialog.jobs.runs[0].jobs)
    if end == "cancelled":
        dialog.cancel_running()
    if end != "dialog closed":
        settle(dialog)
    else:
        dialog.jobs.runs[0].task.cancel()
    # QGIS asks to save the project, so the new items outlast the program.
    assert project.isDirty()
    dialog.done(0)
    wait_for(lambda: dialog.jobs.runs[0].status != "running")
    server.__class__ = sound
    server.on_upload = None
    server.stuck.clear()
    server.job_status.clear()
    sent = [
        m
        for m in server.manifests
        if "datasets" in m and m["maps"][0]["key"] != "map-key"
    ]
    again, _ = make_dialog(server)
    choose_level(again, "internal")
    again.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(again)
    before = len(applies(server))
    publish(again)
    next_sent = applies(server)[before]
    assert next_sent["maps"][0]["key"] != "map-key"
    keys = set(sent_entries(next_sent))
    if how != "map fix":
        assert "parks-key" not in keys
    if end != "upload refused":
        assert next_sent["maps"][0]["key"] == sent[-1]["maps"][0]["key"]
        assert keys == set(sent_entries(sent[-1]))
    if end == "answer lost":
        assert next_sent["maps"][0]["create_only"] is True
        assert all(
            ("create_only" in entry) == (entry["key"] != "parks-key")
            for entry in next_sent["datasets"]
        )
    # Done: from here on the project names the new map and updates it.
    done = identity.map_entry(project, SERVER)["manifest_key"]
    assert done == next_sent["maps"][0]["key"]
    last, _ = make_dialog(server)
    assert not last.as_new_box.isChecked()
    run_analyze(last)
    assert server.manifests[-1]["maps"][0]["key"] == done


def stop_publish(dialog, server, jobs, monkeypatch, end="cancelled"):
    """Publish and end it by `end` while GeoLens still writes `jobs`, how many
    of the last layers' data."""
    done = len(dialog.jobs.runs)
    if end == "waiting stopped":
        monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0.5)
    first = len(server.uploads) + 1
    count = len(dialog._included())
    ids = [f"job-{n}" for n in range(first, first + count)]
    if end == "job failed":
        server.job_status.update({job: "failed" for job in ids[count - jobs :]})
    else:
        server.stuck.update(ids[count - jobs :])
    assert dialog.publish_allowed(), codes(dialog)
    dialog.publish()
    if end == "cancelled":
        wait_for(
            lambda: len(dialog.jobs.runs) > done
            and len([j for j in dialog.jobs.runs[0].jobs.values() if j.ended])
            == count - jobs
            and dialog.jobs.runs[0].jobs
        )
        dialog.cancel_running()
    settle(dialog)
    monkeypatch.undo()
    server.stuck.clear()
    server.job_status.clear()


@pytest.mark.parametrize("cancel", [True, False])
def test_a_pending_layer_copy_points_to_jobs_before_retrying(
    make_dialog, monkeypatch, cancel
):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",), mode="layer")
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    if cancel:
        answer = server.response

        def cancel_during_apply(manifest):
            if not manifest["dry_run"]:
                dialog._publish_task.cancel()
            return answer(manifest)

        server.response = cancel_during_apply
    else:
        monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    (run,) = dialog.jobs.runs
    assert run.outcome.cancelled == cancel
    assert run.outcome.datasets[0].state == publish_run.PENDING
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"
    (sent,) = applies(server)[0]["datasets"]
    assert identity.new_items(QgsProject.instance(), SERVER)[parks.id()] == sent["key"]
    text = dialog.status.text()
    assert "Published to" not in text and "Nothing was published" not in text
    assert "Check GeoLens Jobs before publishing again" in text
    assert "Save the project" in text and "updates these items" not in text
    top = dialog.jobs.tree.topLevelItem(0)
    assert top.text(1) == ("cancelled" if cancel else "still being written")
    assert top.child(0).text(1) == "queued"


def stopped_layer_copy(make_dialog, monkeypatch, level):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",), mode="layer")
    server.details["id-parks-key"] = {"visibility": level, "groups": []}
    choose_level(dialog, "private")
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    stop_publish(dialog, server, 1, monkeypatch)
    (sent,) = applies(server)[0]["datasets"]
    key = sent["key"]
    assert key != "parks-key" and sent["visibility"] == "private"
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"

    # GeoLens finished writing the copy after QGIS stopped waiting.
    server.live[key] = "ds-job-2"
    return dialog, server, parks, key


@pytest.mark.parametrize("end", ["stopped", "complete", "job failed", "refused"])
def test_publish_as_new_checks_an_accepted_copy_before_analyze(
    request, monkeypatch, end
):
    open_dialog = request.getfixturevalue("make_dialog")
    if end == "stopped":
        first, server, parks, key = stopped_layer_copy(
            open_dialog, monkeypatch, "internal"
        )
    else:
        first, server, (parks,) = catalog_dialog(open_dialog, ("parks",), mode="layer")
        choose_level(first, "private")
        first.as_new_box.click()
        run_analyze(first)
        if end == "job failed":
            stop_publish(first, server, 1, monkeypatch, end)
        else:
            if end == "refused":
                server.apply_status = 422
            publish(first)
            server.apply_status = None
        key = applies(server)[0]["datasets"][0]["key"]
        if end == "complete":
            server.live[key] = identity.layer_entry(parks, SERVER)["dataset_id"]
    first.done(0)
    project = QgsProject.instance()
    assert identity.new_items(project, SERVER)[parks.id()] == key
    assert f"dataset:{key}" not in identity.unconfirmed(project, SERVER)
    linked = identity.layer_entry(parks, SERVER)
    assert linked["manifest_key"] == (key if end == "complete" else "parks-key")

    again, _ = open_dialog(server)
    assert again.sharing().level == "internal"
    again.as_new_box.click()
    asked = go_on(again, "internal", publish_module.KEEP)
    (sent,) = applies(server)[1]["datasets"]
    assert sent["key"] not in {key, "parks-key"}
    if end in ("stopped", "complete"):
        audience = "unknown" if end == "stopped" else NOW["private"]
        assert asked == [[("parks", audience, NOW["internal"])]]
        assert sent["visibility"] == "private"
    else:
        assert asked == []
        assert sent["visibility"] == "internal"


def match_preview(server, action):
    """Skip or hold the analyzed entry. Changed inputs queue an update."""
    preview = None

    def answer(manifest):
        nonlocal preview
        response = server.answer(manifest)
        (entry,) = manifest["datasets"]
        inputs = (
            without_upload(entry),
            entry.get("publication"),
            manifest.get("public_fallback"),
        )
        if preview is None:
            assert manifest["dry_run"]
            preview = inputs
        if inputs == preview:
            (result,) = response["results"]
            result["action"] = action
            if action == "blocked":
                result.update(
                    job_id="held-job",
                    run_id="held-run",
                    review_reasons=["destructive_schema_change"],
                )
        return response

    server.response = answer


@pytest.mark.parametrize("action", ["create", "update", "skip", "blocked"])
def test_quota_counts_only_creates_under_reserved_keys(
    make_dialog, monkeypatch, action
):
    dialog, server, _, key = stopped_layer_copy(make_dialog, monkeypatch, "private")
    server.document["me"]["remaining_dataset_quota"] = 0
    if action == "create":
        del server.live[key]
    elif action in ("skip", "blocked"):
        match_preview(server, action)
    run_analyze(dialog)
    assert server.manifests[-1]["dry_run"]
    assert ("A012" in codes(dialog)) == (action == "create")
    assert dialog.publish_allowed() == (action != "create")
    if action == "update":
        dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
        publish(dialog)
        assert "A012" in codes(dialog) and len(applies(server)) == 1
    elif action in ("skip", "blocked"):
        dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
        if action == "blocked":
            assert "A051" in codes(dialog)
        publish(dialog)
        assert applies(server)[1]["datasets"][0]["key"] == key
        if action == "blocked":
            (held,) = dialog.jobs.runs[0].outcome.datasets
            assert held.state == publish_run.HELD
            assert held.dataset_id == server.live[key]


@pytest.mark.parametrize(
    "choice", [publish_module.CANCEL, publish_module.CONTINUE, publish_module.AS_NEW]
)
def test_a_held_copy_warns_before_upload_after_another_publish(
    make_dialog, monkeypatch, choice
):
    dialog, server, parks, key = stopped_layer_copy(make_dialog, monkeypatch, "private")
    server.document["publish_create_only"] = True
    match_preview(server, "blocked")
    run_analyze(dialog)
    assert "A051" in codes(dialog)
    analyzed = list(server.uploads)
    (first,) = applies(server)

    # Another session published different data under this key without changing
    # sharing. Apply would update the copy even with the same inputs as Analyze.
    server.response = server.answer
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or choice
    publish(dialog)
    if choice == publish_module.CANCEL:
        assert server.uploads == analyzed and applies(server) == [first]
        assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"
        assert identity.new_items(QgsProject.instance(), SERVER)[parks.id()] == key
    else:
        (sent,) = applies(server)[1]["datasets"]
        if choice == publish_module.CONTINUE:
            assert sent["key"] == key and "create_only" not in sent
        else:
            assert sent["key"] not in {"parks-key", key} and sent["create_only"] is True
        assert dialog.jobs.runs[0].outcome.datasets[0].state == publish_run.PUBLISHED
    assert len(asked) == 1
    summary = summary_of(asked)
    assert "Data: parks" in summary and "may overwrite edits" in summary
    assert "replaces or updates" not in summary


@pytest.mark.parametrize("level", ["private", "public"])
def test_held_copy_checks_only_the_fallback_sent(make_dialog, monkeypatch, level):
    dialog, server, _, key = stopped_layer_copy(make_dialog, monkeypatch, level)
    server.document["me"]["remaining_dataset_quota"] = 0
    server.details[server.live[key]]["visibility"] = level
    choose_level(dialog, level)
    match_preview(server, "blocked")
    run_analyze(dialog)
    assert "A051" in codes(dialog)
    preview = server.manifests[-1]
    assert preview["datasets"][0]["visibility"] == level
    assert "public_fallback" not in preview
    dialog.public_fallback.setChecked(True)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    publish(dialog)
    if level == "private":
        assert "public_fallback" not in applies(server)[1]
        assert dialog.jobs.runs[0].outcome.datasets[0].state == publish_run.HELD
        return

    assert len(applies(server)) == 1
    assert "Run Analyze again." in dialog.messages[0].message
    run_analyze(dialog)
    assert "A051" not in codes(dialog)
    publish(dialog)
    assert applies(server)[1]["public_fallback"] == "internal"


@pytest.mark.parametrize("change", ["sharing", "source"])
def test_changed_held_copy_needs_a_new_overwrite_check(
    make_dialog, monkeypatch, change
):
    dialog, server, parks, key = stopped_layer_copy(
        make_dialog, monkeypatch, "internal"
    )
    server.document["me"]["remaining_dataset_quota"] = 0
    assert server.details[server.live[key]]["visibility"] == "private"
    match_preview(server, "blocked")
    run_analyze(dialog)
    assert "A051" in codes(dialog)
    wider, asked = [], []
    dialog.wider_prompt = lambda copies: wider.append(copies) or publish_module.WIDEN
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CONTINUE
    if change == "sharing":
        choose_level(dialog, "internal")
    else:
        fid = next(parks.getFeatures()).id()
        assert parks.dataProvider().changeAttributeValues({fid: {0: "renamed"}})
    publish(dialog)
    assert len(applies(server)) == 1
    assert not dialog.publish_allowed()
    assert "Run Analyze again." in dialog.messages[0].message
    assert len(wider) == (1 if change == "sharing" else 0)

    run_analyze(dialog)
    assert "A051" not in codes(dialog)
    asked.clear()
    publish(dialog)
    (warning,) = asked
    assert warning.datasets == ["parks"]
    (sent,) = applies(server)[1]["datasets"]
    assert sent["key"] == key
    if change == "sharing":
        assert len(wider) == 2
        assert sent["visibility"] == "internal"
    else:
        assert (
            sent["sources"][0]["checksum"]
            != applies(server)[0]["datasets"][0]["sources"][0]["checksum"]
        )


@pytest.mark.parametrize(
    "choice", [publish_module.CANCEL, publish_module.CONTINUE, publish_module.AS_NEW]
)
def test_a_copy_finished_after_cancellation_warns_before_overwrite(
    make_dialog, monkeypatch, choice
):
    dialog, server, parks, key = stopped_layer_copy(make_dialog, monkeypatch, "private")
    assert parks.startEditing()
    change_value(parks)
    assert parks.commitChanges()
    run_analyze(dialog)
    assert "A053" not in codes(dialog)
    notes = [(m.layer, m.message) for m in dialog.messages if m.code == "A035"]
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or choice
    publish(dialog)
    assert [info.datasets for info in asked] == [["parks"]]
    assert notes == [("parks", "Data replaced or sharing updated")]
    if choice == publish_module.CANCEL:
        assert len(applies(server)) == 1
        assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"
        assert identity.new_items(QgsProject.instance(), SERVER)[parks.id()] == key
        return
    (again,) = applies(server)[1]["datasets"]
    assert again["visibility"] == "private"
    if choice == publish_module.CONTINUE:
        assert again["key"] == key
    else:
        assert again["key"] not in {"parks-key", key}
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == again["key"]


def lost_map_copy(make_dialog, level=None, *, recreate=False):
    """Lose the reply to a first publish, a new copy or a same-key recreation."""
    roads = point_layer("roads")
    roads.setCustomProperty("geolens/dataset_id", "roads-id")
    roads.setCustomProperty("geolens/server", SERVER)
    maps = {}
    if recreate:
        identity.remember_sharing(QgsProject.instance(), SERVER, level, [])
        dialog, server, _ = catalog_dialog(make_dialog, (), map_deleted=True)
    elif level is None:
        dialog, server = make_dialog(CatalogServer({}))
    else:
        dialog, server, _ = catalog_dialog(make_dialog, ())
        server.prior.update(name="Original", visibility=level, groups=[])
        maps["map-key"] = MAP_ID
    copy_id = "3c6227ea-b31d-48db-97f3-d5c12525b384"
    fresh_id = "7f0b3607-95b1-41f9-9f64-83c487b2b369"

    def answer(manifest):
        original = server.prior
        response = server.answer(manifest)
        server.prior = original
        (result,) = response["maps"]
        if result["action"] == "error":
            return response
        key = result["map_key"]
        result["action"] = "update" if key in maps else "create"
        result["map_id"] = maps.get(key)
        if not manifest["dry_run"]:
            if copy_id not in maps.values():
                maps[key] = copy_id
                server.map_details[copy_id] = {"visibility": "private", "groups": []}
                raise URLError("connection reset")
            result["map_id"] = maps.setdefault(key, fresh_id)
        return response

    server.response = answer
    choose_level(dialog, "private")
    if level is not None and not recreate:
        dialog.as_new_box.setChecked(True)
    dialog.name_edit.setText("Copy")
    dialog.summary_edit.setPlainText("First version")
    dialog.overwrite_prompt = lambda info: pytest.fail("The copy is new")
    run_analyze(dialog)
    publish(dialog)
    (first,) = applies(server)
    assert not first.get("datasets")
    (created,) = first["maps"]
    assert created["visibility"] == "private"
    assert created["description"] == "First version"
    key = created["key"]
    project = QgsProject.instance()
    assert maps[key] == copy_id
    if recreate:
        assert key == "map-key"
        assert identity.map_entry(project, SERVER)["map_id"] == MAP_ID
        assert "" not in identity.new_items(project, SERVER)
    else:
        assert key != "map-key"
        assert identity.map_entry(project, SERVER).get("map_id") == maps.get("map-key")
        assert identity.new_items(project, SERVER)[""] == key
    dialog.done(0)
    return server, maps, key


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize("linked", [False, True])
def test_publish_as_new_before_analyze_keeps_a_lost_first_publish_private(
    request, mode, linked
):
    open_dialog = request.getfixturevalue("make_dialog")
    project = QgsProject.instance()
    if mode == "map":
        server, _, original = lost_map_copy(open_dialog, "internal" if linked else None)
        item, collection, label = "", "maps", "Map: Copy"
    else:
        roads = point_layer("roads")
        server = CatalogServer({})
        if linked:
            published(roads, "roads-key")
            server.live["roads-key"] = "id-roads-key"
        first, _ = open_dialog(server, mode="layer", layers=[roads])
        first.as_new_box.setChecked(linked)
        choose_level(first, "private")
        run_analyze(first)
        server.apply_status = 504
        publish(first)
        first.done(0)
        server.apply_status = None
        item, collection, label = roads.id(), "datasets", "roads"
        original = applies(server)[0]["datasets"][0]["key"]
        server.live[original] = "roads-id"
        server.details["roads-id"] = {"visibility": "private", "groups": []}

    def entry():
        if item:
            return identity.layer_entry(project.mapLayer(item), SERVER)
        return identity.map_entry(project, SERVER)

    before = entry()
    assert (
        bool(before) == linked and identity.new_items(project, SERVER)[item] == original
    )
    assert original != before.get("manifest_key")
    # A linked layer enables the checkbox even though it won't be uploaded.
    parks = point_layer("parks")
    published(parks, "parks-key")
    server.live["parks-key"] = "id-parks-key"
    server.details["id-parks-key"] = {"visibility": "private", "groups": []}
    server.document["publish_create_only"] = True

    def reopen():
        dialog, _ = open_dialog(server)
        dialog.name_edit.setText("Copy")
        dialog.in_map[parks.id()].setChecked(False)
        return dialog

    dialog = reopen()
    assert dialog.as_new_box.isEnabled() and not dialog.as_new_box.isChecked()
    dialog.as_new_box.click()
    if linked and mode == "map":
        assert dialog.sharing().level == "internal"
    else:
        choose_level(dialog, "internal")
    run_analyze(dialog)
    (draft,) = server.manifests[-1][collection]
    assert draft["visibility"] == "private"
    server.apply_status = 504
    asked = []
    dialog.overwrite_prompt = lambda info: pytest.fail("The copy has a fresh key")
    dialog.wider_prompt = lambda copies: asked.append(copies) or publish_module.KEEP
    publish(dialog)
    expected = [[(label, "unknown", NOW["internal"])]]
    assert asked == expected
    dialog.done(0)
    (copy,) = applies(server)[1][collection]
    assert copy["visibility"] == "private" and copy["key"] != original
    assert entry() == (before or {"manifest_key": original})
    assert identity.new_items(project, SERVER)[item] == copy["key"]
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"

    server.apply_status = None
    again = reopen()
    assert go_on(again, "internal", publish_module.WIDEN) == expected
    (retry,) = applies(server)[2][collection]
    assert retry["key"] == copy["key"] and retry["visibility"] == "internal"
    assert entry()["manifest_key"] == copy["key"]
    assert item not in identity.copy_sources(project, SERVER)


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize(
    "choice", [publish_module.CANCEL, publish_module.CONTINUE, publish_module.AS_NEW]
)
def test_a_map_copy_whose_reply_was_lost_warns_before_overwrite(
    make_dialog, mixed, choice
):
    server, maps, key = lost_map_copy(make_dialog, "private")
    copy_id = maps[key]
    project = QgsProject.instance()
    (first,) = applies(server)
    if mixed:
        published(point_layer("parks"), "parks-key")
        server.live["parks-key"] = "id-parks-key"
        server.details["id-parks-key"] = {"visibility": "private", "groups": []}
    again, _ = make_dialog(server)
    choose_level(again, "private")
    again.name_edit.setText("Copy")
    again.summary_edit.setPlainText("Edited description")
    run_analyze(again)
    again.name_edit.setText("Revised copy")
    notes = [m.message for m in again.messages if m.code == "A035"]
    asked = []
    again.overwrite_prompt = lambda info: asked.append(info) or choice
    publish(again)
    assert [info.map_name for info in asked] == [copy_id]
    assert asked[0].new_name == "Revised copy"
    assert not asked[0].created_map
    assert "Original" not in summary_of(asked) and copy_id in summary_of(asked)
    assert asked[0].datasets == (["parks"] if mixed else [])
    assert not any("new items" in text or "new map" in text for text in notes)
    if choice == publish_module.CANCEL:
        assert applies(server) == [first]
        assert identity.map_entry(project, SERVER)["map_id"] == MAP_ID
        assert identity.new_items(project, SERVER)[""] == key
        return
    (sent,) = applies(server)[-1]["maps"]
    assert sent["name"] == "Revised copy"
    assert sent["description"] == "Edited description"
    assert sent["visibility"] == "private"
    if choice == publish_module.CONTINUE:
        assert sent["key"] == key
    else:
        assert sent["key"] not in {"map-key", key}
    assert identity.map_entry(project, SERVER)["map_id"] == maps[sent["key"]]


@pytest.mark.parametrize("mode", ["layer", "map"])
def test_a_copy_that_arrives_after_analyze_is_not_overwritten(make_dialog, mode):
    if mode == "map":
        roads = point_layer("roads")
        roads.setCustomProperty("geolens/dataset_id", "roads-id")
        roads.setCustomProperty("geolens/server", SERVER)
    names = ("parks",) if mode == "layer" else ()
    dialog, server, layers = catalog_dialog(
        make_dialog, names, mode, document=capabilities(scope="full")
    )
    server.document["server"]["version"] = "1.37.0"
    choose_level(dialog, "private")
    dialog.as_new_box.setChecked(True)
    dialog.overwrite_prompt = lambda info: publish_module.CANCEL
    run_analyze(dialog)
    server.apply_status = 504
    publish(dialog)
    server.apply_status = None
    (first,) = applies(server)
    collection = "datasets" if layers else "maps"
    (sent,) = first[collection]
    key = sent["key"]
    assert sent["visibility"] == "private"
    item = layers[0].id() if layers else ""
    assert identity.new_items(QgsProject.instance(), SERVER)[item] == key
    dialog.done(0)

    again, _ = make_dialog(server, mode=mode, layers=layers or None)
    choose_level(again, "internal")
    again.overwrite_prompt = lambda info: publish_module.CANCEL
    results = "results" if layers else "maps"
    previews = []

    # The timed-out request reaches this key after the last preview, just
    # before GeoLens resolves the retry's key for writing.
    copy_id = "3c6227ea-b31d-48db-97f3-d5c12525b384"
    copy = {"visibility": sent["visibility"], "groups": []}

    def answer(manifest):
        if manifest["dry_run"]:
            response = server.answer(manifest)
            previews.extend(response[results])
            return response
        if layers:
            server.live[key] = copy_id
            server.details[copy_id] = copy
        else:
            server.map_details[copy_id] = copy
        response = server.answer(manifest)
        if not layers and manifest["maps"][0]["key"] == key:
            response["maps"][0].update(action="update", map_id=copy_id)
        return response

    server.response = answer
    run_analyze(again)
    assert again.sharing().level == "internal"
    (preview,) = server.manifests[-1][collection]
    assert preview["key"] == key and preview["visibility"] == "internal"
    assert previews[-1]["action"] == "create"
    again.publish()
    settle(again)
    assert all(
        entry["key"] != key
        for manifest in applies(server)[1:]
        for entry in manifest.get(collection, ())
    )
    assert not again.publish_allowed()
    assert "Wait and run Analyze again" in again.messages[0].message
    run_fix(again, "A099")
    asked = []
    again.wider_prompt = lambda copies: asked.extend(copies) or publish_module.KEEP
    publish(again)
    (question,) = asked
    assert question[1:] == ("unknown", NOW["internal"])
    (fresh,) = applies(server)[-1][collection]
    assert fresh["visibility"] == "private"
    assert fresh["key"] not in {key, "map-key", "parks-key"}
    assert "create_only" not in fresh


@pytest.mark.parametrize("status", [422, 504])
def test_only_an_unconfirmed_create_blocks_a_legacy_retry(make_dialog, status):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",), mode="layer")
    server.document["publish_create_only"] = 1
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    server.apply_status = status
    publish(dialog)
    server.apply_status = None
    (entry,) = applies(server)[0]["datasets"]
    assert "create_only" not in entry
    run_analyze(dialog)
    if status == 504:
        assert not dialog.publish_allowed()
        assert "Wait and run Analyze again" in dialog.messages[0].message
        # A definite refusal of the retry says nothing about the first apply.
        server.document["publish_create_only"] = True
        run_analyze(dialog)
        server.apply_status = 422
        publish(dialog)
        retry = applies(server)[1]["datasets"][0]
        assert retry["key"] == entry["key"] and retry["create_only"] is True
        server.apply_status = None
        server.document.pop("publish_create_only")
        run_analyze(dialog)
        assert not dialog.publish_allowed()
        assert "Wait and run Analyze again" in dialog.messages[0].message
    else:
        publish(dialog)
        assert applies(server)[1]["datasets"][0]["key"] == entry["key"]


def test_a_first_publish_with_no_reply_keeps_the_keys_on_reopen(make_dialog):
    point_layer("parks")
    dialog, server = make_dialog(CatalogServer({}))
    choose_level(dialog, "internal")
    run_analyze(dialog)
    server.apply_status = 504
    publish(dialog)
    (sent,) = applies(server)
    dialog.done(0)
    server.apply_status = None
    again, _ = make_dialog(server)
    choose_level(again, "internal")
    run_analyze(again)
    assert not again.publish_allowed()
    errors = {m.key for m in again.messages if m.severity == analyze.ERROR}
    assert errors == {sent["datasets"][0]["key"], sent["maps"][0]["key"]}


def test_a_lost_map_resend_leaves_only_the_map_unconfirmed(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    server.document["publish_create_only"] = True
    dialog.as_new_box.setChecked(True)

    def answer(manifest):
        if not manifest.get("datasets") and not manifest["dry_run"]:
            raise URLError("connection reset")
        return server.answer(manifest)

    server.response = answer
    run_analyze(dialog)
    publish(dialog)
    first, resend = applies(server)
    (dataset,) = first["datasets"]
    (created,) = first["maps"]
    assert dataset["create_only"] is True and created["create_only"] is True
    assert resend["maps"][0]["create_only"] is True
    assert resend["maps"][0]["key"] == created["key"]
    dialog.done(0)

    server.document["publish_create_only"] = False
    server.live[dataset["key"]] = "ds-job-2"
    again, _ = make_dialog(server)
    run_analyze(again)
    assert not again.publish_allowed()
    (error,) = [m for m in again.messages if m.severity == analyze.ERROR]
    assert error.action == analyze.FIX_MAP_AS_NEW and error.key == created["key"]


def test_create_only_leaves_a_held_replacement_for_review(make_dialog):
    parks, lakes = point_layer("parks"), point_layer("lakes")
    published(parks, "parks-key")
    server = CatalogServer({"parks-key": "id-parks-key"})
    server.document["publish_create_only"] = True

    def answer(manifest):
        response = server.answer(manifest)
        for result in response["results"]:
            if result["dataset_key"] == "parks-key":
                result.update(
                    action="blocked",
                    dataset_id="id-parks-key",
                    job_id="held-job",
                    run_id="held-run",
                    review_reasons=["destructive_schema_change"],
                )
        return response

    server.response = answer
    dialog, _ = make_dialog(server, mode="layer", layers=[parks, lakes])
    choose_level(dialog, "internal")
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    assert "A051" in codes(dialog)
    publish(dialog)
    (sent,) = applies(server)
    entries = sent_entries(sent)
    assert "create_only" not in entries.pop("parks-key")
    (fresh,) = entries.values()
    assert fresh["create_only"] is True
    (run,) = dialog.jobs.runs
    outcomes = {d.key: d for d in run.outcome.datasets}
    assert outcomes["parks-key"].state == publish_run.HELD
    assert outcomes["parks-key"].reason == "destructive_schema_change"
    assert outcomes[fresh["key"]].state == publish_run.PUBLISHED


def test_a_refused_conditional_create_is_not_retried_as_an_update(make_dialog):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",), mode="layer")
    server.document["publish_create_only"] = True
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    (preview,) = server.manifests[-1]["datasets"]
    server.hidden.add(preview["key"])
    publish(dialog)
    (applied,) = applies(server)
    (entry,) = applied["datasets"]
    assert entry["key"] == preview["key"] and entry["create_only"] is True
    assert "A050" in codes(dialog)
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"


@pytest.mark.parametrize("mode", ["layer", "map"])
@pytest.mark.parametrize(
    "retry",
    [
        "keep",
        "keep public",
        "keep grant",
        "keep original narrowed",
        "widen",
        "original narrowed",
        "copy changed",
        "unreadable",
        "missing id",
    ],
)
def test_reopening_a_private_copy_checks_both_audiences(
    make_dialog, monkeypatch, mode, retry
):
    if mode == "layer":
        first, server, parks, key = stopped_layer_copy(
            make_dialog, monkeypatch, "internal"
        )
        first.done(0)
        copy_id = server.live[key]
        original = server.details["id-parks-key"]
        target = server.details[copy_id]
        dialog, _ = make_dialog(server, mode=mode, layers=[parks])
    else:
        server, maps, key = lost_map_copy(make_dialog, "internal")
        copy_id = maps[key]
        original = server.prior
        target = server.map_details[copy_id]
        dialog, _ = make_dialog(server)

    assert dialog.sharing().level == "internal" and target["visibility"] == "private"
    if retry == "missing id":
        answer = server.response

        def missing_id(manifest):
            response = answer(manifest)
            if mode == "layer":
                response["results"][0].pop("dataset_id")
            else:
                response["maps"][0].pop("map_id")
            return response

        server.response = missing_id
    if retry == "keep original narrowed":
        target.update(visibility="restricted", groups=[{"id": GROUP}])
    run_analyze(dialog)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    asked = []

    def wider(copies):
        asked.extend(copies)
        if retry in ("original narrowed", "keep original narrowed"):
            original["visibility"] = "private"
        elif retry in ("copy changed", "keep grant"):
            target.update(visibility="restricted", groups=[{"id": GROUP}])
        elif retry == "keep public":
            target["visibility"] = "public"
        return publish_module.KEEP if retry.startswith("keep") else publish_module.WIDEN

    dialog.wider_prompt = wider
    if retry == "unreadable":
        target["visibility"] = None
    publish(dialog)
    if retry in ("unreadable", "missing id"):
        assert not asked and len(applies(server)) == 1
        assert "Who can open the original items changed" in dialog.messages[0].message
        return
    (question,) = asked
    assert copy_id in question[0]
    before = "Parks staff" if retry == "keep original narrowed" else NOW["private"]
    assert question[1:] == (before, NOW["internal"])
    if retry not in ("keep", "widen"):
        assert len(applies(server)) == 1
        assert "Who can open the original items changed" in dialog.messages[0].message
        return
    _, again = applies(server)
    (entry,) = again["datasets" if mode == "layer" else "maps"]
    assert entry["key"] == key
    if retry == "keep":
        assert "visibility" not in entry and "groups" not in entry
    else:
        assert entry["visibility"] == "internal"


def go_on(dialog, level, answer):
    """Publish again at `level` and return what the dialog asked about copies."""
    asked = []
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.wider_prompt = lambda copies: asked.append(copies) or answer
    if dialog.sharing().level != level:
        choose_level(dialog, level)
    run_analyze(dialog)
    publish(dialog)
    return asked


@pytest.mark.parametrize("retry", ["cancel", "keep", "widen", "changed"])
def test_a_recreated_map_whose_reply_was_lost_needs_consent(make_dialog, retry):
    server, maps, key = lost_map_copy(make_dialog, "internal", recreate=True)
    replacement = maps[key]
    server.map_visibility = "private"
    dialog, _ = make_dialog(server)
    assert dialog.sharing().level == "internal"
    run_analyze(dialog)
    overwrites, asked = [], []
    dialog.overwrite_prompt = (
        lambda info: overwrites.append(info) or publish_module.CONTINUE
    )

    def wider(copies):
        asked.extend(copies)
        if retry == "changed":
            server.map_details[replacement].update(
                visibility="restricted", groups=[{"id": GROUP}]
            )
        if retry == "cancel":
            return publish_module.CANCEL
        return publish_module.KEEP if retry == "keep" else publish_module.WIDEN

    dialog.wider_prompt = wider
    publish(dialog)
    assert [info.map_name for info in overwrites] == [replacement]
    assert asked == [(f"Map: {replacement}", NOW["private"], NOW["internal"])]
    if retry in ("cancel", "changed"):
        assert len(applies(server)) == 1
        if retry == "changed":
            assert (
                "Who can open the original items changed" in dialog.messages[0].message
            )
        return
    _, again = applies(server)
    (sent,) = again["maps"]
    assert sent["key"] == key
    if retry == "keep":
        assert "visibility" not in sent and "groups" not in sent
    else:
        assert sent["visibility"] == "internal"
    assert identity.map_entry(QgsProject.instance(), SERVER)["map_id"] == replacement


def test_a_recreated_map_whose_update_lacks_an_id_stops_the_retry(make_dialog):
    server, _, _ = lost_map_copy(make_dialog, "internal", recreate=True)
    answer = server.response

    def missing_id(manifest):
        response = answer(manifest)
        if manifest["dry_run"]:
            response["maps"][0].pop("map_id")
        return response

    server.response = missing_id
    dialog, _ = make_dialog(server)
    assert dialog.sharing().level == "internal"
    assert not go_on(dialog, "internal", publish_module.WIDEN)
    assert len(applies(server)) == 1
    assert "Who can open the original items changed" in dialog.messages[0].message


def test_a_retained_map_key_without_an_id_needs_consent(make_dialog):
    server, maps, key = lost_map_copy(make_dialog)
    project = QgsProject.instance()
    # A second interrupted publish as new retained the original by key alone.
    identity.record_map(project, SERVER, {"manifest_key": key})
    identity.remember_new_items(project, SERVER, {"": "new-map"})
    dialog, _ = make_dialog(server)
    assert dialog.as_new_box.isChecked()
    dialog.as_new_box.setChecked(False)
    dialog.name_edit.setText("Copy")
    asked = go_on(dialog, "internal", publish_module.CANCEL)
    assert asked == [[(f"Map: {maps[key]}", NOW["private"], NOW["internal"])]]
    assert len(applies(server)) == 1


def test_a_key_now_updating_a_different_private_dataset_needs_consent(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    server.details["id-parks-key"] = {"visibility": "internal", "groups": []}
    server.live["parks-key"] = "replacement"
    server.details["replacement"] = {"visibility": "private", "groups": []}
    asked = go_on(dialog, "internal", publish_module.CANCEL)
    assert asked == [[("replacement", NOW["private"], NOW["internal"])]]
    assert not applies(server)


@pytest.mark.parametrize(
    "change", ["dataset unreadable", "dataset narrowed", "map narrowed"]
)
def test_map_retry_only_rechecks_unfinished_copies_it_writes(make_dialog, change):
    dialog, server, (parks,) = as_new_dialog(make_dialog, ("internal", []), "internal")
    project = QgsProject.instance()
    identity.record_layer(
        parks, SERVER, {**identity.layer_entry(parks, SERVER), "unfinished": True}
    )
    identity.record_map(
        project, SERVER, {**identity.map_entry(project, SERVER), "unfinished": True}
    )
    server.extra["job-2"] = {"dataset_id": "id-parks-key"}

    def during():
        if change == "dataset unreadable":
            server.dataset_detail_error = True
        elif change == "dataset narrowed":
            server.details["id-parks-key"]["visibility"] = "private"
        else:
            server.prior["visibility"] = "private"

    while_jobs_run(server, during)
    assert go_on(dialog, "internal", publish_module.KEEP) == []
    first, *again = applies(server)
    assert first["datasets"][0]["key"] == "parks-key"
    if change == "map narrowed":
        assert not again
        assert "the new map wasn't created" in dialog.status.text()
    else:
        (retry,) = again
        assert "datasets" not in retry
        (layer,) = retry["maps"][0]["layers"]
        assert layer["dataset_key"] == "parks-key"
        assert dialog.jobs.runs[0].outcome.map_written


@pytest.mark.parametrize("level", ["internal", "public"])
@pytest.mark.parametrize("how", ["question", "box"])
@pytest.mark.parametrize(
    "end, then",
    [
        ("cancelled", "same dialog"),
        ("cancelled", "opened again"),
        ("cancelled", "QGIS restarted"),
        ("waiting stopped", "same dialog"),
        ("waiting stopped", "opened again"),
    ],
)
def test_an_unfinished_copy_is_never_opened_to_more_people_unasked(
    make_dialog, monkeypatch, tmp_path, end, then, how, level
):
    dialog, server, (parks,) = as_new_dialog(
        make_dialog,
        ("private", []),
        level,
        make_layer=lambda name: QgsProject.instance().addMapLayer(
            geojson_layer(tmp_path, name)
        ),
    )
    dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
    dialog.wider_prompt = lambda copies: publish_module.KEEP
    if how == "box":
        dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    stop_publish(dialog, server, 1, monkeypatch, end)
    (sent,) = applies(server)[0]["datasets"]
    assert sent["key"] != "parks-key" and sent["visibility"] == "private"
    layer_id = parks.id()
    project = QgsProject.instance()
    if then != "same dialog":
        dialog.done(0)
    if then == "QGIS restarted":
        path = str(tmp_path / "town.qgz")
        assert project.write(path)
        project.clear()
        assert project.read(path)
    if then != "same dialog":
        dialog, _ = make_dialog(server)
    before = len(applies(server))
    asked = go_on(dialog, level, publish_module.KEEP)
    assert asked == [[("parks", NOW["private"], NOW[level])]]
    (again,) = applies(server)[before]["datasets"]
    assert again["key"] == sent["key"] and again["visibility"] == "private"
    # Done: the project names the copy, which is an item like any other now.
    entry = identity.layer_entry(project.mapLayer(layer_id), SERVER)
    assert entry["manifest_key"] == sent["key"] and "unfinished" not in entry


@pytest.mark.parametrize("answer", [publish_module.WIDEN, publish_module.KEEP])
@pytest.mark.parametrize("then", ["same dialog", "opened again"])
@pytest.mark.parametrize("end", ["cancelled", "job failed"])
def test_copies_made_before_a_publish_stopped_are_asked_about_too(
    make_dialog, monkeypatch, end, then, answer
):
    """Of two copies one was made; with a failed job the map was as well."""
    dialog, server, layers = as_new_dialog(
        make_dialog,
        ("private", []),
        "public",
        names=("parks", "lakes"),
        map_level="internal",
    )
    dialog.wider_prompt = lambda copies: publish_module.KEEP
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    stop_publish(dialog, server, 1, monkeypatch, end)
    entries = [identity.layer_entry(layer, SERVER) for layer in layers]
    made = [not entry["manifest_key"].endswith("s-key") for entry in entries]
    assert sorted(made) == [False, True]
    map_entry = identity.map_entry(QgsProject.instance(), SERVER)
    assert (map_entry["manifest_key"] != "map-key") == (end == "job failed")
    if then == "opened again":
        dialog.done(0)
        dialog, _ = make_dialog(server)
    before = len(applies(server))
    (asked,) = go_on(dialog, "public", answer)
    assert sorted(asked) == [
        ("Map: Town", NOW["internal"], NOW["public"]),
        ("lakes", NOW["private"], NOW["public"]),
        ("parks", NOW["private"], NOW["public"]),
    ]
    wide = answer == publish_module.WIDEN
    for entry in applies(server)[before]["datasets"]:
        assert entry.get("visibility", "private") == ("public" if wide else "private")
    for manifest in applies(server)[before:]:
        for entry in manifest.get("maps") or ():
            level = entry.get("visibility", "internal")
            assert level == ("public" if wide else "internal")
    # Finished: a wider level chosen from here on is an ordinary update.
    dialog.done(0)
    last, _ = make_dialog(server)
    assert go_on(last, "public", publish_module.CANCEL) == []


def test_a_recovered_map_needs_consent_after_a_layer_job_failed(request):
    open_dialog = request.getfixturevalue("make_dialog")
    server, maps, original = lost_map_copy(open_dialog)
    parks = point_layer("parks")
    dialog, _ = open_dialog(server)
    dialog.name_edit.setText("Copy")
    choose_level(dialog, "internal")
    run_analyze(dialog)
    dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
    dialog.wider_prompt = lambda copies: publish_module.KEEP
    server.job_status["job-2"] = "failed"
    publish(dialog)
    dialog.done(0)

    _, upload, resend = applies(server)
    (created,) = resend["maps"]
    key = created["key"]
    assert key != original and key == upload["maps"][0]["key"]
    assert created["visibility"] == "private"
    (kept,) = created["layers"]
    assert kept["dataset_id"] == "roads-id"
    project = QgsProject.instance()
    linked = identity.map_entry(project, SERVER)
    assert linked["map_id"] == maps[key] and linked["manifest_key"] == key
    server.map_details[maps[key]] = {
        "name": "Copy",
        "visibility": "private",
        "groups": [],
    }

    again, _ = open_dialog(server)
    again.in_map[parks.id()].setChecked(False)
    asked = go_on(again, "internal", publish_module.KEEP)
    assert asked == [[("Map: Copy", NOW["private"], NOW["internal"])]]
    (update,) = applies(server)[-1]["maps"]
    assert update["key"] == key and update.get("visibility", "private") == "private"
    assert "unfinished" not in identity.map_entry(project, SERVER)


@pytest.mark.usefixtures("make_dialog")
@pytest.mark.parametrize("key_only", [True, False])
def test_a_partial_publish_keeps_key_only_originals_until_linked(key_only):
    project = QgsProject.instance()
    parks = point_layer("parks")
    if key_only:
        identity.record_layer(parks, SERVER, {"manifest_key": "original-parks"})
        identity.record_map(project, SERVER, {"manifest_key": "original-town"})
    identity.remember_new_items(project, SERVER, {parks.id(): "parks", "": "town"})
    record = publish_run.Record(project, SERVER, {"parks": parks.id()}, map_key="town")
    dataset = publish_run.DatasetOutcome(
        "parks", "Parks", "create", publish_run.PENDING
    )
    record.write(publish_run.Outcome(applied=True, datasets=[dataset]))
    pending = identity.layer_entry(parks, SERVER)
    assert pending["manifest_key"] == ("original-parks" if key_only else "parks")

    dataset.state = publish_run.PUBLISHED
    dataset.dataset_id = "parks-id"
    failed = publish_run.DatasetOutcome("lakes", "Lakes", "create", publish_run.FAILED)
    record.write(
        publish_run.Outcome(
            applied=True,
            datasets=[dataset, failed],
            map={"action": "create", "map_id": MAP_ID},
        )
    )
    layer = identity.layer_entry(parks, SERVER)
    town = identity.map_entry(project, SERVER)
    assert layer["manifest_key"] == "parks" and layer["dataset_id"] == "parks-id"
    assert town["manifest_key"] == "town" and town["map_id"] == MAP_ID
    assert bool(layer.get("unfinished")) == key_only
    assert bool(town.get("unfinished")) == key_only


@pytest.mark.parametrize("key_saved", [False, True])
def test_a_recovered_copy_needs_consent_after_another_job_failed(
    request, monkeypatch, key_saved
):
    open_dialog = request.getfixturevalue("make_dialog")
    parks = point_layer("parks")
    identity.record_layer(parks, SERVER, {"manifest_key": "parks-key"})
    server = CatalogServer({"parks-key": "id-parks-key"})
    server.document["publish_create_only"] = True
    server.details["id-parks-key"] = {"visibility": "private", "groups": []}

    def prepare(layers, choice):
        dialog, _ = open_dialog(server, mode="layer", layers=layers)
        choose_level(dialog, "internal")
        run_analyze(dialog)
        dialog.overwrite_prompt = lambda info: choice
        dialog.wider_prompt = lambda copies: publish_module.KEEP
        return dialog

    if key_saved:
        dialog = prepare([parks], publish_module.AS_NEW)
        with monkeypatch.context() as waiting:
            waiting.setattr(publish_run, "DEADLINE_SECONDS", 0)
            publish(dialog)
        dialog.done(0)
        pending = identity.layer_entry(parks, SERVER)
        assert not pending.get("dataset_id")
        server.job_status[server.uploads[-1]] = "failed"

    choice = publish_module.CONTINUE if key_saved else publish_module.AS_NEW
    dialog = prepare([parks, point_layer("lakes")], choice)
    stop_publish(dialog, server, 1, monkeypatch, "job failed")
    dialog.done(0)
    sent, _ = applies(server)[-1]["datasets"]
    key = sent["key"]
    assert key != "parks-key" and sent["visibility"] == "private"
    if key_saved:
        assert key == pending["manifest_key"]
    linked = identity.layer_entry(parks, SERVER)
    assert linked["manifest_key"] == key and linked["dataset_id"]
    server.live[key] = linked["dataset_id"]

    again, _ = open_dialog(server, mode="layer", layers=[parks])
    asked = go_on(again, "internal", publish_module.KEEP)
    assert asked == [[("parks", NOW["private"], NOW["internal"])]]
    (update,) = applies(server)[-1]["datasets"]
    assert update["key"] == key and update.get("visibility", "private") == "private"
    assert "unfinished" not in identity.layer_entry(parks, SERVER)


def test_an_unfinished_copy_deleted_in_geolens_is_asked_about_before_it_is_made_again(
    make_dialog, monkeypatch
):
    dialog, server, layers = as_new_dialog(
        make_dialog, ("private", []), "public", names=("parks", "lakes")
    )
    dialog.wider_prompt = lambda copies: publish_module.KEEP
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    stop_publish(dialog, server, 1, monkeypatch)
    entries = [identity.layer_entry(layer, SERVER) for layer in layers]
    (made,) = [entry for entry in entries if entry.get("unfinished")]
    del server.details[made["dataset_id"]]
    dialog.done(0)
    again, _ = make_dialog(server)
    before = len(applies(server))
    (asked,) = go_on(again, "public", publish_module.KEEP)
    assert {"parks", "lakes"} <= {item[0] for item in asked}
    sent = applies(server)[before]["datasets"]
    assert [entry["visibility"] for entry in sent] == ["private", "private"]


def test_a_dataset_still_held_for_review_leaves_the_publish_unfinished():
    outcome = publish_run.Outcome(applied=True)
    outcome.datasets = [
        publish_run.DatasetOutcome("a", "A", "create", publish_run.HELD)
    ]
    assert not outcome.finished
    outcome.datasets[0].dataset_id = "id-a"
    assert outcome.finished


@pytest.mark.parametrize(
    "reorder, include, original_only",
    [
        (False, True, None),
        (True, True, None),
        (True, False, None),
        (False, True, "map"),
        (True, True, "map"),
        (True, True, "layer"),
        (True, True, "same dialog"),
    ],
)
def test_an_unfinished_dataset_of_a_duplicated_layer_goes_on_under_its_key(
    make_dialog, monkeypatch, reorder, include, original_only
):
    dialog, server, (parks, copy) = as_new_dialog(
        make_dialog, ("private", []), "internal", names=("parks", "copy")
    )
    identity.record_layer(copy, SERVER, identity.layer_entry(parks, SERVER))
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    first = []
    dialog.wider_prompt = lambda copies: first.append(copies) or publish_module.KEEP
    original, duplicate = dialog.layers
    if not include:
        dialog.in_map[original.id()].setChecked(False)
    run_analyze(dialog)
    stop_publish(dialog, server, 2 if include else 1, monkeypatch)

    def keys(manifest):
        return {entry["title"]: entry["key"] for entry in manifest["datasets"]}

    sent = keys(applies(server)[0])
    assert (original.name() in sent) == include
    if not include:
        sent[original.name()] = "parks-key"
    assert sent[original.name()] == "parks-key"
    if original_only == "same dialog":
        run_analyze(dialog)
        assert keys(server.manifests[-1]) == sent
    else:
        dialog.done(0)
    if original_only:
        if original_only == "map":
            dialog, _ = make_dialog(server)
        if original_only == "layer":
            dialog, _ = make_dialog(server, mode="layer", layers=[original])
        else:
            dialog.in_map[duplicate.id()].setChecked(False)
        for _ in range(2 if original_only == "same dialog" else 1):
            before = len(applies(server))
            assert go_on(dialog, "private", publish_module.KEEP) == []
            assert dialog.jobs.runs[0].outcome.finished
            assert keys(applies(server)[before]) == {original.name(): "parks-key"}
        dialog.done(0)
    if reorder:
        root = QgsProject.instance().layerTreeRoot()
        node = root.findLayer(duplicate.id())
        root.insertChildNode(0, node.clone())
        root.removeChildNode(node)
    again, _ = make_dialog(server)
    if reorder:
        assert again.layers[0] == duplicate
    again.in_map[original.id()].setChecked(True)
    again.in_map[duplicate.id()].setChecked(True)
    before = len(applies(server))
    asked = go_on(again, "internal", publish_module.KEEP)
    assert keys(applies(server)[before]) == sent
    assert len(first[0]) == 1 and asked == first


def test_an_unfinished_new_map_keeps_the_name_typed_for_it(make_dialog, monkeypatch):
    dialog, server, _ = as_new_dialog(make_dialog, ("internal", []), "internal")
    server.prior.update(name="Town 2024", description="Old")
    fill(dialog, name="Town 2025", description="New")
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    stop_publish(dialog, server, 1, monkeypatch)
    dialog.done(0)
    again, _ = make_dialog(server)
    assert again.name_edit.text() == "Town 2025"
    assert again.summary_edit.toPlainText() == "New"


@pytest.mark.parametrize("key_only", [False, True])
def test_cancelling_analyze_keeps_publish_as_new(make_dialog, key_only):
    dialog, server, (parks,) = as_new_dialog(make_dialog, ("private", []), "internal")
    if key_only:
        identity.record_layer(parks, SERVER, {"manifest_key": "parks-key"})
    assert parks.startEditing()
    run_analyze(dialog)
    dialog.overwrite_prompt = lambda info: publish_module.AS_NEW

    def change(copies):
        add_feature(parks)
        return publish_module.KEEP

    dialog.wider_prompt = change
    publish(dialog)
    assert parks.featureCount() == 2
    assert "Run Analyze again." in dialog.messages[0].message
    assert not applies(server) and dialog.as_new_box.isChecked()
    dialog.analyze()
    dialog.cancel_running()
    settle(dialog)
    assert "Analyze was cancelled" in dialog.status.text()
    assert dialog.as_new_box.isChecked()

    asked = go_on(dialog, "internal", publish_module.KEEP)
    label = "id-parks-key" if key_only else "parks"
    assert asked == [[(label, NOW["private"], NOW["internal"])]]
    sent = applies(server)[0]
    (copy,) = sent["datasets"]
    assert copy["key"] != "parks-key" and copy["visibility"] == "private"
    assert sent["maps"][0]["key"] != "map-key"
    assert parks.rollBack()


@pytest.mark.parametrize("answer", [publish_module.WIDEN, publish_module.KEEP])
def test_an_original_whose_sharing_nobody_knows_is_asked_about(make_dialog, answer):
    dialog, server, (parks,) = as_new_dialog(make_dialog, ("private", []), "internal")
    assert "visibility" not in identity.layer_entry(parks, SERVER)
    fail_detail(server, PARKS, 404)
    asked = publish_as_new(dialog, answer=answer, how="box")
    assert asked == [("parks", "unknown", NOW["internal"])]
    (sent,) = applies(server)[0]["datasets"]
    wide = answer == publish_module.WIDEN
    assert sent["visibility"] == ("internal" if wide else "private")


def test_unfinished_new_items_are_saved_with_the_project(make_dialog, tmp_path):
    project = QgsProject.instance()
    items = {"": "qgis-map-1", "layer": "qgis-1"}
    identity.remember_new_items(project, SERVER, items)
    path = str(tmp_path / "town.qgz")
    assert project.write(path)
    project.clear()
    assert identity.new_items(project, SERVER) == {}
    assert project.read(path)
    assert identity.new_items(project, SERVER) == items


def test_unticking_publish_as_new_after_an_unfinished_one_updates_the_old_items(
    make_dialog,
):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",))
    project = QgsProject.instance()
    identity.remember_new_items(
        project, SERVER, {"": "new-map", parks.id(): "new-parks", "other": "kept"}
    )
    again, _ = make_dialog(server)
    assert again.as_new_box.isChecked()
    again.as_new_box.setChecked(False)
    choose_level(again, "internal")
    again.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(again)
    publish(again)
    assert set(sent_entries(applies(server)[0])) == {"parks-key"}
    # Another dialog's unfinished items stay noted.
    assert identity.new_items(project, SERVER) == {"other": "kept"}


def test_unticking_publish_as_new_updates_the_old_items(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    dialog.as_new_box.setChecked(True)
    run_analyze(dialog)
    dialog.as_new_box.setChecked(False)
    assert not dialog.publish_allowed()
    run_analyze(dialog)
    assert set(sent_entries(server.manifests[-1])) == {"parks-key"}
    assert server.manifests[-1]["maps"][0]["key"] == "map-key"


def test_publish_as_new_needs_something_published_before(make_dialog):
    point_layer("parks")
    dialog, _ = make_dialog()
    assert not dialog.as_new_box.isEnabled()


@pytest.mark.parametrize(
    "level, severity",
    [("private", "info"), ("internal", "warning"), ("public", "warning")],
)
def test_analyze_names_the_fields_hidden_in_qgis(make_dialog, level, severity):
    parks = point_layer("parks")
    parks.dataProvider().addAttributes(
        [
            QgsField("secret_note", QMetaType.Type.QString),
            QgsField("owner", QMetaType.Type.QString),
        ]
    )
    parks.updateFields()
    for name in ("secret_note", "owner"):
        index = parks.fields().indexFromName(name)
        parks.setEditorWidgetSetup(index, QgsEditorWidgetSetup("Hidden", {}))
    point_layer("lakes")
    dialog, _ = make_dialog()
    choose_level(dialog, level)
    run_analyze(dialog)
    (row,) = [m for m in dialog.messages if "hidden in QGIS" in m.message]
    assert (row.layer, row.severity) == ("parks", severity)
    assert row.message.endswith("can read them: secret_note, owner.")
    # The warning is due as soon as others could read them.
    assert dialog.publish_allowed()
    choose_level(dialog, "internal" if level != "internal" else "private")
    assert dialog.publish_allowed() == (level != "private")


def test_share_as_web_layer_uses_the_name_typed(make_dialog):
    parks = point_layer("Places")
    server = CatalogServer({})
    dialog, _ = make_dialog(server, mode="layer", layers=[parks])
    assert dialog.name_edit.text() == "Places"
    fill(dialog, name="Libraries only", description="Just these")
    choose_level(dialog, "internal")
    run_analyze(dialog)
    publish(dialog)
    (entry,) = applies(server)[0]["datasets"]
    assert (entry["title"], entry["description"]) == ("Libraries only", "Just these")
    # A map that holds the layer changes neither by itself.
    server.live[entry["key"]] = identity.layer_entry(parks, SERVER)["dataset_id"]
    shared, _ = make_dialog(server)
    choose_level(shared, "internal")
    run_analyze(shared)
    (again,) = server.manifests[-1]["datasets"]
    assert (again["title"], again["description"]) == ("Libraries only", "Just these")
    # A new name for the layer in QGIS is a change.
    parks.setName("Libraries and museums")
    run_analyze(shared)
    assert server.manifests[-1]["datasets"][0]["title"] == "Libraries and museums"


@pytest.mark.parametrize(
    "resumed, change",
    [
        (resumed, change)
        for resumed in (False, True)
        for change in ("name", "visibility", "groups", "intent", "source")
    ]
    + [
        (True, change)
        for change in ("widen", "keep", "keep target changed", "keep choice changed")
    ],
)
def test_changing_a_skipped_web_layer_needs_a_new_overwrite_check(
    make_dialog, monkeypatch, resumed, change
):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",), mode="layer")
    keep = change.startswith("keep")
    level = "internal" if change == "visibility" or keep else "private"
    server.details["id-parks-key"] = {"visibility": level, "groups": []}
    choose_level(dialog, level)
    if change == "groups":
        server.details["id-parks-key"] = {
            "visibility": "restricted",
            "groups": [{"id": GROUP}],
        }
        dialog.groups_list.item(0).setCheckState(Qt.CheckState.Checked)
    if change == "intent":
        server.document["server"]["version"] = "1.36.0"
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.as_new_box.setChecked(resumed)
    run_analyze(dialog)
    if resumed:
        stop_publish(dialog, server, 1, monkeypatch)
    else:
        publish(dialog)
    (published_entry,) = applies(server)[0]["datasets"]
    key = published_entry["key"]
    if resumed:
        server.live[key] = "ds-job-2"
    if keep:
        dialog.done(0)
        server.details["ds-job-2"]["visibility"] = "private"
        dialog, _ = make_dialog(server, mode="layer", layers=[parks])
        assert dialog.sharing().level == "internal"
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"

    # An edit in GeoLens is at risk only when the entry changes.
    def answer(manifest):
        response = server.answer(manifest)
        (entry,) = manifest["datasets"]
        (result,) = response["results"]
        if without_upload(entry) == without_upload(published_entry) and entry.get(
            "publication"
        ) == published_entry.get("publication"):
            result["action"] = "skip"
        elif manifest["dry_run"]:
            result["messages"] = [
                {"code": "A053", "severity": "warning", "message": EDITED}
            ]
        return response

    server.response = answer
    run_analyze(dialog)
    assert dialog.content_tree.topLevelItem(0).text(3) == "unchanged"
    assert dialog.publish_allowed() and "A053" not in codes(dialog)
    wider = []
    decision = publish_module.KEEP if keep else publish_module.WIDEN
    dialog.wider_prompt = lambda copies: wider.append(copies) or decision
    if change == "name":
        dialog.name_edit.setText("Town parks")
    elif change == "visibility":
        choose_level(dialog, "private")
    elif change == "groups":
        dialog.groups_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    elif change == "widen":
        choose_level(dialog, "internal")
    elif change == "source":
        # A provider write need not emit the layer's editing signals.
        fid = next(parks.getFeatures()).id()
        assert parks.dataProvider().changeAttributeValues({fid: {0: "renamed"}})
    elif change == "intent":
        server.document["flags"]["require_metadata_for_publish"] = True
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CONTINUE
    dialog.publish()
    settle(dialog)
    assert len(applies(server)) == 1
    if change == "name":
        assert not asked
    assert not dialog.publish_allowed()
    assert "Run Analyze again." in dialog.messages[0].message

    if change == "keep target changed":
        server.details["ds-job-2"]["visibility"] = "internal"
    elif change == "keep choice changed":
        choose_level(dialog, "private")
    run_analyze(dialog)
    if change == "keep target changed":
        assert dialog.content_tree.topLevelItem(0).text(3) == "unchanged"
        assert "A053" not in codes(dialog)
        return
    if change == "keep":
        assert {"A053", "A056"} <= set(codes(dialog))
        run_analyze(dialog)
        (checked,) = server.manifests[-1]["datasets"]
        assert "visibility" not in checked and "groups" not in checked
    assert "A053" in codes(dialog)
    asked.clear()
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CANCEL
    publish(dialog)
    assert len(applies(server)) == 1
    (warning,) = asked
    assert warning.datasets == ["parks"] and warning.edited == [EDITED]
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    publish(dialog)
    (sent,) = applies(server)[1]["datasets"]
    assert sent["key"] == key
    if change == "name":
        assert sent["title"] == "Town parks"
    elif change in ("visibility", "keep choice changed"):
        assert sent["visibility"] == "private"
    elif change == "keep":
        assert len(wider) == 2
        assert "visibility" not in sent and "groups" not in sent
    elif change == "groups":
        assert sent["groups"] == []
    elif change == "widen":
        assert len(wider) == 2
        assert sent["visibility"] == "internal"
    elif change == "source":
        assert (
            sent["sources"][0]["checksum"] != published_entry["sources"][0]["checksum"]
        )
    else:
        assert sent["publication"]["intent"] == "draft"


def test_a_map_refresh_cannot_change_the_fallback_for_a_held_dataset(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    server.details["id-parks-key"] = {"visibility": "public", "groups": []}
    choose_level(dialog, "public")
    dialog.public_fallback.setChecked(True)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    match_preview(server, "blocked")
    run_analyze(dialog)
    preview = server.manifests[-1]
    assert "A051" in codes(dialog)
    assert "visibility" not in preview["datasets"][0]
    assert preview["maps"][0]["visibility"] == "public"
    assert preview["public_fallback"] == "internal"

    # Once the map is public, the refresh omits its visibility and the fallback.
    server.on_upload = lambda: server.prior.update(visibility="public")
    publish(dialog)
    assert not applies(server)
    assert server.cancelled == server.uploads and len(server.uploads) == 2
    assert "Run Analyze again." in dialog.messages[0].message


@pytest.mark.parametrize("action", ["skip", "blocked"])
def test_a_sharing_refresh_cannot_turn_a_skip_or_hold_into_an_update(
    make_dialog, action
):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",), mode="layer")
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    match_preview(server, action)
    run_analyze(dialog)
    assert "visibility" not in server.manifests[-1]["datasets"][0]

    def widen():
        server.details["id-parks-key"] = {"visibility": "public", "groups": []}

    server.on_upload = widen
    publish(dialog)
    assert not applies(server)
    assert server.cancelled == server.uploads and len(server.uploads) == 2
    assert "Run Analyze again." in dialog.messages[0].message


@pytest.mark.parametrize(
    "mode, field",
    [("layer", "description"), ("map", "tags"), ("map", "collection")],
)
def test_changed_dataset_details_need_a_new_analyze(make_dialog, mode, field):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",), mode=mode)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    dialog._show_field(field, TYPED[field])
    dialog.publish()
    settle(dialog)
    assert not applies(server)
    assert "Run Analyze again." in dialog.messages[0].message
    run_analyze(dialog)
    publish(dialog)
    assert applies(server)


def test_editing_only_the_new_maps_name_and_description_keeps_analyze(make_dialog):
    point_layer("parks")
    dialog, server = make_dialog(CatalogServer({}))
    choose_level(dialog, "private")
    run_analyze(dialog)
    dialog.name_edit.setText("Town")
    dialog.summary_edit.setPlainText("Revised")
    publish(dialog)
    first = applies(server)[0]
    assert first["maps"][0]["name"] == "Town"
    assert first["maps"][0]["description"] == "Revised"
    assert first["datasets"][0]["title"] == "parks"


def test_the_layers_own_title_is_the_name_offered(make_dialog):
    parks = point_layer("parks")
    metadata = parks.metadata()
    metadata.setTitle("Parks of the town")
    parks.setMetadata(metadata)
    dialog, server = make_dialog(mode="layer", layers=[parks])
    assert dialog.name_edit.text() == "Parks of the town"


def test_several_web_layers_keep_their_own_names(make_dialog):
    layers = [point_layer("parks"), point_layer("lakes")]
    dialog, server = make_dialog(mode="layer", layers=layers)
    assert not dialog.name_edit.isEnabled()
    assert "its own name" in dialog.name_edit.toolTip()
    run_analyze(dialog)
    titles = [entry["title"] for entry in server.manifests[-1]["datasets"]]
    assert titles == ["parks", "lakes"]


def two_web_layers(make_dialog):
    """Two layers published one by one with different details."""
    server = CatalogServer({})
    roads, parks = point_layer("roads"), point_layer("parks")
    metadata = parks.metadata()
    metadata.setAbstract("All parks of the town")
    parks.setMetadata(metadata)
    typed = {
        roads: {"name": "Town roads", "description": "Surveyed", "tags": "roads"},
        parks: {"name": "parks", "tags": "green"},
    }
    typed[roads]["collection"] = "Streets"
    for layer, fields in typed.items():
        dialog, _ = make_dialog(server, mode="layer", layers=[layer])
        fill(dialog, **fields)
        choose_level(dialog, "internal")
        run_analyze(dialog)
        publish(dialog)
        entry = identity.layer_entry(layer, SERVER)
        server.live[entry["manifest_key"]] = entry["dataset_id"]
        dialog.done(0)
    both, _ = make_dialog(server, mode="layer", layers=[parks, roads])
    both.overwrite_prompt = lambda info: publish_module.CONTINUE
    return both, server


def told(entry):
    return (
        entry["title"],
        entry.get("description"),
        entry.get("metadata", {}).get("tags"),
        entry.get("collection"),
    )


@pytest.mark.parametrize("typed", [False, True])
def test_web_layers_keep_their_own_details_unless_the_user_types_some(
    make_dialog, typed
):
    both, server = two_web_layers(make_dialog)
    assert both._fields() == {
        "name": "",
        "description": "",
        "tags": "",
        "collection": "",
    }
    own = "Each layer keeps its own"
    boxes = (both.summary_edit, both.tags_edit, both.collection_combo.lineEdit())
    assert [box.placeholderText() for box in boxes] == [own] * 3
    if typed:
        both.tags_edit.setText("town")
        both.summary_edit.setPlainText("For everyone")
        both.collection_combo.setCurrentText("Parks")
    for _ in range(2):
        run_analyze(both)
        publish(both)
        parks, roads = [told(entry) for entry in applies(server)[-1]["datasets"]]
        if typed:
            shared = ("For everyone", ["town"], {"id": "c1"})
            assert parks == ("parks", *shared)
            assert roads == ("Town roads", *shared)
        else:
            assert parks == ("parks", "All parks of the town", ["green"], None)
            streets = {"name": "Streets"}
            assert roads == ("Town roads", "Surveyed", ["roads"], streets)


def test_details_all_web_layers_share_are_shown(make_dialog):
    server = CatalogServer({})
    layers = [point_layer("roads"), point_layer("parks")]
    dialog, _ = make_dialog(server, mode="layer", layers=layers)
    fill(dialog, description="Both", tags="town", collection="Streets")
    choose_level(dialog, "internal")
    run_analyze(dialog)
    publish(dialog)
    again, _ = make_dialog(server, mode="layer", layers=layers)
    assert again._fields() == {
        "name": "",
        "description": "Both",
        "tags": "town",
        "collection": "Streets",
    }
    assert again.tags_edit.placeholderText() == ""


def test_a_description_corrected_in_qgis_replaces_the_one_typed(make_dialog):
    server = CatalogServer({})
    parks = point_layer("parks")
    dialog, _ = make_dialog(server, mode="layer", layers=[parks])
    fill(dialog, name="City parks", description="First draft")
    choose_level(dialog, "internal")
    run_analyze(dialog)
    publish(dialog)
    metadata = parks.metadata()
    metadata.setAbstract("Corrected in QGIS")
    parks.setMetadata(metadata)
    entry = identity.layer_entry(parks, SERVER)
    server.live[entry["manifest_key"]] = entry["dataset_id"]
    again, _ = make_dialog(server)
    choose_level(again, "internal")
    run_analyze(again)
    (sent,) = server.manifests[-1]["datasets"]
    # The name in QGIS didn't change, so the one typed stays.
    assert (sent["title"], sent["description"]) == ("City parks", "Corrected in QGIS")


def test_a_collection_deleted_in_geolens_is_sent_by_its_name(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    identity.remember_details(
        QgsProject.instance(),
        SERVER,
        {"collection": {"id": "gone"}, "collection_name": "Streets"},
    )
    again, _ = make_dialog(server)
    assert again.collection_combo.currentText() == "Streets"
    assert again.collection() == {"name": "Streets"}


def test_a_message_with_a_code_the_plugin_does_not_know_is_shown(make_dialog):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",))
    row = {"severity": "warning", "fix": "Look at it."}
    server.entry_messages = [{**row, "code": "A998", "message": "New about data."}]
    server.map_messages = [{**row, "code": "A999", "message": "New about the map."}]
    run_analyze(dialog)

    def shown():
        table = dialog.messages_table
        return {
            table.item(row, 1).text(): table.item(row, 3).text()
            for row in range(table.rowCount())
        }

    expected = {"A998": "New about data.", "A999": "New about the map."}
    assert expected.items() <= shown().items()
    assert dialog.publish_allowed()
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    publish(dialog)
    assert expected.items() <= shown().items()
    (item,) = [m for m in dialog.jobs.runs[0].outcome.messages if m.code == "A999"]
    assert (item.severity, item.fix) == ("warning", "Look at it.")


def test_the_whole_text_of_a_message_can_be_read(make_dialog):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    text = "A long sentence that says what happens to this layer. " * 8
    server.map_messages = [
        {"severity": "warning", "code": "A999", "message": text, "fix": text}
    ]
    dialog.resize(700, 600)
    dialog.show()
    run_analyze(dialog)
    table = dialog.messages_table
    row = next(r for r in range(table.rowCount()) if table.item(r, 1).text() == "A999")
    assert table.item(row, 3).toolTip() == text
    assert table.item(row, 4).toolTip() == text

    def fits():
        QgsApplication.processEvents()
        return table.rowHeight(row) >= table.sizeHintForRow(row)

    assert fits()
    wide = table.rowHeight(row)
    dialog.resize(560, 600)
    assert fits() and table.rowHeight(row) > wide


def test_analyze_with_nothing_to_report_says_so(make_dialog):
    dialog, _, _ = catalog_dialog(make_dialog, ("parks",))
    dialog._show_messages([])
    assert not dialog.no_messages.isHidden()
    assert "nothing to report" in dialog.no_messages.text()
    assert dialog.messages_table.isHidden() and dialog.fix_button.isHidden()
    dialog._show_messages([analyze.Message("A099", analyze.ERROR, "Something")])
    assert dialog.no_messages.isHidden()
    assert not dialog.messages_table.isHidden()


def test_a_publish_asks_to_save_the_project(make_dialog):
    point_layer("parks")
    dialog, _ = make_dialog(CatalogServer({}))
    choose_level(dialog, "internal")
    run_analyze(dialog)
    publish(dialog)
    assert "Save the project" in dialog.status.text()


@pytest.mark.parametrize("end", ["refused", "cancelled", "failed"])
def test_a_publish_that_did_nothing_leaves_what_the_project_remembers(make_dialog, end):
    dialog, server, _ = catalog_dialog(make_dialog, ("parks",))
    project = QgsProject.instance()
    before = {"name": "Town", "tags": "old"}
    identity.remember_details(project, SERVER, before)
    identity.remember_sharing(project, SERVER, "internal", [])
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    fill(dialog, **TYPED)
    choose_level(dialog, "private")
    run_analyze(dialog)

    def stop():
        if end == "refused":
            server.hidden.add("parks-key")
            server.map_refused = True
        elif end == "cancelled":
            dialog.cancel_running()
        else:
            raise URLError("connection reset")

    server.on_upload = stop
    publish(dialog)
    assert identity.remembered_details(project, SERVER) == before
    assert identity.remembered_sharing(project, SERVER)["level"] == "internal"
    assert "Save the project" not in dialog.status.text()


def test_ticking_publish_as_new_after_a_publish_makes_new_items_again(make_dialog):
    dialog, server, (parks,) = catalog_dialog(make_dialog, ("parks",))
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    sent = []
    for _ in range(2):
        dialog.as_new_box.setChecked(True)
        run_analyze(dialog)
        publish(dialog)
        entry = identity.layer_entry(parks, SERVER)
        server.live[entry["manifest_key"]] = entry["dataset_id"]
        map_key = identity.map_entry(QgsProject.instance(), SERVER)["manifest_key"]
        sent += [entry["manifest_key"], map_key]
        assert not dialog.as_new_box.isChecked()
    assert len(set(sent)) == 4 and "parks-key" not in sent and "map-key" not in sent


def test_compare_fits_and_keeps_the_rename_warning_without_layer_changes(qgis_app):
    info = publish_module.compare.Overwrite(map_name="Town", new_name="Atlas")
    dialog = publish_module.OverwriteDialog(info, SERVER)
    dialog.show()
    dialog.compare_button.setChecked(True)
    QgsApplication.processEvents()
    changes = dialog.changes
    item = changes.topLevelItem(0)
    assert 'Map: Town, which will be called "Atlas"' in dialog.summary.text()
    assert item.text(0) == "No layer comparison available."
    needed = changes.sizeHintForIndex(changes.indexFromItem(item)).width()
    assert changes.visualItemRect(item).width() >= needed
    dialog.close()


def test_the_compare_list_shows_whole_names(qgis_app):
    name = "A dataset with a rather long name that somebody typed " * 3
    info = publish_module.compare.Overwrite(
        map_name="Town", changes=[(publish_module.compare.NEW, name)] * 12
    )
    dialog = publish_module.OverwriteDialog(info, SERVER)
    dialog.show()
    dialog.compare_button.setChecked(True)
    QgsApplication.processEvents()
    changes = dialog.changes
    assert changes.height() > publish_module.CHANGES_HEIGHT + 40
    assert dialog.scroll.height() < changes.height() / 2
    assert changes.columnWidth(1) >= changes.fontMetrics().horizontalAdvance(name)
    assert changes.topLevelItem(0).toolTip(1) == name
    dialog.close()
