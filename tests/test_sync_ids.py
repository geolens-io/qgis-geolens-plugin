"""Sync can only address features identified by the loaded layer."""

import sys
from collections import Counter
from unittest.mock import MagicMock, Mock, call

import pytest

pytest.importorskip("qgis.PyQt.QtCore")

from geolens_qgis.dialogs import geolens_dock as dock_module  # noqa: E402
from geolens_qgis.dialogs.geolens_dock import GeoLensDock  # noqa: E402


def _row(fid, gid, value):
    return fid, gid, {"properties": {"score": value}}


@pytest.fixture
def loaded_rows(monkeypatch):
    layer = Mock()
    layer.id.return_value = "sites"
    layer.source.return_value = "sites.geojson"
    layer.subsetString.return_value = ""
    layer.isEditable.return_value = layer.isModified.return_value = False
    layer.fields.return_value = MagicMock()
    layer.fields().names.return_value = ["_geolens_gid", "score"]
    layer.customProperty.side_effect = {
        "geolens/server": "https://gis.example.org",
        "geolens/dataset_id": "sites",
        "geolens/table_id": "15",
    }.get
    dock = Mock()
    dock.client.base_url = "https://gis.example.org"
    dock.client.dataset_detail.return_value = {"id": "sites", "origin": "upload"}
    dock.iface.activeLayer.return_value = layer
    dock._pending = dock._conflicted_files = dock._emptied_layers = set()
    dock._syncing = {}
    dock._saves = Counter()
    dock.baselines = {}
    dock._field_types = {}
    rows = [_row(0, 1, 20)]

    # The independent file read can see an edit before the layer refreshes.
    ogr = Mock()
    saved = MagicMock()
    ogr.Open().GetLayer.return_value = saved
    fields = saved.GetLayerDefn()
    fields.GetFieldCount.return_value = 2
    fields.GetFieldDefn.side_effect = lambda i: Mock(
        GetName=Mock(return_value=["_geolens_gid", "score"][i])
    )

    def file_rows():
        for _, gid, feature in rows:
            row = Mock()
            row.GetGeometryRef.return_value = None
            row.GetField.side_effect = [gid, feature["properties"]["score"]]
            yield row

    saved.__iter__.side_effect = file_rows
    monkeypatch.setitem(sys.modules, "osgeo", Mock(ogr=ogr))
    project = Mock()
    project.instance().mapLayer.return_value = layer
    monkeypatch.setattr(dock_module, "QgsProject", project)
    monkeypatch.setattr(dock_module, "QgsVectorLayer", Mock)
    monkeypatch.setattr(dock_module, "_exported_features", lambda _: rows)
    monkeypatch.setattr(dock_module, "_reload", lambda _: None)
    monkeypatch.setattr(dock_module.QMessageBox, "question", Mock())
    snapshots = {1: ("v1", None)}
    assert not GeoLensDock._start_sync_baseline(dock, layer, "15", "15", snapshots, {})
    return dock, layer, rows


@pytest.mark.parametrize("copied_id", [1, 2, True, "1"])
def test_a_copied_id_cannot_update_an_existing_row(loaded_rows, copied_id):
    dock, layer, rows = loaded_rows
    rows.append(_row(1, copied_id, 94))
    GeoLensDock.sync_active_layer(dock)
    dock._run.assert_not_called()
    dock_module.QMessageBox.question.assert_not_called()
    assert "_geolens_gid" in dock._message.call_args.args[0]
    assert dock.baselines["sites"] == {
        1: {"properties": {"score": 20}, "feature_version": "v1"}
    }

    rows[1] = _row(1, None, 94)
    GeoLensDock.sync_active_layer(dock)
    dock._run.assert_called_once()


def test_a_dropped_id_column_cannot_turn_edits_into_deletes(loaded_rows):
    dock, layer, rows = loaded_rows
    layer.fields().names.return_value = ["score"]
    rows[0] = _row(0, None, 94)
    GeoLensDock.sync_active_layer(dock)
    dock_module.QMessageBox.question.assert_not_called()
    dock._run.assert_not_called()
    assert "_geolens_gid" in dock._message.call_args.args[0]
    assert GeoLensDock.has_unsynced_edits(dock, layer)


def test_identical_duplicates_are_not_a_synced_layer(loaded_rows):
    dock, layer, rows = loaded_rows
    rows.append(_row(1, 1, 20))
    assert GeoLensDock.has_unsynced_edits(dock, layer)


def test_duplicate_server_ids_cannot_start_an_editable_layer(loaded_rows):
    dock, layer, rows = loaded_rows
    rows.append(_row(1, 1, 94))
    snapshots = {1: ("v1", None)}
    assert GeoLensDock._start_sync_baseline(dock, layer, "15", "15", snapshots, {})
    assert layer.id() not in dock.baselines


def test_a_duplicate_only_in_the_file_stops_the_update(loaded_rows, monkeypatch):
    dock, _, rows = loaded_rows
    rows.append(_row(1, 1, 94))
    monkeypatch.setattr(dock_module, "_exported_features", lambda _: rows[1:])
    GeoLensDock.sync_active_layer(dock)
    dock._run.assert_not_called()
    assert "nothing was sent" in dock._message.call_args.args[0]


@pytest.mark.parametrize("gids", [[1, 1], [1, 1, 2], [1, 3], [1], [1, 2, 3]])
def test_download_must_match_the_versioned_ids_exactly(loaded_rows, gids):
    dock, layer, rows = loaded_rows
    rows.append(_row(1, 2, 10))
    client = dock.client
    client.feature_table_id.return_value = "15"
    client.feature_versions.return_value = {1: "v1", 2: "v2"}
    client.features.side_effect = [
        {"features": [{"id": 1}]},
        {"features": [{"id": gid} for gid in gids]},
    ]
    collection, _, before, after, _, snapshots = dock_module._download_features(
        client, "sites", 10, None
    )
    assert [f["id"] for f in collection["features"]] == gids
    assert GeoLensDock._start_sync_baseline(dock, layer, before, after, snapshots, {})
    assert layer.id() not in dock.baselines


@pytest.mark.parametrize("gids", [[], [2], [1, 2]])
def test_normalized_ids_must_still_match_the_versions(loaded_rows, gids):
    dock, layer, rows = loaded_rows
    rows[:] = [_row(fid, gid, 94) for fid, gid in enumerate(gids)]
    snapshots = {1: ("v1", None)}
    assert GeoLensDock._start_sync_baseline(dock, layer, "15", "15", snapshots, {})
    assert layer.id() not in dock.baselines


def test_versions_follow_ids_without_becoming_layer_fields(loaded_rows):
    dock, layer, rows = loaded_rows
    rows.insert(0, _row(1, 2, 10))
    client = dock.client
    client.feature_table_id.return_value = "15"
    client.feature_versions.return_value = {1: "v1", 2: "v2"}
    client.features.side_effect = [
        {"features": [{"id": 1}]},
        {"features": [{"id": 1}, {"id": 2}]},
    ]
    bbox = (0, 1, 2, 3)
    collection, _, before, after, _, snapshots = dock_module._download_features(
        client, "sites", 10, bbox
    )
    reads = [
        read
        for read in client.method_calls
        if read[0] in ("features", "feature_versions")
    ]
    assert reads == [
        call.features("sites", 1),
        call.feature_versions("sites", 10, bbox, "15"),
        call.features("sites", 10, bbox),
        call.feature_versions("sites", 10, bbox, "15"),
    ]
    assert not GeoLensDock._start_sync_baseline(
        dock, layer, before, after, snapshots, {}
    )
    assert collection["features"] == [
        {"id": gid, "properties": {"_geolens_gid": gid}} for gid in (1, 2)
    ]
    assert rows == [_row(1, 2, 10), _row(0, 1, 20)]
    rows[0] = _row(1, 2, 11)
    GeoLensDock.sync_active_layer(dock)
    work = dock._run.call_args.args[2]
    work()
    client.matches_feature_snapshot.assert_not_called()
    client.patch_feature.assert_called_once_with(
        "sites", 2, {"properties": {"score": 11}}, "15", "v2"
    )


def test_an_unverified_update_stops_the_run_and_blocks_a_delete(loaded_rows):
    dock, layer, rows = loaded_rows
    client = dock.client
    rows.append(_row(1, 2, 10))
    snapshots = {1: ("v1", None), 2: ("v2", None)}
    assert not GeoLensDock._start_sync_baseline(dock, layer, "15", "15", snapshots, {})
    rows[:] = [_row(0, 1, 21), _row(1, 2, 11)]
    client.patch_feature.side_effect = [None, "v3"]
    GeoLensDock.sync_active_layer(dock)
    outcome = dock._run.call_args.args[2]()
    client.patch_feature.assert_called_once_with(
        "sites", 1, {"properties": {"score": 21}}, "15", "v1"
    )
    GeoLensDock._synced(dock, layer.id(), layer, False, 2, "", outcome)
    dock._report_stopped_sync.assert_called_once_with(outcome, conflict=False)

    rows.pop(0)
    dock_module.QMessageBox.question.return_value = (
        dock_module.QMessageBox.StandardButton.Yes
    )
    dock._run.reset_mock()
    GeoLensDock.sync_active_layer(dock)
    dock._run.call_args.args[2]()
    client.delete_feature.assert_not_called()
    client.patch_feature.assert_called_with(
        "sites", 2, {"properties": {"score": 11}}, "15", "v2"
    )
    assert client.patch_feature.call_count == 2
    client.feature_versions.assert_not_called()


@pytest.mark.parametrize(
    "detail",
    [
        {"id": "sites", "origin": "postgis"},
        {"id": "other", "origin": "upload"},
        {},
    ],
)
def test_only_a_confirmed_patch_replaces_the_downloaded_snapshot(loaded_rows, detail):
    dock, layer, rows = loaded_rows
    client = dock.client
    client.feature_table_id.return_value = "15"
    client.dataset_detail.return_value = detail
    client.feature_versions.return_value = {1: "v1"}
    raw = {
        "type": "Feature",
        "id": 1,
        "properties": {"score": 20},
        "geometry": {"type": "Point", "coordinates": [2, 4]},
    }
    fingerprint = dock_module.feature_fingerprint(raw)
    assert fingerprint
    client.features.return_value = {"features": [raw]}
    _, _, before, after, _, snapshots = dock_module._download_features(
        client, "sites", 10, None
    )
    assert not GeoLensDock._start_sync_baseline(
        dock, layer, before, after, snapshots, {}
    )
    client.matches_feature_snapshot.side_effect = [False, True]
    client.patch_feature.side_effect = ["v2", "v3"]
    for score in (21, 21, 22):
        rows[0] = _row(0, 1, score)
        dock._run.reset_mock()
        GeoLensDock.sync_active_layer(dock)
        outcome = dock._run.call_args.args[2]()
        GeoLensDock._synced(dock, layer.id(), layer, False, 1, "", outcome)
    assert (
        client.matches_feature_snapshot.call_args_list
        == [call("sites", 1, "15", "v1", fingerprint)] * 2
    )
    assert client.patch_feature.call_args_list == [
        call("sites", 1, {"properties": {"score": 21}}, "15", "v1"),
        call("sites", 1, {"properties": {"score": 22}}, "15", "v2"),
    ]
    assert client.feature_versions.call_count == 2


def test_stop_during_a_snapshot_check_prevents_the_delete(loaded_rows):
    dock, layer, rows = loaded_rows
    snapshots = {1: ("v1", "original")}
    assert not GeoLensDock._start_sync_baseline(dock, layer, "15", "15", snapshots, {})
    rows.clear()
    dock_module.QMessageBox.question.return_value = (
        dock_module.QMessageBox.StandardButton.Yes
    )

    def stop(*_):
        dock._syncing[layer.id()].stop.set()
        return True

    dock.client.matches_feature_snapshot.side_effect = stop
    GeoLensDock.sync_active_layer(dock)
    dock._run.call_args.args[2]()
    dock.client.matches_feature_snapshot.assert_called_once_with(
        "sites", 1, "15", "v1", "original"
    )
    dock.client.delete_feature.assert_not_called()


def test_after_deleting_the_last_row_creates_still_check_the_table(loaded_rows):
    dock, _, rows = loaded_rows
    rows[:] = [_row(0, None, 11)]
    dock_module.QMessageBox.question.return_value = (
        dock_module.QMessageBox.StandardButton.Yes
    )
    dock.client.sync_table_id.return_value = "16"
    GeoLensDock.sync_active_layer(dock)
    outcome = dock._run.call_args.args[2]()
    dock.client.delete_feature.assert_called_once_with("sites", 1, "15", "v1")
    dock.client.sync_table_id.assert_called_once_with("sites")
    dock.client.create_feature_for_sync.assert_not_called()
    assert outcome.replaced
