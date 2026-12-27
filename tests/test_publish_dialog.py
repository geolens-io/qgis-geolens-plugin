"""The Share to GeoLens dialog and its Analyze step against a real QGIS."""

import json
import sys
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
    QgsApplication,
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
    QgsVectorTileLayer,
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


def test_overwrite_explains_which_map_edits_are_kept(qgis_app):
    info = publish_module.compare.Overwrite(
        map_name="Parks", styling="replace_if_unedited"
    )
    dialog = publish_module.OverwriteDialog(info, "GeoLens")
    assert "If layer styling changed in GeoLens" in dialog.summary.text()
    assert "GeoLens applies the project's layer styling" in dialog.summary.text()
    assert "view, basemap or bookmarks" in dialog.summary.text()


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
        # Dataset details by id; any other dataset answers 404.
        self.details = {}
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
        if path.startswith("/api/datasets/") and path.split("/")[3] in self.details:
            body = self.details[path.split("/")[3]]
            return BytesIO(json.dumps(body).encode())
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
        # The real question would wait for an answer; a test gives its own.
        dialog.wider_prompt = lambda copies: publish_module.CANCEL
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


def test_the_general_tab_calls_the_text_a_description(make_dialog):
    dialog, _ = make_dialog()
    form = dialog.general_tab.layout()
    assert form.labelForField(dialog.summary_edit).text() == "&Description:"


def test_an_update_is_not_promised_to_replace_the_data():
    # GeoLens answers `update` for a change of sharing alone too.
    replaced = publish_module.change_text(publish_module.compare.REPLACED)
    assert replaced == "Data replaced or sharing updated"
    info = publish_module.compare.Overwrite(datasets=["Parks"])
    text = publish_module.OverwriteDialog(info, "GeoLens").summary.text()
    assert text.startswith("This publish replaces or updates items on GeoLens:")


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


def test_a_copy_moved_first_cannot_reclaim_a_key_after_an_interrupted_fix(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    copy = parks.clone()
    fresh = {parks.id(): "retry-key"}
    keys, copies = identity.assign_keys(
        [copy, parks], SERVER, fresh, unlinked={parks.id()}
    )
    assert keys[parks.id()] == "retry-key"
    assert keys[copy.id()] not in {"parks-key", "retry-key"}
    assert copies == {copy.id()}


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
    private_index = dialog.sharing_combo.findData("private")
    assert (
        dialog.sharing_combo.itemText(private_index)
        == "Private (owner and administrators)"
    )
    dialog.sharing_combo.setCurrentIndex(private_index)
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


@pytest.mark.parametrize("mode", ["layer", "map"])
@pytest.mark.parametrize("narrowed", [True, False])
def test_unfinished_copy_rechecks_consent_after_upload(make_dialog, mode, narrowed):
    parks = point_layer("parks")
    entry = {"manifest_key": "copy-key", "visibility": "private", "unfinished": True}
    target = {"id": MAP_ID, "visibility": "private", "groups": []}
    server = FakeServer()
    if mode == "map":
        identity.record_map(QgsProject.instance(), SERVER, {**entry, "map_id": MAP_ID})
        server.prior = target
    else:
        identity.record_layer(parks, SERVER, {**entry, "dataset_id": MAP_ID})
        server.details[MAP_ID] = target
    dialog, _ = make_dialog(server, mode=mode, layers=[parks])
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData("internal"))
    target["visibility"] = "internal"
    run_analyze(dialog)
    assert dialog.publish_allowed()

    def narrow():
        target["visibility"] = "private"

    if narrowed:
        server.on_upload = narrow
    dialog.publish()
    settle(dialog)
    applied = [m for m in server.manifests if not m["dry_run"]]
    if narrowed:
        assert target["visibility"] == "private"
        assert not applied
        assert "Who can open the original items changed" in dialog.messages[0].message
    else:
        (sent,) = applied[0]["maps" if mode == "map" else "datasets"]
        assert sent["key"] == "copy-key"
        assert "visibility" not in sent and "groups" not in sent


@pytest.mark.parametrize(
    "mode, change",
    [
        (mode, change)
        for mode in ("layer", "map")
        for change in ("level", "grant", "reopened", "explicit")
    ]
    + [("layer", "groups only"), ("layer", "visibility only")],
)
def test_unfinished_copy_checks_the_refreshed_entry(
    make_dialog, monkeypatch, mode, change
):
    parks = point_layer("parks")
    entry = {"manifest_key": "copy-key", "visibility": "private", "unfinished": True}
    target = {"id": MAP_ID, "visibility": "private", "groups": []}
    server = FakeServer()
    if mode == "map":
        parks.setCustomProperty("geolens/dataset_id", "parks-id")
        parks.setCustomProperty("geolens/server", SERVER)
        identity.record_map(QgsProject.instance(), SERVER, {**entry, "map_id": MAP_ID})
        server.prior = target
    else:
        if change == "groups only":
            entry["sent"] = {"groups": []}
        elif change == "visibility only":
            entry["sent"] = {"visibility": "private"}
        identity.record_layer(parks, SERVER, {**entry, "dataset_id": MAP_ID})
        server.details[MAP_ID] = target
    dialog, _ = make_dialog(server, mode=mode, layers=[parks])
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    assert dialog.sharing().level == "private"
    dialog.summary_edit.setPlainText("New description")
    if change == "reopened":
        target["visibility"] = "internal"
    run_analyze(dialog)
    assert dialog.publish_allowed()

    refresh = publish_module.sharing_refresh
    refreshed = []

    def change_during_publish(*args, **kwargs):
        decide = refresh(*args, **kwargs)

        def update(manifest, **options):
            target["visibility"] = "internal" if change == "explicit" else "private"
            rows = decide(manifest, **options)
            (outgoing,) = manifest["maps" if mode == "map" else "datasets"]
            refreshed.append(
                {k: outgoing[k] for k in ("visibility", "groups") if k in outgoing}
            )
            if change in ("grant", "visibility only"):
                target.update(visibility="restricted", groups=[{"id": GROUP}])
            else:
                target["visibility"] = "internal"
            return rows

        return update

    monkeypatch.setattr(publish_module, "sharing_refresh", change_during_publish)
    dialog.publish()
    settle(dialog)
    if change.endswith(" only"):
        assert refreshed == [entry["sent"]]
    else:
        assert refreshed
    applied = [m for m in server.manifests if not m["dry_run"]]
    if change == "explicit":
        (sent,) = applied[0]["maps" if mode == "map" else "datasets"]
        assert sent["visibility"] == "private" and sent["groups"] == []
    else:
        assert not applied
        assert "Who can open the original items changed" in dialog.messages[0].message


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


@pytest.mark.parametrize("suffix", ["qgs", "qgz"])
def test_publish_entries_survive_reopening_the_project(
    real_qgis, qgis_app, tmp_path, suffix
):
    project = QgsProject()
    staging = SERVER + "/staging"
    assert identity.server_hash(SERVER)[0].isdigit()
    assert identity.server_hash(staging)[0].isalpha()
    identity.record_map(project, SERVER, {"map_id": "first"})
    identity.remember_sharing(project, SERVER, "internal", [GROUP])
    identity.record_map(project, staging, {"map_id": "second"})
    identity.remember_sharing(project, staging, "private", [])

    path = str(tmp_path / f"publish.{suffix}")
    assert project.write(path)
    reopened = QgsProject()
    assert reopened.read(path)
    alias = "https://GIS.example.org:443/"
    assert identity.map_entry(reopened, alias) == {"map_id": "first"}
    assert identity.remembered_sharing(reopened, alias) == {
        "level": "internal",
        "groups": [GROUP],
    }
    assert identity.map_entry(reopened, staging) == {"map_id": "second"}
    assert identity.remembered_sharing(reopened, staging) == {
        "level": "private",
        "groups": [],
    }
    # Older clients can still read both entries under the original letter-leading key.
    for name in ("map", "sharing"):
        _, found = reopened.readEntry("geolens", f"{name}/b5d9bdd67bb42e2c", "")
        assert found


def test_legacy_publish_entries_yield_to_a_cleared_map_and_new_sharing(
    real_qgis, qgis_app, tmp_path
):
    # Some QGIS versions cannot store the old digit-leading keys in a project file.
    class LegacyProject(QgsProject):
        def readEntry(self, scope, name, default):
            if scope == "geolens":
                if name == "map/6c2c0da6a6573df3":
                    return '{"map_id":"old"}', True
                if name == "sharing/6c2c0da6a6573df3":
                    return '{"level":"public","groups":[]}', True
            return super().readEntry(scope, name, default)

    project = LegacyProject()
    assert identity.map_entry(project, SERVER) == {"map_id": "old"}
    assert identity.remembered_sharing(project, SERVER)["level"] == "public"
    identity.record_map(project, SERVER, {})
    identity.remember_sharing(project, SERVER, "private", [])
    path = str(tmp_path / "cleared.qgz")
    assert project.write(path)
    reopened = LegacyProject()
    assert reopened.read(path)
    assert identity.map_entry(reopened, SERVER) == {}
    assert identity.remembered_sharing(reopened, SERVER)["level"] == "private"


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


def during_connection_handoff(dialog, start, action):
    manager = QgsApplication.taskManager()
    before = set(manager.tasks())
    start()
    (check,) = set(manager.tasks()) - before
    check_id = manager.taskId(check)
    states = []

    def leaving(task_id):
        if task_id == check_id:
            states.append((dialog.busy, dialog.analyze_button.isEnabled()))
            action()

    manager.taskAboutToBeDeleted.connect(leaving)
    try:
        settle(dialog)
        QApplication.processEvents()
    finally:
        manager.taskAboutToBeDeleted.disconnect(leaving)

    assert states == [(True, False)]
    assert not dialog.busy


@pytest.mark.parametrize("action", ["remove", "cancel", "close"])
def test_analyze_waits_for_the_connection_task_to_leave_the_queue(make_dialog, action):
    point_layer("parks")
    trails = point_layer("trails")
    dialog, server = make_dialog()

    def interrupt():
        if action == "remove":
            QgsProject.instance().removeMapLayer(trails.id())
        elif action == "cancel":
            dialog.cancel_running()
        else:
            dialog.done(0)

    during_connection_handoff(dialog, dialog.analyze, interrupt)
    if action == "remove":
        assert server.uploads == ["job-1"]
        assert len(server.manifests) == 1
        assert len(server.manifests[0]["datasets"]) == 1
    else:
        assert not server.uploads and not server.manifests
        if action == "close":
            assert not dialog.isVisible()
        else:
            assert dialog.analyze_button.isEnabled()
            run_analyze(dialog)
            assert len(server.manifests) == 1


@pytest.mark.parametrize("action", ["cancel", "replace"])
def test_interrupting_publish_before_export_sends_nothing(make_dialog, action):
    point_layer("parks")
    dialog, server = make_dialog()
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    assert dialog.publish_allowed()
    uploads = list(server.uploads)

    def interrupt():
        if action == "cancel":
            dialog.cancel_running()
        else:
            QgsProject.instance().clear()
            point_layer("new project")

    during_connection_handoff(dialog, dialog.publish, interrupt)
    assert server.uploads == uploads
    assert len(server.manifests) == 1 and server.manifests[0]["dry_run"]
    assert not dialog.jobs.runs
    assert dialog.analyze_button.isEnabled()
    if action == "cancel":
        assert dialog.status.text() == "The publish was cancelled. Nothing was sent."
    else:
        assert not dialog.publish_allowed()


def selected_parks():
    parks = point_layer("parks")
    other = next(parks.getFeatures())
    other["name"] = "garden"
    assert parks.dataProvider().addFeatures([other])[0]
    first, second = sorted(parks.allFeatureIds())
    parks.selectByIds([first])
    return parks, second


@pytest.mark.parametrize("change", ["selection", "filter", "order", "group", "hidden"])
def test_live_choices_after_analyze_block_overwrite(make_dialog, change):
    parks, second = selected_parks()
    point_layer("lakes")
    project = QgsProject.instance()
    root = project.layerTreeRoot()
    identity.record_map(project, SERVER, {"manifest_key": "map-key", "map_id": MAP_ID})
    server = FakeServer(prior={"id": MAP_ID, "visibility": "internal", "groups": []})
    dialog, _ = make_dialog(server)
    dialog.selected_only[parks.id()].setChecked(change == "selection")
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    assert dialog.publish_allowed()
    uploads = list(server.uploads)
    node = root.findLayer(parks.id())
    if change == "selection":
        parks.selectByIds([second])
    elif change == "filter":
        assert parks.setSubsetString("name = 'garden'")
    elif change == "order":
        root.setCustomLayerOrder(list(reversed(root.layerOrder())))
        root.setHasCustomLayerOrder(True)
    elif change == "group":
        root.addGroup("Green space").addLayer(parks)
        root.removeChildNode(node)
    else:
        node.setItemVisibilityChecked(False)

    dialog.publish()
    settle(dialog)
    assert server.uploads == uploads
    assert len(server.manifests) == 1 and server.manifests[0]["dry_run"]
    assert not dialog.jobs.runs
    assert not dialog.publish_allowed()
    assert "Run Analyze again." in dialog.messages[0].message
    run_analyze(dialog)
    assert dialog.publish_allowed()


@pytest.mark.parametrize("change", ["insert", "hide"])
def test_live_basemap_change_blocks_overwrite(make_dialog, change):
    from test_manifest_map import OSM, POSITRON

    project = QgsProject.instance()
    if change == "insert":
        project.addMapLayer(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    point_layer("parks")
    identity.record_map(
        project,
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "basemap": "openstreetmap"},
    )
    offered = [{"id": "openstreetmap"}, {"id": "openfreemap-positron"}]
    server = FakeServer(
        capabilities(basemaps=offered),
        prior={"id": MAP_ID, "visibility": "internal", "groups": []},
    )
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    root = project.layerTreeRoot()
    positron = QgsVectorTileLayer(POSITRON, "Positron")

    def insert():
        project.addMapLayer(positron, False)
        root.insertLayer(len(root.children()), positron)

    if change == "hide":
        insert()
    run_analyze(dialog)
    assert dialog.publish_allowed()
    uploads = list(server.uploads)
    if change == "insert":
        insert()
    else:
        root.findLayer(positron.id()).setItemVisibilityChecked(False)
    dialog.publish()
    settle(dialog)
    assert server.uploads == uploads
    assert len(server.manifests) == 1 and server.manifests[0]["dry_run"]
    assert not dialog.jobs.runs
    assert "Run Analyze again." in dialog.messages[0].message
    run_analyze(dialog)
    assert dialog.publish_allowed()
    assert server.manifests[-1]["maps"][0].get("basemap_style") == (
        "openfreemap-positron" if change == "insert" else None
    )


def test_unchecked_tile_layer_is_not_sent_as_a_basemap(make_dialog):
    from test_manifest_map import OSM

    osm = QgsRasterLayer(OSM, "OpenStreetMap", "wms")
    QgsProject.instance().addMapLayer(osm)
    point_layer("parks")
    server = FakeServer(capabilities(basemaps=[{"id": "openstreetmap"}]))
    dialog, _ = make_dialog(server)
    dialog.in_map[osm.id()].setChecked(False)
    run_analyze(dialog)
    assert "basemap_style" not in server.manifests[-1]["maps"][0]


@pytest.mark.parametrize("phase", ["analyze", "export", "thumbnail"])
def test_live_choices_during_preparation_need_new_analyze(
    make_dialog, monkeypatch, phase
):
    parks, second = selected_parks()
    dialog, server = make_dialog()
    dialog.sharing_combo.setCurrentIndex(0)
    # Only a whole layer can be rendered into the map thumbnail.
    dialog.selected_only[parks.id()].setChecked(phase != "thumbnail")
    if phase != "analyze":
        run_analyze(dialog)
        assert dialog.publish_allowed()
    before = export_folders()
    export_task = publish_module.ExportTask

    def change_after_snapshot(*args):
        task = export_task(*args)
        parks.selectByIds([second])
        return task

    def change_before_send(settings, done):
        root = QgsProject.instance().layerTreeRoot()
        root.findLayer(parks.id()).setItemVisibilityChecked(False)
        done()

    if phase == "thumbnail":
        monkeypatch.setattr(publish_module.thumbnail, "render", change_before_send)
    else:
        monkeypatch.setattr(publish_module, "ExportTask", change_after_snapshot)
    if phase == "analyze":
        run_analyze(dialog)
        assert not dialog.publish_allowed()
    dialog.publish()
    settle(dialog)
    assert server.uploads == server.cancelled
    assert all(m["dry_run"] for m in server.manifests)
    assert not dialog.jobs.runs
    assert not dialog.publish_allowed()
    assert export_folders() <= before


@pytest.mark.parametrize("mode", ["layer", "map"])
def test_live_choices_outside_export_keep_analyze(make_dialog, mode):
    parks, second = selected_parks()
    project = QgsProject.instance()
    identity.record_map(project, SERVER, {"manifest_key": "map-key", "map_id": MAP_ID})
    server = FakeServer(prior={"id": MAP_ID, "visibility": "internal", "groups": []})
    dialog, _ = make_dialog(server, mode=mode, layers=[parks])
    dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    parks.selectByIds([second])
    if mode == "layer":
        project.layerTreeRoot().findLayer(parks.id()).setItemVisibilityChecked(False)
    dialog.sharing_combo.setCurrentIndex(1)
    dialog.publish()
    settle(dialog)
    applied = next(m for m in server.manifests if not m["dry_run"])
    if mode == "map":
        assert applied["maps"][0]["key"] != "map-key"


@pytest.mark.parametrize("publishing", [False, True])
def test_export_setup_error_blocks_publish_until_analyze_succeeds(
    make_dialog, monkeypatch, publishing
):
    point_layer("parks")
    dialog, server = make_dialog()
    dialog.sharing_combo.setCurrentIndex(0)
    if publishing:
        run_analyze(dialog)
        assert dialog.publish_allowed()
    uploads = list(server.uploads)
    manifests = list(server.manifests)
    escaped = []
    create = tempfile.mkdtemp

    def no_space(*args, **kwargs):
        if kwargs.get("prefix") == "geolens_publish_":
            raise OSError("No space for export")
        return create(*args, **kwargs)

    with monkeypatch.context() as patch:
        # An exception escaping a Qt callback can abort the host.
        patch.setattr(sys, "excepthook", lambda kind, error, tb: escaped.append(kind))
        patch.setattr(tempfile, "mkdtemp", no_space)
        if publishing:
            dialog.publish()
        else:
            dialog.analyze()
        settle(dialog)

    assert not escaped
    assert server.uploads == uploads and server.manifests == manifests
    assert not dialog.publish_allowed()
    assert dialog.analyze_button.isEnabled()
    assert any(
        m.code == "A099" and "No space for export" in m.message for m in dialog.messages
    )
    run_analyze(dialog)
    assert dialog.publish_allowed()
    assert len(server.manifests) == len(manifests) + 1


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
    dialog, server = make_dialog()
    server.details["id-parks-key"] = {"visibility": "internal", "groups": []}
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
