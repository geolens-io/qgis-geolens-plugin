"""Syncing layer edits: partial writes, and refusal after a table replacement."""

import json
import os
import shutil
import threading
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("pytest_qgis")

from qgis.core import (  # noqa: E402
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import (  # noqa: E402
    QCoreApplication,
    QDate,
    QDateTime,
    QMetaType,
    QSettings,
    QTime,
)
from qgis.PyQt.QtWidgets import QMessageBox  # noqa: E402

from dock_tasks import settle  # noqa: E402

from geolens_qgis.dialogs import geolens_dock  # noqa: E402

TABLE_ID = "4242"
FEATURES = [
    {
        "type": "Feature",
        "id": gid,
        "geometry": {"type": "Point", "coordinates": [gid, gid]},
        # QGIS reads the timestamp back as 2024-01-02T10:11:12.000.
        "properties": {"name": name, "seen": "2024-01-02T10:11:12", "score": 1.5},
    }
    for gid, name in ((1, "A"), (2, "C"))
]


FAIL = object()


class _Server:
    """An opener serving one editable dataset and recording every write.

    Single-feature reads answer with `table_ids` in turn, repeating the last;
    None leaves the id out, as older servers do, and FAIL answers 500.
    Writes wait for `gate` when it is set, and those using a method in
    `answers` get that (status, body) reply.
    """

    def __init__(
        self,
        table_ids=(TABLE_ID,),
        replaced=False,
        created_in=TABLE_ID,
    ):
        self.table_ids = list(table_ids)
        self.replaced = replaced
        self.created_in = created_in
        self.writes = []
        self.gate = None
        self.writing = threading.Event()
        self.answers = {}

    def __call__(self, request, timeout=0):
        url = urlparse(request.full_url)
        method = request.get_method()
        if method != "GET":
            if self.gate is not None:
                self.writing.set()
                self.gate.wait(10)
            body = json.loads(request.data) if request.data else None
            self.writes.append((method, url.path, parse_qs(url.query), body))
            if method in self.answers:
                status, reply = self.answers[method]
                if status >= 400:
                    return _error(request, status, reply)
                return BytesIO(reply)
            if self.replaced and method in ("PATCH", "DELETE"):
                detail = {"code": "dataset_replaced", "message": "Read it again."}
                return _error(request, 409, {"detail": detail})
            reply = {}
            if method == "POST":
                reply = {"id": 99}
                if self.created_in is not None:
                    reply["table_id"] = self.created_in
            return BytesIO(json.dumps(reply).encode())
        if url.path.startswith("/api/datasets/roads/features/"):
            table_id = self.table_ids[0]
            if len(self.table_ids) > 1:
                self.table_ids.pop(0)
            if table_id is FAIL:
                return _error(request, 500, {"detail": "Database unavailable"})
            single = {**FEATURES[0]}
            if table_id is not None:
                single["table_id"] = table_id
            return BytesIO(json.dumps(single).encode())
        bodies = {
            "/api/search/datasets/": {
                "features": [
                    {
                        "id": "roads",
                        "properties": {"title": "Roads", "geometry_type": "POINT"},
                    }
                ]
            },
            "/api/capabilities": {"flags": {"enable_dataset_editing": True}},
            "/api/collections/roads/items": {
                "type": "FeatureCollection",
                "features": FEATURES,
            },
        }
        if url.path not in bodies:
            return _error(request, 404, {})
        return BytesIO(json.dumps(bodies[url.path]).encode())


def _error(request, status, body):
    payload = BytesIO(json.dumps(body).encode())
    raise HTTPError(request.full_url, status, "Error", {}, payload)


@pytest.fixture
def profile(qgis_app):
    QSettings().remove("geolens")
    yield
    QSettings().remove("geolens")


@pytest.fixture
def loaded(qgis_iface, profile):
    """Load roads into a dock, then hand back (dock, layer) for a given server."""
    from geolens_qgis.dialogs import GeoLensDock

    docks = []

    def load(server):
        dock = GeoLensDock(qgis_iface, opener=server)
        docks.append(dock)
        dock.use_server("https://gis.example.org")
        dock.connect_server()
        settle(dock)
        dock.view_only.setChecked(False)
        dock.results.setCurrentItem(dock.results.topLevelItem(0))
        dock.add_features()
        settle(dock)
        (layer,) = QgsProject.instance().mapLayersByName("Roads")
        qgis_iface.setActiveLayer(layer)
        layer.startEditing()
        return dock, layer

    yield load
    for dock in docks:
        dock.cleanup()
    QgsProject.instance().clear()


def _shown(dock):
    """Every message pushed to the QGIS message bar so far."""
    return " ".join(
        text for texts in dock.iface.messageBar().messages.values() for text in texts
    )


def _fid(layer, gid):
    return next(
        f.id() for f in layer.getFeatures() if f.attribute("_geolens_gid") == gid
    )


def _rename(layer, gid, name):
    layer.changeAttributeValue(_fid(layer, gid), layer.fields().indexOf("name"), name)


def _add(layer, name="new"):
    feature = QgsFeature(layer.fields())
    feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(7, 7)))
    feature.setAttribute("name", name)
    assert layer.addFeature(feature)


def test_an_attribute_edit_sends_only_that_field(loaded):
    dock, layer = loaded(server := _Server())
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/1",
            {"table_id": [TABLE_ID]},
            {"properties": {"name": "B"}},
        )
    ]
    assert "Synchronized 1 change" in _shown(dock)


def test_a_geometry_edit_sends_only_the_geometry(loaded):
    dock, layer = loaded(server := _Server())
    layer.changeGeometry(_fid(layer, 2), QgsGeometry.fromPointXY(QgsPointXY(5, 6)))
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/2",
            {"table_id": [TABLE_ID]},
            {"geometry": {"type": "Point", "coordinates": [5.0, 6.0]}},
        )
    ]
    # Synced, so the next sync has nothing to send.
    dock.sync_active_layer()
    settle(dock)
    assert len(server.writes) == 1


@pytest.mark.parametrize("saved_first", [False, True])
def test_a_map_render_during_a_commit_never_reverts_the_edit(
    loaded, qgis_iface, saved_first, monkeypatch
):
    # A render that opens the file while the edits are committed, by the sync
    # or by saving them first, can leave the layer reading the old features.
    # It takes QGIS's default parallel rendering and happens in a fraction of
    # attempts, so the sync is repeated.
    reads = []

    def observe(read):
        reads.append({gid: feature for _, gid, feature in read})
        return read

    _read_as(monkeypatch, observe)
    canvas = qgis_iface.mapCanvas()
    parallel = canvas.isParallelRenderingEnabled()
    canvas.setParallelRenderingEnabled(True)
    try:
        for attempt in range(150):
            dock, layer = loaded(server := _Server())
            canvas.setLayers([layer])
            canvas.setExtent(layer.extent().buffered(1))
            layer.changeGeometry(
                _fid(layer, 2), QgsGeometry.fromPointXY(QgsPointXY(5, 6))
            )
            _rename(layer, 2, "D")
            canvas.refresh()
            while not canvas.isDrawing():
                QCoreApplication.processEvents()
            if saved_first:
                assert layer.commitChanges()
            reads.clear()
            before = _shown(dock)
            dock.sync_active_layer()
            settle(dock)
            stale = _new(dock, before, STALE)
            if stale:
                # Sync stops rendering before its own commit. A separate
                # save can race the render and require a manual retry.
                assert saved_first, attempt
                assert server.writes == [], attempt
            else:
                assert len(server.writes) == 1, (attempt, server.writes)
            canvas.waitWhileRendering()
            if stale:
                dock.sync_active_layer()
                settle(dock)
                assert reads[0] != reads[-1], attempt
            assert server.writes == [
                (
                    "PATCH",
                    "/api/datasets/roads/features/2",
                    {"table_id": [TABLE_ID]},
                    {
                        "properties": {"name": "D"},
                        "geometry": {"type": "Point", "coordinates": [5, 6]},
                    },
                )
            ], attempt
            dock.sync_active_layer()
            settle(dock)
            assert len(server.writes) == 1, (attempt, server.writes)
            # The render's connection can come back after the sync's own reload.
            geolens_dock._reload(layer)
            (shown,) = [f for f in layer.getFeatures() if f["_geolens_gid"] == 2]
            assert (shown.geometry().asPoint(), shown["name"]) == (
                QgsPointXY(5, 6),
                "D",
            ), attempt
            geometry, values = _in_file(layer)[2]
            assert (geometry["coordinates"], values["name"]) == ([5, 6], "D"), attempt
            QgsProject.instance().removeMapLayer(layer.id())
    finally:
        canvas.setLayers([])
        canvas.setParallelRenderingEnabled(parallel)


STALE = "older copy of this layer, so nothing was sent"


def _in_file(layer):
    """The (geometry, properties) of each feature in the layer's file, by gid."""
    data = json.loads(Path(layer.source().split("|")[0]).read_text())
    return {
        f["properties"]["_geolens_gid"]: (f["geometry"], f["properties"])
        for f in data["features"]
    }


def _show_older(layer, features):
    """Leave `layer` showing `features` while its file holds the current ones.

    A connection that opened the file before a save keeps reading the file
    that the save replaced, and QGIS hands it to later reads.
    """
    path = Path(layer.source().split("|")[0])
    current = path.read_text()

    def replace(text):
        new = path.with_suffix(".new")
        new.write_text(text)
        new.replace(path)

    layer.dataProvider().reloadData()
    replace(json.dumps({**json.loads(current), "features": features}))
    list(layer.getFeatures())
    replace(current)


@pytest.mark.parametrize("saved_first", [False, True])
@pytest.mark.parametrize("editing_first", [False, True])
@pytest.mark.parametrize("older, edited", [("value", 1), ("value", 2), ("missing", 1)])
def test_an_edit_of_a_layer_showing_old_values_sends_only_that_edit(
    loaded, monkeypatch, edited, older, editing_first, saved_first
):
    dock, layer = loaded(server := _Server())
    before = json.loads(Path(layer.source().split("|")[0]).read_text())["features"]
    layer.changeGeometry(_fid(layer, 2), QgsGeometry.fromPointXY(QgsPointXY(5, 6)))
    _rename(layer, 2, "D")
    dock.sync_active_layer()
    settle(dock)
    assert len(server.writes) == 1
    if editing_first:
        assert layer.startEditing()
    _show_older(layer, before if older == "value" else before[:1])
    shown = {f["_geolens_gid"]: f["name"] for f in layer.getFeatures()}
    assert shown == ({1: "A", 2: "C"} if older == "value" else {1: "A"})

    if not editing_first:
        assert layer.startEditing()
    score = layer.fields().indexOf("score")
    assert layer.changeAttributeValue(_fid(layer, edited), score, 9.5)
    if saved_first:
        assert layer.commitChanges()
    for _ in range(3):
        dock.sync_active_layer()
        settle(dock)
    assert [(w[0], w[1][-1], w[3]) for w in server.writes[1:]] == [
        ("PATCH", str(edited), {"properties": {"score": 9.5}})
    ]
    geometry, values = _in_file(layer)[2]
    assert (geometry["coordinates"], values["name"]) == ([5, 6], "D")


def _spelled(path, spelling):
    """Another way to write `path`."""
    path = Path(path)
    if spelling == "dot":
        return f"{path.parent}/./{path.name}"
    if spelling == "relative":
        return os.path.relpath(path)
    if spelling == "link":
        link = path.with_name(f"link_{path.name}")
        link.symlink_to(path)
        return str(link)
    return {"driver": f"GeoJSON:{path}", "sublayer": f"{path}|layername={path.stem}"}[
        spelling
    ]


@pytest.mark.parametrize(
    "spelling", ["duplicate", "dot", "relative", "link", "driver", "sublayer"]
)
def test_only_one_layer_on_a_file_can_be_edited(loaded, spelling):
    dock, layer = loaded(server := _Server())
    layer.rollBack()
    if spelling == "duplicate":
        copy = layer.clone()
    else:
        copy = QgsVectorLayer(_spelled(layer.source(), spelling), "Roads", "ogr")
    copy.setName("Roads copy")
    before = _shown(dock)
    assert QgsProject.instance().addMapLayer(copy).isValid()
    assert not copy.startEditing()
    assert _new(dock, before, "Roads copy uses the same file as Roads, so it is read")
    assert layer.startEditing()
    copy.selectByIds([_fid(copy, 1)])
    _rename(layer, 2, "D")
    assert layer.commitChanges()
    assert copy.selectedFeatureIds() == [_fid(copy, 1)]
    assert {f["_geolens_gid"]: f["name"] for f in copy.getFeatures()} == {
        1: "A",
        2: "D",
    }
    dock.sync_active_layer()
    settle(dock)
    assert [(w[0], w[1][-1], w[3]) for w in server.writes] == [
        ("PATCH", "2", {"properties": {"name": "D"}})
    ]
    assert not copy.startEditing() and layer.startEditing()


def test_a_layer_repointed_to_a_download_cannot_overwrite_it(loaded, tmp_path):
    other = tmp_path / "other.geojson"
    other.write_text(json.dumps({"type": "FeatureCollection", "features": FEATURES}))
    copy = QgsVectorLayer(str(other), "Other", "ogr")
    QgsProject.instance().addMapLayer(copy)
    _, layer = loaded(_Server())
    copy.setDataSource(layer.source(), "Other", "ogr")
    assert not copy.startEditing()
    copy.setReadOnly(False)
    assert not copy.startEditing()
    _rename(layer, 1, "B")
    assert layer.commitChanges()
    assert _in_file(layer)[1][1]["name"] == "B"
    assert copy.getFeature(_fid(copy, 1))["name"] == "B"
    copy.setDataSource(str(other), "Other", "ogr")
    assert copy.startEditing()


def test_an_editing_duplicate_keeps_its_own_edits_without_reverting_saves(
    loaded, tmp_path
):
    from osgeo import gdal
    from geolens_qgis.publish.export import plan_export

    dock, layer = loaded(server := _Server())
    copy = layer.clone()
    copy.setName("Other")
    assert copy.startEditing()
    score = copy.fields().indexOf("score")
    assert copy.changeAttributeValue(_fid(copy, 2), score, 1.0)
    assert layer.deleteAttribute(layer.fields().indexOf("name"))
    QgsProject.instance().addMapLayer(copy)
    assert copy.isModified() and layer.isModified()
    assert layer.commitChanges()
    assert layer.startEditing()
    score = layer.fields().indexOf("score")
    assert layer.changeAttributeValue(_fid(layer, 1), score, 3.5)
    assert layer.commitChanges()
    copy.undoStack().undo()
    assert copy.getFeature(_fid(copy, 2))["score"] == 1.5
    copy.undoStack().redo()
    assert copy.getFeature(_fid(copy, 2))["score"] == 1.0
    assert copy.commitChanges()
    assert _in_file(layer)[1][1]["score"] == 3.5
    assert "name" not in _in_file(layer)[1][1]
    assert geolens_dock._saved_features(copy)[0][2][1]["score"] == 1.0
    assert "Other" in _shown(dock) and "Export this copy" in _shown(dock)
    assert "temporary copy" in copy.name()
    dock.iface.setActiveLayer(copy)
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes

    project = QgsProject.instance()
    copy_id = copy.id()
    path = str(tmp_path / "roads.qgz")
    assert project.write(path)
    project.clear()
    assert project.read(path)
    copy = project.mapLayer(copy_id)
    assert "temporary copy" in copy.name()
    assert copy.getFeature(_fid(copy, 2))["score"] == 1.0
    for server_url in ("https://gis.example.org", "https://other.example.org"):
        plan = plan_export([copy], server_url)
        assert not plan.references and not plan.to_export
        assert [issue.code for issue in plan.issues] == ["A030"]
    target = copy.source().split("|")[0]
    assert gdal.VSIStatL(target) is not None
    dock.cleanup()
    dock.cleanup = lambda: None
    assert gdal.VSIStatL(target) is None


def test_a_commit_rechecks_duplicates_even_if_the_lock_change_was_silent(
    loaded, tmp_path
):
    from geolens_qgis.publish.export import plan_export

    dock, layer = loaded(server := _Server())
    project = QgsProject.instance()
    copy = project.addMapLayer(layer.clone())
    original, duplicate = layer.id(), copy.id()
    before = str(tmp_path / "before.qgz")
    after = str(tmp_path / "after.qgz")
    assert project.write(before)
    copy.blockSignals(True)
    assert copy.setReadOnly(False)
    assert copy.startEditing()
    copy.blockSignals(False)
    _rename(copy, 2, "D")
    _rename(layer, 1, "B")
    assert layer.commitChanges()
    assert copy.commitChanges()
    assert _in_file(layer)[1][1]["name"] == "B"
    assert geolens_dock._saved_features(copy)[0][2][1]["name"] == "D"
    assert project.write(after)
    for path in (after, before):
        project.clear()
        assert project.read(path)
        layer, copy = project.mapLayer(original), project.mapLayer(duplicate)
        assert layer.getFeature(_fid(layer, 1))["name"] == "B"
        assert layer.getFeature(_fid(layer, 2))["name"] == "C"
        assert copy.getFeature(_fid(copy, 1))["name"] == "A"
        assert copy.getFeature(_fid(copy, 2))["name"] == "D"
        assert layer.customProperty("geolens/dataset_id") == "roads"
        assert copy.customProperty("geolens/temporary_copy") is True
        assert not copy.customProperty("geolens/dataset_id")
        assert copy.name().count("temporary copy") == 1
        for target in ("https://gis.example.org", "https://other.example.org"):
            plan = plan_export([copy], target)
            assert not plan.references and not plan.to_export
            assert [issue.code for issue in plan.issues] == ["A030"]
    dock.iface.setActiveLayer(layer)
    dock.sync_active_layer()
    settle(dock)
    assert [w[3] for w in server.writes] == [{"properties": {"name": "B"}}]


@pytest.mark.parametrize("copy_first", [False, True])
@pytest.mark.parametrize("failed", ["memory", "disk"])
def test_failed_copy_method_still_protects_both_saves(
    loaded, monkeypatch, copy_first, failed
):
    from osgeo import gdal

    dock, layer = loaded(server := _Server())
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    _rename(layer, 1, "B")
    if failed == "memory":
        monkeypatch.setattr(gdal, "FileFromMemBuffer", lambda *_: None)
    else:
        monkeypatch.setattr(shutil, "copyfile", _no_space)
    QgsProject.instance().addMapLayer(copy)
    for writer in [copy, layer] if copy_first else [layer, copy]:
        assert writer.commitChanges()
    assert geolens_dock._saved_features(layer)[0][1][1]["name"] == "B"
    assert geolens_dock._saved_features(layer)[0][2][1]["name"] == "C"
    assert geolens_dock._saved_features(copy)[0][1][1]["name"] == "A"
    assert geolens_dock._saved_features(copy)[0][2][1]["name"] == "D"
    dock.sync_active_layer()
    settle(dock)
    assert [w[3] for w in server.writes] == [{"properties": {"name": "B"}}]


def test_the_owner_and_its_views_stay_together_on_project_reload(loaded, tmp_path):
    dock, layer = loaded(server := _Server())
    project = QgsProject.instance()
    view = project.addMapLayer(layer.clone())
    original, peer = layer.id(), view.id()
    project_file = str(tmp_path / "before.qgz")
    assert project.write(project_file)
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    _rename(layer, 1, "B")
    project.addMapLayer(copy)
    assert layer.commitChanges()
    assert copy.commitChanges()
    assert not view.startEditing()
    assert view.getFeature(_fid(view, 1))["name"] == "B"
    project.clear()
    assert project.read(project_file)
    layer = project.mapLayer(original)
    view = project.mapLayer(peer)
    assert not view.startEditing()
    assert _in_file(layer)[1][1]["name"] == "B"
    assert _in_file(view)[2][1]["name"] == "C"
    dock.iface.setActiveLayer(layer)
    dock.sync_active_layer()
    settle(dock)
    assert [w[3] for w in server.writes] == [{"properties": {"name": "B"}}]


def test_editing_duplicates_added_together_each_keep_their_edits(loaded):
    _, layer = loaded(_Server())
    first, second = layer.clone(), layer.clone()
    _rename(layer, 1, "B")
    for copy, name in [(first, "D"), (second, "E")]:
        assert copy.startEditing()
        _rename(copy, 2, name)
    QgsProject.instance().addMapLayers([first, second])
    assert len({first.source(), second.source(), layer.source()}) == 3
    for writer in (first, second, layer):
        assert writer.commitChanges()
    assert _in_file(layer)[1][1]["name"] == "B"
    assert _in_file(first)[2][1]["name"] == "D"
    assert _in_file(second)[2][1]["name"] == "E"


def test_a_late_duplicate_saves_the_old_field_by_its_own_index(loaded):
    dock, layer = loaded(_Server())
    copy = layer.clone()
    assert copy.startEditing()
    assert copy.changeAttributeValue(_fid(copy, 2), copy.fields().indexOf("score"), 1.0)
    assert layer.deleteAttribute(layer.fields().indexOf("name"))
    assert layer.commitChanges()
    assert layer.startEditing()
    assert layer.changeAttributeValue(
        _fid(layer, 1), layer.fields().indexOf("score"), 3.5
    )
    assert layer.commitChanges()
    QgsProject.instance().addMapLayer(copy)
    assert copy.commitChanges()
    assert _in_file(layer)[1][1]["score"] == 3.5
    assert "name" not in _in_file(layer)[1][1]
    saved = geolens_dock._saved_features(copy)[0]
    assert set(saved) == {None, 1, 2}
    assert saved[2][1]["score"] == 1.0
    assert saved[2][1]["name"] == "C"
    assert "wrong values until you save" in _shown(dock)
    assert copy.getFeature(_fid(copy, 2))["score"] == 1.0
    assert copy.startEditing()
    _rename(copy, 2, "D")
    assert copy.commitChanges()
    assert copy.getFeature(_fid(copy, 2))["score"] == 1.0
    assert copy.getFeature(_fid(copy, 2))["name"] == "D"
    assert layer.startEditing()
    assert layer.changeAttributeValue(
        _fid(layer, 2), layer.fields().indexOf("score"), 7.0
    )
    assert layer.commitChanges()
    assert _in_file(layer)[1][1]["score"] == 3.5
    assert _in_file(layer)[2][1]["score"] == 7.0
    assert _in_file(copy)[2][1]["name"] == "D"


def test_repointing_the_owner_at_a_temporary_copy_cannot_sync_it(loaded):
    dock, layer = loaded(server := _Server())
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "OtherName")
    QgsProject.instance().addMapLayer(copy)
    assert copy.commitChanges()
    assert layer.rollBack()
    layer.setDataSource(copy.source(), layer.name(), "ogr")
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes


@pytest.mark.parametrize("failure", ["no storage", "wrong identity"])
def test_a_failed_copy_keeps_both_edits_and_stops_synchronization(
    loaded, monkeypatch, failure
):
    from osgeo import gdal

    def bad_copy(source, target):
        if failure == "no storage":
            raise OSError("No space left on device")
        data = json.loads(Path(source).read_bytes())
        data["features"][0]["properties"]["_geolens_gid"] = 7
        Path(target).write_text(json.dumps(data))

    dock, layer = loaded(server := _Server())
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    _rename(layer, 1, "B")
    monkeypatch.setattr(shutil, "copyfile", bad_copy)
    monkeypatch.setattr(gdal, "FileFromMemBuffer", lambda *_: None)
    QgsProject.instance().addMapLayer(copy)
    assert "Do not save either layer" in _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert copy.isModified() and layer.isModified()
    assert copy.getFeature(_fid(copy, 2))["name"] == "D"
    assert layer.getFeature(_fid(layer, 1))["name"] == "B"


def test_an_empty_field_conflict_cannot_undo_a_saved_rename(loaded):
    dock, layer = loaded(server := _Server())
    assert layer.addAttribute(QgsField("extra", QMetaType.Type.QString))
    assert layer.commitChanges()
    assert "extra" in layer.dataProvider().fields().names()
    copy = QgsProject.instance().addMapLayer(layer.clone())
    copy.blockSignals(True)
    assert copy.setReadOnly(False)
    assert copy.startEditing()
    copy.blockSignals(False)
    _rename(copy, 2, "D")
    assert copy.commitChanges()
    assert _in_file(layer)[2][1]["name"] == "D"
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
        assert _in_file(layer)[2][1]["name"] == "D"
        assert not server.writes
    assert "Do not save either layer" in _shown(dock)
    assert not dock.sync_button.isEnabled()
    assert dock.has_unsynced_edits(layer)
    assert _in_file(layer)[2][1]["name"] == "D"


def _no_space(*args, **kwargs):
    raise OSError("No space left on device")


def _no_storage(monkeypatch):
    from osgeo import gdal

    monkeypatch.setattr(shutil, "copyfile", _no_space)
    monkeypatch.setattr(gdal, "FileFromMemBuffer", lambda *_: None)


@pytest.mark.parametrize("copy_first", [False, True])
def test_a_failed_split_stays_blocked_after_both_writers_close(
    loaded, monkeypatch, copy_first
):
    dock, layer = loaded(server := _Server())
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    _rename(layer, 1, "B")
    with monkeypatch.context() as patch:
        _no_storage(patch)
        QgsProject.instance().addMapLayer(copy)
        for writer in [copy, layer] if copy_first else [layer, copy]:
            assert writer.commitChanges()
    saved = _in_file(layer)
    QgsProject.instance().removeMapLayer(copy.id())
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert _in_file(layer) == saved
    assert not layer.startEditing()


def test_a_conflict_at_delete_confirmation_stops_the_send(loaded, monkeypatch):
    dock, layer = loaded(server := _Server())
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    assert layer.deleteFeature(_fid(layer, 1))
    _no_storage(monkeypatch)

    def confirm(*args):
        QgsProject.instance().addMapLayer(copy)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    dock.sync_active_layer()
    settle(dock)
    assert "Do not save either layer" in _shown(dock)
    assert not server.writes


@pytest.mark.parametrize(
    "reply, expected_id",
    [
        (b'{"id":99}', "99"),
        (b"{}", None),
        (b'{"id":88,"table_id":"777"}', "88"),
    ],
)
def test_a_reply_cannot_store_new_ids_after_a_split_fails(
    loaded, monkeypatch, reply, expected_id
):
    dock, layer = loaded(server := _Server())
    server.answers["POST"] = (200, reply)
    before = _shown(dock)
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    _add(layer)
    _add(layer, "another")
    server.gate = threading.Event()
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: hold the first POST in flight
        path = Path(layer.source().split("|")[0])
        saved = path.read_bytes()
        local_ids = {f["name"]: f.id() for f in layer.getFeatures()}
        _no_storage(monkeypatch)
        QgsProject.instance().addMapLayer(copy)
    finally:
        server.gate.set()
    settle(dock)
    assert not layer.startEditing()
    assert copy.getFeature(_fid(copy, 2))["name"] == "D"
    dock.iface.setActiveLayer(layer)
    dock.sync_active_layer()
    settle(dock)
    assert path.read_bytes() == saved
    assert [method for method, *_ in server.writes] == ["POST"]
    name = server.writes[0][3]["properties"]["name"]
    if expected_id is None:
        assert _new(
            dock, before, f"may have saved the feature with QGIS ID {local_ids[name]}."
        )
        assert not _new(dock, before, "Created (QGIS ID")
    else:
        assert _new(dock, before, f"{local_ids[name]} → {expected_id}.")
    assert _new(dock, before, "check the server before reapplying")
    if expected_id == "88":
        assert _new(dock, before, "replacement dataset")


@pytest.mark.parametrize("updated", [False, True])
def test_a_failed_split_reports_a_refused_create(loaded, monkeypatch, updated):
    server = _Server()
    detail = "Too many feature writes. Retry after 30 seconds."
    server.answers["POST"] = (429, {"detail": detail})
    gate = threading.Event()

    def serve(request, timeout):
        if request.get_method() == "POST":
            server.gate = gate
        return server(request, timeout)

    dock, layer = loaded(serve)
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    if updated:
        _rename(layer, 1, "B")
    _add(layer)
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: split while the POST is in flight
        _no_storage(monkeypatch)
        QgsProject.instance().addMapLayer(copy)
        before = _shown(dock)
    finally:
        gate.set()
    settle(dock)
    assert [method for method, *_ in server.writes] == (
        ["PATCH", "POST"] if updated else ["POST"]
    )
    assert _new(dock, before, "The server is busy. Try again in a moment.")
    assert _new(
        dock,
        before,
        "Do not save either layer. Export your edits separately and use Add "
        "features to check the server before reapplying any edits.",
    )
    assert not _new(dock, before, detail)
    assert _new(dock, before, "Updated (server ID) 1.") == updated
    assert not _new(dock, before, "Created (QGIS ID")
    assert not layer.startEditing()


def test_a_failed_split_reports_the_writes_before_the_last_create(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server()
    gate = threading.Event()

    def serve(request, timeout):
        if request.get_method() == "POST":
            server.gate = gate
        return server(request, timeout)

    dock, layer = loaded(serve)
    before = _shown(dock)
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    _rename(layer, 1, "B")
    assert layer.deleteFeature(_fid(layer, 2))
    _add(layer)
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: PATCH and DELETE have succeeded
        _no_storage(monkeypatch)
        QgsProject.instance().addMapLayer(copy)
        dock.iface.setActiveLayer(copy)
        QgsProject.instance().removeMapLayer(layer.id())
    finally:
        gate.set()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["PATCH", "DELETE", "POST"]
    assert _new(dock, before, "Updated (server ID) 1.")
    assert _new(dock, before, "Deleted (server ID) 2.")
    assert _new(dock, before, "→ 99.")


@pytest.mark.parametrize("target", ["unchanged", "moved", "old file"])
def test_a_failed_split_stops_creates_after_the_owner_leaves(
    loaded, monkeypatch, target
):
    dock, layer = loaded(server := _Server())
    _add(layer)
    _add(layer, "another")
    assert layer.commitChanges()
    before = _shown(dock)
    project = QgsProject.instance()
    view = project.addMapLayer(layer.clone())
    assert view.readOnly()
    original = layer.source()
    server.gate = threading.Event()
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: remove the owner during POST
        if target != "unchanged":
            early = QgsVectorLayer(original, "Early", "ogr")
            assert early.startEditing()
            _rename(early, 1, "B")
            project.addMapLayer(early)
            assert view.source() == layer.source() != original
        dock.iface.setActiveLayer(view)
        project.removeMapLayer(layer.id())
        late = (
            QgsVectorLayer(original, "Late", "ogr")
            if target == "old file"
            else view.clone()
        )
        assert late.startEditing()
        _rename(late, 2, "D")
        _no_storage(monkeypatch)
        project.addMapLayer(late)
    finally:
        server.gate.set()
    settle(dock)
    assert _new(dock, before, "Do not save either layer")
    assert late.getFeature(_fid(late, 2))["name"] == "D"
    if target == "old file":
        assert [method for method, *_ in server.writes] == ["POST", "POST"]
        assert not view.readOnly()
    else:
        assert [method for method, *_ in server.writes] == ["POST"]
        assert _new(dock, before, "→ 99.")
        assert not view.startEditing()


@pytest.mark.parametrize("rejected", ["DELETE", "POST"])
def test_a_failed_split_identifies_writes_before_replacement(
    loaded, monkeypatch, rejected
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server()
    gate = threading.Event()

    def serve(request, timeout):
        if request.get_method() == rejected and server.writes:
            server.gate = gate
            detail = {"code": "dataset_replaced", "message": "Read it again."}
            server.answers[rejected] = (409, {"detail": detail})
        return server(request, timeout)

    dock, layer = loaded(serve)
    before = _shown(dock)
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    if rejected == "DELETE":
        _rename(layer, 1, "B")
        assert layer.deleteFeature(_fid(layer, 2))
    else:
        _add(layer)
        _add(layer, "another")
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: conflict during the rejected write
        _no_storage(monkeypatch)
        QgsProject.instance().addMapLayer(copy)
    finally:
        gate.set()
    settle(dock)
    assert len(server.writes) == 2
    if rejected == "DELETE":
        assert _new(dock, before, "Updated (server ID) 1.")
        assert not _new(dock, before, "Deleted (server ID) 2.")
    else:
        assert _new(dock, before, "→ 99.")
        assert not _new(dock, before, "went into the replacement dataset")
    assert _new(dock, before, "before replacement")
    assert _new(dock, before, "Server IDs may now refer to different features")
    assert not layer.startEditing()


def test_a_named_view_follows_the_owner_into_memory(loaded, monkeypatch):
    _, layer = loaded(_Server())
    view = QgsVectorLayer(_spelled(layer.source(), "sublayer"), "View", "ogr")
    assert QgsProject.instance().addMapLayer(view).isValid()
    copy = layer.clone()
    assert copy.startEditing()
    _rename(copy, 2, "D")
    monkeypatch.setattr(shutil, "copyfile", _no_space)
    QgsProject.instance().addMapLayer(copy)
    assert layer.source().startswith("/vsimem/")
    assert view.isValid() and view.readOnly()
    _rename(layer, 1, "B")
    assert layer.commitChanges()
    assert view.getFeature(_fid(view, 1))["name"] == "B"


@pytest.mark.parametrize("disk_back", [False, True])
def test_a_second_duplicate_can_split_from_a_memory_owner(
    loaded, monkeypatch, disk_back
):
    _, layer = loaded(_Server())
    first = layer.clone()
    assert first.startEditing()
    _rename(first, 2, "D")
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfile", _no_space)
        QgsProject.instance().addMapLayer(first)
    assert layer.source().startswith("/vsimem/")
    second = layer.clone()
    assert second.startEditing()
    _rename(second, 2, "E")
    with monkeypatch.context() as patch:
        if not disk_back:
            patch.setattr(geolens_dock.tempfile, "TemporaryDirectory", _no_space)
        QgsProject.instance().addMapLayer(second)
    assert layer.source().startswith("/vsimem/") != disk_back
    assert len({layer.source(), first.source(), second.source()}) == 3
    _rename(layer, 1, "B")
    for writer in (first, second, layer):
        assert writer.commitChanges()
    assert geolens_dock._saved_features(layer)[0][1][1]["name"] == "B"
    assert geolens_dock._saved_features(first)[0][2][1]["name"] == "D"
    assert geolens_dock._saved_features(second)[0][2][1]["name"] == "E"


def test_a_copy_already_read_only_stays_that_way(loaded):
    dock, layer = loaded(_Server())
    copy = layer.clone()
    assert copy.setReadOnly(True)
    project = QgsProject.instance()
    project.addMapLayer(copy)
    project.removeMapLayer(layer.id())
    assert not copy.startEditing()
    dock.cleanup()
    dock.cleanup = lambda: None
    assert not copy.startEditing()


def test_case_variants_share_the_lock_only_if_they_name_the_same_file(loaded):
    _, layer = loaded(_Server())
    path = Path(layer.source())
    other = path.with_name(path.name.swapcase())
    if not other.exists():
        other.write_bytes(path.read_bytes())
    try:
        copy = QgsVectorLayer(str(other), "Other", "ogr")
        QgsProject.instance().addMapLayer(copy)
        assert copy.isValid()
        assert copy.startEditing() != path.samefile(other)
        QgsProject.instance().removeMapLayer(copy.id())
    finally:
        if not path.samefile(other):
            other.unlink()


@pytest.mark.parametrize("reopen", [False, True])
def test_a_field_added_or_dropped_with_a_duplicate_sends_only_the_edits(
    loaded, monkeypatch, tmp_path, reopen
):
    third = {
        "type": "Feature",
        "id": 3,
        "geometry": {"type": "Point", "coordinates": [3, 3]},
        "properties": {**FEATURES[0]["properties"], "name": "D"},
    }
    monkeypatch.setitem(globals(), "FEATURES", [*FEATURES, third])
    dock, layer = loaded(server := _Server())
    layer.rollBack()
    copy = QgsProject.instance().addMapLayer(layer.clone())

    def seen(name):
        return {f["_geolens_gid"]: f[name] for f in copy.getFeatures()}

    assert layer.startEditing()
    assert layer.addAttribute(QgsField("extra", QMetaType.Type.QString))
    assert layer.commitChanges()
    assert layer.startEditing()
    score = layer.fields().indexOf("score")
    assert layer.changeAttributeValue(_fid(layer, 2), score, 12.0)
    assert layer.commitChanges()
    assert seen("score")[2] == 12.0 and _in_file(layer)[2][1]["score"] == 12.0
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/2",
            {"table_id": [TABLE_ID]},
            {"properties": {"score": 12.0}},
        )
    ]
    assert not dock.has_unsynced_edits(layer)
    if reopen:
        project = QgsProject.instance()
        ids = layer.id(), copy.id()
        path = str(tmp_path / "roads.qgz")
        assert project.write(path)
        project.clear()
        assert project.read(path)
        layer, copy = map(project.mapLayer, ids)
        dock.iface.setActiveLayer(layer)
        assert not dock.has_unsynced_edits(layer)
    server.writes.clear()
    assert layer.startEditing()
    _rename(layer, 1, "B")
    assert layer.commitChanges()
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert [body for *_, body in server.writes] == [{"properties": {"name": "B"}}]
    assert not dock.has_unsynced_edits(layer)
    server.writes.clear()
    assert layer.startEditing()
    assert layer.deleteAttribute(layer.fields().indexOf("name"))
    assert layer.commitChanges()
    for value in (3.5, 4.5):
        assert layer.startEditing()
        score = layer.fields().indexOf("score")
        assert layer.changeAttributeValue(_fid(layer, 1), score, value)
        assert layer.commitChanges()
    assert copy.fields().names() == layer.fields().names()
    assert seen("score") == {1: 4.5, 2: 12.0, 3: 1.5}
    for _ in range(3):
        dock.sync_active_layer()
        settle(dock)
    assert not [w for w in server.writes if w[0] == "DELETE" or "geometry" in w[3]]
    assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("patch", [False, True])
def test_creates_omit_empty_local_fields_but_keep_known_nulls(loaded, patch):
    dock, layer = loaded(server := _Server())
    assert layer.addAttribute(QgsField("extra", QMetaType.Type.QString))
    assert layer.commitChanges()
    assert layer.startEditing()
    if patch:
        assert layer.changeAttributeValue(
            _fid(layer, 2), layer.fields().indexOf("score"), 12.0
        )
    _add(layer)
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == (
        ["PATCH", "POST"] if patch else ["POST"]
    )
    properties = server.writes[-1][3]["properties"]
    assert "extra" not in properties
    assert properties["score"] is None and properties["name"] == "new"
    assert not dock.has_unsynced_edits(layer)
    assert layer.startEditing()
    _rename(layer, 99, "changed")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes[-1][0:2] == ("PATCH", "/api/datasets/roads/features/99")
    assert server.writes[-1][3] == {"properties": {"name": "changed"}}
    assert not dock.has_unsynced_edits(layer)


def test_a_created_id_is_visible_when_a_render_keeps_the_old_file(loaded, monkeypatch):
    dock, layer = loaded(server := _Server())
    _add(layer)
    assert layer.commitChanges()
    previous = json.loads(Path(layer.source().split("|")[0]).read_text())["features"]
    commit = layer.commitChanges

    def save_with_old_reader():
        saved = commit()
        if saved:
            _show_older(layer, previous)
        return saved

    monkeypatch.setattr(layer, "commitChanges", save_with_old_reader)
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"]
    assert _in_file(layer)[99][1]["name"] == "new"
    assert layer.getFeature(_fid(layer, 99))["name"] == "new"


@pytest.mark.parametrize(
    "reply",
    [b'{"id":', b"", b"{}", b'{"id":true}', "timeout", "incomplete", 408, 502],
)
def test_an_unconfirmed_create_stops_the_batch_and_cannot_be_repeated(loaded, reply):
    server = _Server()
    saved = []

    def serve(request, timeout):
        response = server(request, timeout)
        if request.get_method() == "POST":
            saved.append(server.writes[-1][3]["properties"]["name"])
            if len(saved) == 2:
                if reply == "timeout":
                    raise TimeoutError()
                if reply == "incomplete":
                    raise IncompleteRead(b"{")
                if isinstance(reply, int):
                    return _error(request, reply, {})
                return BytesIO(reply)
        return response

    dock, layer = loaded(serve)
    for name in ("P", "Q", "R"):
        _add(layer, name)
    assert layer.commitChanges()
    local_ids = {f["name"]: f.id() for f in layer.getFeatures()}
    before = _shown(dock)
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert len(saved) == 2
    assert layer.getFeature(_fid(layer, 99))["name"] == saved[0]
    assert {f["name"] for f in layer.getFeatures()} == set(local_ids)
    assert not layer.readOnly()
    assert not dock.sync_button.isEnabled()
    assert dock.has_unsynced_edits(layer)
    assert _new(
        dock, before, f"may have saved the feature with QGIS ID {local_ids[saved[1]]}."
    )
    assert _new(dock, before, "check the server before reapplying")
    assert not _new(dock, before, "Synchronized ")


def test_a_created_id_still_hidden_after_reload_stops_sync(loaded, monkeypatch):
    dock, layer = loaded(server := _Server())
    _add(layer)
    assert layer.commitChanges()
    previous = json.loads(Path(layer.source().split("|")[0]).read_text())["features"]
    fid = next(f.id() for f in layer.getFeatures() if f["name"] == "new")
    reload_layer = geolens_dock._reload

    def reload_with_old_reader(target):
        reload_layer(target)
        if server.writes:
            _show_older(target, previous)

    before = _shown(dock)
    with monkeypatch.context() as patch:
        patch.setattr(geolens_dock, "_reload", reload_with_old_reader)
        dock.sync_active_layer()
        settle(dock)
    assert _in_file(layer)[99][1]["name"] == "new"
    assert not dock.sync_button.isEnabled()
    assert _new(dock, before, f"{fid} → 99.")
    assert not _new(dock, before, "Synchronized ")
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"]


@pytest.mark.parametrize("failure", ["stopRendering", "reloadData"])
def test_a_failed_id_save_keeps_the_unconfirmed_create_warning(
    loaded, monkeypatch, failure
):
    server = _Server()

    def serve(request, timeout):
        response = server(request, timeout)
        if request.get_method() == "POST":
            server.answers["POST"] = (200, b"")
        return response

    dock, layer = loaded(serve)
    _add(layer, "P")
    _add(layer, "Q")
    assert layer.commitChanges()
    local_ids = {f["name"]: f.id() for f in layer.getFeatures()}
    target = (
        dock.iface.mapCanvas() if failure == "stopRendering" else layer.dataProvider()
    )
    original = getattr(target, failure)
    failed = False

    def fail_once():
        nonlocal failed
        if server.writes and not failed:
            failed = True
            raise RuntimeError("provider unavailable")
        return original()

    before = _shown(dock)
    with monkeypatch.context() as patch:
        patch.setattr(target, failure, fail_once)
        dock.sync_active_layer()
        settle(dock)
    assert failed

    def refuse_delete(*args):
        pytest.fail("Sync offered to delete the confirmed feature")

    monkeypatch.setattr(QMessageBox, "question", refuse_delete)
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["POST", "POST"]
    confirmed, uncertain = [
        local_ids[body["properties"]["name"]] for *_, body in server.writes
    ]
    assert _new(dock, before, f"{confirmed} → 99.")
    assert _new(dock, before, f"may have saved the feature with QGIS ID {uncertain}.")
    assert _new(dock, before, "check the server before reapplying")
    assert not dock.sync_button.isEnabled()
    assert dock.has_unsynced_edits(layer)
    if failure == "reloadData":
        assert (
            _in_file(layer)[99][1]["name"] == server.writes[0][3]["properties"]["name"]
        )


def test_create_with_a_populated_local_field_can_be_corrected_and_retried(loaded):
    dock, layer = loaded(server := _Server())
    server.answers["POST"] = (422, {"detail": "Unknown field: extra."})
    assert layer.addAttribute(QgsField("extra", QMetaType.Type.QString))
    _add(layer)
    index = layer.fields().indexOf("extra")
    fid = next(f.id() for f in layer.getFeatures() if f["name"] == "new")
    assert layer.changeAttributeValue(fid, index, "keep me")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes[-1][3]["properties"]["extra"] == "keep me"
    assert "Synchronized 0/1; 1 failed." in _shown(dock)
    assert dock.has_unsynced_edits(layer)
    assert layer.startEditing()
    row = next(f for f in layer.getFeatures() if f["name"] == "new")
    assert row["extra"] == "keep me"
    assert layer.changeAttributeValue(row.id(), layer.fields().indexOf("extra"), None)
    del server.answers["POST"]
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert [method for method, *_ in server.writes] == ["POST", "POST"]
    assert "extra" not in server.writes[-1][3]["properties"]
    assert not dock.has_unsynced_edits(layer)


@pytest.mark.parametrize(
    "fail", [None, "addAttribute", "changeAttributeValue", "commitChanges"]
)
def test_first_create_on_an_empty_layer_is_never_repeated(loaded, monkeypatch, fail):
    monkeypatch.setitem(globals(), "FEATURES", [])
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    assert layer.addAttribute(QgsField("name", QMetaType.Type.QString))
    assert layer.addAttribute(QgsField("extra", QMetaType.Type.QString))
    # OGR loads an empty collection as a table.
    feature = QgsFeature(layer.fields())
    feature.setAttribute("name", "new")
    assert layer.addFeature(feature)
    assert layer.commitChanges()
    if fail:
        monkeypatch.setattr(layer, fail, lambda *args: False)
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"]
    if fail:
        assert "could not be stored locally" in _shown(dock)
        assert dock.has_unsynced_edits(layer)
        return
    assert server.writes[0][3]["properties"] == {"name": "new"}
    assert not dock.has_unsynced_edits(layer)
    assert layer.startEditing()
    _rename(layer, 99, "changed")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes[-1][0:2] == ("PATCH", "/api/datasets/roads/features/99")


def test_clearing_an_existing_value_sends_null(loaded):
    dock, layer = loaded(server := _Server())
    _rename(layer, 1, None)
    dock.sync_active_layer()
    settle(dock)
    assert [body for *_, body in server.writes] == [{"properties": {"name": None}}]


def test_a_populated_new_field_still_reports_the_server_refusal(loaded):
    dock, layer = loaded(server := _Server())
    server.answers["PATCH"] = (422, {"detail": "Unknown field: extra."})
    assert layer.addAttribute(QgsField("extra", QMetaType.Type.QString))
    assert layer.changeAttributeValue(
        _fid(layer, 2), layer.fields().indexOf("extra"), "new value"
    )
    dock.sync_active_layer()
    settle(dock)
    assert [body for *_, body in server.writes] == [
        {"properties": {"extra": "new value"}}
    ]
    assert "Synchronized 0/1; 1 failed." in _shown(dock)
    assert dock.has_unsynced_edits(layer)


def test_a_duplicate_can_be_edited_once_the_first_layer_is_gone(loaded, tmp_path):
    dock, layer = loaded(_Server())
    layer.rollBack()
    project = QgsProject.instance()
    ids = [project.addMapLayer(layer.clone()).id() for _ in range(6)]
    path = str(tmp_path / "roads.qgz")
    assert project.write(path)
    first = layer.id()
    before = _shown(dock)
    project.clear()
    assert project.read(path)
    # Read again, the project still has one layer to edit, and no new message.
    assert not any(project.mapLayer(i).startEditing() for i in ids)
    assert project.mapLayer(first).startEditing()
    assert project.mapLayer(first).rollBack()
    assert _shown(dock) == before
    project.removeMapLayer(first)
    editable = [i for i in ids if project.mapLayer(i).startEditing()]
    assert len(editable) == 1
    # A layer pasted later doesn't take over.
    assert not project.addMapLayer(project.mapLayer(ids[0]).clone()).startEditing()
    assert project.mapLayer(editable[0]).isEditable()
    dock.cleanup()
    assert not any(project.mapLayer(i).readOnly() for i in ids)
    dock.cleanup = lambda: None


@pytest.mark.parametrize("explicit", [False, True])
def test_a_duplicate_made_during_a_sync_stays_read_only(loaded, explicit):
    dock, layer = loaded(server := _Server())
    _rename(layer, 1, "B")
    server.gate = threading.Event()
    project = QgsProject.instance()
    try:
        dock.sync_active_layer()
        copy = layer.clone()
        if explicit:
            if copy.readOnly():
                assert copy.setReadOnly(False)
            assert copy.setReadOnly(True)
        project.addMapLayer(copy)
        assert layer.readOnly() and copy.readOnly()
    finally:
        server.gate.set()
    settle(dock)
    assert not layer.readOnly() and copy.readOnly()
    project.removeMapLayer(layer.id())
    if explicit:
        assert not copy.startEditing()
    if copy.readOnly():
        assert copy.setReadOnly(False)
    assert copy.startEditing()
    assert copy.rollBack()


def _new(dock, before, text):
    """Whether `text` was shown since `_shown` returned `before`."""
    return _shown(dock).count(text) > before.count(text)


def _read_as(monkeypatch, change):
    """Make the sync's read of the layer return `change` of what it holds."""
    real = geolens_dock._exported_features

    def stale(layer):
        return change(list(real(layer)))

    monkeypatch.setattr(geolens_dock, "_exported_features", stale)


def test_a_read_older_than_the_file_sends_no_update(loaded, monkeypatch):
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    layer.changeGeometry(_fid(layer, 2), QgsGeometry.fromPointXY(QgsPointXY(5, 6)))
    dock.sync_active_layer()
    settle(dock)
    old = FEATURES[1]["geometry"]
    _read_as(
        monkeypatch,
        lambda read: [
            (fid, gid, {**f, "geometry": old} if gid == 2 else f)
            for fid, gid, f in read
        ],
    )
    dock.sync_active_layer()
    settle(dock)
    assert len(server.writes) == 1
    assert _new(dock, shown, STALE)


@pytest.mark.parametrize("saved_first", [False, True])
def test_a_read_that_misses_an_edit_warns_and_a_retry_sends_it_once(
    loaded, monkeypatch, saved_first
):
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    _rename(layer, 2, "D")
    if saved_first:
        assert layer.commitChanges()
    with monkeypatch.context() as stale:
        _read_gid_as(stale, 2, _with("name", "C"))
        dock.sync_active_layer()
        settle(dock)
        assert server.writes == []
        assert _new(dock, shown, STALE)

    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/2",
            {"table_id": [TABLE_ID]},
            {"properties": {"name": "D"}},
        )
    ]
    dock.sync_active_layer()
    settle(dock)
    assert len(server.writes) == 1


def test_a_read_missing_a_saved_feature_deletes_nothing(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    _read_as(monkeypatch, lambda read: [r for r in read if r[1] != 2])
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert _new(dock, shown, STALE)


def _read_gid_as(monkeypatch, wanted, change):
    """Make the sync's read return `change` of the feature with gid `wanted`."""
    _read_as(
        monkeypatch,
        lambda read: [
            (fid, gid, change(f) if gid == wanted else f) for fid, gid, f in read
        ],
    )


def _with(key, value):
    return lambda f: {**f, "properties": {**f["properties"], key: value}}


@pytest.mark.parametrize(
    "key, older",
    [("seen", "2023-12-31T09:00:00.000"), ("tags", {"a": 0})],
    ids=["date", "json"],
)
def test_a_read_of_an_older_date_or_json_value_sends_nothing(
    loaded, monkeypatch, key, older
):
    features = [
        {**f, "properties": {**f["properties"], "tags": {"a": 1}}} for f in FEATURES
    ]
    monkeypatch.setitem(globals(), "FEATURES", features)
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    _read_gid_as(monkeypatch, 1, _with(key, older))
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert _new(dock, shown, STALE)


def _passes_the_file_check(loaded, monkeypatch, gid, geometry=None, properties=()):
    """Load FEATURES with feature `gid` changed, and check that a sync of the
    file as loaded sends nothing and one after renaming it sends the name."""
    features = [dict(f) for f in FEATURES]
    for f in features:
        if f["id"] == gid:
            f["properties"] = {**f["properties"], **dict(properties)}
            f["geometry"] = geometry or f["geometry"]
    monkeypatch.setitem(globals(), "FEATURES", features)
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    layer.rollBack()
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    # The commit rewrites the file.
    layer.startEditing()
    _rename(layer, gid, "B")
    dock.sync_active_layer()
    settle(dock)
    assert [body["properties"]["name"] for *_, body in server.writes] == ["B"]
    assert not _new(dock, shown, STALE)


@pytest.mark.parametrize(
    "coordinates",
    [
        [10.5, 20.25, 4358.27],
        [583960.0599999999, 4507523.123456789, 4608.0599999999995],
        [-4100.123456789, 8200.987654321, -4100.37],
    ],
    ids=["elevation", "projected", "negative"],
)
def test_large_coordinates_pass_the_file_check(loaded, monkeypatch, coordinates):
    geometry = {"type": "Point", "coordinates": coordinates}
    _passes_the_file_check(loaded, monkeypatch, 2, geometry=geometry)


@pytest.mark.parametrize(
    "properties",
    [
        {"seen": "2024-01-02T10:11:12.9996"},
        {"seen": "2024-01-02T10:11:59.9997+02:00"},
        {"at": "23:59:59.9995"},
    ],
    ids=["datetime", "second-59", "time"],
)
def test_a_fraction_that_rounds_to_the_next_second_passes_the_file_check(
    loaded, monkeypatch, properties
):
    _passes_the_file_check(loaded, monkeypatch, 1, properties=properties)


@pytest.mark.parametrize(
    "properties",
    [{"seen": "2024-01-02T10:00:00.878500"}, {"at": "10:00:00.878500"}],
    ids=["datetime", "time"],
)
def test_a_half_millisecond_passes_the_file_check(loaded, monkeypatch, properties):
    _passes_the_file_check(loaded, monkeypatch, 1, properties=properties)


def test_a_field_shown_through_a_value_map_syncs_its_stored_value(loaded):
    from qgis.core import QgsEditorWidgetSetup

    dock, layer = loaded(server := _Server())
    layer.setEditorWidgetSetup(
        layer.fields().indexOf("score"),
        QgsEditorWidgetSetup("ValueMap", {"map": [{"High": "1.5"}]}),
    )
    shown = _shown(dock)
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert [body["properties"]["name"] for *_, body in server.writes] == ["B"]
    assert all("score" not in body["properties"] for *_, body in server.writes)
    assert not _new(dock, shown, STALE)


def test_a_local_time_skipped_by_daylight_saving_passes_the_file_check(
    loaded, monkeypatch
):
    import time

    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        _passes_the_file_check(
            loaded, monkeypatch, 1, properties={"seen": "2024-03-10T02:30:00"}
        )
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize(
    "change",
    [
        _with("score", 1.5000005),
        lambda f: {**f, "geometry": {"type": "Point", "coordinates": [1.0000005, 1]}},
        lambda f: {**f, "geometry": {"type": "Point", "coordinates": [1.000000001, 1]}},
    ],
    ids=["number", "geometry", "geometry-1e-9"],
)
def test_a_read_off_by_less_than_a_millionth_sends_nothing(loaded, monkeypatch, change):
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    _read_gid_as(monkeypatch, 1, change)
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert _new(dock, shown, STALE)


def _first_new(change):
    """A read change applying `change` to the read's first new feature."""

    def apply(read):
        i = next(i for i, (_fid, gid, _f) in enumerate(read) if gid is None)
        fid, gid, feature = read[i]
        return [*read[:i], (fid, gid, change(feature)), *read[i + 1 :]]

    return apply


@pytest.mark.parametrize(
    "names, change",
    [
        (
            ["new"],
            lambda f: {**f, "geometry": {"type": "Point", "coordinates": [7.0, 8.0]}},
        ),
        # The file holds "new" twice and "other" once; the read, the reverse.
        (["new", "new", "other"], _with("name", "other")),
    ],
    ids=["moved", "duplicated"],
)
def test_a_read_older_than_the_file_sends_no_new_features(
    loaded, monkeypatch, names, change
):
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    for name in names:
        _add(layer, name)
    _read_as(monkeypatch, _first_new(change))
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert _new(dock, shown, STALE)


def test_new_features_read_in_another_order_pass_the_file_check(loaded, monkeypatch):
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    _add(layer)
    _add(layer, "other")
    _read_as(monkeypatch, lambda read: read[::-1])
    dock.sync_active_layer()
    settle(dock)
    assert sorted(body["properties"]["name"] for *_, body in server.writes) == [
        "new",
        "other",
    ]
    assert not _new(dock, shown, STALE)


def test_a_filtered_layer_is_not_synchronized(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    assert layer.commitChanges()
    assert layer.setSubsetString("\"name\" = 'A'")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert _new(dock, shown, "Clear the filter, then synchronize")


def test_a_layer_file_ogr_cannot_read_sends_nothing(loaded, monkeypatch):
    from osgeo import ogr

    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    _rename(layer, 1, "B")
    monkeypatch.setattr(ogr, "Open", lambda *_: None)
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert _new(dock, shown, "couldn't read this layer's file")


def test_a_sync_of_every_kind_of_edit_passes_the_file_check(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    fid = _fid(layer, 1)
    index = layer.fields().indexOf
    when = QDateTime(QDate(2025, 3, 4), QTime(5, 6, 7))
    layer.changeAttributeValue(fid, index("seen"), when)
    layer.changeAttributeValue(fid, index("score"), 2.123456789)
    layer.changeAttributeValue(fid, index("name"), None)
    layer.changeGeometry(fid, QgsGeometry.fromPointXY(QgsPointXY(3.123456789, 4.5)))
    layer.deleteFeature(_fid(layer, 2))
    _add(layer)
    dock.sync_active_layer()
    settle(dock)
    assert [(method, path) for method, path, *_ in server.writes] == [
        ("PATCH", "/api/datasets/roads/features/1"),
        ("DELETE", "/api/datasets/roads/features/2"),
        ("POST", "/api/datasets/roads/features/"),
    ]
    patch = server.writes[0][3]
    assert patch["properties"]["name"] is None
    assert patch["properties"]["score"] == pytest.approx(2.123456789)
    assert patch["properties"]["seen"].startswith("2025-03-04T05:06:07")
    assert patch["geometry"]["coordinates"] == pytest.approx([3.123457, 4.5])
    dock.sync_active_layer()
    settle(dock)
    assert len(server.writes) == 3
    assert not _new(dock, shown, STALE)


def test_geometry_collections_pass_the_file_check(loaded, monkeypatch):
    collections = [
        {
            **feature,
            "geometry": {
                "type": "GeometryCollection",
                "geometries": [
                    feature["geometry"],
                    {"type": "LineString", "coordinates": [[0, 0], [1.123456789, 2]]},
                ],
            },
        }
        for feature in FEATURES
    ]
    monkeypatch.setitem(globals(), "FEATURES", collections)
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    _rename(layer, 2, "D")
    dock.sync_active_layer()
    settle(dock)
    assert [body for *_, body in server.writes] == [{"properties": {"name": "D"}}]
    assert not _new(dock, shown, STALE)


def test_checking_for_unsynced_edits_keeps_the_selection(loaded):
    dock, layer = loaded(_Server())
    layer.selectByIds([_fid(layer, 1)])
    assert not dock.has_unsynced_edits(layer)
    assert layer.selectedFeatureIds() == [_fid(layer, 1)]


def test_a_vertex_is_sent_at_full_precision(loaded):
    dock, layer = loaded(server := _Server())
    point = QgsPointXY(5.1234567891, 6.9876543211)
    layer.changeGeometry(_fid(layer, 2), QgsGeometry.fromPointXY(point))
    dock.sync_active_layer()
    settle(dock)
    *_, body = server.writes[0]
    assert body["geometry"]["coordinates"] == [5.1234567891, 6.9876543211]


def test_guarded_writes_carry_the_table_id_and_precede_creates(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    _rename(layer, 1, "B")
    layer.deleteFeature(_fid(layer, 2))
    _add(layer)
    dock.sync_active_layer()
    settle(dock)
    assert [(method, path, query) for method, path, query, _ in server.writes] == [
        ("PATCH", "/api/datasets/roads/features/1", {"table_id": [TABLE_ID]}),
        ("DELETE", "/api/datasets/roads/features/2", {"table_id": [TABLE_ID]}),
        # GeoLens takes no table id on a create.
        ("POST", "/api/datasets/roads/features/", {}),
    ]


def test_a_replaced_dataset_stops_the_sync_and_keeps_the_edits(loaded):
    dock, layer = loaded(server := _Server(replaced=True))
    _rename(layer, 1, "B")
    _rename(layer, 2, "D")
    _add(layer)
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["PATCH"]
    assert layer.id() not in dock.baselines
    assert not dock.sync_button.isEnabled()
    assert layer.isEditable()
    names = sorted(str(f.attribute("name")) for f in layer.getFeatures())
    assert names == ["B", "D", "new"]
    assert "replaced on the GeoLens server" in _shown(dock)


def test_a_server_without_table_ids_syncs_without_one(loaded):
    dock, layer = loaded(server := _Server(table_ids=[None], created_in=None))
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert [(method, query) for method, _, query, _ in server.writes] == [("PATCH", {})]


def test_a_replaced_dataset_gets_no_new_features(loaded):
    dock, layer = loaded(server := _Server(table_ids=[TABLE_ID, TABLE_ID, "777"]))
    _add(layer)
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert layer.id() not in dock.baselines
    assert layer.isEditable()
    assert "replaced on the GeoLens server" in _shown(dock)


def test_creates_wait_until_the_table_can_be_confirmed(loaded):
    dock, layer = loaded(server := _Server(table_ids=[TABLE_ID, TABLE_ID, FAIL]))
    _add(layer)
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert layer.id() in dock.baselines
    assert "couldn't confirm" in _shown(dock)


@pytest.mark.parametrize("confirmed", [True, False])
def test_a_create_into_a_replacement_stops_the_sync(loaded, confirmed):
    dock, layer = loaded(server := _Server(created_in="777"))
    if not confirmed:
        server.answers["POST"] = (200, b'{"table_id":"777"}')
    _add(layer)
    _add(layer)
    before = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"]
    assert layer.id() not in dock.baselines
    assert _new(dock, before, "One new feature was added") == confirmed
    if not confirmed:
        assert _new(dock, before, "may have saved the feature with QGIS ID")
        assert _new(dock, before, "The dataset was replaced")


@pytest.mark.parametrize(
    "table_ids, shown",
    [
        ([TABLE_ID, "777"], "replaced on the server while it was loading"),
        ([FAIL, TABLE_ID], "couldn't confirm which version"),
        ([TABLE_ID, FAIL], "couldn't confirm which version"),
    ],
    ids=["replaced-during-load", "read-before-fails", "read-after-fails"],
)
def test_a_load_that_cant_be_pinned_to_one_table_is_not_syncable(
    loaded, table_ids, shown
):
    dock, layer = loaded(_Server(table_ids=table_ids))
    assert layer.id() not in dock.baselines
    assert layer.customProperty("geolens/editable") is False
    assert not dock.sync_button.isEnabled()
    assert shown in _shown(dock)


@pytest.mark.parametrize("edit", [False, True], ids=["field-only", "with-an-edit"])
def test_a_removed_field_is_reported_not_cleared(loaded, edit):
    dock, layer = loaded(server := _Server())
    layer.deleteAttribute(layer.fields().indexOf("score"))
    if edit:
        _rename(layer, 1, "B")
    dock.iface.messageBar().clear_messages()
    dock.sync_active_layer()
    settle(dock)
    expected = [{"properties": {"name": "B"}}] if edit else []
    assert [body for *_, body in server.writes] == expected
    shown = _shown(dock)
    assert "keeps their values: score." in shown
    if edit:
        assert shown.index("Removed fields") < shown.index("Synchronized 1 change")


def test_the_sync_runs_in_the_background_with_the_layer_locked(loaded):
    dock, layer = loaded(server := _Server())
    server.gate = threading.Event()
    _rename(layer, 1, "B")
    try:
        dock.sync_active_layer()
        assert dock.status.text() == "Synchronizing Roads…"
        assert not dock.sync_button.isEnabled()
        # An edit made now would join the session that stores new IDs.
        assert not layer.startEditing()
        dock.sync_active_layer()
    finally:
        server.gate.set()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["PATCH"]
    assert dock.sync_button.isEnabled()
    assert layer.startEditing()
    assert "Synchronized 1 change" in _shown(dock)


def test_a_failed_write_is_reported_and_sync_stays_available(loaded):
    dock, layer = loaded(server := _Server())
    server.answers["PATCH"] = (500, {"detail": "Database unavailable"})
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert "Synchronized 0/1; 1 failed" in _shown(dock)
    assert dock.sync_button.isEnabled()
    # Unsent, so the next sync tries it again.
    del server.answers["PATCH"]
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["PATCH", "PATCH"]


def test_a_reply_that_stops_the_sync_keeps_what_was_written(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    server.answers["DELETE"] = (200, b"<html>not json</html>")
    _rename(layer, 1, "B")
    layer.deleteFeature(_fid(layer, 2))
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["PATCH", "DELETE"]
    assert not layer.readOnly()
    # The rename reached the server, so only the delete is sent again.
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["PATCH", "DELETE", "DELETE"]


@pytest.mark.parametrize("during", ["absent", "reopened", "other"])
def test_a_create_cannot_be_repeated_after_its_layer_is_removed(
    loaded, tmp_path, monkeypatch, during
):
    questions = []

    def confirm(*args):
        questions.append(args)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    dock, layer = loaded(server := _Server())
    _add(layer)
    assert layer.commitChanges()
    layer_id = layer.id()
    project = QgsProject.instance()
    path = str(tmp_path / "roads.qgz")
    assert project.write(path)
    server.gate = threading.Event()
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: switch projects during the POST
        project.clear()
        if during == "reopened":
            assert project.read(path)
            reopened = project.mapLayer(layer_id)
            assert reopened.startEditing()
            _rename(reopened, 1, "pending")
        elif during == "other":
            other = QgsVectorLayer("Point?field=name:string", "Other", "memory")
            other.setId(layer_id)
            assert other.setReadOnly(True)
            project.addMapLayer(other)
    finally:
        server.gate.set()
    settle(dock)
    if during == "other":
        assert other.readOnly()
        assert other.fields().names() == ["name"]
    if during == "reopened":
        assert reopened.isModified()
        assert reopened.getFeature(_fid(reopened, 1))["name"] == "pending"
        assert reopened.rollBack()
    project.clear()
    assert project.read(path)
    layer = project.mapLayer(layer_id)
    dock.iface.setActiveLayer(layer)
    dock.sync_active_layer()
    settle(dock)
    assert not questions
    assert [method for method, *_ in server.writes] == ["POST"]
    assert "could not be stored locally" in _shown(dock)
    assert "Reload it with Add features" in _shown(dock)
    assert dock.has_unsynced_edits(layer)


def test_a_stopped_sync_still_reports_its_kept_edits_as_unsynced(loaded):
    dock, layer = loaded(_Server(replaced=True))
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert layer.id() not in dock.baselines
    assert dock.has_unsynced_edits(layer)


def test_a_removed_field_counts_as_an_unsynced_edit(loaded, monkeypatch):
    from geolens_qgis.dialogs import geolens_dock

    dock, layer = loaded(_Server())
    assert not dock.has_unsynced_edits(layer)
    baseline = dock.baselines[layer.id()]

    def without_score(_layer):
        for gid, feature in baseline.items():
            properties = {
                k: v for k, v in feature["properties"].items() if k != "score"
            }
            yield gid, gid, {**feature, "properties": properties}

    monkeypatch.setattr(geolens_dock, "_exported_features", without_score)
    assert dock.has_unsynced_edits(layer)
