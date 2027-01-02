"""Syncing layer edits, partial writes and conflicts with changes on the server."""

import json
import os
import re
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("pytest_qgis")

from qgis.core import (  # noqa: E402
    Qgis,
    QgsExpression,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
    QgsVectorLayerUtils,
)
from qgis.PyQt.QtCore import (  # noqa: E402
    QCoreApplication,
    QDate,
    QDateTime,
    QLocale,
    QMetaType,
    QSettings,
    QTime,
)
from qgis.PyQt.QtWidgets import QMessageBox  # noqa: E402

from dock_tasks import settle  # noqa: E402

from geolens_qgis.dialogs import geolens_dock  # noqa: E402

UPGRADE_WARNING = (
    "Pause Sync during upgrades and rollbacks. Older servers can "
    "overwrite or delete newer edits without warning."
)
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


LINES = [
    {
        **feature,
        "geometry": {"type": "LineString", "coordinates": [[0, y], [10, y]]},
    }
    for y, feature in zip((0, 5), FEATURES)
]

FAIL = object()


def _guard(version):
    return {"table_id": [TABLE_ID], "expected_feature_version": [version]}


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
        features=None,
    ):
        self.table_ids = list(table_ids)
        self.replaced = replaced
        self.created_in = created_in
        self.detail = {"id": "roads", "origin": "upload"}
        self.rows_table_id = TABLE_ID
        self.next_gid = 99
        self.patch_count = 0
        self.returns_versions = True
        self.features = {f["id"]: f for f in features or FEATURES}
        self.versions = {gid: f"loaded-{gid}" for gid in self.features}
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
            query = parse_qs(url.query)
            self.writes.append((method, url.path, query, body))
            if method in self.answers:
                status, reply = self.answers[method]
                if status >= 400:
                    return _error(request, status, reply)
                return BytesIO(reply)
            if self.replaced and method in ("PATCH", "DELETE"):
                detail = {"code": "dataset_replaced", "message": "Read it again."}
                return _error(request, 409, {"detail": detail})
            reply = {}
            if method in ("PATCH", "DELETE"):
                gid = int(url.path.rsplit("/", 1)[1])
                # The server accepts unconditional writes from older clients.
                expected = query.get("expected_feature_version")
                if expected is not None and expected != [self.versions[gid]]:
                    detail = {"code": "feature_changed", "message": "Read it again."}
                    return _error(request, 409, {"detail": detail})
                if method == "PATCH":
                    self.patch_count += 1
                    self.versions[gid] = f"patched-{gid}-{self.patch_count}"
                    current = self.features[gid]
                    self.features[gid] = {
                        **current,
                        **body,
                        "properties": {
                            **current["properties"],
                            **body.get("properties", {}),
                        },
                    }
                    reply = {
                        **self.features[gid],
                        "table_id": TABLE_ID,
                        "feature_version": self.versions[gid],
                    }
                else:
                    del self.features[gid]
                    del self.versions[gid]
            if method == "POST":
                gid = self.next_gid
                self.next_gid += 1
                self.versions[gid] = f"created-{gid}"
                self.features[gid] = {**body, "id": gid}
                reply = {**self.features[gid], "feature_version": self.versions[gid]}
                if self.created_in is not None:
                    reply["table_id"] = self.created_in
            return BytesIO(json.dumps(reply).encode())
        if url.path.startswith("/api/datasets/roads/features/"):
            table_id = self.table_ids[0]
            if len(self.table_ids) > 1:
                self.table_ids.pop(0)
            if table_id is FAIL:
                return _error(request, 500, {"detail": "Database unavailable"})
            gid = int(url.path.rsplit("/", 1)[1])
            single = self.features[gid].copy()
            if self.returns_versions:
                single["feature_version"] = self.versions[gid]
            if table_id is not None:
                single["table_id"] = table_id
            return BytesIO(json.dumps(single).encode())
        if url.path == "/api/datasets/roads/rows/":
            query = parse_qs(url.query)
            limit = int(query.get("limit", ["50"])[0])
            after = int(query.get("after", ["0"])[0])
            if query.get("gid") == ["0"]:
                gids = [0] if 0 in self.versions else []
            else:
                gids = sorted(gid for gid in self.versions if gid > after)[:limit]
            page = {
                "table_id": self.rows_table_id,
                "rows": [{"gid": gid} for gid in gids],
                "feature_versions": (
                    [self.versions[gid] for gid in gids]
                    if query.get("with_feature_versions") == ["true"]
                    else None
                ),
                "next_cursor": gids[-1] if len(gids) == limit else None,
            }
            if not self.returns_versions:
                del page["feature_versions"]
            return BytesIO(json.dumps(page).encode())
        bodies = {
            "/api/datasets/roads": self.detail,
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
                "features": list(self.features.values()),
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
def loaded(qgis_iface, profile, tmp_path, monkeypatch):
    """Load roads into a dock, then hand back (dock, layer) for a given server."""
    from geolens_qgis.dialogs import GeoLensDock

    # Unloading keeps files with unsent edits.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # The message bar is shared by all tests and keeps what they pushed.
    qgis_iface.messageBar().clear_messages()
    docks = []

    def load(server, extent=None):
        dock = GeoLensDock(qgis_iface, opener=server)
        docks.append(dock)
        dock.use_server("https://gis.example.org")
        dock.connect_server()
        settle(dock)
        dock.view_only.setChecked(extent is not None)
        if extent is not None:
            qgis_iface.mapCanvas().setExtent(extent)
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


@pytest.fixture
def no_rendering(qgis_iface):
    """Keep the canvas from reading a layer's file while a save writes it.

    QGIS could then give the test a connection that still holds the old file.
    """
    canvas = qgis_iface.mapCanvas()
    canvas.stopRendering()
    canvas.setRenderFlag(False)
    yield
    canvas.setRenderFlag(True)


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


@pytest.mark.parametrize("saved_first", [False, True])
@pytest.mark.parametrize(
    "edit", ["copy", "replace", "unknown", "clear", "swap", "drop", "rename"]
)
def test_ambiguous_feature_ids_stop_all_writes(loaded, monkeypatch, edit, saved_first):
    dock, layer = loaded(server := _Server())
    shown = _shown(dock)
    questions = []

    def confirm(*args):
        questions.append(args)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    first = _fid(layer, 1)
    index = layer.fields().indexOf("_geolens_gid")
    _rename(layer, 2, "D")
    if edit in ("copy", "replace"):
        copy = layer.getFeature(first)
        copy.setAttribute("name", "copy")
        if edit == "replace":
            assert layer.deleteFeature(first)
        assert layer.addFeature(copy)
    elif edit == "swap":
        _swap_ids(layer)
    elif edit == "drop":
        assert layer.deleteAttribute(index)
    elif edit == "rename":
        assert layer.renameAttribute(index, "former_id")
    else:
        gid = 42 if edit == "unknown" else None
        assert layer.changeAttributeValue(first, index, gid)
    if saved_first:
        assert layer.commitChanges()
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert not questions
    assert not server.writes
    assert _new(dock, shown, "_geolens_gid")
    assert dock.has_unsynced_edits(layer)
    if not saved_first:
        assert layer.isModified()
        assert layer.rollBack()
        assert not dock.has_unsynced_edits(layer)


def _swap_ids(layer):
    first, second = _fid(layer, 1), _fid(layer, 2)
    index = layer.fields().indexOf("_geolens_gid")
    assert layer.changeAttributeValue(first, index, 2)
    assert layer.changeAttributeValue(second, index, 1)


@contextmanager
def _grouped_edits(layer):
    """Edit `layer` and another one in a buffered transaction group."""
    assert layer.rollBack()
    project = QgsProject.instance()
    previous = project.transactionMode()
    other = project.addMapLayer(
        QgsVectorLayer("Point?crs=EPSG:4326&field=name:string", "Notes", "memory")
    )
    assert project.setTransactionMode(Qgis.TransactionMode.BufferedGroups)
    try:
        assert project.startEditing(layer)
        assert layer.isEditable() and other.isEditable()
        yield project, other
    finally:
        group = project.editBufferGroup()
        if group is not None and group.isEditing():
            ok, errors = project.rollBack()
            assert ok, errors
        if project.transactionMode() != previous:
            assert project.setTransactionMode(previous)


@pytest.fixture
def buffered_group(loaded):
    dock, layer = loaded(server := _Server())
    with _grouped_edits(layer) as (project, other):
        yield project, dock, layer, other, server


def test_a_grouped_save_of_swapped_ids_stays_blocked_after_changing_mode(
    buffered_group,
):
    project, dock, layer, _, server = buffered_group
    shown = _shown(dock)
    _swap_ids(layer)
    ok, errors = project.commitChanges()
    assert ok, errors
    assert _in_file(layer)[1][1]["name"] == "C"
    assert project.setTransactionMode(Qgis.TransactionMode.Disabled)
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert _new(dock, shown, "_geolens_gid")
    assert dock.has_unsynced_edits(layer)


def test_sync_leaves_other_grouped_edits_for_a_manual_save(buffered_group):
    project, dock, layer, other, server = buffered_group
    _rename(layer, 2, "D")
    if hasattr(layer, "beforeCommitChecks"):
        _swap_ids(layer)
        layer.undoStack().undo()
        layer.undoStack().undo()
    _add(other, "unsaved")
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert layer.isModified() and other.isModified()
    assert other.dataProvider().featureCount() == 0
    assert "Stop editing the group and save any edits" in _shown(dock)
    ok, errors = project.commitChanges()
    assert ok, errors
    assert other.dataProvider().featureCount() == 1
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/2",
            _guard("loaded-2"),
            {"properties": {"name": "D"}},
        )
    ]


@pytest.mark.parametrize("discard", ["undo", "rollback"])
def test_sync_after_discarding_a_group_id_swap(buffered_group, discard):
    project, dock, layer, _, server = buffered_group
    original = _in_file(layer)
    before = _shown(dock)
    has_checks = hasattr(layer, "beforeCommitChecks")

    _swap_ids(layer)
    if discard == "rollback":
        ok, errors = project.rollBack()
        assert ok, errors
        assert not layer.isEditable()
        if has_checks:
            assert not dock.has_unsynced_edits(layer)
        assert project.startEditing(layer)
    else:
        layer.undoStack().undo()
        layer.undoStack().undo()
    assert _in_file(layer) == original
    assert layer.getFeature(_fid(layer, 2))["name"] == "C"
    _rename(layer, 2, "D")
    checks = []
    if has_checks:
        layer.beforeCommitChecks.connect(lambda *_: checks.append(True))
    ok, errors = project.commitChanges()
    assert ok, errors
    assert not layer.isEditable()
    if has_checks:
        assert checks
    saved = _in_file(layer)
    names = {gid: props["name"] for gid, (_, props) in saved.items()}
    assert names == {1: "A", 2: "D"}

    shown = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert _in_file(layer) == saved
    if not has_checks:
        # A grouped save could have written the IDs without reporting success.
        assert not server.writes
        assert _new(dock, before, "_geolens_gid")
        assert _new(dock, shown, "Synchronize is off for this layer")
        assert dock.has_unsynced_edits(layer)
        return
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/2",
            _guard("loaded-2"),
            {"properties": {"name": "D"}},
        )
    ]
    assert not dock.has_unsynced_edits(layer)


def test_a_saved_group_still_in_edit_mode_explains_how_to_sync(buffered_group):
    project, dock, layer, other, server = buffered_group
    _rename(layer, 2, "D")
    ok, errors = project.commitChanges(False)
    assert ok, errors
    assert layer.isEditable() and other.isEditable()
    assert not layer.isModified() and not other.isModified()
    assert _in_file(layer)[2][1]["name"] == "D"
    before = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert layer.isEditable() and other.isEditable()
    instructed = _new(dock, before, "Stop editing")

    ok, errors = project.commitChanges()
    assert ok, errors
    assert not layer.isEditable() and not other.isEditable()
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/2",
            _guard("loaded-2"),
            {"properties": {"name": "D"}},
        )
    ]
    assert instructed


def test_a_grouped_create_stores_its_id_and_uses_it_for_the_next_edit(buffered_group):
    project, dock, layer, other, server = buffered_group
    _add(layer)
    ok, errors = project.commitChanges()
    assert ok, errors
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"]
    assert _in_file(layer)[99][1]["name"] == "new"
    assert not dock.has_unsynced_edits(layer)
    assert not other.isEditable()
    assert other.dataProvider().featureCount() == 0

    assert project.startEditing(layer)
    _rename(layer, 99, "changed")
    ok, errors = project.commitChanges()
    assert ok, errors
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["POST", "PATCH"]
    assert server.writes[-1][1] == "/api/datasets/roads/features/99"
    assert server.writes[-1][2] == _guard("created-99")
    assert server.writes[-1][3] == {"properties": {"name": "changed"}}


def test_a_create_reply_leaves_a_reopened_group_untouched(buffered_group):
    project, dock, layer, other, server = buffered_group
    _add(layer)
    ok, errors = project.commitChanges()
    assert ok, errors
    fid = next(f.id() for f in layer.getFeatures() if f["name"] == "new")
    path = Path(layer.source().split("|")[0])
    saved = path.read_bytes()
    before = _shown(dock)
    server.gate = threading.Event()
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: reopen the group during the POST
        assert layer.readOnly()
        assert layer.setReadOnly(False)
        assert project.startEditing(other)
        assert layer.isEditable() and other.isEditable()
        _add(other, "unsaved")
    finally:
        server.gate.set()
        settle(dock)
    assert layer.isEditable() and not layer.isModified()
    assert path.read_bytes() == saved
    assert other.isEditable() and other.isModified()
    assert [f["name"] for f in other.getFeatures()] == ["unsaved"]
    assert other.dataProvider().featureCount() == 0
    assert _new(dock, before, f"{fid} → 99.")
    assert _new(dock, before, "could not be stored locally")
    assert dock.has_unsynced_edits(layer)

    ok, errors = project.rollBack()
    assert ok, errors
    assert not other.isEditable()
    dock.iface.setActiveLayer(layer)
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"]


@pytest.mark.parametrize("save", [False, True])
def test_an_id_swap_by_a_duplicate_survives_the_original_reopening(
    loaded, tmp_path, save
):
    dock, layer = loaded(server := _Server())
    assert layer.rollBack()
    project = QgsProject.instance()
    original = layer.id()
    path = str(tmp_path / "original.qgz")
    assert project.write(path)
    copy = project.addMapLayer(layer.clone())
    project.removeMapLayer(original)
    assert copy.startEditing()
    _swap_ids(copy)
    if save:
        assert copy.commitChanges()
        assert _in_file(copy)[1][1]["name"] == "C"
    else:
        assert copy.rollBack()
    project.clear()
    assert project.read(path)
    layer = project.mapLayer(original)
    dock.iface.setActiveLayer(layer)
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert dock.has_unsynced_edits(layer) == save
    if not save:
        assert layer.startEditing()
        _rename(layer, 2, "D")
        dock.sync_active_layer()
        settle(dock)
        assert server.writes == [
            (
                "PATCH",
                "/api/datasets/roads/features/2",
                _guard("loaded-2"),
                {"properties": {"name": "D"}},
            )
        ]


def test_an_id_swap_written_without_a_save_completion_blocks_a_retry(loaded):
    dock, layer = loaded(server := _Server())
    _swap_ids(layer)
    # Simulate a failure after the provider has written the attributes but
    # before QGIS reports a successful save.
    layer.committedAttributeValuesChanges.connect(lambda *_: layer.blockSignals(True))
    try:
        assert layer.commitChanges()
        assert layer.signalsBlocked()
    finally:
        layer.blockSignals(False)
    assert _in_file(layer)[1][1]["name"] == "C"
    assert layer.startEditing()
    assert layer.commitChanges()
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert dock.has_unsynced_edits(layer)


def test_undoing_an_id_change_sends_only_the_other_edit(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    _rename(layer, 2, "D")
    index = layer.fields().indexOf("_geolens_gid")
    assert layer.changeAttributeValue(_fid(layer, 1), index, 2)
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    layer.undoStack().undo()
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/2",
            _guard("loaded-2"),
            {"properties": {"name": "D"}},
        )
    ]


def test_a_cleared_copy_can_replace_a_deleted_feature_after_confirmation(
    loaded, monkeypatch
):
    dock, layer = loaded(server := _Server())
    first = _fid(layer, 1)
    copy = layer.getFeature(first)
    copy.setAttribute("_geolens_gid", None)
    copy.setAttribute("name", "copy")
    assert layer.deleteFeature(first)
    assert layer.addFeature(copy)
    assert layer.commitChanges()
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "question", lambda *_: next(answers))
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert server.writes == [
        ("DELETE", "/api/datasets/roads/features/1", _guard("loaded-1"), None),
        (
            "POST",
            "/api/datasets/roads/features/",
            {},
            {
                "type": "Feature",
                "geometry": FEATURES[0]["geometry"],
                "properties": {
                    "name": "copy",
                    "score": 1.5,
                    "seen": "2024-01-02T10:11:12.000",
                },
            },
        ),
    ]
    assert layer.getFeature(_fid(layer, 99))["name"] == "copy"
    assert not dock.has_unsynced_edits(layer)


def _replace_and_reopen_without_ids(
    dock, layer, tmp_path, *, subset="", copies=(1,), surviving_ids=()
):
    project = QgsProject.instance()
    original = layer.id()
    path = str(tmp_path / "replacement.qgz")
    assert project.write(path)
    if subset:
        assert layer.rollBack()
        assert layer.setSubsetString(subset)
        assert layer.startEditing()
    replacements = [layer.getFeature(_fid(layer, gid)) for gid in copies]
    assert layer.deleteFeatures([f.id() for f in layer.getFeatures()])
    for replacement in replacements:
        replacement.setAttribute("_geolens_gid", None)
        assert layer.addFeature(replacement)
    assert layer.commitChanges()
    if subset:
        assert layer.setSubsetString("")
    file = Path(layer.source().split("|")[0])
    project.clear()
    # Some versions of the GeoJSON driver keep explicit nulls. Removing a
    # surviving non-null ID instead simulates a lost column.
    data = json.loads(file.read_text())
    rows = data["features"]
    assert len(rows) == len(copies) + len(surviving_ids)
    ids = [row["properties"].pop("_geolens_gid", None) for row in rows]
    assert {gid for gid in ids if gid is not None} == set(surviving_ids)
    file.write_text(json.dumps(data))
    assert project.read(path)
    layer = project.mapLayer(original)
    dock.iface.setActiveLayer(layer)
    assert "_geolens_gid" not in layer.fields().names()
    return layer


@pytest.mark.parametrize("saved_first", [False, True])
def test_renaming_another_field_cannot_assign_ids_to_replacements(
    loaded, monkeypatch, tmp_path, saved_first
):
    features = [
        {**f, "properties": {**f["properties"], "rank": 3 - f["id"]}} for f in FEATURES
    ]
    monkeypatch.setitem(globals(), "FEATURES", features)
    dock, layer = loaded(server := _Server())
    layer = _replace_and_reopen_without_ids(dock, layer, tmp_path, copies=(1, 2))
    shown = _shown(dock)
    assert layer.startEditing()
    assert layer.renameAttribute(layer.fields().indexOf("rank"), "_geolens_gid")
    assert not layer.editBuffer().changedAttributeValues()
    assert {f["name"]: f["_geolens_gid"] for f in layer.getFeatures()} == {
        "A": 2,
        "C": 1,
    }
    if saved_first:
        assert layer.commitChanges()
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert _new(dock, shown, "_geolens_gid")
    assert dock.has_unsynced_edits(layer)
    if not saved_first:
        assert layer.isModified()


def test_deleting_every_visible_row_does_not_prove_a_filtered_file_was_empty(
    loaded, monkeypatch, tmp_path
):
    dock, layer = loaded(server := _Server())
    layer = _replace_and_reopen_without_ids(
        dock, layer, tmp_path, subset="\"name\" = 'A'", surviving_ids=(2,)
    )
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: pytest.fail("Hidden row lost its ID")
    )
    shown = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert _new(dock, shown, "_geolens_gid")
    assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("subset", ["", '"score" > 0'])
def test_a_blank_id_after_replacing_every_row_can_be_omitted_by_geojson(
    loaded, monkeypatch, tmp_path, subset
):
    dock, layer = loaded(server := _Server())
    layer = _replace_and_reopen_without_ids(dock, layer, tmp_path, subset=subset)
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "question", lambda *_: next(answers))
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert server.writes == [
        ("DELETE", "/api/datasets/roads/features/1", _guard("loaded-1"), None),
        ("DELETE", "/api/datasets/roads/features/2", _guard("loaded-2"), None),
        (
            "POST",
            "/api/datasets/roads/features/",
            {},
            {
                "type": "Feature",
                "geometry": FEATURES[0]["geometry"],
                "properties": {
                    "name": "A",
                    "score": 1.5,
                    "seen": "2024-01-02T10:11:12.000",
                },
            },
        ),
    ]
    assert layer.getFeature(_fid(layer, 99))["name"] == "A"
    assert set(server.features) == set(server.versions) == {99}
    assert not dock.has_unsynced_edits(layer)


def test_sync_button_warns_about_older_servers_before_sync(loaded):
    dock, _ = loaded(_Server())
    button = dock.sync_button
    assert "feature layers added with Add features" in button.toolTip()
    assert UPGRADE_WARNING in button.toolTip()
    assert UPGRADE_WARNING in button.accessibleDescription()


@pytest.mark.parametrize("count, noun", [(1, "feature"), (2, "features")])
def test_delete_warning_precedes_confirmation(loaded, monkeypatch, count, noun):
    dock, layer = loaded(server := _Server())
    assert layer.deleteFeatures([_fid(layer, gid) for gid in range(1, count + 1)])
    questions = []

    def decline(parent, title, text):
        questions.append(text)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", decline)
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    assert len(questions) == 1
    assert questions[0].startswith(UPGRADE_WARNING)
    number = QLocale().toString(count)
    assert questions[0].endswith(
        f"Synchronizing will delete {number} server {noun}. Continue?"
    )


def test_deleting_all_features_still_requires_confirmation(loaded, monkeypatch):
    dock, layer = loaded(server := _Server())
    assert layer.deleteFeatures([_fid(layer, 1), _fid(layer, 2)])
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "question", lambda *_: next(answers))
    dock.sync_active_layer()
    settle(dock)
    assert not server.writes
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "DELETE",
            f"/api/datasets/roads/features/{gid}",
            _guard(f"loaded-{gid}"),
            None,
        )
        for gid in (1, 2)
    ]


@pytest.mark.parametrize("changed", [False, True])
def test_zero_is_bracketed_and_updated_by_its_own_version(loaded, changed):
    server = _Server()
    server.detail = {"id": "roads", "origin": "postgis"}
    server.features = {0: dict(FEATURES[0], id=0), 2: FEATURES[1]}
    server.versions = {0: "zero", 2: "two"}
    reads = []

    def serve(request, timeout):
        url = urlparse(request.full_url)
        query = parse_qs(url.query)
        if url.path.endswith("/rows/") and query.get("gid") == ["0"]:
            reads.append("zero")
        response = server(request, timeout)
        if url.path.endswith("/items") and query["limit"] != ["1"]:
            reads.append("download")
            if changed:
                server.versions[0] = "changed"
        return response

    dock, layer = loaded(serve)
    assert reads == ["zero", "download", "zero"]
    assert layer.featureCount() == 2
    _rename(layer, 0, "B")
    dock.sync_active_layer()
    settle(dock)
    if changed:
        assert layer.id() not in dock.baselines
        assert not dock.sync_button.isEnabled()
        assert server.writes == []
        return
    if not layer.isEditable():
        assert layer.startEditing()
    _rename(layer, 0, "D")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/0",
            _guard(version),
            {"properties": {"name": name}},
        )
        for name, version in [("B", "zero"), ("D", "patched-0-1")]
    ]


@pytest.mark.parametrize("west, expected", [(0, [0, 2]), (1, [2, 3]), (-2, [-1, 0])])
def test_filtered_zero_after_a_negative_probe(west, expected):
    from geolens_qgis.client import GeoLensClient

    server = _Server()
    server.detail = {"id": "roads", "origin": "postgis"}
    server.features = {
        gid: dict(
            FEATURES[0], id=gid, geometry={"type": "Point", "coordinates": [gid, 0]}
        )
        for gid in (-1, 0, 2, 3)
    }
    server.versions = {gid: f"v{gid}" for gid in server.features}
    bbox = (west, -1, 4, 1)
    visible = [gid for gid in server.features if west <= gid <= 4]
    filtered = _Server()
    filtered.versions = {gid: server.versions[gid] for gid in visible}
    pages = []

    def serve(request, timeout):
        url = urlparse(request.full_url)
        query = parse_qs(url.query)
        if url.path.endswith("/items"):
            if "bbox" in query:
                assert query["bbox"] == [f"{west},-1,4,1"]
                assert query["limit"] == ["2"]
                gids = visible[:2]
            else:
                assert query["limit"] == ["1"]
                gids = [-1]
            items = [server.features[gid] for gid in gids]
            body = {"type": "FeatureCollection", "features": items}
            return BytesIO(json.dumps(body).encode())
        if url.path.endswith("/rows/"):
            polygon = json.loads(query["filter"][0])["args"][1]
            xs, ys = zip(*polygon["coordinates"][0])
            assert (min(xs), min(ys), max(xs), max(ys)) == bbox
            pages.append((query.get("gid"), query.get("after"), query["limit"]))
            return filtered(request, timeout)
        return server(request, timeout)

    client = GeoLensClient("https://gis.example.org", opener=serve)
    with ThreadPoolExecutor(1) as worker:
        task = worker.submit(geolens_dock._download_features, client, "roads", 2, bbox)
        collection, _, _, _, _, snapshots = task.result()
    assert [item["id"] for item in collection["features"]] == expected
    remaining = "1" if 0 in visible else "2"
    assert pages == [(["0"], None, ["1"]), (None, ["0"], [remaining])] * 2
    if -1 in expected:
        assert snapshots is None
    else:
        assert {gid: snapshots[gid][0] for gid in snapshots} == {
            gid: server.versions[gid] for gid in expected
        }


def test_the_full_64_bit_server_id_addresses_the_update(loaded, monkeypatch):
    gid = 2**53 + 1
    features = [{**FEATURES[0], "id": gid}, FEATURES[1]]
    monkeypatch.setitem(globals(), "FEATURES", features)
    dock, layer = loaded(server := _Server())
    _rename(layer, gid, "B")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            f"/api/datasets/roads/features/{gid}",
            _guard(f"loaded-{gid}"),
            {"properties": {"name": "B"}},
        )
    ]


def test_an_attribute_edit_sends_only_that_field(loaded):
    dock, layer = loaded(server := _Server())
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/1",
            _guard("loaded-1"),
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
            _guard("loaded-2"),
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
                    _guard("loaded-2"),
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
    assert server.writes[-1][2] == _guard("patched-2-1" if edited == 2 else "loaded-1")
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
    dock.cleanup()
    dock.cleanup = lambda: None
    assert gdal.VSIStatL(target) is not None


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
        write = gdal.FileFromMemBuffer
        # Layer copies get a folder. The check of the saved values doesn't.
        monkeypatch.setattr(
            gdal,
            "FileFromMemBuffer",
            lambda path, data: None if path.count("/") > 2 else write(path, data),
        )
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


def test_a_late_duplicate_saves_the_old_field_by_its_own_index(loaded, no_rendering):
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
    geolens_dock._reload(copy)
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
    geolens_dock._reload(copy)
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
            patch.setattr(geolens_dock.tempfile, "mkdtemp", _no_space)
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
            _guard("loaded-2"),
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
    assert server.writes[-1][2] == _guard("created-99")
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
    assert server.writes[-1][2] == _guard("created-99")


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
            _guard("loaded-2"),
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
        ("PATCH", "/api/datasets/roads/features/1", _guard("loaded-1")),
        ("DELETE", "/api/datasets/roads/features/2", _guard("loaded-2")),
        # GeoLens takes no table id on a create.
        ("POST", "/api/datasets/roads/features/", {}),
    ]


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_a_stale_edit_stays_local_while_another_succeeds(loaded, monkeypatch, method):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    peer = {
        **server.features[1],
        "properties": {**server.features[1]["properties"], "name": "Other editor"},
    }
    server.features[1] = peer
    server.versions[1] = "changed-elsewhere"
    if method == "PATCH":
        _rename(layer, 1, "B")
    else:
        assert layer.deleteFeature(_fid(layer, 1))
    _rename(layer, 2, "D")
    before = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    stale = (
        method,
        "/api/datasets/roads/features/1",
        _guard("loaded-1"),
        {"properties": {"name": "B"}} if method == "PATCH" else None,
    )
    accepted = (
        "PATCH",
        "/api/datasets/roads/features/2",
        _guard("loaded-2"),
        {"properties": {"name": "D"}},
    )
    assert server.features.get(1) == peer
    assert server.versions.get(1) == "changed-elsewhere"
    assert server.features[2]["properties"]["name"] == "D"
    assert sorted(server.writes) == sorted([stale, accepted])
    assert "Synchronized 1/2; 1 failed" in _shown(dock)
    assert _new(dock, before, "Feature 1 was changed or deleted in GeoLens")
    assert _new(dock, before, "Export this layer, then use Add features")
    assert dock.sync_button.isEnabled()
    assert dock.has_unsynced_edits(layer)
    dock.sync_active_layer()
    settle(dock)
    assert server.writes[2:] == [stale]
    assert server.features.get(1) == peer
    assert server.versions.get(1) == "changed-elsewhere"
    saved = _in_file(layer)
    assert saved[2][1]["name"] == "D"
    if method == "PATCH":
        assert saved[1][1]["name"] == "B"
    else:
        assert 1 not in saved
    assert dock.has_unsynced_edits(layer)


def test_two_stale_deletes_log_both_server_ids_while_an_update_succeeds(
    loaded, monkeypatch
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    features = [dict(FEATURES[0], id=gid) for gid in (41, 72, 93)]
    monkeypatch.setitem(globals(), "FEATURES", features)
    dock, layer = loaded(server := _Server())
    logged = []
    monkeypatch.setattr(
        geolens_dock.QgsMessageLog,
        "logMessage",
        lambda message, tag, level: logged.append((message, tag, level)),
    )
    for gid in (41, 72):
        feature = server.features[gid]
        server.features[gid] = {
            **feature,
            "properties": {**feature["properties"], "name": f"Other editor {gid}"},
        }
        server.versions[gid] = f"changed-{gid}"
        assert layer.deleteFeature(_fid(layer, gid))
    _rename(layer, 93, "Local change")
    dock.iface.messageBar().clear_messages()
    dock.sync_active_layer()
    settle(dock)
    assert "Synchronized 1/3; 2 failed" in _shown(dock)
    assert _shown(dock).count("was changed or deleted in GeoLens") == 1
    assert server.features[93]["properties"]["name"] == "Local change"
    assert set(_in_file(layer)) == {93}
    assert dock.has_unsynced_edits(layer)
    (message, tag, level), (shown, *_) = logged
    assert shown in _shown(dock)
    assert (tag, level) == ("GeoLens", Qgis.MessageLevel.Warning)
    for gid in (41, 72):
        assert f"Feature {gid} was changed or deleted in GeoLens" in message
    assert "Other editor" not in message and "Local change" not in message
    assert "Read it again." not in message
    dock.sync_active_layer()
    settle(dock)
    assert sorted(server.writes[3:]) == [
        ("DELETE", f"/api/datasets/roads/features/{gid}", _guard(f"loaded-{gid}"), None)
        for gid in (41, 72)
    ]
    for gid in (41, 72):
        assert server.features[gid]["properties"]["name"] == f"Other editor {gid}"
        assert server.versions[gid] == f"changed-{gid}"
    assert server.patch_count == 1


@pytest.mark.parametrize(
    "reply",
    [
        {"id": 1, "table_id": TABLE_ID},
        {"id": 1, "table_id": TABLE_ID, "feature_version": True},
        {"id": 2, "table_id": TABLE_ID, "feature_version": "unrelated"},
        {"id": 1, "table_id": "777", "feature_version": "unrelated"},
    ],
    ids=["missing-version", "invalid-version", "wrong-feature", "wrong-table"],
)
def test_an_incomplete_patch_reply_cannot_authorize_another_edit(loaded, reply):
    dock, layer = loaded(server := _Server())
    server.answers["PATCH"] = (200, json.dumps(reply).encode())
    warning = "couldn't verify the new version of feature 1"
    before = _shown(dock)
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert _new(dock, before, warning)
    assert layer.startEditing()
    _rename(layer, 1, "B again")
    before = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert _new(dock, before, warning)
    assert server.writes == [
        (
            "PATCH",
            "/api/datasets/roads/features/1",
            _guard("loaded-1"),
            {"properties": {"name": "B"}},
        )
    ]
    assert layer.getFeature(_fid(layer, 1))["name"] == "B again"
    assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize("moved", [False, True])
def test_a_create_without_a_version_keeps_its_id_but_blocks_edits(
    loaded, monkeypatch, method, moved
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server()
    lookups = []

    def serve(request, timeout):
        response = server(request, timeout)
        if (
            request.get_method() == "GET"
            and urlparse(request.full_url).path == "/api/datasets/roads/features/99"
        ):
            lookups.append(request.full_url)
        if request.get_method() != "POST":
            return response
        created = json.load(response)
        del created["feature_version"]
        # Coordinates rounded for GeoJSON can mask a later geometry change.
        if moved:
            server.features[99]["geometry"] = {"type": "Point", "coordinates": [8, 7]}
        server.versions[99] = "changed-elsewhere"
        return BytesIO(json.dumps(created).encode())

    dock, layer = loaded(serve)
    warning = "couldn't verify the new version of feature 99"
    before = _shown(dock)
    _add(layer)
    dock.sync_active_layer()
    settle(dock)
    assert _new(dock, before, warning)
    assert _in_file(layer)[99][1]["name"] == "new"
    assert not dock.has_unsynced_edits(layer)
    assert layer.startEditing()
    if method == "PATCH":
        _rename(layer, 99, "changed")
    else:
        assert layer.deleteFeature(_fid(layer, 99))
    before = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert _new(dock, before, warning)
    assert [method for method, *_ in server.writes] == ["POST"]
    assert lookups == []
    assert dock.has_unsynced_edits(layer)


def test_each_patch_uses_the_last_acknowledged_version(loaded):
    dock, layer = loaded(server := _Server())
    for name, version in (
        ("B", "loaded-1"),
        ("D", "patched-1-1"),
        ("E", "patched-1-2"),
    ):
        if not layer.isEditable():
            assert layer.startEditing()
        _rename(layer, 1, name)
        dock.sync_active_layer()
        settle(dock)
        assert server.writes[-1] == (
            "PATCH",
            "/api/datasets/roads/features/1",
            _guard(version),
            {"properties": {"name": name}},
        )
        assert not dock.has_unsynced_edits(layer)
    assert len(server.writes) == 3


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


def test_a_server_without_table_ids_disables_sync(loaded):
    dock, layer = loaded(server := _Server(table_ids=[None], created_in=None))
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert layer.id() not in dock.baselines
    assert not dock.sync_button.isEnabled()
    assert "couldn't verify the feature versions" in _shown(dock)


@pytest.mark.parametrize(
    "problem",
    ["missing", "null", "malformed", "incomplete", "wrong table", "moved"],
)
def test_unverified_versions_disable_sync_on_load(loaded, qgis_iface, problem):
    server = _Server()

    def serve(request, timeout):
        url = urlparse(request.full_url)
        response = server(request, timeout)
        if problem == "moved":
            if url.path.endswith("/items") and parse_qs(url.query)["limit"] != ["1"]:
                # Only the geometry changed while the downloaded copy was in flight.
                server.features[2] = {
                    **server.features[2],
                    "geometry": {"type": "Point", "coordinates": [5, 6]},
                }
                server.versions[2] = "moved"
            return response
        if url.path != "/api/datasets/roads/rows/":
            return response
        page = json.load(response)
        if problem == "missing":
            del page["feature_versions"]
        elif problem == "null":
            page["feature_versions"][1] = None
        elif problem == "malformed":
            page["feature_versions"][1] = 123
        elif problem == "incomplete":
            page["feature_versions"].pop()
        elif problem == "wrong table":
            page["table_id"] = "777"
        return BytesIO(json.dumps(page).encode())

    before = _shown(SimpleNamespace(iface=qgis_iface))
    dock, layer = loaded(serve)
    assert layer.featureCount() == 2
    assert layer.id() not in dock.baselines
    assert layer.customProperty("geolens/editable") is False
    assert not dock.sync_button.isEnabled()
    assert _new(dock, before, "couldn't verify the feature versions")
    assert _new(dock, before, "you need edit access to the dataset")
    assert _new(dock, before, "must run GeoLens 1.38 or later")
    assert layer.readOnly() and not layer.isEditable()
    assert not layer.startEditing()
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []


@pytest.mark.parametrize(
    "case, text",
    [
        ("conflict", "was changed or deleted in GeoLens"),
        ("replaced", "your edits weren't sent"),
        ("rolled back", "Nothing was sent"),
        ("refused", "HTTP 400"),
        ("lost column", "can't match the feature IDs"),
        ("filter", "Clear the filter"),
        ("sent", "Synchronized 1 change to GeoLens."),
    ],
)
def test_only_messages_about_unsent_edits_stay_and_are_logged(
    loaded, monkeypatch, case, text
):
    dock, layer = loaded(server := _Server(replaced=case == "replaced"))
    pushed, logged = [], []
    monkeypatch.setattr(
        dock.iface.messageBar(),
        "pushMessage",
        lambda _title, text, level, duration: pushed.append((text, duration)),
    )
    monkeypatch.setattr(
        geolens_dock.QgsMessageLog, "logMessage", lambda text, *_: logged.append(text)
    )
    _rename(layer, 1, "B")
    if case == "conflict":
        server.versions[1] = "changed-elsewhere"
    elif case == "rolled back":
        server.returns_versions = False
    elif case == "refused":
        server.answers["PATCH"] = (400, {"detail": "Not allowed"})
    elif case == "lost column":
        assert layer.deleteAttribute(layer.fields().indexOf("_geolens_gid"))
    elif case == "filter":
        assert layer.commitChanges()
        assert layer.setSubsetString("name = 'B'")
    dock.sync_active_layer()
    settle(dock)
    ((shown, duration),) = pushed
    assert (duration == 0) == (case != "sent")
    assert any(text in line for line in (logged if duration == 0 else [shown]))
    assert bool(logged) == (case != "sent")


@pytest.mark.parametrize("origin", ["upload", "postgis"])
def test_an_edit_of_a_feature_someone_deleted_is_a_conflict(loaded, origin):
    server = _Server()
    server.detail["origin"] = origin
    gone = []

    def serve(request, timeout):
        path = urlparse(request.full_url).path
        if gone and path == "/api/datasets/roads/features/1":
            if request.get_method() == "GET":
                return _error(request, 404, {"detail": "Feature not found"})
            detail = {"code": "feature_changed", "message": "Read it again."}
            return _error(request, 409, {"detail": detail})
        return server(request, timeout)

    dock, layer = loaded(serve)
    _rename(layer, 1, "B")
    gone.append(True)
    before = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert _new(dock, before, "Feature 1 was changed or deleted in GeoLens")
    assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("supported", [True, False])
def test_an_empty_layer_is_editable_only_if_the_server_returns_versions(
    loaded, monkeypatch, supported
):
    monkeypatch.setitem(globals(), "FEATURES", [])
    server = _Server()
    server.returns_versions = supported
    dock, layer = loaded(server)
    assert layer.featureCount() == 0
    assert layer.readOnly() != supported
    assert layer.isEditable() == supported
    assert (layer.id() in dock.baselines) == supported
    assert layer.customProperty("geolens/editable") is supported


@pytest.mark.parametrize("origin", ["upload", "postgis"])
@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_a_server_that_stopped_returning_versions_gets_no_writes(
    loaded, monkeypatch, method, origin
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server()
    server.detail["origin"] = origin
    dock, layer = loaded(server)
    server.returns_versions = False
    if method == "PATCH":
        _rename(layer, 1, "B")
    else:
        assert layer.deleteFeature(_fid(layer, 1))
    _add(layer)
    for _ in range(2):
        before = _shown(dock)
        dock.sync_active_layer()
        settle(dock)
        assert _new(dock, before, "Nothing was sent")
        assert _new(dock, before, "a version before 1.38")
    assert server.writes == []
    assert dock.has_unsynced_edits(layer)


def test_a_failed_version_check_before_the_first_write_sends_nothing(loaded):
    server = _Server()
    failing = []

    def serve(request, timeout):
        if failing and urlparse(request.full_url).path.endswith("/rows/"):
            return _error(request, 503, {"detail": "Database unavailable"})
        return server(request, timeout)

    dock, layer = loaded(serve)
    _rename(layer, 1, "B")
    failing.append(True)
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert dock.has_unsynced_edits(layer)
    failing.clear()
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == ["PATCH"]
    assert not dock.has_unsynced_edits(layer)


def test_a_reply_without_a_version_stops_the_remaining_edits(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    reply = {"id": 1, "table_id": TABLE_ID}
    server.answers["PATCH"] = (200, json.dumps(reply).encode())
    before = _shown(dock)
    _rename(layer, 1, "B")
    assert layer.deleteFeature(_fid(layer, 2))
    _add(layer)
    dock.sync_active_layer()
    settle(dock)
    assert [(method, path) for method, path, *_ in server.writes] == [
        ("PATCH", "/api/datasets/roads/features/1")
    ]
    assert _new(dock, before, "Updated (server ID) 1.")
    assert _new(dock, before, "the other edits weren't sent")
    assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("saved_first", [False, True])
@pytest.mark.parametrize("edit", ["split", "duplicate"])
def test_a_split_or_duplicated_feature_syncs_as_a_new_one(loaded, edit, saved_first):
    dock, layer = loaded(server := _Server(features=LINES))
    layer.selectByIds([_fid(layer, 1)])
    if edit == "split":
        cut = [QgsPointXY(5, -1), QgsPointXY(5, 1)]
        assert layer.splitFeatures(cut) == Qgis.GeometryOperationResult.Success
    else:
        QgsVectorLayerUtils.duplicateFeature(
            layer, layer.getFeature(_fid(layer, 1)), QgsProject.instance()
        )
    _rename(layer, 2, "D")
    if saved_first:
        assert layer.commitChanges()
    dock.sync_active_layer()
    settle(dock)
    updated = ["PATCH", "PATCH"] if edit == "split" else ["PATCH"]
    assert [method for method, *_ in server.writes] == [*updated, "POST"]
    assert "_geolens_gid" not in json.dumps(server.writes)
    assert server.features[2]["properties"]["name"] == "D"
    assert server.features[1]["properties"]["name"] == "A"
    assert server.features[99]["properties"]["name"] == "A"
    lengths = [
        abs(line[-1][0] - line[0][0])
        for line in (server.features[g]["geometry"]["coordinates"] for g in (1, 99))
    ]
    assert lengths == ([5, 5] if edit == "split" else [10, 10])
    assert not dock.has_unsynced_edits(layer)


@pytest.mark.parametrize(
    "case",
    [
        "untouched",
        "undone",
        "reverted",
        "sent",
        "unsent",
        "refused",
        "removed field",
        "bad ids",
        "separated",
    ],
)
def test_unloading_keeps_only_files_with_unsent_edits(loaded, case):
    dock, layer = loaded(server := _Server())
    if case == "separated":
        _rename(layer, 1, "B")
        assert layer.commitChanges()
        copy = layer.clone()
        assert copy.startEditing()
        original = layer.source()
        QgsProject.instance().addMapLayer(copy)
        assert layer.source() != original
        assert copy.rollBack()
    elif case == "bad ids":
        _swap_ids(layer)
        _rename(layer, 1, "B")
        assert layer.commitChanges()
        assert layer.id() not in dock.baselines
    elif case == "untouched":
        assert layer.rollBack()
    else:
        _rename(layer, 1, "B")
        if case == "removed field":
            assert layer.deleteAttribute(layer.fields().indexOf("score"))
        assert layer.rollBack() if case == "undone" else layer.commitChanges()
    if case == "reverted":
        assert layer.startEditing()
        _rename(layer, 1, "A")
        assert layer.commitChanges()
    if case == "refused":
        server.versions[1] = "changed-elsewhere"
    if case in ("reverted", "sent", "refused", "removed field"):
        dock.sync_active_layer()
        settle(dock)
        assert dock.has_unsynced_edits(layer) == (case in ("refused", "removed field"))
    file = Path(layer.source().split("|")[0])
    dock.cleanup()
    dock.cleanup = lambda: None
    if case in ("untouched", "undone", "reverted", "sent"):
        assert not file.exists()
    else:
        assert "B" in [props["name"] for _, props in _in_file(layer).values()]


def _numbered(*gids):
    return [
        {**FEATURES[0], "id": gid, "properties": {"name": f"old {gid}", "score": 1.5}}
        for gid in gids
    ]


def _names(layer):
    """The saved name of each feature by its server ID."""
    return {gid: values["name"] for gid, (_, values) in _in_file(layer).items()}


@pytest.mark.parametrize("edit", ["create", "two creates", "create, update, delete"])
@pytest.mark.parametrize("gids", [(1, 5, 8), (101, 102, 103)], ids=["gaps", "high"])
def test_a_created_feature_can_sync_again_when_qgis_renumbers_its_row(
    loaded, monkeypatch, gids, edit
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server(features=_numbered(*gids))
    server.next_gid = 900
    dock, layer = loaded(server)
    names = {gid: f"old {gid}" for gid in gids}
    _add(layer, "first")
    names[900] = "first"
    sent = ["POST"]
    if edit == "two creates":
        _add(layer, "second")
        names[901] = "second"
        sent = ["POST", "POST"]
    elif edit == "create, update, delete":
        _rename(layer, gids[1], "renamed")
        names[gids[1]] = "renamed"
        assert layer.deleteFeature(_fid(layer, gids[2]))
        del names[gids[2]]
        sent = ["PATCH", "DELETE", "POST"]
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == sent
    assert _names(layer) == names
    assert not dock.has_unsynced_edits(layer)

    assert layer.startEditing()
    _rename(layer, 900, "again")
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == [*sent, "PATCH"]
    assert server.writes[-1][1] == "/api/datasets/roads/features/900"
    assert not dock.has_unsynced_edits(layer)


class _GeoLens138(_Server):
    """Replies as GeoLens 1.38 does where that changes how QGIS saves the file.

    A member follows `features`, so QGIS rewrites the whole file on the first
    save and only appends new rows after that. Extents filter the rows, and a
    created feature comes without a version.
    """

    def __call__(self, request, timeout=0):
        query = parse_qs(urlparse(request.full_url).query)
        corners = None
        if "bbox" in query:
            x0, y0, x1, y1 = map(float, query["bbox"][0].split(","))
            corners = [(x0, y0), (x1, y1)]
        elif "filter" in query:
            corners = json.loads(query["filter"][0])["args"][1]["coordinates"][0]
        everything = self.features, self.versions
        if corners:
            xs, ys = zip(*corners)
            self.features = {
                gid: feature
                for gid, feature in self.features.items()
                if min(xs) <= feature["geometry"]["coordinates"][0] <= max(xs)
                and min(ys) <= feature["geometry"]["coordinates"][1] <= max(ys)
            }
            self.versions = {gid: self.versions[gid] for gid in self.features}
        try:
            reply = json.load(super().__call__(request, timeout))
        finally:
            if corners:
                self.features, self.versions = everything
        if request.get_method() == "POST":
            del reply["feature_version"]
        elif reply.get("type") == "FeatureCollection":
            reply["numberReturned"] = len(reply["features"])
        return BytesIO(json.dumps(reply).encode())


@pytest.mark.parametrize("earlier", ["edit", "add", "unsent edit"])
@pytest.mark.parametrize(
    "gids, shown",
    [
        ((1, 5, 8), None),
        ((101, 102, 103), None),
        (range(1, 9), (5, 6, 7, 8)),
        (range(1, 9), None),
    ],
    ids=["gaps", "high", "part loaded", "no gaps"],
)
def test_a_feature_added_after_an_earlier_save_keeps_sync_on(
    loaded, gids, shown, earlier
):
    server = _GeoLens138(
        features=[
            {**feature, "geometry": {"type": "Point", "coordinates": [gid, gid]}}
            for gid, feature in zip(gids, _numbered(*gids))
        ]
    )
    server.next_gid = new = max(gids) + 1
    extent = QgsRectangle(4.5, 4.5, 8.5, 8.5) if shown else None
    dock, layer = loaded(server, extent)
    names = {gid: f"old {gid}" for gid in shown or gids}
    assert _names(layer) == names
    sent = []

    def sync(method):
        sent.append(method)
        dock.sync_active_layer()
        settle(dock)
        assert [method for method, *_ in server.writes] == sent
        assert _names(layer) == names
        assert not dock.has_unsynced_edits(layer)
        assert layer.startEditing()

    if earlier == "add":
        _add(layer, "earlier")
        names[new] = "earlier"
        new += 1
        sync("POST")
    else:
        edited = min(names)
        _rename(layer, edited, "earlier")
        names[edited] = "earlier"
        if earlier == "edit":
            sync("PATCH")
        else:
            assert layer.commitChanges()
            assert layer.startEditing()
            sent.append("PATCH")
    for name in ("added", "added next"):
        _add(layer, name)
        names[new] = name
        new += 1
        sync("POST")


INEXACT = "QGIS can't read the saved values of these fields exactly"
ALTERED = "QGIS may have changed a number you entered in these fields"
UNSTORABLE = "These GeoLens fields can't hold a value you entered"
LARGE = 2**53 + 3
DELETED = object()


def _column(kind, values):
    """A server whose features 1, 5 and 8 have `values` in a `kind` column."""
    features = [
        {**feature, "properties": {"name": f"old {feature['id']}", "value": value}}
        for feature, value in zip(_numbered(1, 5, 8), values)
    ]
    server = _GeoLens138(features=features)
    server.detail["column_info"] = [
        {"name": "name", "type": "text"},
        {"name": "value", "type": kind},
    ]
    return server


def _sent(server):
    return [
        (method, int(path.rsplit("/", 1)[1] or 0), body and body["properties"])
        for method, path, _, body in server.writes
    ]


def _edit_value(layer, gid, value):
    fid = _fid(layer, gid)
    if value is DELETED:
        assert layer.deleteFeature(fid)
    else:
        index = layer.fields().indexOf("value")
        assert layer.changeAttributeValue(fid, index, value)


@pytest.fixture
def agree_to_delete(monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )


@pytest.mark.parametrize("saves", [0, 1, 2])
@pytest.mark.parametrize(
    "kind, values, gid, value",
    [
        ("text", ["n/a", "10:11", "10:12"], 1, "10:13"),
        ("text", ["n/a", "10:11", "10:12"], 1, None),
        ("text", ["n/a", "2024/01/02", "2024-01-03"], 1, "2024-01-04"),
        ("text", ["n/a", "2024-01-02T10:11:12", None], 1, "2024-01-04T01:02:03"),
        ("text", ["n/a", "2024-01-02T10:11:12", None], 1, DELETED),
        ("text", [None, None, None], 1, "10:11"),
        ("jsonb", [[1, 2], {"k": 1}, ["a"]], 5, DELETED),
        ("jsonb", [5, "2024-01-02T10:11:12", None], 1, DELETED),
        ("jsonb", [5, "x", {"k": 1}], 1, None),
        (
            "timestamp with time zone",
            ["infinity", "2024-01-02T10:11:12.123456+00:00", None],
            1,
            DELETED,
        ),
    ],
    ids=[
        "text to time",
        "text to time by clearing",
        "text to date",
        "text to datetime",
        "text to datetime by deleting",
        "empty text to time",
        "json to text list",
        "json to datetime",
        "json to text",
        "text to timestamp",
    ],
)
def test_values_read_as_another_type_are_not_sent(
    loaded, agree_to_delete, kind, values, gid, value, saves
):
    dock, layer = loaded(server := _column(kind, values))
    _edit_value(layer, gid, value)
    for number in range(saves):
        # QGIS writes the values as it read them after the save before.
        assert layer.commitChanges()
        assert layer.startEditing()
        _rename(layer, 8, f"save {number}")
    for _ in range(2):
        before = _shown(dock)
        dock.sync_active_layer()
        settle(dock)
        assert _new(dock, before, INEXACT)
        assert server.writes == []
        assert dock.has_unsynced_edits(layer)
    assert "value" in _shown(dock)[_shown(dock).index(INEXACT) :]

    # Undoing the edit doesn't bring back what a save has already rewritten.
    if value is not DELETED:
        assert layer.startEditing()
        _edit_value(layer, gid, "n/a")
        dock.sync_active_layer()
        settle(dock)
        assert all("value" not in sent for _, gid, sent in _sent(server) if gid != 1)


@pytest.mark.parametrize("saves", [0, 1, 2])
@pytest.mark.parametrize(
    "kind, values, value, sent",
    [
        ("text", ["n/a", "2024-01-02", "2024-01-03"], "2024-01-04", "2024-01-04"),
        ("text", ["a", "1", "007"], "3", "3"),
        ("text", ["a", "true", "false"], "true", "true"),
        ("text", [None, None, None], "2024-01-02", "2024-01-02"),
        ("date", ["2024-01-02", None, None], None, None),
        ("date", [None, None, None], "2024-01-02", "2024-01-02"),
        ("timestamp with time zone", ["2024-01-02T10:11:12Z", None, None], None, None),
        (
            "timestamp with time zone",
            [None, None, None],
            "2024-01-02T10:00:00Z",
            "2024-01-02T10:00:00.000Z",
        ),
        ("boolean", [True, None, None], None, None),
        ("boolean", [True, False, None], False, False),
        ("integer", [1, 2, 3], 4, 4),
        ("bigint", [1, LARGE, LARGE], LARGE - 2, LARGE - 2),
        ("double precision", [1.5, 1e17, 2.5], 1.2345e18, 1.2345e18),
        ("double precision", [1.5, 2.0, 3.0], 4.0, 4.0),
    ],
)
def test_a_changed_type_that_keeps_the_values_does_not_stop_sync(
    loaded, kind, values, value, sent, saves
):
    dock, layer = loaded(server := _column(kind, values))
    _edit_value(layer, 1, value)
    for number in range(saves):
        assert layer.commitChanges()
        assert layer.startEditing()
        _rename(layer, 1, f"save {number}")
    dock.sync_active_layer()
    settle(dock)
    renamed = {"name": f"save {saves - 1}"} if saves else {}
    assert _sent(server) == [("PATCH", 1, {"value": sent, **renamed})]
    assert type(server.writes[0][3]["properties"]["value"]) is type(sent)
    assert not dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("new", [False, True], ids=["edited", "added"])
@pytest.mark.parametrize(
    "values, value, message",
    [
        ([1, 2, 3], LARGE, INEXACT),
        ([1, 2, 3], 1.5, UNSTORABLE),
        ([1, 2, LARGE], 1e19, ALTERED),
        ([1, 2, LARGE], 0.4, ALTERED),
        ([1, 2, 3], "abc", ALTERED),
        ([1, 2, LARGE], "abc", ALTERED),
    ],
    ids=[
        "too large",
        "decimal",
        "too large for 64 bits",
        "decimal saved as 0",
        "text saved as 0",
        "text saved as 0 in 64 bits",
    ],
)
def test_a_number_its_field_cannot_hold_is_not_sent_as_another(
    loaded, values, value, message, new
):
    dock, layer = loaded(server := _column("bigint", values))
    if new:
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(7, 7)))
        feature.setAttribute("value", value)
        assert layer.addFeature(feature)
    else:
        _edit_value(layer, 1, value)
    if not layer.commitChanges():
        # The file can have another number even so.
        assert layer.rollBack()
    dock.sync_active_layer()
    settle(dock)
    assert [
        body
        for *_, body in server.writes
        if body["properties"].get("value") is not None
    ] == []
    if server.writes == []:
        assert message in _shown(dock)


@pytest.mark.parametrize(
    "kind, values, value, sent",
    [
        ("text", ["10:11", "10:12"], "10:13", None),
        ("character varying(20)", ["10:11", "10:12"], "10:13", None),
        ("text", ["2024/01/02", "2024/01/03"], "2024/01/04", None),
        ("text", ["2024-01-02 10:11", "2024-01-03 10:11"], "2024-01-04 10:11", None),
        ("text", ["2024-01-02", "2024-01-03"], "2024-01-04", "2024-01-04"),
        ("time without time zone", ["10:11:00", None], "10:13:00", "10:13:00.000"),
    ],
)
def test_text_that_loads_as_a_date_or_time_is_sent_as_typed_or_not_at_all(
    loaded, kind, values, value, sent
):
    dock, layer = loaded(server := _column(kind, [*values, None]))
    assert layer.fields().field("value").typeName() != "String"
    _edit_value(layer, 1, value)
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    if sent:
        assert _sent(server) == [("PATCH", 1, {"value": sent})]
    else:
        assert server.writes == []
        assert INEXACT in _shown(dock)


def test_text_that_loads_as_json_is_not_sent_in_quotes(loaded):
    dock, layer = loaded(server := _column("text", ["10:11", "2024-01-02", None]))
    assert layer.fields().field("value").typeName() == "JSON"
    _edit_value(layer, 1, "text")
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert server.writes == []
    assert INEXACT in _shown(dock)
    assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("session", ["open", "new", "grouped"])
@pytest.mark.parametrize("value", ["10:59", DELETED], ids=["edited", "deleted"])
@pytest.mark.parametrize("text", ["plain words", "10:13"])
def test_text_entered_after_its_field_became_json_is_not_sent_in_quotes(
    loaded, agree_to_delete, value, session, text
):
    dock, layer = loaded(server := _column("text", ["Main", "10:11", "2024-01-02"]))
    _edit_value(layer, 1, value)
    assert layer.commitChanges(session != "open")
    geolens_dock._reload(layer)
    assert layer.dataProvider().fields().field("value").typeName() == "JSON"
    if session == "grouped":
        assert layer.startEditing()
        with _grouped_edits(layer) as (project, _):
            _edit_value(layer, 5, text)
            assert project.commitChanges()[0]
    else:
        assert layer.isEditable() or layer.startEditing()
        _edit_value(layer, 5, text)
        assert layer.commitChanges()
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert server.writes == []
    assert f"{INEXACT}, so nothing was sent: value." in _shown(dock)
    assert dock.has_unsynced_edits(layer)


def test_text_entered_in_a_file_that_holds_only_dates_and_times_is_not_sent(loaded):
    dock, layer = loaded(server := _column("text", ["Main", "10:11", "2024-01-02"]))
    path = Path(layer.source())
    path.write_text(path.read_text().replace('"Main"', '"10:59"'))
    geolens_dock._reload(layer)
    _edit_value(layer, 5, "plain words")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert INEXACT in _shown(dock)


@pytest.mark.parametrize(
    "values, value",
    [
        ([1, 2, LARGE], 4.5),
        ([1, 2, LARGE], 0.4),
        ([1, 2, LARGE], 1e19),
        ([1, 2, LARGE], "abc"),
        ([1, 2, 3], "abc"),
    ],
)
@pytest.mark.parametrize("new", [False, True], ids=["edited", "added"])
def test_a_grouped_edit_of_a_number_its_field_cannot_hold_is_not_sent(
    loaded, values, value, new
):
    dock, layer = loaded(server := _column("bigint", values))
    with _grouped_edits(layer) as (project, _):
        if new:
            feature = QgsFeature(layer.fields())
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(7, 7)))
            feature.setAttribute("value", value)
            assert layer.addFeature(feature)
        else:
            _edit_value(layer, 1, value)
        if not project.commitChanges()[0]:
            # The file can have another number even so.
            assert project.rollBack()[0]
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert [
        body
        for *_, body in server.writes
        if body["properties"].get("value") is not None
    ] == []
    if server.writes == []:
        assert ALTERED in _shown(dock)


@pytest.mark.parametrize(
    "kind, values, gid, value",
    [
        ("text", ["n/a", "10:11", "10:12"], 1, "10:13"),
        ("text", ["n/a", "2024/01/02", "2024-01-03"], 1, "2024-01-04"),
        ("jsonb", [[1, 2], {"k": 1}, ["a"]], 5, DELETED),
        ("jsonb", [5, "x", {"k": 1}], 1, None),
    ],
)
def test_values_that_grouped_saves_rewrote_are_not_sent(
    loaded, agree_to_delete, kind, values, gid, value
):
    dock, layer = loaded(server := _column(kind, values))
    with _grouped_edits(layer) as (project, _):
        _edit_value(layer, gid, value)
        assert project.commitChanges()[0]
        for name in "ab":
            assert project.startEditing(layer)
            _rename(layer, 8, name)
            assert project.commitChanges()[0]
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert INEXACT in _shown(dock)


def test_a_list_with_a_number_that_may_be_rounded_is_not_sent(loaded):
    dock, layer = loaded(server := _column("jsonb", [[1, 2], [3], None]))
    _edit_value(layer, 1, [2.0**60])
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert INEXACT in _shown(dock)


@pytest.mark.parametrize("value", ["text", None], ids=["held back", "cleared"])
def test_a_sync_sends_either_all_the_edits_or_none(loaded, agree_to_delete, value):
    dock, layer = loaded(server := _column("text", ["10:11", "2024-01-02", None]))
    _edit_value(layer, 1, value)
    _edit_value(layer, 8, DELETED)
    moved = QgsGeometry.fromPointXY(QgsPointXY(7, 7))
    assert layer.changeGeometry(_fid(layer, 5), moved)
    dock.sync_active_layer()
    settle(dock)
    if value is None:
        assert [
            (method, path.rsplit("/", 1)[1]) for method, path, *_ in server.writes
        ] == [("PATCH", "1"), ("PATCH", "5"), ("DELETE", "8")]
    else:
        assert server.writes == []
        assert f"{INEXACT}, so nothing was sent: value." in _shown(dock)


@pytest.mark.parametrize("empty", [False, True], ids=["filled", "empty"])
@pytest.mark.parametrize("past", [-1, 0, 1], ids=["inside", "limit", "past"])
@pytest.mark.parametrize("sign", [-1, 1], ids=["lowest", "highest"])
@pytest.mark.parametrize(
    "kind, bits", [("smallint", 15), ("integer", 31), ("bigint", 63)]
)
def test_the_limits_of_each_integer_type(loaded, kind, bits, sign, past, empty):
    values = [None] * 3 if empty else [1, 2, LARGE if bits == 63 else 3]
    dock, layer = loaded(server := _column(kind, values))
    value = (-(2**bits) if sign < 0 else 2**bits - 1) + sign * past
    # A field without values is text in QGIS.
    _edit_value(layer, 1, str(value) if empty else value)
    if not layer.commitChanges():
        assert layer.rollBack()
    dock.sync_active_layer()
    settle(dock)
    refused = past == 1
    if bits == 63 and not empty:
        # QGIS gives a number that is too large a limit, so those are refused.
        # GDAL 3.12 rounds a column that holds the numbers near the lowest.
        loaded_as = layer.dataProvider().fields().field("value").typeName()
        refused = past >= 0 or loaded_as == "Real"
    if refused:
        assert server.writes == []
        assert "so nothing was sent: value." in _shown(dock)
    else:
        assert _sent(server) == [("PATCH", 1, {"value": value})]
        assert type(_sent(server)[0][2]["value"]) is int


@pytest.mark.parametrize("entered", ["10000000000000000000", "1e300"])
def test_a_number_the_calculator_cut_to_a_limit_is_not_sent(loaded, entered):
    dock, layer = loaded(server := _column("bigint", [1, 2, LARGE]))
    number = QgsExpression(entered).evaluate()
    stored = layer.fields().field("value").convertCompatible(number)
    assert stored in (-(2**63), 2**63 - 1)
    for value in (stored, 7):
        assert server.writes == []
        _edit_value(layer, 1, value)
        dock.sync_active_layer()
        settle(dock)
        layer.startEditing()
    shown = _shown(dock)
    assert UNSTORABLE in shown or "can't read the saved values" in shown
    if layer.dataProvider().fields().field("value").typeName() == "Integer64":
        assert _sent(server) == [("PATCH", 1, {"value": 7})]


@pytest.mark.parametrize("value", [-(2**31), 2**31 - 1])
def test_a_32_bit_field_keeps_its_limits(qgis_app, value):
    assert geolens_dock._holds("Integer", value)
    assert not geolens_dock._holds("Integer", value * 2)


@pytest.mark.parametrize("new", [False, True], ids=["edited", "added"])
@pytest.mark.parametrize(
    "kind, text, sent",
    [
        ("integer", "5", 5),
        ("integer", "-5.0", -5),
        ("integer", "5.5", UNSTORABLE),
        ("integer", "3000000000", UNSTORABLE),
        ("integer", "five", UNSTORABLE),
        ("integer", "true", UNSTORABLE),
        ("bigint", "9007199254740993", 2**53 + 1),
        ("bigint", "9007199254740993.0", 2**53 + 1),
        ("double precision", "2.5", 2.5),
        ("double precision", "5", 5),
        ("double precision", "1e400", UNSTORABLE),
        ("double precision", "NaN", UNSTORABLE),
        ("double precision", "[1]", UNSTORABLE),
        ("numeric", "1,5", UNSTORABLE),
        ("numeric", "2.5", 2.5),
        ("boolean", "true", True),
        ("boolean", "False", False),
        ("boolean", "maybe", UNSTORABLE),
        ("boolean", "1", UNSTORABLE),
        ("text", "5", "5"),
    ],
)
def test_the_first_value_of_a_field_is_sent_in_the_type_of_its_column(
    loaded, kind, text, sent, new
):
    dock, layer = loaded(server := _column(kind, [None, None, None]))
    if new:
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(7, 7)))
        feature.setAttribute("value", text)
        assert layer.addFeature(feature)
    else:
        _type_in_form(layer, 1, text)
    dock.sync_active_layer()
    settle(dock)
    if isinstance(sent, str) and sent == UNSTORABLE:
        assert server.writes == []
        assert f"{sent}, so nothing was sent: value." in _shown(dock)
        assert dock.has_unsynced_edits(layer)
        return
    ((_, _, body),) = _sent(server)
    assert repr(body["value"]) == repr(sent)
    assert not dock.has_unsynced_edits(layer)
    dock.sync_active_layer()
    settle(dock)
    assert len(server.writes) == 1


def test_the_first_value_can_be_cleared_again(loaded):
    dock, layer = loaded(server := _column("integer", [None, None, None]))
    for text in ("5", ""):
        _edit_value(layer, 1, text)
        dock.sync_active_layer()
        settle(dock)
        layer.startEditing()
    assert _sent(server) == [("PATCH", 1, {"value": 5}), ("PATCH", 1, {"value": None})]


def test_a_field_read_as_another_type_can_still_be_cleared(loaded):
    dock, layer = loaded(server := _column("text", ["n/a", None, None]))
    _edit_value(layer, 1, "10:11")
    assert layer.commitChanges()
    assert layer.startEditing()
    _edit_value(layer, 1, None)
    dock.sync_active_layer()
    settle(dock)
    assert _sent(server) == [("PATCH", 1, {"value": None})]


@pytest.mark.parametrize("saves", [0, 1, 2])
@pytest.mark.parametrize("smallest", [-(2**63) + 1, -(2**62)])
def test_large_integers_are_sent_exactly_or_not_at_all(loaded, smallest, saves):
    # GDAL 3.12 reads an integer with 20 characters, and so its whole column,
    # as floating point. GDAL 3.10 doesn't.
    dock, layer = loaded(server := _column("bigint", [LARGE, LARGE, LARGE]))
    _edit_value(layer, 5, smallest)
    for number in range(saves):
        assert layer.commitChanges()
        assert layer.startEditing()
        _rename(layer, 5, f"save {number}")
    dock.sync_active_layer()
    settle(dock)
    kind = layer.dataProvider().fields().field("value").typeName()
    if kind == "Integer64":
        ((method, gid, sent),) = _sent(server)
        assert (method, gid, sent["value"]) == ("PATCH", 5, smallest)
        assert type(sent["value"]) is int
    else:
        assert kind == "Real"
        assert server.writes == []
        assert INEXACT in _shown(dock)
        assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("new", [False, True], ids=["edited", "added"])
@pytest.mark.parametrize("value", [LARGE - 2, 9])
def test_integers_that_load_rounded_do_not_round_an_edit(loaded, value, new):
    dock, layer = loaded(server := _column("bigint", [LARGE, -(2**63) + 1, 7]))
    exact = layer.fields().field("value").typeName() == "Integer64"
    _rename(layer, 1, "other field")
    if new:
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(7, 7)))
        feature.setAttribute("value", value)
        assert layer.addFeature(feature)
    else:
        _edit_value(layer, 8, value)
    dock.sync_active_layer()
    settle(dock)
    if exact or value == 9:
        first, second = _sent(server)
        assert first == ("PATCH", 1, {"name": "other field"})
        assert second[2]["value"] == value
    else:
        assert server.writes == []
        assert INEXACT in _shown(dock)


def _type_in_form(layer, gid, text):
    """Enter `text` in the value box of the feature form, as a user would."""
    from qgis.gui import QgsAttributeForm
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtTest import QTest
    from qgis.PyQt.QtWidgets import QLineEdit, QWidget

    form = QgsAttributeForm(layer, layer.getFeature(_fid(layer, gid)))
    form.show()
    boxes = [box for box in form.findChildren(QWidget) if box.objectName() == "value"]
    lines = [
        box if isinstance(box, QLineEdit) else box.findChild(QLineEdit) for box in boxes
    ]
    line = next(line for line in lines if line is not None)
    line.setFocus()
    line.selectAll()
    QTest.keyClicks(line, text)
    assert line.text() == text
    assert form.save()
    form.close()


@pytest.mark.parametrize(
    "kind, values, expected",
    [
        ("double precision", [1, 2, None], "Real"),
        ("real", [1, 2, 3], "Real"),
        ("numeric", [1, 2, 3], "Real"),
        ("numeric", [1, 2, 10**20], "Real"),
        ("numeric", [1, 2**53 + 1, 4], "Real"),
        ("real", [1, 2**53 + 1, 4], "Real"),
        ("double precision", [1, 2**53 + 1, 4], "Real"),
        ("bigint", [1, 2, 3], "Real"),
        ("bigint", [1, 2, 3_000_000_000], "Real"),
        ("bigint", [1, 2, LARGE], "Integer64"),
        ("integer", [1, 2, 3], "Real"),
        ("smallint", [1, 2, 3], "Real"),
        ("jsonb", [1, 2, 3], "Real"),
        ("ARRAY", [[1, 2], [3], None], "RealList"),
        ("boolean", [True, False, None], "Boolean"),
        ("text", ["1", "2", "3"], "String"),
    ],
)
def test_number_fields_hold_more_than_32_bits(loaded, kind, values, expected):
    dock, layer = loaded(server := _column(kind, values))
    types = {field.name(): field.typeName() for field in layer.fields()}
    assert types == {"name": "String", "value": expected, "_geolens_gid": "Integer"}
    _rename(layer, 1, "renamed")
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
        assert _sent(server) == [("PATCH", 1, {"name": "renamed"})]
    assert layer.fields().field("value").typeName() == expected


@pytest.mark.parametrize(
    "kind, values, text, sent",
    [
        ("double precision", [1, 2, 3], "2.5", 2.5),
        ("double precision", [1, 2, 3], "3000000000", 3e9),
        ("numeric", [1, 2, 3], "2.5", 2.5),
        ("numeric", [1, 2, 3], "3000000000", 3e9),
        ("real", [1, 2, 3], "2.5", 2.5),
        ("numeric", [1, 2**53 + 1, 4], "2.5", 2.5),
        ("real", [1, 2**53 + 1, 4], "2.5", 2.5),
        ("double precision", [1, 2**53 + 1, 4], "2.5", 2.5),
        ("bigint", [1, 2, 3], "3000000000", 3_000_000_000),
        ("bigint", [1, 2, 3], str(2**53 - 1), 2**53 - 1),
        ("bigint", [1, 2, LARGE], str(2**53 + 1), 2**53 + 1),
        ("bigint", [1, 2, 3], str(2**53 + 1), INEXACT),
        ("bigint", [1, 2, 3], "2.5", UNSTORABLE),
        ("integer", [1, 2, 3], "7", 7),
        ("integer", [1, 2, 3], str(2**31 - 1), 2**31 - 1),
        ("integer", [1, 2, 3], str(2**31), UNSTORABLE),
        ("integer", [1, 2, 3], "2.5", UNSTORABLE),
        ("smallint", [1, 2, 3], str(-(2**15)), -(2**15)),
        ("smallint", [1, 2, 3], str(2**15), UNSTORABLE),
    ],
)
def test_a_number_typed_in_the_form_is_sent_as_typed_or_not_at_all(
    loaded, kind, values, text, sent
):
    dock, layer = loaded(server := _column(kind, values))
    _type_in_form(layer, 1, text)
    dock.sync_active_layer()
    settle(dock)
    if isinstance(sent, str):
        assert server.writes == []
        assert f"{sent}, so nothing was sent: value." in _shown(dock)
        assert dock.has_unsynced_edits(layer)
    else:
        assert _sent(server) == [("PATCH", 1, {"value": sent})]
        # PostgreSQL's driver refuses 7.0 for an integer column.
        assert type(_sent(server)[0][2]["value"]) is type(sent)
        dock.sync_active_layer()
        settle(dock)
        assert len(server.writes) == 1


def test_whole_numbers_in_new_features_and_lists_are_sent_as_integers(loaded):
    dock, layer = loaded(server := _column("integer", [1, 2, 3]))
    feature = QgsFeature(layer.fields())
    feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(7, 7)))
    feature.setAttribute("value", 7)
    assert layer.addFeature(feature)
    dock.sync_active_layer()
    settle(dock)
    ((_, _, sent),) = _sent(server)
    assert repr(sent["value"]) == "7"
    assert repr(geolens_dock._whole([1.0, 2.5, [3.0], None])) == "[1, 2.5, [3], None]"


def test_a_number_its_column_cannot_hold_can_be_corrected(loaded):
    dock, layer = loaded(server := _column("integer", [1, 2, 3]))
    for text in ("2.5", "4"):
        _type_in_form(layer, 1, text)
        dock.sync_active_layer()
        settle(dock)
        layer.startEditing()
    assert _sent(server) == [("PATCH", 1, {"value": 4})]


@pytest.mark.parametrize("kind", ["double precision", "bigint", "integer", "jsonb"])
@pytest.mark.parametrize("text", ["2.5", "3000000000", "7", None])
@pytest.mark.parametrize("session", ["open", "new"])
def test_edits_in_a_field_the_file_narrowed_are_not_sent(loaded, kind, text, session):
    dock, layer = loaded(server := _column(kind, [1, 2, 3]))
    if session == "new":
        assert layer.rollBack()
    path = Path(layer.source())
    path.write_text(re.sub(r'("value": \d+)\.0', r"\1", path.read_text()))
    geolens_dock._reload(layer)
    if session == "new":
        assert layer.startEditing()
    # QGIS updates the layer's own list of fields only when a session starts.
    listed = layer.fields().field("value").typeName()
    assert listed == ("Real" if session == "open" else "Integer")
    assert layer.dataProvider().fields().field("value").typeName() == "Integer"
    if text is None:
        _rename(layer, 1, "renamed")
    else:
        _type_in_form(layer, 1, text)
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    if text is None:
        assert _sent(server) == [("PATCH", 1, {"name": "renamed"})]
    else:
        assert server.writes == []
        assert dock.has_unsynced_edits(layer)
        if layer.isModified():
            # QGIS refused to save a number that the file's field can't hold.
            assert (session, text) == ("open", "3000000000")
            assert "Commit the QGIS layer edits" in _shown(dock)
        else:
            assert f"{ALTERED}, so nothing was sent: value." in _shown(dock)


@pytest.mark.parametrize("value", [5, DELETED], ids=["edited", "deleted"])
def test_a_field_narrowed_by_losing_its_only_large_value_sends_no_edit(
    loaded, agree_to_delete, value
):
    dock, layer = loaded(server := _column("bigint", [1, 2, LARGE]))
    _edit_value(layer, 8, value)
    dock.sync_active_layer()
    settle(dock)
    assert len(server.writes) == 1
    layer.startEditing()
    _type_in_form(layer, 1, "3000000000")
    assert layer.commitChanges()
    assert _in_file(layer)[1][1]["value"] is None
    dock.sync_active_layer()
    settle(dock)
    assert len(server.writes) == 1
    assert f"{ALTERED}, so nothing was sent: value." in _shown(dock)
    assert dock.has_unsynced_edits(layer)


def test_values_that_could_not_be_checked_are_not_sent(loaded, monkeypatch):
    from osgeo import gdal

    dock, layer = loaded(server := _Server())
    monkeypatch.setattr(gdal, "FileFromMemBuffer", lambda *_: None)
    _rename(layer, 1, "B")
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert INEXACT in _shown(dock)
    assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("raises", [False, True], ids=["codes", "exceptions"])
def test_a_file_that_cannot_be_checked_marks_every_field(tmp_path, qgis_app, raises):
    from osgeo import gdal

    expected = {"name": "String", "value": "Integer"}
    missing = tmp_path / "missing.geojson"
    broken = tmp_path / "broken.geojson"
    broken.write_text("{")
    before = gdal.GetUseExceptions()
    (gdal.UseExceptions if raises else gdal.DontUseExceptions)()
    try:
        for path in (str(missing), str(broken), "/vsimem/missing.geojson"):
            assert geolens_dock._misread_fields(path, expected) == set(expected), path
    finally:
        (gdal.UseExceptions if before else gdal.DontUseExceptions)()


@pytest.mark.parametrize("added", [1, 2])
def test_features_added_while_deleting_all_others_can_sync_again(
    loaded, monkeypatch, added
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    for gid in (1, 2):
        assert layer.deleteFeature(_fid(layer, gid))
    for i in range(added):
        _add(layer, f"new {i}")
    dock.sync_active_layer()
    settle(dock)
    sent = ["DELETE", "DELETE", *["POST"] * added]
    assert [method for method, *_ in server.writes] == sent
    assert _names(layer) == {99 + i: f"new {i}" for i in range(added)}
    assert not dock.has_unsynced_edits(layer)

    assert layer.startEditing()
    _rename(layer, 99, "again")
    dock.sync_active_layer()
    settle(dock)
    assert [method for method, *_ in server.writes] == [*sent, "PATCH"]
    assert not dock.has_unsynced_edits(layer)


@pytest.mark.parametrize(
    "wrong", ["missing", "repeated", "on an old row", "on two new rows"]
)
@pytest.mark.parametrize("gids", [(1, 2), (1, 5, 8)], ids=["no gaps", "gaps"])
def test_a_wrongly_stored_id_stops_sync_and_keeps_the_file(
    loaded, monkeypatch, gids, wrong
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server(features=_numbered(*gids))
    server.next_gid = 900
    dock, layer = loaded(server)
    _add(layer)
    assert layer.commitChanges()
    store = geolens_dock._store_created_ids

    def store_wrongly(layer, created):
        assert store(layer, created)
        index = layer.fields().indexOf("_geolens_gid")
        new, old = _fid(layer, 900), _fid(layer, 1)
        assert layer.startEditing()
        if wrong == "on two new rows":
            # The same content too, so only the repeated ID is wrong.
            assert layer.addFeature(QgsFeature(layer.getFeature(new)))
            return layer.commitChanges()
        if wrong == "on an old row":
            assert layer.changeAttributeValue(old, index, 900)
        value = 1 if wrong == "repeated" else None
        assert layer.changeAttributeValue(new, index, value)
        return layer.commitChanges()

    monkeypatch.setattr(geolens_dock, "_store_created_ids", store_wrongly)
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"]
    assert layer.id() not in dock.baselines
    assert dock.has_unsynced_edits(layer)
    file = Path(layer.source().split("|")[0])
    dock.cleanup()
    dock.cleanup = lambda: None
    assert file.exists()


def test_an_id_the_layer_already_has_stops_sync(loaded, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    dock, layer = loaded(server := _Server())
    server.next_gid = 1
    _add(layer)
    for _ in range(2):
        dock.sync_active_layer()
        settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"]
    assert layer.id() not in dock.baselines


@pytest.mark.parametrize(
    "gids, written, sends",
    [
        ((1, 2, 5), {2: "2"}, True),
        ((1, 2, 5), {1: "1", 2: "2", 5: "5"}, False),
        ((1, 2, 5), {2: 2.0}, False),
        ((1, 2, 5), {2: ""}, False),
        ((1, 2, 3_000_000_000), {2: "2"}, True),
        ((1, 2, 3_000_000_000), {}, True),
        ((1, 2, 2**53 + 1), {2: "2"}, True),
        ((1, 2, 2**53 + 1), {}, True),
        ((1, 2, 2**53 + 1), {2: 2.0}, False),
    ],
    ids=[
        "one quoted",
        "all quoted",
        "decimal",
        "empty text",
        "64-bit and quoted",
        "64-bit",
        "above 2^53 and quoted",
        "above 2^53",
        "above 2^53 and decimal",
    ],
)
def test_how_the_file_writes_an_id_deletes_and_repeats_nothing(
    loaded, monkeypatch, gids, written, sends
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: pytest.fail("Sync asked to delete")
    )
    # The first save only appends, so the file keeps the IDs as written here.
    server = _Server(features=_numbered(*gids))
    dock, layer = loaded(server)
    path = Path(layer.source())
    collection = json.loads(path.read_text())
    for feature in collection["features"]:
        gid = feature["properties"]["_geolens_gid"]
        feature["properties"]["_geolens_gid"] = written.get(gid, gid)
    path.write_text(json.dumps(collection))
    _add(layer, "added")
    for _ in range(3):
        dock.sync_active_layer()
        settle(dock)
    assert [method for method, *_ in server.writes] == ["POST"] * sends
    kept = [
        feature["properties"]["_geolens_gid"]
        for feature in json.loads(path.read_text())["features"]
    ]
    assert len(kept) == len(gids) + 1
    if sends:
        assert sorted(map(int, kept)) == sorted([*gids, 99])
        assert not dock.has_unsynced_edits(layer)
    else:
        assert kept.count(None) == 1
        assert dock.has_unsynced_edits(layer)


def test_a_row_with_an_id_gets_no_other(loaded):
    _, layer = loaded(_Server())
    assert layer.rollBack()
    saved = _in_file(layer)
    assert not geolens_dock._store_created_ids(layer, [(_fid(layer, 1), 900)])
    assert layer.rollBack()
    assert _in_file(layer) == saved


@pytest.mark.parametrize("gids", [(1, 2), (1, 5, 8)], ids=["no gaps", "gaps"])
def test_a_created_id_on_another_new_row_sends_nothing_twice(loaded, monkeypatch, gids):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server(features=_numbered(*gids))
    server.next_gid = 900
    dock, layer = loaded(server)
    _add(layer, "sent")
    assert layer.commitChanges()
    server.gate = threading.Event()
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: save twice during the POST
        # The first save renumbers the new row if there are gaps, and the
        # second then gives its old number to another new row.
        assert layer.setReadOnly(False)
        assert layer.startEditing()
        assert layer.deleteFeature(_fid(layer, gids[-1]))
        assert layer.commitChanges()
        assert layer.startEditing()
        _add(layer, "other")
        assert layer.commitChanges()
    finally:
        server.gate.set()
        settle(dock)
    dock.sync_active_layer()
    settle(dock)
    posted = [
        body["properties"]["name"]
        for method, *_, body in server.writes
        if method == "POST"
    ]
    assert posted.count("sent") == 1
    if layer.id() in dock.baselines:
        assert _names(layer)[900] == "sent"
    else:
        assert dock.has_unsynced_edits(layer)


@pytest.mark.parametrize("sent", ["PATCH", "POST", "DELETE", "DELETE question"])
def test_an_edit_saved_while_a_sync_runs_survives_unloading(loaded, monkeypatch, sent):
    dock, layer = loaded(server := _Server())

    def save_another_edit():
        # Project Properties lets the user clear the lock a sync sets.
        assert layer.setReadOnly(False)
        assert layer.startEditing()
        _rename(layer, 1, "later")
        assert layer.commitChanges()

    def confirm(*_):
        if sent == "DELETE question":
            save_another_edit()
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    if sent == "PATCH":
        _rename(layer, 1, "B")
    elif sent == "POST":
        _add(layer)
    else:
        assert layer.deleteFeature(_fid(layer, 2))
    assert layer.commitChanges()
    before = _shown(dock)
    server.gate = threading.Event()
    try:
        dock.sync_active_layer()
        assert server.writing.wait(5)  # test-wait: save again during the request
        if sent != "DELETE question":
            assert layer.readOnly()
            save_another_edit()
    finally:
        server.gate.set()
        settle(dock)
    assert _new(dock, before, "Synchronized 1 change")
    assert len(server.writes) == 1
    assert dock.has_unsynced_edits(layer)
    assert not layer.isEditable()
    dock.cleanup()
    dock.cleanup = lambda: None
    assert _in_file(layer)[1][1]["name"] == "later"


@pytest.mark.parametrize("edited", ["before", "after"])
@pytest.mark.parametrize("storage", ["file", "memory"])
def test_a_layer_in_edit_mode_can_still_be_saved_after_the_plugin_unloads(
    loaded, monkeypatch, storage, edited
):
    dock, layer = loaded(_Server())
    if storage == "memory":
        copy = layer.clone()
        assert copy.startEditing()
        monkeypatch.setattr(shutil, "copyfile", _no_space)
        QgsProject.instance().addMapLayer(copy)
        assert layer.source().startswith("/vsimem/")
    if edited == "before":
        _rename(layer, 1, "B")
    dock.cleanup()
    dock.cleanup = lambda: None
    if edited == "after":
        _rename(layer, 1, "B")
    assert layer.commitChanges()
    assert geolens_dock._saved_features(layer)[0][1][1]["name"] == "B"


def test_unloading_keeps_a_file_that_two_layers_could_not_share(loaded, monkeypatch):
    dock, layer = loaded(_Server())
    copy = layer.clone()
    assert copy.startEditing()
    _no_storage(monkeypatch)
    QgsProject.instance().addMapLayer(copy)
    assert "could not separate" in _shown(dock)
    dock.cleanup()
    dock.cleanup = lambda: None
    assert set(_in_file(layer)) == {1, 2}


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize("origin", ["postgis", None])
def test_the_version_matches_but_the_downloaded_geometry_changed(
    loaded, monkeypatch, origin, method
):
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server()
    server.detail = {"id": "roads", "origin": origin}
    moved = {"type": "Point", "coordinates": [5, 6]}

    def serve(request, timeout):
        response = server(request, timeout)
        url = urlparse(request.full_url)
        if url.path.endswith("/items") and parse_qs(url.query)["limit"] != ["1"]:
            # The point moved and returned between the two version reads.
            page = json.load(response)
            page["features"][1]["geometry"] = moved
            return BytesIO(json.dumps(page).encode())
        return response

    dock, layer = loaded(serve)
    assert _in_file(layer)[2][0] == moved
    _rename(layer, 1, "B")
    if method == "PATCH":
        _rename(layer, 2, "D")
    else:
        assert layer.deleteFeature(_fid(layer, 2))

    def check_conflict():
        before = _shown(dock)
        dock.sync_active_layer()
        settle(dock)
        assert _new(dock, before, "Feature 2 was changed or deleted in GeoLens")
        assert dock.has_unsynced_edits(layer)
        assert server.writes == [
            (
                "PATCH",
                "/api/datasets/roads/features/1",
                _guard("loaded-1"),
                {"properties": {"name": "B"}},
            )
        ]

    check_conflict()
    # Matching geometry on retry cannot authorize a different version.
    server.features[2] = {**server.features[2], "geometry": moved}
    server.versions[2] = "changed-elsewhere"
    check_conflict()


def test_an_empty_table_replaced_before_the_first_create_gets_no_writes(
    loaded, monkeypatch
):
    monkeypatch.setitem(globals(), "FEATURES", [])
    dock, layer = loaded(server := _Server())
    assert layer.customProperty("geolens/table_id") == TABLE_ID
    assert layer.addAttribute(QgsField("name", QMetaType.Type.QString))
    feature = QgsFeature(layer.fields())
    feature.setAttribute("name", "new")
    assert layer.addFeature(feature)
    server.rows_table_id = "777"
    before = _shown(dock)
    dock.sync_active_layer()
    settle(dock)
    assert server.writes == []
    assert layer.id() not in dock.baselines
    assert _new(dock, before, "replaced on the GeoLens server")
    assert [f["name"] for f in layer.getFeatures()] == ["new"]
    assert dock.has_unsynced_edits(layer)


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
    assert "Synchronize is off for this layer" in _shown(dock)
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


@pytest.mark.parametrize("blocked", ["GET", "PATCH"])
def test_unloading_during_sync_stops_the_next_write(loaded, monkeypatch, blocked):
    import time

    from qgis.PyQt.QtTest import QTest

    monkeypatch.setattr(
        QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes
    )
    server = _Server()
    if blocked == "GET":
        server.detail["origin"] = "postgis"
    reached = threading.Event()
    release = threading.Event()
    timed_out = False
    target = None

    def serve(request, timeout):
        nonlocal timed_out
        response = server(request, timeout)
        if (request.get_method(), urlparse(request.full_url).path) == target:
            reached.set()
            # test-wait: hold the snapshot or first write response through unload.
            timed_out = not release.wait(10)
        return response

    dock, layer = loaded(serve)
    gid = 2 if blocked == "GET" else 1
    target = (blocked, f"/api/datasets/roads/features/{gid}")
    if blocked == "PATCH":
        _rename(layer, 1, "B")
    assert layer.deleteFeature(_fid(layer, 2))
    try:
        dock.sync_active_layer()
        assert reached.wait(5)  # test-wait: unload with the request in flight.
        assert layer.readOnly()
        dock.cleanup()
        dock.cleanup = lambda: None
        assert not layer.readOnly()
        assert dock._dropped
        before = _shown(dock)
    finally:
        release.set()
        deadline = time.monotonic() + 10
        while dock._pending or dock._dropped:
            assert time.monotonic() < deadline
            QTest.qWait(10)  # test-wait: deliver the dropped task's completion.
    assert not timed_out
    assert [method for method, *_ in server.writes] == (
        [] if blocked == "GET" else ["PATCH"]
    )
    assert _shown(dock) == before
    assert not layer.readOnly()
