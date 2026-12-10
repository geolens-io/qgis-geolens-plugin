"""The Share to GeoLens dialog and its Analyze step against a real QGIS."""

import json
import tempfile
import threading
import time
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse

import pytest

pytest.importorskip("pytest_qgis")

from qgis.core import (  # noqa: E402
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QSettings, Qt  # noqa: E402
from qgis.PyQt.QtTest import QTest  # noqa: E402
from qgis.PyQt.QtWidgets import QApplication  # noqa: E402

from geolens_qgis.connections import (  # noqa: E402
    SavedConnection,
    save_connection,
    set_current_connection,
)
from geolens_qgis.dialogs import publish_dialog as publish_module  # noqa: E402
from geolens_qgis.dialogs.publish_dialog import PublishDialog  # noqa: E402
from geolens_qgis.publish import identity  # noqa: E402

SERVER = "https://gis.example.org"
STAGING = "https://staging.example.org"
GROUP = "6c1e0b52-0d0f-4f5a-9a52-3b9d7c1e8a10"
MAP_ID = "0b7d4e1f-6a2c-4f88-9d3e-5c1a2b8e7f90"


def capabilities(scope="publish", **changes):
    document = {
        "server": {"version": "1.36.0", "edition": "community"},
        "publish_contract": 2,
        "auth": {"password_login_enabled": True, "methods": ["password"]},
        "upload": {
            "max_file_size_bytes": 10_000_000,
            "allowed_extensions": [".fgb", ".gpkg", ".tif"],
            "presigned": False,
        },
        "basemaps": [],
        "flags": {
            "enable_dataset_editing": False,
            "require_metadata_for_publish": False,
            "restrict_public_visibility": False,
        },
        "status_order": ["draft", "ready", "internal", "published"],
        "rate_limits": {"global_per_second": 60, "login_per_minute": 5},
        "me": {
            "username": "ana",
            "permissions": ["upload", "edit_metadata"],
            "key": {"scope": scope, "expires_at": None},
            "remaining_dataset_quota": None,
            "groups": [{"id": GROUP, "name": "Parks staff"}],
        },
    }
    document.update(changes)
    return document


class FakeServer:
    """Answers the calls the dialog makes and records what it was sent.

    `response` may be a function of the manifest; `apply_status` makes the
    dry run fail with that HTTP status; `on_upload` runs before each upload
    answers, on the task's thread.
    """

    def __init__(self, document=None, response=None, prior=None, apply_status=None):
        self.document = document or capabilities()
        self.response = response or {"accepted": True, "dry_run": True, "results": []}
        self.prior = prior
        self.apply_status = apply_status
        self.on_upload = None
        self.cancel_error = None
        self.on_cancel = None
        self.aborted = False
        self.cancelling = False
        self.cancel_aborted = False
        self.manifests = []
        self.uploads = []
        self.cancelled = []

    def abort(self):
        self.aborted = True
        if self.cancelling:
            self.cancel_aborted = True

    def __call__(self, request, timeout=0):
        path = urlparse(request.full_url).path
        if path == "/api/capabilities":
            return BytesIO(json.dumps(self.document).encode())
        if path == "/api/catalog/collections/":
            body = {"collections": [{"id": "c1", "name": "Parks"}], "total": 1}
            return BytesIO(json.dumps(body).encode())
        if path == f"/api/maps/{MAP_ID}" and self.prior is not None:
            return BytesIO(json.dumps(self.prior).encode())
        if path == "/api/ingest/upload":
            # The body is sent from disk, never as bytes in memory.
            assert not isinstance(request.data, (bytes, bytearray))
            body = request.data.read()
            assert b'name="file"' in body
            if self.on_upload:
                self.on_upload()
            job_id = f"job-{len(self.uploads) + 1}"
            self.uploads.append(job_id)
            return BytesIO(json.dumps({"job_id": job_id, "status": "pending"}).encode())
        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            self.cancelling = True
            if self.on_cancel:
                self.on_cancel()
            self.cancelling = False
            if self.cancel_aborted:
                raise OSError("Operation canceled")
            self.cancelled.append(path.split("/")[3])
            if self.cancel_error:
                raise self.cancel_error
            return BytesIO(b'{"status": "cancelled"}')
        if path == "/api/ingest/manifest/apply":
            manifest = json.loads(request.data)
            self.manifests.append(manifest)
            if self.apply_status:
                raise HTTPError(
                    request.full_url, self.apply_status, "", {}, BytesIO(b"{}")
                )
            response = self.response
            if callable(response):
                response = response(manifest)
            return BytesIO(json.dumps(response).encode())
        raise HTTPError(request.full_url, 404, "Not Found", {}, BytesIO(b"{}"))


def point_layer(name):
    layer = QgsVectorLayer("Point?crs=epsg:4326&field=name:string", name, "memory")
    feature = QgsFeature(layer.fields())
    feature.setAttributes([name])
    feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(1, 2)))
    layer.dataProvider().addFeatures([feature])
    QgsProject.instance().addMapLayer(layer)
    return layer


def published(layer, key, server=SERVER):
    identity.record_layer(
        layer, server, {"manifest_key": key, "dataset_id": f"id-{key}", "link": ""}
    )


def settle(dialog, timeout=20):
    deadline = time.monotonic() + timeout
    while dialog.busy:
        assert time.monotonic() < deadline, "the dialog is still busy"
        QTest.qWait(20)


@pytest.fixture
def make_dialog(real_qgis, qgis_iface, qgis_app):
    QSettings().remove("geolens")
    save_connection(SavedConnection("work", SERVER, ""))
    set_current_connection("work")
    dialogs = []

    def make(server=None, mode="map", layers=None, jobs=None):
        server = server or FakeServer()
        dialog = PublishDialog(qgis_iface, mode, layers, opener=server, jobs=jobs)
        dialogs.append(dialog)
        dialog.show()
        settle(dialog)
        return dialog, server

    yield make
    for dialog in dialogs:
        dialog.done(0)
        dialog.deleteLater()
    QgsProject.instance().clear()
    QSettings().remove("geolens")


def run_analyze(dialog):
    dialog.analyze()
    settle(dialog)


def tab_titles(dialog):
    return [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())]


def codes(dialog):
    return [message.code for message in dialog.messages]


def test_tabs_render_and_messages_appear_after_analyze(make_dialog):
    point_layer("parks")
    dialog, _ = make_dialog()
    assert tab_titles(dialog) == ["General", "Configuration", "Content"]
    assert dialog.collection_combo.findText("Parks") >= 0
    assert dialog.groups_list.count() == 1
    run_analyze(dialog)
    assert tab_titles(dialog) == ["General", "Configuration", "Content", "Messages"]
    assert dialog.tabs.currentWidget() is dialog.messages_tab


def test_analyze_fills_messages_from_the_server_dry_run(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    response = {
        "accepted": True,
        "dry_run": True,
        "results": [],
        "maps": [
            {
                "map_key": "m",
                "action": "update",
                "messages": [
                    {
                        "code": "A057",
                        "severity": "warning",
                        "message": "Map Springfield becomes visible to more people.",
                        "fix": "Continue, or keep the current level.",
                    }
                ],
            }
        ],
    }
    dialog, server = make_dialog(FakeServer(response=response))
    run_analyze(dialog)
    (manifest,) = server.manifests
    assert manifest["dry_run"] is True
    assert manifest["client"]["id"] == "geolens-qgis"
    assert [layer["key"] for layer in manifest["maps"][0]["layers"]] == ["parks-key"]
    row = next(m for m in dialog.messages if m.code == "A057")
    assert row.message == "Map Springfield becomes visible to more people."
    assert dialog.messages_table.item(0, 1).text() in codes(dialog)
    assert dialog.messages_table.rowCount() == len(dialog.messages)


def test_publish_stays_disabled_while_errors_exist(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    response = {
        "accepted": True,
        "dry_run": True,
        "results": [],
        "maps": [
            {
                "map_key": "m",
                "action": "error",
                "messages": [
                    {"code": "A050", "severity": "error", "message": "Not yours."}
                ],
            }
        ],
    }
    dialog, _ = make_dialog(FakeServer(response=response))
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    assert "A050" in codes(dialog)
    assert not dialog.publish_allowed()
    assert not dialog.publish_button.isEnabled()
    assert dialog.publish_button.toolTip() == "Fix the errors Analyze found first."


def test_general_tab_order_follows_the_layout(make_dialog, request):
    point_layer("parks")
    dialog, _ = make_dialog()
    dialog.activateWindow()
    order = [
        dialog.name_edit,
        dialog.summary_edit,
        dialog.tags_edit,
        dialog.collection_combo,
        dialog.sharing_combo,
        dialog.groups_list,
        dialog.public_fallback,
    ]
    dialog.name_edit.setFocus()
    QApplication.processEvents()
    reached = [QApplication.focusWidget()]
    for _ in order[1:]:
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        widget = QApplication.focusWidget()
        # An editable combo box gives focus to its line edit.
        reached.append(
            widget.parentWidget()
            if widget is dialog.collection_combo.lineEdit()
            else widget
        )
    assert reached == order


def test_a_duplicated_layer_gets_a_fresh_key(make_dialog):
    first, copy = point_layer("parks"), point_layer("parks copy")
    published(first, "parks-key")
    published(copy, "parks-key")
    dialog, _ = make_dialog()
    run_analyze(dialog)
    rows = [
        dialog.content_tree.topLevelItem(i)
        for i in range(dialog.content_tree.topLevelItemCount())
    ]
    keys = [row.text(4) for row in rows if row.text(0) in ("parks", "parks copy")]
    assert len(keys) == 2
    assert len(set(keys)) == 2
    assert "parks-key" in keys


def test_first_publish_has_no_sharing_level_and_publish_waits_for_one(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    dialog, server = make_dialog()
    assert dialog.sharing_combo.currentIndex() == -1
    run_analyze(dialog)
    assert not dialog.publish_allowed()
    assert dialog.publish_button.toolTip() == (
        "Choose who can open it under Sharing level first."
    )
    assert "visibility" not in server.manifests[-1]["maps"][0]
    dialog.sharing_combo.setCurrentIndex(0)
    assert dialog.publish_allowed()
    run_analyze(dialog)
    assert server.manifests[-1]["maps"][0]["visibility"] == "private"


def test_republish_sends_sharing_only_when_changed(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    prior = {"id": MAP_ID, "visibility": "internal", "groups": []}
    dialog, server = make_dialog(FakeServer(prior=prior))
    assert dialog.sharing_combo.currentData() == "internal"
    assert not hasattr(dialog, "overwrite")
    run_analyze(dialog)
    sent = server.manifests[-1]["maps"][0]
    assert sent["key"] == "map-key"
    assert "visibility" not in sent and "groups" not in sent
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    sent = server.manifests[-1]["maps"][0]
    assert sent["visibility"] == "private"
    assert sent["groups"] == []


def test_everyone_is_disabled_for_a_publish_key(make_dialog):
    point_layer("parks")
    dialog, _ = make_dialog()
    item = dialog.sharing_combo.model().item(2)
    assert not item.isEnabled()
    assert item.toolTip() == "A Publish API key can't make anything public."


def test_publishing_to_a_second_server_keeps_the_first_servers_entries(real_qgis):
    layer = point_layer("parks")
    project = QgsProject.instance()
    try:
        identity.record_layer(layer, SERVER, {"manifest_key": "a", "dataset_id": "1"})
        identity.record_map(project, SERVER, {"manifest_key": "m1", "map_id": "x"})
        identity.record_layer(layer, STAGING, {"manifest_key": "b", "dataset_id": "2"})
        identity.record_map(project, STAGING, {"manifest_key": "m2", "map_id": "y"})
        assert identity.layer_entry(layer, SERVER)["manifest_key"] == "a"
        assert identity.layer_entry(layer, STAGING)["manifest_key"] == "b"
        assert identity.layer_entry(layer, SERVER + "/")["dataset_id"] == "1"
        assert identity.map_entry(project, SERVER)["map_id"] == "x"
        assert identity.map_entry(project, STAGING)["map_id"] == "y"
    finally:
        project.clear()


def test_a_removed_layer_shows_the_A059_row(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    point_layer("new trails")
    gone = "Layer trails is no longer in the map. Its dataset stays on the server."
    dialog_response = {
        "accepted": True,
        "dry_run": True,
        "results": [],
        "maps": [
            {
                "map_key": "m",
                "action": "update",
                "messages": [
                    {
                        "code": "A059",
                        "severity": "info",
                        "message": gone,
                        "layer": "trails",
                    }
                ],
            }
        ],
    }
    dialog, _ = make_dialog(FakeServer(response=dialog_response))
    run_analyze(dialog)
    rows = [m for m in dialog.messages if m.code == "A059"]
    assert [row.message for row in rows] == [gone]
    assert rows[0].layer == "trails"


def test_a_layer_that_needs_an_upload_gets_server_messages_at_analyze(make_dialog):
    point_layer("trails")

    def answer(manifest):
        message = {
            "code": "A020",
            "severity": "info",
            "message": "Trails is created as a new dataset.",
        }
        return {
            "accepted": True,
            "dry_run": True,
            "results": [
                {"dataset_key": entry["key"], "action": "create", "messages": [message]}
                for entry in manifest.get("datasets", [])
            ],
        }

    dialog, server = make_dialog(FakeServer(response=answer))
    run_analyze(dialog)
    (dataset,) = server.manifests[-1]["datasets"]
    assert dataset["sources"][0]["uri"] == "upload:job-1"
    assert dataset["sources"][0]["checksum"].startswith("sha256:")
    assert [
        layer["dataset_key"] for layer in server.manifests[-1]["maps"][0]["layers"]
    ] == [dataset["key"]]
    row = next(m for m in dialog.messages if m.code == "A020")
    assert row.layer == "trails"
    assert server.cancelled == server.uploads == ["job-1"]


def test_a_failed_dry_run_still_cancels_its_uploads(make_dialog):
    point_layer("trails")
    point_layer("parks")
    dialog, server = make_dialog(FakeServer(apply_status=500))
    run_analyze(dialog)
    assert len(server.manifests) == 1
    assert "A099" in codes(dialog)
    assert server.uploads == ["job-1", "job-2"]
    assert server.cancelled == server.uploads


def test_an_unexpected_failure_mid_upload_still_cancels_and_reports(make_dialog):
    point_layer("trails")
    point_layer("parks")
    dialog, server = make_dialog()
    calls = []

    def fail_second():
        calls.append(1)
        if len(calls) == 2:
            raise TypeError("transport can't send this body")

    server.on_upload = fail_second
    run_analyze(dialog)
    assert server.manifests == []
    assert server.cancelled == server.uploads == ["job-1"]
    row = next(m for m in dialog.messages if m.code == "A099")
    assert "transport can't send this body" in row.message


def test_a_client_error_uploads_nothing(make_dialog):
    point_layer("trails")
    document = capabilities()
    document["upload"]["max_file_size_bytes"] = 10
    dialog, server = make_dialog(FakeServer(document=document))
    run_analyze(dialog)
    assert "A010" in codes(dialog)
    assert server.uploads == [] and server.manifests == []


def _stop_during_upload(make_dialog, stop):
    point_layer("trails")
    point_layer("parks")
    dialog, server = make_dialog()
    started, release = threading.Event(), threading.Event()

    def hold():
        started.set()
        # test-wait: the main thread stops Analyze while this upload is in flight.
        release.wait(10)

    server.on_upload = hold
    dialog.analyze()
    deadline = time.monotonic() + 20
    while not started.is_set():
        assert time.monotonic() < deadline
        QTest.qWait(20)
    stop(dialog)
    release.set()
    settle(dialog)
    return dialog, server


def test_cancelling_analyze_cancels_its_uploads(make_dialog):
    dialog, server = _stop_during_upload(make_dialog, lambda d: d.cancel_analyze())
    assert server.manifests == []
    assert server.uploads == ["job-1"]
    assert server.cancelled == ["job-1"]
    assert dialog.status.text() == "Analyze was cancelled."
    assert dialog.analyze_button.isEnabled()


def test_closing_the_dialog_mid_analyze_cancels_its_uploads(make_dialog):
    _, server = _stop_during_upload(make_dialog, lambda d: d.done(0))
    assert server.manifests == []
    assert server.cancelled == server.uploads == ["job-1"]


def test_the_messages_table_runs_a_fix_from_the_keyboard(make_dialog, qgis_iface):
    empty = point_layer("parks")
    empty.dataProvider().truncate()
    dialog, _ = make_dialog()
    run_analyze(dialog)
    assert codes(dialog) == ["A036", "A031"]
    shown = []
    qgis_iface.showLayerProperties = lambda layer: shown.append(layer.id())
    dialog.messages_table.setFocus()
    dialog.messages_table.setCurrentCell(1, 0)
    QTest.keyClick(dialog.messages_table, Qt.Key.Key_Return)
    assert shown == [empty.id()]


def export_folders():
    return set(Path(tempfile.gettempdir()).glob("geolens_publish_*"))


@pytest.mark.parametrize(
    "server",
    [
        lambda: FakeServer(),
        lambda: FakeServer(apply_status=500),
    ],
    ids=["accepted", "refused"],
)
def test_analyze_removes_its_export_folder(make_dialog, server):
    point_layer("trails")
    before = export_folders()
    dialog, _ = make_dialog(server())
    run_analyze(dialog)
    assert export_folders() <= before


def test_cancelling_analyze_removes_its_export_folder(make_dialog):
    before = export_folders()
    _stop_during_upload(make_dialog, lambda d: d.cancel_analyze())
    assert export_folders() <= before


def test_a_failing_cancel_does_not_stop_the_others_or_hide_the_error(make_dialog):
    point_layer("trails")
    point_layer("parks")
    server = FakeServer(apply_status=500)
    server.cancel_error = ValueError("proxy answered with HTML")
    dialog, server = make_dialog(server)
    run_analyze(dialog)
    assert server.cancelled == server.uploads == ["job-1", "job-2"]
    assert "A099" in codes(dialog)


def test_cancelling_analyze_aborts_the_upload_in_flight(make_dialog):
    point_layer("trails")
    dialog, server = make_dialog()
    started, release = threading.Event(), threading.Event()

    def hold():
        started.set()
        # test-wait: the main thread cancels while this upload is in flight.
        release.wait(10)
        if server.aborted:
            raise OSError("Operation canceled")

    server.on_upload = hold
    dialog.analyze()
    deadline = time.monotonic() + 20
    while not started.is_set():
        assert time.monotonic() < deadline
        QTest.qWait(20)
    dialog.cancel_analyze()
    assert server.aborted
    release.set()
    settle(dialog)
    assert dialog.status.text() == "Analyze was cancelled."
    assert "A099" not in codes(dialog)


def test_a_deleted_previous_map_does_not_fail_the_capabilities_load(make_dialog):
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    dialog, _ = make_dialog(FakeServer())
    assert dialog.status.text() == ""
    assert dialog.groups_list.count() == 1
    assert not dialog.sharing_combo.model().item(2).isEnabled()


def test_a_remembered_public_level_is_not_preselected_when_everyone_is_disabled(
    make_dialog,
):
    point_layer("parks")
    identity.remember_sharing(QgsProject.instance(), SERVER, "public", [])
    dialog, _ = make_dialog()
    assert dialog.sharing_combo.currentData() != "public"


def test_closing_the_dialog_mid_export_removes_the_late_export(
    make_dialog, monkeypatch
):
    point_layer("trails")
    before = export_folders()
    started, release = threading.Event(), threading.Event()
    original = publish_module.ExportTask.run

    def slow_run(self):
        started.set()
        # test-wait: the main thread closes the dialog while this export runs.
        release.wait(10)
        self.folder.mkdir(exist_ok=True)
        (self.folder / "late.fgb").write_bytes(b"x")
        return original(self)

    monkeypatch.setattr(publish_module.ExportTask, "run", slow_run)
    dialog, _ = make_dialog()
    dialog.analyze()
    deadline = time.monotonic() + 20
    while not started.is_set():
        assert time.monotonic() < deadline
        QTest.qWait(20)
    dialog.done(0)
    release.set()
    settle(dialog)
    assert export_folders() <= before


def test_closing_the_dialog_during_cleanup_does_not_abort_a_cancel_in_flight(
    make_dialog,
):
    point_layer("trails")
    server = FakeServer(apply_status=500)
    dialog, server = make_dialog(server)
    started, release = threading.Event(), threading.Event()

    def hold():
        started.set()
        # test-wait: the main thread closes the dialog while this cancel is in flight.
        release.wait(10)

    server.on_cancel = hold
    dialog.analyze()
    deadline = time.monotonic() + 20
    while not started.is_set():
        assert time.monotonic() < deadline
        QTest.qWait(20)
    dialog.done(0)
    release.set()
    settle(dialog)
    assert not server.cancel_aborted
    assert server.cancelled == server.uploads == ["job-1"]


def test_a_public_prior_map_is_republished_as_public_with_a_publish_key(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    prior = {"id": MAP_ID, "visibility": "public", "groups": []}
    dialog, server = make_dialog(FakeServer(prior=prior))
    assert not dialog.sharing_combo.model().item(2).isEnabled()
    assert dialog.sharing_combo.currentData() == "public"
    assert not dialog.sharing().changed
    run_analyze(dialog)
    sent = server.manifests[-1]["maps"][0]
    assert "visibility" not in sent and "groups" not in sent


def test_the_content_tab_lists_action_size_and_compare_before_the_key(make_dialog):
    point_layer("parks")
    dialog, _ = make_dialog()
    headers = [
        dialog.content_tree.headerItem().text(i)
        for i in range(dialog.content_tree.columnCount())
    ]
    assert headers == ["Item", "Action", "Size", "Compare", "Key"]
    run_analyze(dialog)
    tree = dialog.content_tree
    row = tree.topLevelItem(tree.topLevelItemCount() - 1)
    dialog.resize(420, 592)
    dialog.tabs.setCurrentWidget(dialog.tabs.widget(2))
    QApplication.processEvents()
    assert tree.horizontalScrollBar().maximum() == 0
    assert row.text(1) in ("upload", "update", "replace", "reference")


def test_the_placeholder_spans_the_item_column_and_the_checkbox_columns_fit(
    make_dialog,
):
    point_layer("parks")
    dialog, _ = make_dialog()
    placeholder = dialog.content_tree.topLevelItem(0)
    assert placeholder.isFirstColumnSpanned()
    header = dialog.layers_table.horizontalHeader()
    for column in (1, 2):
        assert (
            header.sectionResizeMode(column) == type(header).ResizeMode.ResizeToContents
        )


LONG_NAME = (
    "A deliberately long layer name for the municipal wastewater collection network"
)


def test_a_long_layer_name_elides_and_the_other_columns_stay_visible(make_dialog):
    point_layer("parks")
    point_layer(LONG_NAME)
    dialog, _ = make_dialog()
    dialog.resize(640, 592)
    run_analyze(dialog)
    dialog.tabs.setCurrentWidget(dialog.tabs.widget(2))
    QApplication.processEvents()
    tree = dialog.content_tree
    cap = int(0.4 * dialog.width())
    assert tree.columnWidth(0) <= cap
    fixed = sum(tree.columnWidth(column) for column in range(4))
    assert fixed <= tree.viewport().width()
    rows = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
    long_row = next(row for row in rows if row.text(0) == LONG_NAME)
    assert long_row.toolTip(0) == LONG_NAME


def test_the_item_column_grows_back_when_the_dialog_is_widened_again(make_dialog):
    point_layer("parks")
    point_layer(LONG_NAME)
    dialog, _ = make_dialog()
    dialog.resize(640, 592)
    run_analyze(dialog)
    tree = dialog.content_tree
    natural = dialog._item_natural
    cap = int(0.4 * dialog.width())
    assert natural > cap
    assert tree.columnWidth(0) == cap
    dialog.resize(420, 592)
    narrow = int(0.4 * dialog.width())
    assert tree.columnWidth(0) == narrow
    dialog.resize(1400, 592)
    assert dialog.width() > 640
    assert tree.columnWidth(0) == min(natural, int(0.4 * dialog.width()))
    assert tree.columnWidth(0) > narrow
    tree.setColumnWidth(0, 120)
    dialog.resize(1000, 592)
    assert tree.columnWidth(0) == 120


def test_the_item_column_is_not_collapsed_before_analyze(make_dialog):
    point_layer("parks")
    dialog, _ = make_dialog()
    dialog.resize(700, 592)
    dialog.tabs.setCurrentWidget(dialog.tabs.widget(2))
    QApplication.processEvents()
    tree = dialog.content_tree
    header_text = tree.fontMetrics().horizontalAdvance(tree.headerItem().text(0))
    assert tree.columnWidth(0) >= header_text


def test_a_layer_removed_after_the_dialog_opened_is_left_out_of_analyze(make_dialog):
    point_layer("parks")
    trails = point_layer("trails")
    dialog, server = make_dialog()
    assert dialog.layers_table.rowCount() == 2
    QgsProject.instance().removeMapLayer(trails.id())
    assert dialog.layers_table.rowCount() == 1
    run_analyze(dialog)
    assert server.uploads == ["job-1"]
    assert len(server.manifests[-1]["datasets"]) == 1


def test_cancelling_a_dry_run_that_never_started_removes_its_export(
    make_dialog, monkeypatch
):
    point_layer("trails")
    before = export_folders()
    monkeypatch.setattr(publish_module.DryRunTask, "run", lambda self: False)
    dialog, _ = make_dialog()
    run_analyze(dialog)
    assert export_folders() <= before


def test_a_published_layer_is_listed_as_an_update(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    dialog, _ = make_dialog()
    run_analyze(dialog)
    rows = {
        dialog.content_tree.topLevelItem(i)
        .text(0): dialog.content_tree.topLevelItem(i)
        .text(1)
        for i in range(dialog.content_tree.topLevelItemCount())
    }
    assert rows["parks"] == "update"
    assert not hasattr(dialog, "overwrite")


def test_content_lists_the_map_name_analyze_submitted(make_dialog):
    point_layer("parks")
    dialog, server = make_dialog()
    dialog.name_edit.setText("Original")
    started, release = threading.Event(), threading.Event()

    def hold():
        started.set()
        # test-wait: the main thread edits Name while this upload is in flight.
        release.wait(10)

    server.on_upload = hold
    dialog.analyze()
    deadline = time.monotonic() + 20
    while not started.is_set():
        assert time.monotonic() < deadline
        QTest.qWait(20)
    dialog.name_edit.setText("Renamed")
    release.set()
    settle(dialog)
    assert dialog.content_tree.topLevelItem(0).text(0) == "Original"
    assert server.manifests[-1]["maps"][0]["name"] == "Original"


def test_a_layer_summary_becomes_the_datasets_description(make_dialog, qgis_iface):
    parks = point_layer("parks")
    dialog, server = make_dialog(mode="layer", layers=[parks])
    dialog.summary_edit.setPlainText("Park boundaries")
    run_analyze(dialog)
    (dataset,) = server.manifests[-1]["datasets"]
    assert dataset["description"] == "Park boundaries"


def test_a_layer_removed_during_the_upload_still_shows_the_results(make_dialog):
    point_layer("parks")
    trails = point_layer("trails")
    dialog, server = make_dialog()
    started, release = threading.Event(), threading.Event()

    def hold():
        started.set()
        # test-wait: the main thread removes a layer while this upload is in flight.
        release.wait(10)

    server.on_upload = hold
    dialog.analyze()
    deadline = time.monotonic() + 20
    while not started.is_set():
        assert time.monotonic() < deadline
        QTest.qWait(20)
    QgsProject.instance().removeMapLayer(trails.id())
    release.set()
    settle(dialog)
    assert dialog.analyzed
    names = [
        dialog.content_tree.topLevelItem(i).text(0)
        for i in range(dialog.content_tree.topLevelItemCount())
    ]
    assert "trails" in names and "parks" in names


def test_an_editable_reference_without_a_baseline_asks_for_a_reload(qgis_iface):
    from types import SimpleNamespace

    QSettings().remove("geolens")
    save_connection(SavedConnection("work", SERVER, ""))
    set_current_connection("work")
    layer = point_layer("parks copy")
    layer.setCustomProperty("geolens/dataset_id", "roads")
    layer.setCustomProperty("geolens/server", SERVER)
    layer.setCustomProperty("geolens/editable", True)
    dock = SimpleNamespace(
        baselines={},
        session_key_for=lambda _connection: "",
        has_unsynced_edits=lambda _layer: False,
    )
    dialog = PublishDialog(qgis_iface, "map", None, dock=dock, opener=FakeServer())
    try:
        dialog.show()
        settle(dialog)
        run_analyze(dialog)
        (row,) = [m for m in dialog.messages if m.code == "A055"]
        assert "can't confirm" in row.message
        assert "Sync" not in row.fix and row.action == ""
    finally:
        dialog.done(0)
        dialog.deleteLater()
        QgsProject.instance().clear()
        QSettings().remove("geolens")


def test_a_multi_layer_summary_describes_each_dataset(make_dialog):
    parks, trails = point_layer("parks"), point_layer("trails")
    dialog, server = make_dialog(mode="layer", layers=[parks, trails])
    dialog.summary_edit.setPlainText("City open data")
    run_analyze(dialog)
    manifest = server.manifests[-1]
    assert "description" not in manifest["catalog"]
    assert [d["description"] for d in manifest["datasets"]] == ["City open data"] * 2


def test_a_whitespace_summary_sends_no_description(make_dialog):
    parks = point_layer("parks")
    dialog, server = make_dialog(mode="layer", layers=[parks])
    dialog.summary_edit.setPlainText("   \n ")
    run_analyze(dialog)
    manifest = server.manifests[-1]
    assert "description" not in manifest["catalog"]
    assert all(d.get("description") != "" for d in manifest["datasets"])
    assert "A099" not in codes(dialog)


def test_a_whitespace_summary_lets_the_layers_own_description_through(make_dialog):
    parks = point_layer("parks")
    metadata = parks.metadata()
    metadata.setAbstract("Boundaries of city parks")
    parks.setMetadata(metadata)
    dialog, server = make_dialog(mode="layer", layers=[parks])
    dialog.summary_edit.setPlainText("   ")
    run_analyze(dialog)
    (dataset,) = server.manifests[-1]["datasets"]
    assert dataset["description"] == "Boundaries of city parks"
