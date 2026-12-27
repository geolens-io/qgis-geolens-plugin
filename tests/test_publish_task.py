"""Publish against a real QGIS: the task, the overwrite warning, the Jobs dock."""

import html
import json
import random
import threading
import time
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import urlparse

import pytest

pytest.importorskip("pytest_qgis")

from qgis.core import QgsProject, QgsRasterLayer, QgsVectorTileLayer  # noqa: E402
from qgis.PyQt.QtCore import Qt  # noqa: E402
from qgis.PyQt.QtGui import QColor, QImage, QTextDocumentFragment  # noqa: E402
from qgis.PyQt.QtTest import QTest  # noqa: E402
from qgis.PyQt.QtWidgets import QApplication, QLabel, QPushButton  # noqa: E402
from test_export import add_no_data, save_statistics  # noqa: E402
from test_manifest_map import OSM, POSITRON, geotiff  # noqa: E402
from test_publish_dialog import (  # noqa: E402
    GROUP,
    MAP_ID,
    SERVER,
    FakeServer,
    capabilities,
    make_dialog,  # noqa: F401  # a fixture used by the tests below
    point_layer,
    published,
    run_analyze,
    settle,
)

from geolens_qgis.dialogs import publish_dialog as publish_module  # noqa: E402
from geolens_qgis.dialogs.jobs_dock import JobsDock  # noqa: E402
from geolens_qgis.dialogs.result_card import audience  # noqa: E402
from geolens_qgis.publish import analyze, compare, identity, thumbnail  # noqa: E402
from geolens_qgis.publish import run as publish_run  # noqa: E402
from geolens_qgis.publish.manifest import Sharing, item_sharing  # noqa: E402

VIEWER = f"{SERVER}/maps/{MAP_ID}"
EDITED = (
    "Features in 'parks' were edited in GeoLens since the last publish. "
    "Replacing discards those edits; the previous version stays restorable once."
)


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(publish_run, "POLL_SECONDS", 0.05)


def dataset_id(job_id):
    return f"ds-{job_id}"


class PublishServer(FakeServer):
    """A FakeServer that also publishes: jobs, their status, and the map.

    Each upload job runs for `runs` status requests, then completes, unless
    `stuck` holds it. `dataset_action` decides each entry's apply action.
    """

    def __init__(self, *args, runs=1, dataset_action="create", **kwargs):
        super().__init__(*args, response=self.answer, **kwargs)
        self.runs = runs
        self.dataset_action = dataset_action
        self.polls: dict[str, int] = {}
        self.stuck: set[str] = set()
        self.job_status: dict[str, str] = {}
        self.extra: dict[str, dict] = {}
        self.dry_run_messages: dict[str, list] = {}
        self.map_messages: list = []
        self.map_links = {"viewer": VIEWER, "share": None, "embed": None}
        self.map_visibility = "internal"
        self.map_styling = "applied"
        self.map_messages = []
        self.dataset_override = None
        # What GET /jobs/{id} answers for a job; any other answers 404.
        self.job_details: dict[str, dict] = {}
        self.status_error = False
        # Status polls answered with a body that isn't JSON.
        self.bad_status = 0
        # Map and dataset detail reads fail with 503, or dataset ones only.
        self.detail_error = False
        self.dataset_detail_error = False
        self.map_detail_error = False
        self.detail_status = 503
        # A job-status body to answer with instead of the jobs' statuses.
        self.status_body = None

    def answer(self, manifest):
        datasets = manifest.get("datasets") or []
        if manifest["dry_run"]:
            return {
                "accepted": True,
                "dry_run": True,
                "results": [
                    {
                        "dataset_key": d["key"],
                        "action": self.dataset_action,
                        "message": "",
                        "messages": self.dry_run_messages.get(d["key"], []),
                    }
                    for d in datasets
                ],
                "maps": [
                    {
                        "map_key": m["key"],
                        "action": "update" if m["key"] == "map-key" else "create",
                        "messages": list(self.map_messages),
                    }
                    for m in manifest.get("maps") or ()
                ],
            }
        results = []
        for d in datasets:
            job_id = d["sources"][0]["uri"].split(":", 1)[1]
            result = {
                "dataset_key": d["key"],
                "action": self.dataset_action,
                "job_id": job_id,
                "dataset_id": None,
                "message": "",
                "messages": [],
                "visibility": d.get("visibility", "internal"),
                "groups": [],
                "links": {"page": f"{SERVER}/datasets/{dataset_id(job_id)}"},
                "job_pending": False,
            }
            if self.dataset_override:
                result.update(self.dataset_override(d, job_id))
            results.append(result)
            if result["action"] != "error":
                # What the dataset's detail reads once its job has run.
                held = result["dataset_id"] or dataset_id(job_id)
                before = self.details.get(held, {"visibility": "internal"})
                self.details[held] = {
                    "visibility": d.get("visibility", before["visibility"]),
                    "groups": [],
                }
        maps = []
        for m in manifest.get("maps") or ():
            if datasets and any(r["action"] in ("create", "update") for r in results):
                maps.append(
                    {
                        "map_key": m["key"],
                        "action": "error",
                        "map_id": MAP_ID if m["key"] == "map-key" else None,
                        "messages": [
                            {
                                "code": "A052",
                                "severity": "error",
                                "message": "The dataset isn't ready yet.",
                                "layer": layer["key"],
                            }
                            for layer in m["layers"]
                        ],
                    }
                )
            else:
                if self.prior is not None and "visibility" in m:
                    self.prior = {**self.prior, "visibility": m["visibility"]}
                maps.append(
                    {
                        "map_key": m["key"],
                        "action": "create",
                        "map_id": MAP_ID,
                        "messages": list(self.map_messages),
                        "visibility": m.get("visibility", self.map_visibility),
                        "groups": [],
                        "styling": self.map_styling,
                        "links": dict(self.map_links),
                        "removed_layers": [],
                    }
                )
        return {"accepted": True, "dry_run": False, "results": results, "maps": maps}

    def status_of(self, job_id):
        if job_id in self.job_status:
            return self.job_status[job_id]
        self.polls[job_id] = self.polls.get(job_id, 0) + 1
        if job_id in self.stuck or self.polls[job_id] <= self.runs:
            return "running"
        return "complete"

    def __call__(self, request, timeout=0):
        path = urlparse(request.full_url).path
        if path == "/api/jobs/status/" and self.status_error:
            raise HTTPError(request.full_url, 503, "", {}, BytesIO(b"{}"))
        if path == "/api/jobs/status/" and self.status_body is not None:
            return BytesIO(json.dumps(self.status_body).encode())
        if path == "/api/jobs/status/" and self.bad_status:
            self.bad_status -= 1
            return BytesIO(b"<html>busy</html>")
        if (
            (self.detail_error and path.startswith(("/api/maps/", "/api/datasets/")))
            or (self.dataset_detail_error and path.startswith("/api/datasets/"))
            or (self.map_detail_error and path.startswith("/api/maps/"))
        ):
            raise HTTPError(
                request.full_url, self.detail_status, "", {}, BytesIO(b"{}")
            )
        if path.startswith("/api/jobs/") and path.split("/")[3] in self.job_details:
            if not path.endswith("/cancel"):
                body = self.job_details[path.split("/")[3]]
                return BytesIO(json.dumps(body).encode())
        if path == "/api/jobs/status/":
            ids = json.loads(request.data)["job_ids"]
            jobs = []
            for job_id in ids:
                status = self.status_of(job_id)
                entry = {
                    "id": job_id,
                    "status": status,
                    "dataset_id": dataset_id(job_id) if status == "complete" else None,
                    "progress": 1.0 if status == "complete" else 0.5,
                    "can_retry": False,
                }
                entry.update(self.extra.get(job_id, {}))
                jobs.append(entry)
            return BytesIO(json.dumps({"jobs": jobs}).encode())
        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            self.job_status[path.split("/")[3]] = "cancelled"
        return super().__call__(request, timeout)


def wait_for(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        QTest.qWait(20)


def publish(dialog):
    assert dialog.publish_allowed(), dialog.publish_button.toolTip()
    dialog.publish()
    settle(dialog)


def applies(server):
    return [m for m in server.manifests if not m["dry_run"]]


def test_publish_uploads_applies_waits_and_sends_the_map_again(make_dialog):
    parks = point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyze_uploads = list(server.uploads)
    publish(dialog)
    first, second = applies(server)
    (entry,) = first["datasets"]
    job_id = entry["sources"][0]["uri"].split(":", 1)[1]
    assert job_id not in analyze_uploads
    assert first["maps"][0]["thumbnail"].startswith("data:image/png;base64,")
    # The map is sent again alone, once its dataset's job is complete.
    assert "datasets" not in second
    assert second["maps"][0]["key"] == first["maps"][0]["key"]
    assert [layer["dataset_key"] for layer in second["maps"][0]["layers"]] == [
        entry["key"]
    ]
    assert server.polls[job_id] >= 2
    # Only Analyze's uploads were cancelled; the publish claimed its own.
    assert server.cancelled == analyze_uploads
    layer_entry = identity.layer_entry(parks, SERVER)
    assert layer_entry["manifest_key"] == entry["key"]
    assert layer_entry["dataset_id"] == dataset_id(job_id)
    map_entry = identity.map_entry(QgsProject.instance(), SERVER)
    assert map_entry["map_id"] == MAP_ID
    assert map_entry["link"] == VIEWER
    assert dialog.jobs.tree.topLevelItem(0).text(0) == "Map (work)"
    assert dialog.result_card.card.title == "Map"
    assert dialog.result_card.link_edit.text() == VIEWER
    assert dialog.result_card.audience_label.text() == (
        "Everyone in your organization can open it."
    )
    assert dialog.tabs.currentWidget() is dialog.result_tab
    (run,) = dialog.jobs.runs
    assert run.status == "finished"
    assert [job.status for job in run.jobs.values()] == ["complete"]
    # A publish leaves Analyze to be run again before the next one.
    assert not dialog.publish_allowed()


def test_keys_are_not_written_when_the_apply_is_refused(make_dialog):
    parks = point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    server.apply_status = 422
    publish(dialog)
    assert identity.layer_entry(parks, SERVER) == {}
    assert identity.map_entry(QgsProject.instance(), SERVER) == {}
    assert identity.remembered_sharing(QgsProject.instance(), SERVER) == {}
    assert "A099" in [m.code for m in dialog.messages]
    # The refused publish's upload is cancelled with Analyze's.
    assert server.cancelled == server.uploads
    assert not identity.unconfirmed(QgsProject.instance(), SERVER)
    assert dialog.status.text() == "Nothing was published. See Messages."


def test_an_unchanged_dataset_frees_its_upload(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    server = PublishServer(dataset_action="skip")
    server.dataset_override = lambda d, job_id: {
        "job_id": "earlier-job",
        "dataset_id": "id-parks-key",
    }
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    publish(dialog)
    (first,) = applies(server)
    job_id = first["datasets"][0]["sources"][0]["uri"].split(":", 1)[1]
    assert job_id in server.cancelled
    assert not server.polls
    # Nothing changed, so the map was written by the first apply.
    assert identity.map_entry(QgsProject.instance(), SERVER)["map_id"] == MAP_ID


def completed_skip(key):
    return {
        "dataset_key": key,
        "action": "skip",
        "job_id": f"earlier-{key}",
        "job_pending": False,
        "dataset_id": f"id-{key}",
        "errors": [],
        "messages": [],
    }


@pytest.mark.parametrize("choice", [publish_module.CANCEL, publish_module.CONTINUE])
def test_a_completed_skip_warns_before_upload_and_keeps_the_note(make_dialog, choice):
    parks = point_layer("parks")
    published(parks, "parks-key")
    server = PublishServer(dataset_action="skip")
    server.details["id-parks-key"] = {"visibility": "private", "groups": []}

    def answer(manifest):
        response = server.answer(manifest)
        (result,) = response["results"]
        result.update(completed_skip("parks-key"))
        result["messages"] = [
            {
                "code": "A053",
                "severity": "info",
                "message": "GeoLens keeps its version.",
            }
        ]
        return response

    server.response = answer
    dialog, _ = make_dialog(server, mode="layer", layers=[parks])
    dialog.sharing_combo.setCurrentIndex(0)
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or choice
    run_analyze(dialog)
    assert any(m.code == "A053" and m.severity == "info" for m in dialog.messages)
    analyzed = list(server.uploads)
    if choice == publish_module.CANCEL:
        # Another session finished a different publish under this key.
        server.dataset_action = "update"
        server.response = server.answer
    publish(dialog)
    (info,) = asked
    assert not info.edited
    summary = publish_module.OverwriteDialog(info, SERVER).summary.text()
    assert "Data: parks" in summary and SERVER in summary
    assert "Continue may overwrite edits made since Analyze." in summary
    assert "replaces or updates" not in summary
    if choice == publish_module.CANCEL:
        assert server.uploads == analyzed and not applies(server)
        return
    (sent,) = applies(server)
    assert sent["datasets"][0]["key"] == "parks-key"
    assert dialog.jobs.tree.topLevelItem(0).text(0) == "parks (work)"
    assert dialog.result_card.card.title == "parks"
    assert server.cancelled == server.uploads


@pytest.mark.parametrize("how", ["question", "checkbox"])
@pytest.mark.parametrize("choice", ["keep", "widen", "cancel", "changed"])
def test_publish_as_new_checks_the_private_dataset_found_by_analyze(
    make_dialog, monkeypatch, choice, how
):
    parks = point_layer("parks")
    # The first publish stopped before it could record the completed job's id.
    identity.record_layer(parks, SERVER, {"manifest_key": "parks-key"})
    server = PublishServer()
    server.document["publish_create_only"] = True
    original = server.details["id-parks-key"] = {"visibility": "private", "groups": []}

    def answer(manifest):
        response = server.answer(manifest)
        if manifest["dry_run"]:
            (result,) = response["results"]
            if result["dataset_key"] == "parks-key":
                result.update(completed_skip("parks-key"))
        return response

    server.response = answer
    dialog, _ = make_dialog(server, mode="layer", layers=[parks])
    choose(dialog, "private")
    run_analyze(dialog)
    choose(dialog, "internal")
    if how == "checkbox":
        dialog.as_new_box.click()
        run_analyze(dialog)
        assert server.manifests[-1]["datasets"][0]["visibility"] == "private"
        dialog.overwrite_prompt = lambda info: pytest.fail("The copy is new")
    else:
        dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
    analyzed = list(server.uploads)
    dialog.wider_prompt = None
    asked = []

    def ask(prompt):
        row = prompt.items.topLevelItem(0)
        asked.append((row.text(1), row.text(2), prompt.keep_button.isDefault()))
        if choice == "cancel":
            prompt.cancel_button.click()
        elif choice == "keep":
            prompt.keep_button.click()
        else:
            prompt.widen_button.click()
        return prompt.choice

    monkeypatch.setattr(publish_module.WiderCopiesDialog, "ask", ask)
    if choice == "changed":
        server.on_upload = lambda: original.update(
            visibility="restricted", groups=[{"id": GROUP}]
        )
    publish(dialog)
    assert asked == [("owner and administrators", "your organization", True)]
    if choice == "cancel":
        assert server.uploads == analyzed and not applies(server)
        assert dialog.as_new_box.isChecked() == (how == "checkbox")
        assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"
    elif choice == "changed":
        assert not applies(server)
        assert "Who can open the original items changed" in dialog.messages[0].message
    else:
        (sent,) = applies(server)
        (entry,) = sent["datasets"]
        assert entry["key"] != "parks-key" and entry["create_only"] is True
        assert entry["visibility"] == ("private" if choice == "keep" else "internal")


@pytest.mark.parametrize("answer", [publish_module.KEEP, publish_module.WIDEN])
def test_publish_as_new_before_analyze_asks_about_keys_without_ids(
    request, tmp_path, answer
):
    from test_publish_choices import CatalogServer, geojson_layer

    open_dialog = request.getfixturevalue("make_dialog")
    project = QgsProject.instance()
    parks = project.addMapLayer(geojson_layer(tmp_path, "parks"))
    identity.record_layer(parks, SERVER, {"manifest_key": "parks-key"})
    identity.record_map(project, SERVER, {"manifest_key": "map-key"})
    server = CatalogServer({"parks-key": "id-parks-key"})
    server.details["id-parks-key"] = {"visibility": "private", "groups": []}
    first, _ = open_dialog(server)
    first.name_edit.setText("Town")
    choose(first, "private")
    run_analyze(first)
    assert server.manifests[-1]["datasets"][0]["key"] == "parks-key"
    first.done(0)
    path = str(tmp_path / "town.qgz")
    assert project.write(path)
    project.clear()
    assert project.read(path)

    # A layer never published before has no original to protect.
    point_layer("lakes")
    dialog, _ = open_dialog(server)
    dialog.name_edit.setText("Town")
    dialog.as_new_box.click()
    choose(dialog, "internal")
    run_analyze(dialog)
    draft = server.manifests[-1]
    assert draft["maps"][0]["visibility"] == "private"
    assert {d["title"]: d["visibility"] for d in draft["datasets"]} == {
        "parks": "private",
        "lakes": "internal",
    }
    asked = []
    dialog.wider_prompt = lambda copies: asked.extend(copies) or answer
    dialog.overwrite_prompt = lambda info: pytest.fail("The copies are new")
    publish(dialog)
    assert asked == [
        ("parks", "unknown", "your organization"),
        ("Map: Town", "unknown", "your organization"),
    ]
    expected = "private" if answer == publish_module.KEEP else "internal"
    sent = applies(server)
    datasets = {d["title"]: d for d in sent[0]["datasets"]}
    assert datasets["parks"]["key"] != "parks-key"
    assert datasets["parks"]["visibility"] == expected
    assert datasets["lakes"]["visibility"] == "internal"
    for manifest in sent:
        (copied,) = manifest["maps"]
        assert copied["key"] != "map-key" and copied["visibility"] == expected


def test_publish_as_new_keeps_a_recovered_private_map_private(make_dialog):
    from test_publish_choices import lost_map_copy

    server, maps, key = lost_map_copy(make_dialog, "internal")
    dialog, _ = make_dialog(server)
    choose(dialog, "internal")
    run_analyze(dialog)
    dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
    asked = []
    dialog.wider_prompt = lambda copies: asked.extend(copies) or publish_module.KEEP
    publish(dialog)
    assert asked == [
        (f"Map: {maps[key]}", "owner and administrators", "your organization")
    ]
    _, sent = applies(server)
    (entry,) = sent["maps"]
    assert entry["key"] not in {key, "map-key"} and entry["visibility"] == "private"


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize("stop", ["read", "before apply"])
def test_publish_as_new_rechecks_the_recovered_source_on_retry(
    request, tmp_path, mode, stop
):
    from test_publish_choices import CatalogServer, geojson_layer, lost_map_copy

    open_dialog = request.getfixturevalue("make_dialog")
    project = QgsProject.instance()
    if mode == "map":
        server, maps, key = lost_map_copy(open_dialog, "internal")
        item = ""
        source = maps[key]
        detail = server.map_details[source]
    else:
        parks = project.addMapLayer(geojson_layer(tmp_path, "parks"))
        published(parks, "parks-key")
        item = parks.id()
        key, source = "copy-key", "id-copy-key"
        identity.remember_new_items(project, SERVER, {item: key})
        server = CatalogServer({"parks-key": "id-parks-key", key: source})
        detail = server.details[source] = {"visibility": "private", "groups": []}

    def analyze_copy():
        layers = [project.mapLayer(item)] if item else None
        dialog, _ = open_dialog(server, mode=mode, layers=layers)
        choose(dialog, "internal")
        run_analyze(dialog)
        return dialog

    dialog = analyze_copy()
    before = len(applies(server))
    dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
    asked = []

    def interrupt(copies):
        asked.extend(copies)
        detail["visibility"] = None
        return publish_module.KEEP

    dialog.wider_prompt = interrupt
    if stop == "read":
        detail["visibility"] = None
    publish(dialog)
    assert len(applies(server)) == before
    assert len(asked) == (stop == "before apply")
    detail["visibility"] = "private"
    if stop == "before apply":
        dialog.done(0)
        path = str(tmp_path / "retry.qgz")
        assert project.write(path)
        project.clear()
        assert project.read(path)
        dialog = analyze_copy()
    else:
        run_analyze(dialog)

    # The saved project identifies the source. Only its live grants count.
    detail.update(visibility="restricted", groups=[{"id": GROUP}])
    asked.clear()
    dialog.overwrite_prompt = lambda info: publish_module.AS_NEW
    dialog.wider_prompt = lambda copies: asked.extend(copies) or publish_module.KEEP
    publish(dialog)
    label = source if item else f"Map: {source}"
    assert asked == [(label, "Parks staff", "your organization")]
    (sent,) = applies(server)[before:]
    (entry,) = sent["datasets" if item else "maps"]
    assert entry["key"] not in {key, "map-key", "parks-key"}
    assert entry["visibility"] == "private" and entry["groups"] == [GROUP]


@pytest.mark.parametrize("source", ["private", "missing"])
def test_recovered_source_stays_until_the_copy_has_a_dataset_id(
    request, tmp_path, monkeypatch, source
):
    from test_publish_choices import CatalogServer, geojson_layer

    open_dialog = request.getfixturevalue("make_dialog")
    project = QgsProject.instance()
    parks = project.addMapLayer(geojson_layer(tmp_path, "parks"))
    item = parks.id()
    identity.record_layer(parks, SERVER, {"manifest_key": "parks-key"})
    server = CatalogServer({"parks-key": "id-parks-key"})
    server.document["publish_create_only"] = True
    server.details["id-parks-key"] = {"visibility": "private", "groups": []}
    path = str(tmp_path / "parks.qgz")

    def send(choice, answer=publish_module.KEEP):
        layer = project.mapLayer(item)
        dialog, _ = open_dialog(server, mode="layer", layers=[layer])
        choose(dialog, "internal")
        run_analyze(dialog)
        dialog.overwrite_prompt = lambda info: choice
        asked = []
        dialog.wider_prompt = lambda copies: asked.extend(copies) or answer
        publish(dialog)
        dialog.done(0)
        return asked, identity.layer_entry(layer, SERVER)

    expected = [("id-parks-key", "owner and administrators", "your organization")]
    with monkeypatch.context() as waiting:
        waiting.setattr(publish_run, "DEADLINE_SECONDS", 0)
        for choice in (publish_module.AS_NEW, publish_module.CONTINUE):
            asked, stored = send(choice)
            assert asked == expected
            assert not stored.get("dataset_id")
            assert stored["manifest_key"] != "parks-key"
            # The accepted job failed after QGIS stopped waiting. The next
            # Analyze can create under the same key, still without a target id.
            server.job_status[server.uploads[-1]] = "failed"
            if source == "missing" and choice == publish_module.AS_NEW:
                del server.live["parks-key"]
                del server.details["id-parks-key"]
                expected = [("id-parks-key", "unknown", "your organization")]
            assert project.write(path)
            project.clear()
            assert project.read(path)

    answer = publish_module.WIDEN if source == "missing" else publish_module.KEEP
    asked, linked = send(publish_module.CONTINUE, answer)
    assert asked == expected
    key = linked["manifest_key"]
    sent = [m["datasets"][0] for m in applies(server)]
    assert [d["key"] for d in sent] == [key] * 3
    final = "internal" if source == "missing" else "private"
    assert [d["visibility"] for d in sent] == ["private", "private", final]

    # A later copy takes its sharing from the now-linked dataset.
    server.live[key] = linked["dataset_id"]
    server.details[linked["dataset_id"]]["visibility"] = "internal"
    asked, fresh = send(publish_module.AS_NEW)
    assert not asked and fresh["manifest_key"] != key
    assert applies(server)[-1]["datasets"][0]["visibility"] == "internal"


@pytest.mark.parametrize(
    "update, duplicate", [(False, False), (True, False), (True, True)]
)
def test_publish_as_new_resumes_only_sent_keys_after_reopen(
    request, tmp_path, update, duplicate
):
    from test_publish_choices import CatalogServer, geojson_layer

    open_dialog = request.getfixturevalue("make_dialog")
    project = QgsProject.instance()
    parks = project.addMapLayer(geojson_layer(tmp_path, "parks"))
    published(parks, "parks-key")
    parks_id = parks.id()
    pending = {parks_id: "pending-parks"}
    lakes = point_layer("lakes")
    published(lakes, "lakes-key")
    other = project.addMapLayer(geojson_layer(tmp_path, "other"))
    published(other, "parks-key" if duplicate else "other-key")
    other_id = other.id()
    if update:
        identity.record_map(
            project, SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
        )
        pending.update(
            {"": "pending-map", lakes.id(): "pending-lakes", other_id: "pending-other"}
        )
    identity.remember_new_items(project, SERVER, pending)
    server = CatalogServer(
        {
            "parks-key": "id-parks-key",
            "pending-parks": "id-pending",
            "pending-other": "id-pending-other",
            "lakes-key": "id-lakes-key",
            "other-key": "id-other-key",
        }
    )
    dialog, _ = open_dialog(server)
    dialog.in_map[parks_id].setChecked(False)
    dialog.in_map[other_id].setChecked(False)
    if update:
        assert dialog.as_new_box.isChecked()
        dialog.as_new_box.click()
    choose(dialog, "private")
    run_analyze(dialog)
    choice = publish_module.CONTINUE if update else publish_module.AS_NEW
    dialog.overwrite_prompt = lambda info: choice
    publish(dialog)
    (sent,) = applies(server)[0]["datasets"]
    assert (sent["key"] == "lakes-key") == update
    dialog.done(0)
    path = str(tmp_path / "layers.qgz")
    assert project.write(path)
    project.clear()
    assert project.read(path)
    pending = identity.new_items(project, SERVER)
    assert pending[parks_id] == "pending-parks"
    if update:
        assert pending[other_id] == "pending-other"
    else:
        assert other_id not in pending
    for item in (parks_id, other_id) if update else (parks_id,):
        again, _ = open_dialog(server, mode="layer", layers=[project.mapLayer(item)])
        choose(again, "private")
        run_analyze(again)
        (retry,) = server.manifests[-1]["datasets"]
        assert retry["key"] == pending[item]
        again.done(0)


def test_skipped_datasets_need_confirmation_even_after_a_complete_dry_run():
    parks, lakes = completed_skip("parks"), completed_skip("lakes")
    manifest = {"datasets": [{"key": "parks"}, {"key": "lakes"}]}

    def warning(results, **response):
        return compare.overwrite(
            manifest=manifest,
            response={
                "accepted": True,
                "dry_run": True,
                "results": results,
                "maps": [],
                **response,
            },
            names={},
            map_entry={},
            published_keys=["parks", "lakes"],
            styling="",
        )

    assert warning([parks, lakes])
    assert warning([parks])
    assert warning([parks, parks])
    assert warning([parks, lakes, None])
    assert warning([parks, lakes], accepted=False)
    assert warning([parks, lakes], dry_run=False)
    assert warning([parks, lakes], maps=None)
    assert warning([parks, lakes], maps=[{"map_key": "m", "action": "update"}])
    assert warning([parks, dict(lakes, action="update")]).datasets == ["lakes"]
    for change in (
        {"job_pending": True},
        {"job_pending": None},
        {"job_id": None},
        {"dataset_id": None},
        {"messages": None},
        {"messages": [{}]},
        {"messages": [{"code": "A053", "severity": "warning", "message": EDITED}]},
        {"messages": [{"code": "A051", "severity": "warning"}]},
        {"errors": ["Failed"]},
    ):
        assert warning([parks, {**lakes, **change}])
    manifest["maps"] = [{"key": "m", "name": "Town", "layers": [{"key": "parks"}]}]
    assert warning([parks, lakes]).created_map == "Town"


def run_alone(server, manifest, names=None, uploads=None):
    """A PublishRun on `server`'s transport, run on this thread."""
    from geolens_qgis.client import GeoLensClient

    client = GeoLensClient(SERVER, "", server)
    run = publish_run.PublishRun(
        client, manifest, uploads or [], names or {}, poll_seconds=0
    )
    return run.execute(lambda: False, lambda _value: None, lambda _jobs: None)


def test_cancel_during_a_failure_detail_read_stops_the_next_request():
    from geolens_qgis.client import GeoLensClient

    reads = []
    server = PublishServer()
    server.job_status.update({"parks": "failed", "lakes": "failed"})
    manifest = {
        "dry_run": False,
        "datasets": [
            {"key": key, "sources": [{"uri": f"upload:{key}"}]}
            for key in server.job_status
        ],
    }

    def transport(request, timeout=0):
        path = urlparse(request.full_url).path
        if path in ("/api/jobs/parks", "/api/jobs/lakes"):
            reads.append(path)
            return BytesIO(b'{"error_message":"Missing geometry."}')
        return server(request, timeout)

    client = GeoLensClient(SERVER, "", transport)
    run = publish_run.PublishRun(client, manifest, [], {})
    outcome = run.execute(lambda: bool(reads), lambda _: None, lambda _: None)
    assert reads == ["/api/jobs/parks"]
    assert outcome.cancelled
    parks, lakes = outcome.datasets
    assert parks.state == publish_run.FAILED and "Missing geometry." in parks.reason
    assert lakes.state == publish_run.PENDING


@pytest.mark.parametrize(
    "pending, status, state",
    [
        ({}, "failed", publish_run.FAILED),
        ({}, "not_found", publish_run.PENDING),
        ({}, "unreachable", publish_run.PENDING),
        ({"job_pending": False}, "unreachable", publish_run.UNCHANGED),
    ],
)
def test_skip_of_an_existing_dataset_needs_a_known_job_result(pending, status, state):
    server = PublishServer()
    server.status_error = status == "unreachable"
    result = completed_skip("parks")
    result.pop("job_pending")
    result.update(pending)
    server.job_status[result["job_id"]] = status
    server.job_details[result["job_id"]] = {"error_message": "Missing geometry."}
    server.response = {"accepted": True, "dry_run": False, "results": [result]}
    outcome = run_alone(server, {"datasets": [{"key": "parks"}]})
    assert outcome.datasets[0].state == state
    assert outcome.finished == (state == publish_run.UNCHANGED)


@pytest.mark.parametrize(
    "late, known, move_on, mode",
    [
        (False, False, None, "map"),
        (False, True, None, "map"),
        (True, False, None, "map"),
        (True, True, None, "map"),
        (True, True, "analyze", "map"),
        (True, True, "project", "map"),
        (True, True, "close", "map"),
        (False, True, None, "layer"),
        (True, True, None, "layer"),
    ],
)
def test_a_missing_skip_job_needs_verification(
    make_dialog, monkeypatch, late, known, move_on, mode
):
    parks = point_layer("parks")
    server = PublishServer()
    server.job_status["earlier"] = "not_found"

    def answer(manifest):
        response = server.answer(manifest)
        if not manifest["dry_run"]:
            (result,) = response["results"]
            result.update(action="skip", job_id="earlier")
            result.pop("job_pending")
            if known:
                result["dataset_id"] = "existing"
        return response

    server.response = answer
    dialog, _ = make_dialog(
        server, mode=mode, layers=[parks] if mode == "layer" else None
    )
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    if late:
        monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    dock = dialog.jobs
    (run,) = dock.runs
    (job,) = run.jobs.values()
    if late:
        assert dock.tree.topLevelItem(0).text(1) == "still being written"
        if move_on:
            dock.timer.stop()
        if move_on == "analyze":
            run_analyze(dialog)
        elif move_on == "project":
            QgsProject.instance().clear()
        elif move_on == "close":
            dialog.close()
        before = dialog.status.text(), list(dialog.messages), dialog.analyzed
        dock.poll()
        wait_for(lambda: job.ended)
        if move_on:
            assert job.status == "not_found"
            assert (dialog.status.text(), dialog.messages, dialog.analyzed) == before
            return
    assert job.status == "not_found"
    assert "Check GeoLens before publishing again" in dialog.status.text()
    assert all("still writing" not in row.message for row in dialog.messages)
    if known:
        assert any(
            "Check GeoLens before publishing again" in row.message
            for row in dialog.messages
        )
    assert dialog.tabs.currentWidget() is dialog.result_card
    assert not dialog.publish_allowed()
    top = dock.tree.topLevelItem(0)
    assert top.text(1) == top.child(0).text(1) == "unknown"
    assert not dock.timer.isActive()
    dock.select(run, job.job_id)
    assert not dock.cancel_button.isEnabled()
    reopened = dock.show_result()
    for card in (dialog.result_card, reopened):
        labels = card.findChildren(QLabel)
        assert any(
            label.accessibleName().startswith("parks: unknown") for label in labels
        )
        text = " ".join(label.text() for label in labels)
        assert "Check GeoLens before publishing again" in text
        assert "still writing" not in text and "still being written" not in text
    reopened.close()
    for text in (dock.messages_text(run), dock.messages_text(run, job)):
        assert "doesn't list this layer's job" in text
        assert "Check GeoLens before publishing again" in text
        assert (
            "run Analyze and publish again" not in text and "still writing" not in text
        )
    assert not run.outcome.finished
    assert not run.outcome.map_written and len(applies(server)) == 1
    key = applies(server)[0]["datasets"][0]["key"]
    pending = identity.unconfirmed(QgsProject.instance(), SERVER)
    if known:
        assert identity.layer_entry(parks, SERVER)["dataset_id"] == "existing"
        assert f"dataset:{key}" not in pending
    else:
        assert f"dataset:{key}" in pending
        run_analyze(dialog)
        assert not dialog.publish_allowed()
        assert any(
            "Wait and run Analyze again" in row.message for row in dialog.messages
        )


def test_a_visible_skip_job_can_confirm_the_dataset_after_recovery():
    server = PublishServer()
    result = completed_skip("parks")
    result.pop("job_pending")
    server.response = {"accepted": True, "dry_run": False, "results": [result]}
    manifest = {"datasets": [{"key": "parks"}]}
    server.job_status[result["job_id"]] = "not_found"
    assert not run_alone(server, manifest).finished
    server.job_status[result["job_id"]] = "complete"
    outcome = run_alone(server, manifest)
    assert outcome.finished and not outcome.unconfirmed
    assert outcome.datasets[0].state == publish_run.PUBLISHED


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"accepted": True, "results": []},
        {"results": [completed_skip("parks"), completed_skip("parks")]},
        {"results": [{"dataset_key": "parks", "action": "create", "job_id": " "}]},
        {"results": [{"dataset_key": "parks", "action": "create"}]},
        {"results": [{"dataset_key": "parks", "action": "create", "job_id": "other"}]},
        {"results": [{"dataset_key": "parks", "action": "update", "dataset_id": "d"}]},
        {"results": [{"dataset_key": "parks", "action": "skip", "dataset_id": "d"}]},
    ],
)
def test_incomplete_apply_keeps_the_upload_and_key(tmp_path, reply):
    server = PublishServer()
    server.response = reply
    path = tmp_path / "parks.fgb"
    path.write_bytes(b"parks")
    entry = {"key": "parks", "sources": [{}]}
    outcome = run_alone(server, {"datasets": [entry]}, uploads=[(entry, path)])
    assert server.uploads and not server.cancelled
    assert outcome.unconfirmed == {"dataset:parks"}
    assert not outcome.finished and not outcome.took_something
    assert "Check GeoLens before publishing again" in str(outcome.error)


def apply_uploads(server, tmp_path, keys):
    entries = [{"key": key, "sources": [{}]} for key in keys]
    path = tmp_path / "points.fgb"
    path.write_bytes(b"data")
    uploads = [(entry, path) for entry in entries]
    manifest = {"dry_run": False, "datasets": entries}
    return run_alone(server, manifest, uploads=uploads)


def test_conflicting_apply_keeps_both_uploads_and_reservations(
    real_qgis, qgis_app, tmp_path
):
    server = PublishServer(runs=0)
    server.dataset_override = lambda *_: {"job_id": server.uploads[-1]}
    project = QgsProject()
    record = publish_run.Record(project, SERVER)
    targets = {"dataset:parks", "dataset:lakes"}
    record.begin_creates(targets)
    outcome = apply_uploads(server, tmp_path, ["parks", "lakes"])
    record.write(outcome)
    assert not outcome.finished and not outcome.datasets
    assert not server.polls and not server.cancelled
    assert identity.unconfirmed(project, SERVER) == targets


@pytest.mark.parametrize(
    "first, second",
    [
        ({"action": "create", "job_id": "job-2"}, completed_skip("lakes")),
        (
            {"action": "update", "job_id": "job-2"},
            {"action": "update", "job_id": "job-1"},
        ),
        ({"action": "skip", "job_id": "prior"}, {"action": "skip", "job_id": "prior"}),
    ],
)
def test_mixed_apply_follows_only_independent_jobs(tmp_path, first, second):
    server = PublishServer(runs=0)
    results = {
        "parks": first,
        "lakes": second,
        "roads": {"action": "create", "job_id": "job-3"},
        "trees": {"action": "skip", "job_id": "pending", "job_pending": True},
        "paths": {"action": "update", "job_id": "sharing", "dataset_id": "ds-sharing"},
    }
    server.response = {
        "results": [{"dataset_key": key, **row} for key, row in results.items()]
    }
    outcome = apply_uploads(server, tmp_path, results)
    assert not outcome.finished
    assert outcome.unconfirmed == {"dataset:parks", "dataset:lakes"}
    assert server.cancelled == ["job-4", "job-5"]
    assert server.polls == {"job-3": 1, "pending": 1, "sharing": 1}
    assert [d.dataset_id for d in outcome.datasets] == [
        "ds-job-3",
        "ds-pending",
        "ds-sharing",
    ]


def test_partial_apply_keeps_a_confirmed_map_and_follows_the_confirmed_job():
    server = PublishServer(runs=1)
    server.response = {
        "accepted": True,
        "dry_run": False,
        "results": [{"dataset_key": "roads", "action": "create", "job_id": "job-r"}],
        "maps": [{"map_key": "parks", "action": "create", "map_id": MAP_ID}],
    }
    manifest = {
        "datasets": [{"key": "parks"}, {"key": "roads"}],
        "maps": [{"key": "parks"}],
    }
    outcome = run_alone(server, manifest)
    assert outcome.map_written and outcome.took_something
    assert outcome.datasets[0].dataset_id == dataset_id("job-r")
    assert outcome.unconfirmed == {"dataset:parks"}
    assert not outcome.finished and outcome.error is not None


@pytest.mark.parametrize("missing", ["dataset", "map", "resend"])
def test_partial_apply_keeps_only_confirmed_items(make_dialog, missing):
    parks = point_layer("parks")
    server = PublishServer(runs=0)
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyzed = list(server.uploads)

    def answer(manifest):
        response = server.answer(manifest)
        if not manifest["dry_run"]:
            if missing == "dataset":
                response["results"] = []
            elif missing == "map" or not manifest.get("datasets"):
                response["maps"] = [
                    {"map_key": "other", "action": "create", "map_id": "wrong"}
                ]
        return response

    server.response = answer
    publish(dialog)
    (run,) = dialog.jobs.runs
    assert run.status == "failed" and not run.outcome.finished
    assert not run.card.visibility
    assert "Check GeoLens before publishing again" in dialog.status.text()
    assert len(applies(server)) == (2 if missing == "resend" else 1)
    assert server.cancelled == analyzed
    project = QgsProject.instance()
    first = applies(server)[0]
    if missing == "dataset":
        assert not identity.layer_entry(parks, SERVER)
        pending = "dataset:" + first["datasets"][0]["key"]
    else:
        assert identity.layer_entry(parks, SERVER)["dataset_id"] == dataset_id(
            server.uploads[-1]
        )
        pending = "map:" + first["maps"][0]["key"]
    assert not identity.map_entry(project, SERVER)
    assert identity.unconfirmed(project, SERVER) == {pending}
    run_analyze(dialog)
    assert not dialog.publish_allowed()
    assert any("Wait and run Analyze again" in row.message for row in dialog.messages)


@pytest.mark.parametrize("pending", [{}, {"job_pending": True}])
def test_a_pending_job_from_an_earlier_apply_is_waited_on(pending):
    server = PublishServer(runs=2)

    def answer(manifest):
        if "datasets" not in manifest:
            return PublishServer.answer(server, manifest)
        return {
            "accepted": True,
            "dry_run": False,
            "results": [
                {
                    "dataset_key": "parks",
                    "action": "skip",
                    "job_id": "earlier",
                    **pending,
                    "message": "",
                }
            ],
            "maps": [
                {
                    "map_key": "m",
                    "action": "error",
                    "messages": [
                        {"code": "A052", "severity": "error", "message": "wait"}
                    ],
                }
            ],
        }

    server.response = answer
    manifest = {
        "manifest_version": "2",
        "dry_run": False,
        "datasets": [{"key": "parks", "sources": [{"uri": "upload:x"}]}],
        "maps": [{"key": "m", "layers": [{"key": "parks", "dataset_key": "parks"}]}],
    }
    outcome = run_alone(server, manifest)
    assert server.polls["earlier"] == 3
    assert [d.state for d in outcome.datasets] == [publish_run.PUBLISHED]
    assert outcome.map_written


def skip_at_apply(server, pending):
    def answer(manifest):
        response = server.answer(manifest)
        if not manifest["dry_run"] or server.dataset_action == "skip":
            result = response["results"][0]
            result.update(action="skip", job_id="earlier", links={})
            result.pop("job_pending", None)
            result.update(pending)
            response["results"] = [result]
        return response

    server.response = answer


@pytest.mark.parametrize("pending", [{}, {"job_pending": True}])
@pytest.mark.parametrize(
    "choice", [publish_module.CANCEL, publish_module.CONTINUE, publish_module.AS_NEW]
)
def test_a_skip_without_a_dataset_id_asks_before_retrying(request, pending, choice):
    open_dialog = request.getfixturevalue("make_dialog")
    parks = point_layer("parks")
    server = PublishServer(dataset_action="skip")
    server.document["publish_create_only"] = True
    skip_at_apply(server, pending)
    dialog, _ = open_dialog(server, mode="layer", layers=[parks])
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyzed = list(server.uploads)
    key = server.manifests[-1]["datasets"][0]["key"]
    if choice != publish_module.CONTINUE:
        server.dataset_action = (
            "create" if choice == publish_module.AS_NEW else "update"
        )
        server.response = server.answer
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or choice
    publish(dialog)
    (info,) = asked
    summary = publish_module.OverwriteDialog(info, SERVER).summary.text()
    assert "Data: parks" in summary and "may overwrite edits" in summary
    if choice == publish_module.CANCEL:
        assert server.uploads == analyzed and not applies(server)
        return
    (sent,) = applies(server)
    (entry,) = sent["datasets"]
    if choice == publish_module.AS_NEW:
        assert entry["key"] != key and entry["create_only"] is True
    else:
        assert entry["key"] == key and "create_only" not in entry
        assert server.polls["earlier"] >= 2
        assert identity.layer_entry(parks, SERVER)["dataset_id"] == dataset_id(
            "earlier"
        )


def analyze_deleted_layer(open_dialog, tmp_path, pending):
    from test_publish_choices import geojson_layer

    project = QgsProject.instance()
    parks = project.addMapLayer(geojson_layer(tmp_path, "parks"))
    published(parks, "parks-key")
    server = PublishServer()
    server.document["server"]["version"] = "1.35.0"
    skip_at_apply(server, pending)
    dialog, _ = open_dialog(server, mode="layer", layers=[parks])
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    return dialog, server, parks.id()


@pytest.mark.parametrize("pending", [{}, {"job_pending": True}])
@pytest.mark.parametrize(
    "late, repeat", [(False, None), (True, None), (True, "task"), (True, "dock")]
)
@pytest.mark.parametrize("status", ["failed", "cancelled", "complete", "not_found"])
def test_skip_retry_after_project_reopen(
    request, monkeypatch, tmp_path, pending, late, repeat, status
):
    open_dialog = request.getfixturevalue("make_dialog")
    project = QgsProject.instance()
    dialog, server, layer_id = analyze_deleted_layer(open_dialog, tmp_path, pending)
    server.job_status["earlier"] = status
    if late:
        monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    dock = dialog.jobs
    (run,) = dock.runs
    key = "dataset:parks-key"
    if late:
        dock.timer.stop()
        assert identity.unconfirmed(project, SERVER) == {key}
        if repeat:
            server.dataset_action = "skip"
            run_analyze(dialog)
            if repeat == "task":
                monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 5)
            publish(dialog)
            assert len(dock.runs) == 2
            assert dock.runs[0].jobs["earlier"].ended == (repeat == "task")
            server.dataset_action = "create"
        if status == "cancelled":
            dock.select(run, "earlier")
            dock.cancel_selected()
            wait_for(lambda: run.jobs["earlier"].ended)
        dock.poll()
        wait_for(lambda: all(r.jobs["earlier"].ended for r in dock.runs))
    unknown = status == "not_found"
    for followed in dock.runs:
        assert followed.outcome.unconfirmed == ({key} if unknown else set())
    assert ("Check GeoLens before publishing again" in dialog.status.text()) == unknown
    check_retry_after_reopen(open_dialog, dialog, server, tmp_path, layer_id, unknown)


def check_retry_after_reopen(open_dialog, dialog, server, tmp_path, layer_id, unknown):
    project = QgsProject.instance()
    key = "dataset:parks-key"
    dialog.done(0)
    path = str(tmp_path / "parks.qgz")
    assert project.write(path)
    project.clear()
    assert project.read(path)
    assert identity.unconfirmed(project, SERVER) == ({key} if unknown else set())
    again, _ = open_dialog(server, mode="layer", layers=[project.mapLayer(layer_id)])
    again.sharing_combo.setCurrentIndex(1)
    run_analyze(again)
    assert server.manifests[-1]["datasets"][0]["key"] == "parks-key"
    assert again.publish_allowed() == (not unknown)


@pytest.mark.parametrize("old", ["failed", "cancelled"])
@pytest.mark.parametrize(
    "when, new",
    [
        ("before", "failed"),
        ("before", "unknown"),
        ("upload", "failed"),
        ("upload", "cancelled"),
        ("upload", "complete"),
        ("upload", "unknown"),
        ("after", "failed"),
        ("after", "unknown"),
    ],
)
def test_skip_becomes_create_when_the_first_job_ends(
    request, monkeypatch, tmp_path, old, when, new
):
    open_dialog = request.getfixturevalue("make_dialog")
    project = QgsProject.instance()
    dialog, server, layer_id = analyze_deleted_layer(open_dialog, tmp_path, {})
    monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    dock = dialog.jobs
    dock.timer.stop()
    (first,) = dock.runs
    server.dataset_action = "skip"
    run_analyze(dialog)

    def finish_first():
        if old == "cancelled":
            dock.select(first, "earlier")
            dock.cancel_selected()
        else:
            server.job_status["earlier"] = old
            dock.poll()
        wait_for(lambda: first.jobs["earlier"].ended)
        assert first.jobs["earlier"].status == old

    reached, resume = threading.Event(), threading.Event()

    def hold():
        reached.set()
        resume.wait(20)  # test-wait: let Jobs settle the first run during upload.

    if when == "before":
        finish_first()
    if when == "upload":
        server.on_upload = hold
    server.dataset_action = "create"
    server.response = server.answer
    if new == "unknown":
        server.apply_status = 504
    elif new != "cancelled":
        monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 5)

        def set_status(_, job_id):
            server.job_status[job_id] = new
            return {}

        server.dataset_override = set_status
    dialog.publish()
    if when == "upload":
        try:
            wait_for(reached.is_set)
            finish_first()
            assert identity.unconfirmed(project, SERVER) == {"dataset:parks-key"}
        finally:
            resume.set()
    settle(dialog)
    second, _ = dock.runs
    if when == "after":
        finish_first()
    if new == "unknown":
        assert second.outcome.unconfirmed == {"dataset:parks-key"}
        server.apply_status = None
    else:
        (dataset,) = second.outcome.datasets
        assert dataset.action == "create" and dataset.job_id == server.uploads[-1]
        job = second.jobs[dataset.job_id]
        if new == "cancelled":
            dock.select(second, job.job_id)
            dock.cancel_selected()
            wait_for(lambda: job.ended)
        assert job.status == new
    server.on_upload = None
    check_retry_after_reopen(
        open_dialog, dialog, server, tmp_path, layer_id, new == "unknown"
    )


@pytest.mark.parametrize("old", ["failed", "not_found"])
def test_a_third_publish_follows_the_newly_accepted_create(
    request, monkeypatch, tmp_path, old
):
    open_dialog = request.getfixturevalue("make_dialog")
    dialog, server, layer_id = analyze_deleted_layer(open_dialog, tmp_path, {})
    monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    dock = dialog.jobs
    dock.timer.stop()
    server.dataset_action = "skip"
    run_analyze(dialog)
    server.dataset_action = "create"
    server.response = server.answer
    publish(dialog)
    dock.timer.stop()
    claimed = server.uploads[-1]
    assert claimed in dock.runs[0].jobs

    server.dataset_action = "skip"
    skip_at_apply(server, {"job_id": claimed})
    run_analyze(dialog)
    publish(dialog)
    assert claimed in dock.runs[0].jobs
    server.job_status = {"earlier": old, claimed: "failed"}
    dock.poll()
    wait_for(lambda: all(j.ended for r in dock.runs for j in r.jobs.values()))
    server.dataset_action = "create"
    check_retry_after_reopen(
        open_dialog, dialog, server, tmp_path, layer_id, old == "not_found"
    )


@pytest.mark.parametrize("during_apply", [False, True])
def test_repeated_skips_share_only_the_same_job(
    real_qgis, qgis_app, monkeypatch, during_apply
):
    project = QgsProject()
    manifest = {"datasets": [{"key": "parks"}, {"key": "lakes"}, {"key": "roads"}]}
    targets = set(compare.targets(manifest))
    server = PublishServer()

    def follow(**jobs):
        server.response = {
            "results": [
                {"dataset_key": key, "action": "skip", "job_id": job}
                for key, job in jobs.items()
            ]
        }
        return run_alone(server, manifest)

    first = publish_run.Record(project, SERVER, manifest=manifest)
    first.begin_creates(targets)
    monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    first.write(follow(parks="p", lakes="l", roads="r"))
    second = publish_run.Record(project, SERVER, manifest=manifest)
    second.begin_creates(set())
    second.write(follow(parks="p", lakes="l", roads="r"))
    last = publish_run.Record(project, SERVER, manifest=manifest)
    last.begin_creates(set())
    if during_apply:
        for target in targets:
            first.release_create(target)
        assert identity.unconfirmed(project, SERVER) == targets
    # Another job took over lakes and GeoLens gave no answer for roads.
    monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 5)
    server.job_status = {"p": "not_found", "different": "failed"}
    last.write(follow(parks="p", lakes="different"))
    if not during_apply:
        for target in targets:
            first.release_create(target)
    assert identity.unconfirmed(project, SERVER) == {"dataset:lakes", "dataset:roads"}


def test_a_late_task_cannot_clear_a_newer_unanswered_apply(real_qgis, qgis_app):
    project = QgsProject()
    manifest = {"datasets": [{"key": "parks"}, {"key": "lakes"}]}
    first = publish_run.Record(project, SERVER, manifest=manifest)
    first.begin_creates(set(compare.targets(manifest)))
    newer = publish_run.Record(
        project, SERVER, manifest={"datasets": [{"key": "parks"}]}
    )
    newer.begin_creates(set())
    pending = {"dataset:parks"}
    newer.write(publish_run.Outcome(apply_sent=True, unconfirmed=pending))
    first.write(publish_run.Outcome(cancelled=True))
    assert identity.unconfirmed(project, SERVER) == pending


@pytest.mark.parametrize("reserved", ["prior", "newer", "other project"])
def test_late_skip_does_not_release_another_reservation(request, monkeypatch, reserved):
    open_dialog = request.getfixturevalue("make_dialog")
    project = QgsProject.instance()
    parks = point_layer("parks")
    published(parks, "parks-key")
    server = PublishServer()
    server.document["publish_create_only"] = True
    skip_at_apply(server, {})
    server.job_status["earlier"] = "failed"
    keys = {"dataset:parks-key", "dataset:other"}
    if reserved == "prior":
        identity.remember_unconfirmed(project, SERVER, keys)
    else:
        identity.remember_unconfirmed(project, SERVER, {"dataset:other"})
    dialog, _ = open_dialog(server, mode="layer", layers=[parks])
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    dock = dialog.jobs
    dock.timer.stop()
    (run,) = dock.runs
    assert identity.unconfirmed(project, SERVER) == keys
    dialog.done(0)
    if reserved == "other project":
        project.clear()
        identity.remember_unconfirmed(project, SERVER, keys)
    elif reserved == "newer":
        newer, _ = open_dialog(server, mode="layer", layers=[parks])
        newer.sharing_combo.setCurrentIndex(1)
        run_analyze(newer)
        server.apply_status = 504
        publish(newer)
        assert newer.jobs.runs[0].outcome.unconfirmed == {"dataset:parks-key"}
    dock.poll()
    wait_for(lambda: run.jobs["earlier"].ended)
    assert not run.outcome.unconfirmed
    assert identity.unconfirmed(project, SERVER) == keys


@pytest.mark.parametrize(
    "pending, other_unknown, identifier",
    [
        ({}, False, "earlier-id"),
        ({"job_pending": True}, False, "earlier-id"),
        ({"job_pending": True}, True, "earlier-id"),
        ({}, False, "  "),
    ],
)
def test_a_late_skip_confirms_only_its_own_dataset(
    request, monkeypatch, pending, other_unknown, identifier
):
    open_dialog = request.getfixturevalue("make_dialog")
    layers = [point_layer("parks")]
    if other_unknown:
        layers.append(point_layer("lakes"))
    server = PublishServer(runs=0)
    server.extra["earlier"] = {"dataset_id": identifier}

    skip_at_apply(server, pending)
    dialog, _ = open_dialog(server, mode="layer", layers=layers)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    dock = dialog.jobs
    (run,) = dock.runs
    outcome = run.outcome
    (dataset,) = outcome.datasets
    assert not dataset.dataset_id
    targets = {"dataset:" + d["key"] for d in applies(server)[0]["datasets"]}
    assert outcome.unconfirmed == targets
    dock.poll()
    wait_for(lambda: run.jobs["earlier"].ended)
    if identifier.strip():
        assert dataset.dataset_id == identifier
        assert dataset.state == publish_run.PUBLISHED
        targets.remove("dataset:" + dataset.key)
    else:
        assert not dataset.dataset_id
    assert outcome.unconfirmed == targets
    assert identity.unconfirmed(QgsProject.instance(), SERVER) == targets
    assert outcome.finished == (not targets)
    assert dialog.status.text().startswith("Published to") == (not targets)
    assert ("Check GeoLens before publishing again" in dialog.status.text()) == bool(
        targets
    )


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize(
    "result, status, state",
    [
        ("held", "held for review", publish_run.HELD),
        ("accepted", "complete", publish_run.PUBLISHED),
        ("failed", "failed", publish_run.FAILED),
    ],
)
def test_replacement_job_in_the_publish_and_jobs_dock(
    request, monkeypatch, late, mode, result, status, state
):
    open_dialog = request.getfixturevalue("make_dialog")
    parks = point_layer("parks")
    published(parks, "parks-key")
    server = PublishServer(dataset_action="update", runs=0)
    target = "id-parks-key"
    server.details[target] = {"visibility": "internal", "groups": []}
    restore = "To get the changes back, restore it from Version History."
    server.dataset_override = lambda *_: {
        "dataset_id": target,
        "messages": [
            {"code": "A053", "severity": "warning", "message": EDITED, "fix": restore},
            {"code": "A056", "severity": "warning", "message": "Kept sharing."},
        ],
    }
    server.job_status["job-2"] = "failed"
    reasons = ["destructive_schema_change", "feature_count_drop"]
    if result != "failed":
        server.extra["job-2"] = {
            "dataset_id": target,
            "error_code": "review_required",
            "refresh_run": {"status": "blocked", "review_reasons": reasons},
        }
    if result == "accepted":
        server.extra["job-2"]["accepted_by_job_id"] = "job-accept"
        server.extra["job-accept"] = {"dataset_id": target}
    dialog, _ = open_dialog(
        server, mode=mode, layers=[parks] if mode == "layer" else None
    )
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    if late:
        monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    dock = dialog.jobs
    (run,) = dock.runs
    (dataset,) = run.outcome.datasets
    if late:
        assert dataset.state == publish_run.PENDING
        assert dialog.result_card.audience_label.isHidden()
        dock.poll()
        wait_for(lambda: not dock._polling)
        if result == "accepted":
            assert list(run.jobs) == ["job-accept"] and dock.timer.isActive()
            dock.poll()
            wait_for(lambda: not dock._polling)
    (job,) = run.jobs.values()
    assert job.ended and not dock.timer.isActive()
    expected_id = "job-accept" if result == "accepted" else "job-2"
    assert job.job_id == dataset.job_id == expected_id
    assert dataset.dataset_id == target
    assert identity.layer_entry(parks, SERVER)["dataset_id"] == target
    dock.select(run, job.job_id)
    assert not dock.cancel_button.isEnabled()
    top = dock.tree.topLevelItem(0)
    assert top.child(0).text(1) == status
    assert top.text(1) == ("finished" if result == "accepted" else status)
    assert dataset.state == state
    assert any(row.message == "Kept sharing." for row in dialog.messages)
    assert any(row.fix == restore for row in dialog.messages) == (result == "accepted")
    if result == "failed":
        (failure,) = [row for row in dialog.messages if row.code == "A099"]
        assert "couldn't publish" in failure.message
        assert "Check the layer in QGIS" in failure.fix
    if result == "held":
        assert "Review the replacement in GeoLens." in dialog.status.text()
        assert any(
            row.code == "A051" and all(reason in row.message for reason in reasons)
            for row in dialog.messages
        )
    messages = [dock.messages_text(run, job), dock.messages_text(run)]
    reopened = dock.show_result()
    for card in (dialog.result_card, reopened):
        labels = card.findChildren(QLabel)
        if mode == "layer":
            who = audience(dataset.visibility, [])
            shown = [label.text() for label in labels if not label.isHidden()]
            assert (who in shown) == (result == "accepted")
        messages.append(
            " ".join(label.accessibleName() or label.text() for label in labels)
        )
    reopened.close()
    for text in messages:
        assert "still being written" not in text and "still writing" not in text
        if result == "held":
            assert "Review the replacement in GeoLens." in text
            assert all(reason in text for reason in reasons)
            assert "publish again" not in text.lower()
            assert "couldn't publish" not in text
        elif result == "failed":
            assert "Check the layer in QGIS" in text
        else:
            assert "held for review" not in text
            assert "Check the layer in QGIS" not in text


def test_an_accepted_held_replacement_is_followed_to_its_new_job():
    server = PublishServer(runs=0)
    server.extra["job-1"] = {"accepted_by_job_id": "job-accept"}

    def answer(manifest):
        if "datasets" not in manifest:
            return PublishServer.answer(server, manifest)
        return {
            "accepted": True,
            "dry_run": False,
            "results": [
                {
                    "dataset_key": "parks",
                    "action": "update",
                    "job_id": "job-1",
                    "dataset_id": "d1",
                    "message": "",
                }
            ],
            "maps": [],
        }

    server.response = answer
    manifest = {
        "manifest_version": "2",
        "dry_run": False,
        "datasets": [{"key": "parks", "sources": [{"uri": "upload:x"}]}],
    }
    outcome = run_alone(server, manifest)
    assert "job-accept" in server.polls
    assert outcome.datasets[0].job_id == "job-accept"
    assert outcome.datasets[0].state == publish_run.PUBLISHED


def noisy_image():
    rng = random.Random(7)
    image = QImage(thumbnail.WIDTH, thumbnail.HEIGHT, QImage.Format.Format_ARGB32)
    for y in range(thumbnail.HEIGHT):
        for x in range(thumbnail.WIDTH):
            n = rng.randint(-12, 12)
            image.setPixel(
                x,
                y,
                QColor(
                    max(0, min(255, x * 255 // thumbnail.WIDTH + n)),
                    max(0, min(255, y * 255 // thumbnail.HEIGHT + n)),
                    max(0, min(255, 128 + n)),
                ).rgb(),
            )
    return image


def test_a_large_thumbnail_falls_back_to_jpeg_under_the_limit(real_qgis):
    image = noisy_image()
    assert len(thumbnail._encode(image, "PNG")) > thumbnail.MAX_PNG_BYTES
    uri = thumbnail.data_uri(image)
    assert uri.startswith("data:image/jpeg;base64,")
    assert len(uri) <= thumbnail.MAX_DATA_URI


def test_a_small_thumbnail_stays_png(real_qgis):
    image = QImage(thumbnail.WIDTH, thumbnail.HEIGHT, QImage.Format.Format_ARGB32)
    image.fill(QColor(200, 220, 240))
    assert thumbnail.data_uri(image).startswith("data:image/png;base64,")


@pytest.mark.parametrize("late, mode", [(False, "map"), (True, "map"), (True, "layer")])
def test_cancel_from_the_dock_cancels_the_selected_job(
    make_dialog, monkeypatch, late, mode
):
    parks = point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(
        server, mode=mode, layers=[parks] if mode == "layer" else None
    )
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    server.stuck.add("job-2")
    if late:
        monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    dialog.publish()
    dock = dialog.jobs
    wait_for(lambda: dock.runs and dock.runs[0].jobs)
    (run,) = dock.runs
    (job_id,) = run.jobs
    assert job_id == "job-2"
    if late:
        settle(dialog)
        assert run.outcome.datasets[0].state == publish_run.PENDING
        assert dialog.tabs.currentWidget() is dialog.result_card
    dock.select(run, job_id)
    assert dock.cancel_button.isEnabled()
    dock.cancel_selected()
    settle(dialog)
    wait_for(lambda: not dock._sending)
    assert run.outcome.datasets[0].cancelled
    assert dialog.result_card.audience_label.isHidden()
    assert not dialog.result_card.audience_label.text()
    assert any("job was cancelled" in row.message for row in dialog.messages)
    card_text = " ".join(
        label.text() for label in dialog.result_card.findChildren(QLabel)
    )
    for text in (card_text, dock.messages_text(run)):
        assert "job was cancelled" in text
        assert "still writing" not in text and "still being written" not in text
    assert "still writing" not in dialog.status.text()
    assert not dialog.status.text().startswith("Published")
    if late:
        assert not dock.timer.isActive()
    assert "job-2" in server.cancelled
    assert run.jobs["job-2"].status == "cancelled"
    # Nothing was left to show, so no map was written.
    assert identity.map_entry(QgsProject.instance(), SERVER) == {}
    assert len(applies(server)) == 1
    top = dock.tree.topLevelItem(0)
    assert top.text(1) == top.child(0).text(1) == "cancelled"


PAUSED_NOTE = (
    "Row retention was paused for parks, because the new data has rows older than "
    "the rule on seen_at keeps. No row was deleted. To turn retention on again, "
    "review it under Structure → Retention on the dataset's page and save it."
)


@pytest.mark.parametrize(
    "paused, late, mode",
    [
        (True, False, "map"),
        (False, False, "map"),
        (None, False, "map"),
        (True, True, "map"),
        (True, True, "layer"),
    ],
)
def test_a_publish_that_paused_row_retention_says_so(
    make_dialog, monkeypatch, paused, late, mode
):
    parks = point_layer("parks")
    published(parks, "parks-key")
    server = PublishServer(dataset_action="update")
    # None stands for a server that doesn't send the field.
    if paused is not None:
        value = {"column": "seen_at", "days": 30} if paused else None
        server.extra["job-2"] = {"retention_paused": value}
    dialog, _ = make_dialog(
        server, mode=mode, layers=[parks] if mode == "layer" else None
    )
    dialog.overwrite_prompt = lambda info: "continue"
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    if late:
        monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0)
    publish(dialog)
    (run,) = dialog.jobs.runs
    (job,) = run.jobs.values()
    if late:
        dialog.jobs.poll()
        wait_for(lambda: job.ended)
    assert job.job_id == "job-2"
    assert run.status == "finished"
    assert run.outcome.datasets[0].state == publish_run.PUBLISHED
    if not late or mode == "layer":
        assert dialog.status.text().startswith("Published to")
    notes = [label.text() for label in dialog.result_card.findChildren(QLabel)]
    dock = dialog.jobs
    child = dock.tree.topLevelItem(0).child(0)
    if paused:
        assert notes.count(PAUSED_NOTE) == 1
        if late and mode == "map":
            assert run.outcome.map_waiting in notes
        assert child.text(1) == "complete, row retention paused"
        assert child.toolTip(1) == (
            "<p>complete, row retention paused</p>" f"<p>{html.escape(PAUSED_NOTE)}</p>"
        )
        assert dock.messages_text(run).count(PAUSED_NOTE) == 1
        assert dock.messages_text(run, job) == f"parks: complete\n{PAUSED_NOTE}"
    else:
        assert not any("retention" in note for note in notes)
        assert child.text(1) == "complete"
        assert child.toolTip(1) == "<p>complete</p>"
        assert "retention" not in dock.messages_text(run)
        assert dock.messages_text(run, job) == "parks: complete"


def test_the_dock_reports_a_retention_pause_it_polls_itself(real_qgis, qgis_iface):
    server = PublishServer(runs=0)
    server.extra["job-9"] = {"retention_paused": {"column": "seen_at", "days": 30}}
    dock, run = failed_job_dock(qgis_iface, server)
    run.jobs["job-9"].status = "running"
    dock.poll()
    wait_for(lambda: run.jobs["job-9"].status == "complete")
    child = dock.tree.topLevelItem(0).child(0)
    assert child.text(1) == "complete, row retention paused"
    assert PAUSED_NOTE in dock.messages_text(run)
    dock.cleanup()
    dock.deleteLater()


def test_a_layer_name_in_the_retention_notice_is_never_markup(real_qgis, qgis_iface):
    dock, run = failed_job_dock(qgis_iface, PublishServer())
    job = run.jobs["job-9"]
    job.name, job.status, job.retention_paused = "<table>", "complete", "<b>seen</b>"
    dock._refresh()
    tip = dock.tree.topLevelItem(0).child(0).toolTip(1)
    assert "paused for &lt;table&gt;, because" in tip
    assert "the rule on &lt;b&gt;seen&lt;/b&gt; keeps" in tip
    assert "paused for <table>, because" in dock.messages_text(run, job)
    dock.cleanup()
    dock.deleteLater()


def test_a_long_status_leaves_room_for_the_name(real_qgis, qgis_iface):
    dock, run = failed_job_dock(qgis_iface, PublishServer())
    job = run.jobs["job-9"]
    job.status, job.retention_paused = "complete", "seen_at"
    dock._refresh()
    dock.setFloating(True)
    dock.show()
    tree = dock.tree
    dock.resize(1000, 300)
    wait_for(lambda: tree.width() > 900)
    assert tree.columnWidth(1) >= tree.sizeHintForColumn(1)
    dock.resize(dock.minimumSizeHint().width(), 300)
    wait_for(lambda: tree.width() < 600)
    assert tree.columnWidth(1) < tree.sizeHintForColumn(1)
    assert tree.columnWidth(0) >= tree.columnWidth(1) - 1
    dock.cleanup()
    dock.deleteLater()


INTERNAL = {"error_message": "internal_error"}


@pytest.mark.parametrize(
    "status, step, detail, reason, fix",
    [
        (
            "failed",
            "cog_convert",
            {"error_message": "The raster has no coordinate system."},
            "GeoLens couldn't read or convert the raster file. "
            "The raster has no coordinate system.",
            "Check the layer in QGIS",
        ),
        (
            "failed",
            "cog_convert",
            INTERNAL,
            "GeoLens couldn't read or convert the raster file.",
            "Check the layer in QGIS",
        ),
        (
            "failed",
            "ogr2ogr",
            None,
            "GeoLens couldn't load the layer's features.",
            "Check the layer in QGIS",
        ),
        (
            "failed",
            None,
            INTERNAL,
            "GeoLens couldn't publish the layer's data.",
            "Check the layer in QGIS",
        ),
        (
            "cancelled",
            None,
            None,
            "The job was cancelled, so this layer's data wasn't published.",
            "Run Analyze and publish again.",
        ),
    ],
)
@pytest.mark.parametrize("linked", [False, True])
def test_a_layer_whose_job_ended_badly_says_why_and_what_to_do(
    make_dialog, status, step, detail, reason, fix, linked
):
    point_layer("parks")
    server = PublishServer()
    if not linked:
        server.dataset_override = lambda *_: {"links": {}}
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    server.job_status["job-2"] = status
    server.extra["job-2"] = {"current_step": step}
    if status == "cancelled":
        server.extra["job-2"]["error_code"] = "user_cancelled"
    if detail is not None:
        server.job_details["job-2"] = detail
    publish(dialog)
    (row,) = [m for m in dialog.messages if m.layer == "parks"]
    assert row.message == reason and row.fix.startswith(fix)
    assert row.severity == ("warning" if status == "cancelled" else "error")
    waiting = [m.message for m in dialog.messages if m.code == "A052"]
    assert waiting == [dialog.jobs.runs[0].outcome.map_waiting]
    labels = dialog.result_card.findChildren(QLabel)
    shown = [label.text() for label in labels]
    (item,) = [label for label in labels if label.accessibleName().startswith("parks:")]
    expected = f"parks: {status}: {reason} {row.fix}"
    assert item.accessibleName() == expected
    if linked:
        assert item.textFormat() == Qt.TextFormat.RichText
        assert QTextDocumentFragment.fromHtml(item.text()).toPlainText() == expected
    else:
        assert item.textFormat() == Qt.TextFormat.PlainText
        assert item.text() == expected
    dock = dialog.jobs
    (run,) = dock.runs
    text = dock.messages_text(run, run.jobs["job-2"])
    assert reason in text and fix in text
    assert reason in dock.messages_text(run) and fix in dock.messages_text(run)
    everything = " ".join([*shown, text, row.message])
    assert "user_cancelled" not in everything and "internal_error" not in everything


def test_a_job_that_fails_after_its_publish_says_why_too(real_qgis, qgis_iface):
    server = PublishServer()
    server.job_status["job-9"] = "failed"
    server.extra["job-9"] = {"current_step": "validating"}
    server.job_details["job-9"] = {"error_message": "The file holds no features."}
    dock, run = failed_job_dock(qgis_iface, server)
    run.jobs["job-9"].status = "running"
    for key in ("lakes", "trails"):
        run.jobs[key] = publish_run.JobState(key, key, key, "complete")
    dock.poll()
    wait_for(lambda: run.jobs["job-9"].status == "failed")
    top = dock.tree.topLevelItem(0)
    top.setExpanded(False)
    assert top.text(1) == top.toolTip(1) == "partial success"
    assert run.status == "finished"
    text = dock.messages_text(run, run.jobs["job-9"])
    assert "couldn't read the uploaded file. The file holds no features." in text
    # GeoLens runs no publish job again by itself, so no button offers it.
    assert [b.text().replace("&", "") for b in dock.findChildren(QPushButton)] == [
        "Cancel",
        "View messages",
        "View result",
    ]
    dock.cleanup()
    dock.deleteLater()


def overwrite_setup(make_dialog, choice, stuck=(), severity="warning"):
    parks = point_layer("parks")
    published(parks, "parks-key")
    project = QgsProject.instance()
    identity.record_map(
        project,
        SERVER,
        {
            "manifest_key": "map-key",
            "map_id": MAP_ID,
            "layers": {"parks-key": {"name": "parks", "style": "old"}},
        },
    )
    server = PublishServer(
        dataset_action="update",
        prior={"id": MAP_ID, "visibility": "internal", "groups": []},
    )
    server.details["id-parks-key"] = {"visibility": "internal", "groups": []}
    server.dry_run_messages["parks-key"] = [
        {"code": "A053", "severity": severity, "message": EDITED, "fix": ""}
    ]
    dialog, _ = make_dialog(server)
    asked = []

    def prompt(info):
        asked.append(info)
        return choice

    dialog.overwrite_prompt = prompt
    run_analyze(dialog)
    assert "A053" in [m.code for m in dialog.messages]
    assert dialog.publish_allowed()
    server.stuck.update(stuck)
    publish(dialog)
    return parks, server, asked


@pytest.mark.parametrize("severity", ["info", "warning"])
def test_an_overwrite_warns_with_what_it_replaces_and_continue_keeps_the_keys(
    make_dialog, severity
):
    parks, server, asked = overwrite_setup(
        make_dialog, publish_module.CONTINUE, severity=severity
    )
    (info,) = asked
    assert info.edited == ([] if severity == "info" else [EDITED])
    assert info.map_name
    assert info.datasets == ["parks"]
    assert info.styling == "replace_if_unedited"
    assert (compare.REPLACED, "parks") in info.changes
    assert (compare.RESTYLED, "parks") in info.changes
    first = applies(server)[0]
    assert [d["key"] for d in first["datasets"]] == ["parks-key"]
    assert first["maps"][0]["key"] == "map-key"
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"


def test_publish_as_new_leaves_the_old_items_and_publishes_new_ones(make_dialog):
    parks, server, asked = overwrite_setup(make_dialog, publish_module.AS_NEW)
    assert len(asked) == 1
    first = applies(server)[0]
    (dataset,) = first["datasets"]
    assert dataset["key"] != "parks-key"
    assert dataset["publication"]
    assert first["maps"][0]["key"] != "map-key"
    # New items get the level shown, sent as a choice.
    assert first["maps"][0]["visibility"] == "internal"
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == dataset["key"]
    new_map = identity.map_entry(QgsProject.instance(), SERVER)
    assert new_map["manifest_key"] == first["maps"][0]["key"]


def test_cancelling_the_overwrite_warning_publishes_nothing(make_dialog):
    _parks, server, asked = overwrite_setup(make_dialog, publish_module.CANCEL)
    assert len(asked) == 1
    assert applies(server) == []


def test_a_first_publish_asks_nothing(make_dialog):
    point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or "continue"
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    publish(dialog)
    assert asked == []
    assert len(applies(server)) == 2


@pytest.mark.parametrize(
    "choice", [publish_module.CANCEL, publish_module.CONTINUE, publish_module.AS_NEW]
)
def test_compare_shows_the_published_layer_added_to_a_new_map(make_dialog, choice):
    parks = point_layer("parks")
    published(parks, "parks-key")
    server = PublishServer()
    server.details["id-parks-key"] = {"visibility": "internal", "groups": []}

    def answer(manifest):
        response = server.answer(manifest)
        for result in response["results"]:
            if result["dataset_key"] == "parks-key":
                result.update(completed_skip("parks-key"))
        return response

    server.response = answer
    dialog, _ = make_dialog(server)
    dialog.name_edit.setText("Atlas")
    dialog.sharing_combo.setCurrentIndex(1)
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or choice
    run_analyze(dialog)
    dialog.name_edit.setText("Town")
    publish(dialog)
    (info,) = asked
    assert info.created_map == "Town" and not info.datasets
    prompt = publish_module.OverwriteDialog(info, SERVER)
    assert prompt.windowTitle() == "Publish a new map?"
    assert prompt.scroll.accessibleName() == "New map and existing data"
    summary = prompt.summary.text()
    assert "Town" in summary and "Atlas" not in summary and SERVER in summary
    assert "expects to reuse" in summary and "• parks" in summary
    assert "may overwrite edits made since Analyze" in summary
    assert "a new dataset for each listed layer" in prompt.as_new_note.text()
    prompt.compare_button.click()
    row = prompt.changes.topLevelItem(0)
    assert (row.text(0), row.text(1)) == ("Layer added to the map", "parks")
    prompt.close()
    if choice == publish_module.CANCEL:
        assert not applies(server)
        return
    first = applies(server)[0]
    key = first["datasets"][0]["key"]
    assert (key == "parks-key") == (choice == publish_module.CONTINUE)
    assert first["maps"][0]["name"] == "Town"
    assert first["maps"][0]["visibility"] == "internal"
    assert first["maps"][0]["layers"][0]["dataset_key"] == key
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == key
    saved = identity.map_entry(QgsProject.instance(), SERVER)
    assert (saved["map_id"], saved["name"]) == (MAP_ID, "Town")


def test_a_mixed_map_names_both_skips_separately_from_the_update(request):
    open_dialog = request.getfixturevalue("make_dialog")
    for name in ("parks", "lakes", "trails", "roads"):
        point_layer(name)
    server = PublishServer()

    def answer(manifest):
        response = server.answer(manifest)
        if manifest["dry_run"]:
            for entry, result in zip(manifest["datasets"], response["results"]):
                if entry["title"] == "parks":
                    result.update(completed_skip(entry["key"]))
                elif entry["title"] == "lakes":
                    result.update(action="skip", job_id="earlier", job_pending=True)
                elif entry["title"] == "trails":
                    result["action"] = "update"
        return response

    server.response = answer
    dialog, _ = open_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyzed = list(server.uploads)
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CANCEL
    publish(dialog)
    (info,) = asked
    summary = publish_module.OverwriteDialog(info, SERVER).summary.text()
    updates, skips = summary.split("Continue may overwrite edits made since Analyze.")
    assert "Data: trails" in updates and "Data: roads" not in summary
    assert "Data: parks" in skips and "Data: lakes" in skips
    assert server.uploads == analyzed and not applies(server)


def test_reuse_needs_a_new_map_and_completed_skips():
    created = {"map_key": "atlas", "action": "create", "messages": []}

    def prompt(result, **map_changes):
        info = compare.overwrite(
            manifest={
                "datasets": [{"key": "parks"}],
                "maps": [
                    {"key": "atlas", "name": "Atlas", "layers": [{"key": "parks"}]}
                ],
            },
            response={
                "accepted": True,
                "dry_run": True,
                "results": [result],
                "maps": [{**created, **map_changes}],
            },
            names={},
            map_entry={},
            published_keys=["parks"],
            styling="",
        )
        return info.reused

    parks = completed_skip("parks")
    assert prompt(parks) == ["parks"]
    assert not prompt(dict(parks, job_pending=True))
    assert not prompt(dict(parks, dataset_id=None))
    assert not prompt(dict(parks, action="blocked"))
    assert not prompt(dict(parks, action="update"))
    assert not prompt(parks, action="update")
    assert not prompt(parks, map_key="other")
    assert not prompt(parks, messages=None)
    assert not prompt(parks, errors=["Failed"])
    assert not prompt(parks, removed_layers=[{"key": "roads"}])


def test_compare_needs_a_confirmed_new_map_to_count_every_layer_as_added():
    entry = {"key": "atlas", "name": "Atlas", "layers": [{"key": "parks"}]}
    created = {"map_key": "atlas", "action": "create", "messages": []}

    def changes(maps, **response):
        return compare.overwrite(
            manifest={"maps": [entry]},
            response={"accepted": True, "dry_run": True, "maps": maps, **response},
            names={"parks": "Parks"},
            map_entry={},
            published_keys=["parks"],
            styling="",
        ).changes

    assert changes([created]) == [(compare.ADDED, "Parks")]
    assert not changes([])
    assert not changes([created], accepted=False)
    assert not changes([created], dry_run=False)
    assert not changes([dict(created, map_key="other")])
    assert not changes([dict(created, map_id=MAP_ID)])
    assert not changes([dict(created, action="update", map_id=MAP_ID)])
    assert not changes([created, dict(created, action="update")])
    assert not changes([created, None])
    assert changes([dict(created, removed_layers=[{"key": "roads"}])]) == [
        (compare.REMOVED, "roads")
    ]


def test_compare_lists_layers_added_removed_restyled_and_data_replaced():
    manifest = {
        "maps": [
            {
                "key": "m",
                "name": "Parks map",
                "layers": [
                    {"key": "parks", "dataset_key": "parks", "opacity": 1},
                    {"key": "lakes", "dataset_key": "lakes", "opacity": 1},
                    {"key": "roads", "dataset_key": "roads", "opacity": 0.5},
                ],
            }
        ]
    }
    kept = compare.style_print({"key": "roads", "opacity": 0.5})
    map_entry = {
        "map_id": MAP_ID,
        "layers": {
            "parks": {"name": "Parks", "style": "different"},
            "roads": {"name": "Roads", "style": kept},
            "trails": {"name": "Trails", "style": "x"},
        },
    }
    response = {
        "results": [
            {"dataset_key": "parks", "action": "update"},
            {"dataset_key": "lakes", "action": "create"},
            {"dataset_key": "roads", "action": "skip"},
        ],
        "maps": [{"map_key": "m", "action": "update", "messages": []}],
    }
    names = {"parks": "Parks", "lakes": "Lakes", "roads": "Roads"}
    info = compare.overwrite(
        manifest=manifest,
        response=response,
        names=names,
        map_entry=map_entry,
        published_keys=["parks", "roads"],
        styling="replace",
    )
    assert info.map_name == "Parks map"
    assert info.datasets == ["Parks"]
    assert sorted(info.changes) == sorted(
        [
            (compare.REPLACED, "Parks"),
            (compare.NEW, "Lakes"),
            (compare.ADDED, "Lakes"),
            (compare.RESTYLED, "Parks"),
            (compare.REMOVED, "Trails"),
        ]
    )


def test_an_overwrite_lists_the_layers_that_moved():
    look = compare.style_print({"key": "x"})
    map_entry = {
        "map_id": MAP_ID,
        "layers": {
            key: {"name": key.title(), "style": look}
            for key in ("parks", "roads", "lakes", "trails")
        },
    }
    manifest = {
        "maps": [
            {
                "key": "m",
                "name": "Parks map",
                # Trails removed, roads kept in place between the two that swapped.
                "layers": [{"key": "lakes"}, {"key": "roads"}, {"key": "parks"}],
            }
        ]
    }
    info = compare.overwrite(
        manifest=manifest,
        response={"maps": [{"map_key": "m", "action": "update", "messages": []}]},
        names={"parks": "Parks", "roads": "Roads", "lakes": "Lakes"},
        map_entry=map_entry,
        published_keys=[],
        styling="replace",
    )
    assert sorted(info.changes) == sorted(
        [
            (compare.MOVED, "Lakes"),
            (compare.MOVED, "Parks"),
            (compare.REMOVED, "Trails"),
        ]
    )


def test_nothing_published_before_means_no_overwrite():
    assert (
        compare.overwrite(
            manifest={"maps": [{"key": "m", "layers": [{"key": "a"}]}]},
            response={"results": [{"dataset_key": "a", "action": "create"}]},
            names={},
            map_entry={},
            published_keys=[],
            styling="replace_if_unedited",
        )
        is None
    )


def test_share_and_embed_links_are_kept_when_a_republish_returns_none(real_qgis):
    project = QgsProject.instance()
    try:
        record = publish_run.Record(project=project, server_url=SERVER, map_key="m")
        outcome = publish_run.Outcome(applied=True)
        outcome.map = {
            "map_key": "m",
            "action": "create",
            "map_id": MAP_ID,
            "visibility": "public",
            "links": {"viewer": VIEWER, "share": "S", "embed": "<iframe>"},
        }
        record.write(outcome)
        outcome.map = {**outcome.map, "links": {"viewer": VIEWER}, "action": "update"}
        record.write(outcome)
        entry = identity.map_entry(project, SERVER)
        assert (entry["share"], entry["embed"]) == ("S", "<iframe>")
    finally:
        project.clear()


@pytest.mark.parametrize(
    "visibility, groups, text",
    [
        ("private", [], "The owner and GeoLens administrators can open it."),
        ("restricted", [], "The owner and GeoLens administrators can open it."),
        (
            "restricted",
            ["Parks staff"],
            "The owner, GeoLens administrators, and these groups can open it: "
            "Parks staff.",
        ),
        ("internal", [], "Everyone in your organization can open it."),
        ("public", [], "Anyone with the link can open it."),
    ],
)
def test_the_card_says_who_can_open_it(real_qgis, visibility, groups, text):
    assert audience(visibility, groups) == text


@pytest.mark.parametrize(
    "change",
    [
        {"visibility": None},
        {"visibility": "public"},
        {"groups": ["Water"]},
        {"groups": []},
        {"dataset_id": None},
        {"state": publish_run.FAILED},
        {"state": publish_run.HELD},
        {"state": publish_run.PENDING, "job_missing": True},
    ],
)
def test_layer_card_needs_the_same_confirmed_audience_for_every_layer(qgis_app, change):
    from geolens_qgis.dialogs.result_card import ResultCard, card_for, update_status

    parks = publish_run.DatasetOutcome(
        "parks",
        "Parks",
        "create",
        publish_run.PUBLISHED,
        dataset_id="p",
        visibility="restricted",
        groups=["Water", "<staff>"],
    )
    lakes = publish_run.DatasetOutcome(
        "lakes",
        "Lakes",
        "skip",
        publish_run.UNCHANGED,
        dataset_id="l",
        visibility="restricted",
        groups=["<staff>", "Water"],
    )
    outcome = publish_run.Outcome(applied=True, datasets=[parks, lakes])
    card = card_for("work", "Layers", outcome, {})
    widget = ResultCard(card)
    label = widget.audience_label
    assert label.text() == audience("restricted", lakes.groups)
    assert label.textFormat() == Qt.TextFormat.PlainText
    assert not label.isHidden()

    for key, value in change.items():
        setattr(lakes, key, value)
    update_status(card, outcome)
    assert label.isHidden()
    assert not label.text()
    reopened = ResultCard(card_for("work", "Layers", outcome, {}))
    assert not reopened.audience_label.text()


def test_a_refused_dataset_shows_in_messages_and_skips_its_key(make_dialog):
    parks = point_layer("parks")
    server = PublishServer()
    server.dataset_override = lambda d, job_id: {
        "action": "error",
        "job_id": None,
        "links": None,
        "errors": ["dataset_busy"],
    }
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    publish(dialog)
    assert identity.layer_entry(parks, SERVER) == {}
    assert dialog.jobs.tree.topLevelItem(0).text(1) == "failed"
    assert any(
        m.code == "A099" and "dataset_busy" in m.message for m in dialog.messages
    )


@pytest.mark.parametrize("current, sent", [("internal", True), ("public", False)])
def test_an_unchanged_republish_repeats_the_sharing_it_sent(make_dialog, current, sent):
    # GeoLens skips only an entry identical to the one it applied last, so
    # an unchanged republish sends the same sharing fields again, unless
    # the owner changed sharing in GeoLens since.
    parks = point_layer("parks")
    identity.record_layer(
        parks,
        SERVER,
        {
            "manifest_key": "parks-key",
            "dataset_id": "id-parks-key",
            "sent": {"visibility": "internal"},
            "visibility": "internal",
        },
    )
    server = PublishServer()
    server.details["id-parks-key"] = {"visibility": current, "groups": []}
    dialog, _ = make_dialog(server, mode="layer", layers=[parks])
    assert dialog.sharing_combo.currentData() == current
    run_analyze(dialog)
    (entry,) = server.manifests[-1]["datasets"]
    assert ("visibility" in entry) is sent
    if sent:
        assert entry["visibility"] == "internal"


def test_a_removed_layer_is_named_in_messages_and_on_the_card(make_dialog):
    parks = point_layer("parks")
    published(parks, "parks-key")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {
            "manifest_key": "map-key",
            "map_id": MAP_ID,
            "layers": {
                "parks-key": {"name": "parks", "style": "x"},
                "trails-key": {"name": "trails", "style": "y"},
            },
        },
    )
    removed = {
        "key": "trails-key",
        "dataset_id": "d-trails",
        "link": f"{SERVER}/datasets/d-trails",
    }
    gone = {
        "code": "A059",
        "severity": "info",
        "message": "Layer 'trails' is no longer in the map.",
        "layer": "trails-key",
    }
    server = PublishServer(
        dataset_action="skip",
        prior={"id": MAP_ID, "visibility": "internal", "groups": []},
    )
    server.map_messages = [gone]
    server.dataset_override = lambda d, job_id: {"job_id": None, "dataset_id": "x"}
    original = server.answer

    def answer(manifest):
        response = original(manifest)
        for result in response["maps"]:
            if not manifest["dry_run"]:
                result["removed_layers"] = [removed]
                result["messages"] = [gone]
        return response

    server.response = answer
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    assert [m.layer for m in dialog.messages if m.code == "A059"] == ["trails"]
    publish(dialog)
    assert dialog.result_card.card.removed == [("trails", removed["link"])]


@pytest.mark.parametrize("version, warned", [("1.36.0", True), ("1.37.0", False)])
def test_the_rule_legend_warning_depends_on_the_server_version(
    make_dialog, version, warned
):
    from qgis.core import QgsMarkerSymbol, QgsRuleBasedRenderer

    layer = point_layer("parks")
    root = QgsRuleBasedRenderer.Rule(None)
    for expression, color in (
        ("\"name\" < 'm'", "#e41a1c"),
        ("\"name\" >= 'm'", "#377eb8"),
    ):
        symbol = QgsMarkerSymbol.createSimple({"color": color})
        root.appendChild(QgsRuleBasedRenderer.Rule(symbol, 0, 0, expression))
    layer.setRenderer(QgsRuleBasedRenderer(root))
    server = PublishServer()
    server.document["server"]["version"] = version
    dialog, _ = make_dialog(server, layers=[layer])
    run_analyze(dialog)
    texts = [m.message for m in dialog.messages if m.code == "A060"]
    assert any("legend lists no rule classes" in t for t in texts) is warned
    report = json.dumps(server.manifests[-1]["maps"][0].get("loss_report"))
    assert ("legend lists no rule classes" in report) is warned


def test_a_second_publish_compares_sharing_with_what_the_first_left(make_dialog):
    # The first publish makes a private map internal; narrowing it back to
    # private in the same dialog must send private again.
    parks = point_layer("parks")
    server = PublishServer(prior={"id": MAP_ID, "visibility": "private", "groups": []})
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    assert dialog.sharing_combo.currentData() == "private"
    for level in ("internal", "private"):
        before = len(applies(server))
        dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData(level))
        run_analyze(dialog)
        publish(dialog)
        # The first apply holds the datasets; the map follows in a resend.
        new = applies(server)[before:]
        assert [d.get("visibility") for d in new[0]["datasets"]] == [level]
        assert new[-1]["maps"][0].get("visibility") == level


def test_a_second_unchanged_publish_repeats_what_the_first_sent(make_dialog):
    # GeoLens skips only an entry identical to the one it applied, so data
    # the first publish created is sent with the same sharing again.
    point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData("internal"))
    for _ in range(2):
        before = len(applies(server))
        run_analyze(dialog)
        publish(dialog)
        (entry,) = applies(server)[before]["datasets"]
        assert entry.get("visibility") == "internal"


def test_keys_stay_out_of_a_project_opened_while_publishing(make_dialog):
    point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    server.stuck.add("job-2")
    dialog.publish()
    dock = dialog.jobs
    wait_for(lambda: dock.runs and dock.runs[0].jobs)
    QgsProject.instance().clear()
    server.stuck.clear()
    settle(dialog)
    (run,) = dock.runs
    assert run.outcome.map_written
    assert identity.map_entry(QgsProject.instance(), SERVER) == {}
    assert identity.remembered_sharing(QgsProject.instance(), SERVER) == {}
    assert VIEWER in dock.messages_text(run)


def test_a_job_still_running_at_the_deadline_leaves_the_map_for_later(
    make_dialog, monkeypatch
):
    monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0.3)
    point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    server.stuck.add("job-2")
    publish(dialog)
    (run,) = dialog.jobs.runs
    assert run.outcome.map_waiting
    assert not run.outcome.map_written
    assert identity.map_entry(QgsProject.instance(), SERVER) == {}
    assert len(applies(server)) == 1


def test_a_cancel_during_the_apply_waits_for_its_answer(make_dialog):
    parks = point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    answer = server.response

    def cancel_while_applying(manifest):
        if not manifest["dry_run"]:
            dialog._publish_task.cancel()
        return answer(manifest)

    server.response = cancel_while_applying
    server.aborted = False
    publish(dialog)
    (run,) = dialog.jobs.runs
    assert not server.aborted
    assert run.outcome.applied and run.outcome.cancelled
    # What the server took is recorded, so a later publish updates it.
    assert identity.layer_entry(parks, SERVER)["manifest_key"]


def test_a_cancel_between_uploads_cancels_those_already_sent(make_dialog):
    parks, lakes = point_layer("parks"), point_layer("lakes")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyzed = len(server.uploads)

    def cancel_on_the_second():
        if len(server.uploads) == analyzed + 1:
            dialog._publish_task.cancel()

    server.on_upload = cancel_on_the_second
    server.cancelled.clear()
    publish(dialog)
    sent = server.uploads[analyzed:]
    assert len(sent) == 2
    assert server.cancelled == sent
    assert applies(server) == []
    assert identity.layer_entry(parks, SERVER) == {}
    assert identity.layer_entry(lakes, SERVER) == {}


@pytest.mark.parametrize("visibility", ["internal", "public"])
def test_publish_as_new_without_a_map_yet_still_makes_a_new_map_next_time(
    make_dialog, monkeypatch, visibility
):
    # Otherwise the next publish would replace the old map with the new data.
    with monkeypatch.context() as patch:
        patch.setattr(publish_run, "DEADLINE_SECONDS", 0.3)
        parks, server, _ = overwrite_setup(
            make_dialog, publish_module.AS_NEW, ["job-2"]
        )
    (first,) = applies(server)
    (dataset,) = first["datasets"]
    assert dataset["key"] != "parks-key"
    map_key = first["maps"][0]["key"]
    assert map_key != "map-key"
    # The new dataset isn't known to be there, so the project names the old one.
    project = QgsProject.instance()
    assert identity.layer_entry(parks, SERVER)["manifest_key"] == "parks-key"
    assert identity.map_entry(project, SERVER)["manifest_key"] == "map-key"

    # The job finished after QGIS stopped waiting. Analyze and Apply both
    # identify the existing copy, whose sharing may have changed in GeoLens.
    server.stuck.clear()
    copy_id = dataset_id("job-2")
    server.details[copy_id]["visibility"] = visibility

    def answer(manifest):
        response = server.answer(manifest)
        for result in response["results"]:
            if result["dataset_key"] == dataset["key"]:
                result["dataset_id"] = copy_id
                if not manifest["dry_run"]:
                    server.extra[result["job_id"]] = {"dataset_id": copy_id}
        return response

    server.response = answer
    again, _ = make_dialog(server)
    again.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(again)
    publish(again)
    _, retry, resend = applies(server)
    assert retry["maps"][0]["key"] == resend["maps"][0]["key"] == map_key
    assert retry["datasets"][0]["key"] == dataset["key"]
    assert retry["datasets"][0]["visibility"] == "internal"
    assert identity.layer_entry(parks, SERVER)["dataset_id"] == copy_id
    assert identity.map_entry(project, SERVER)["manifest_key"] == map_key


def test_the_result_card_shows_server_text_as_plain_text(qgis_app):
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtWidgets import QLabel

    from geolens_qgis.dialogs.result_card import Card, ResultCard

    card = Card(
        server="work",
        title="Parks",
        visibility="private",
        groups=["<b>staff</b>"],
        datasets=[("<b>O'Brien</b>", None, "failed", "Can't load A & B.")],
        notes=["<img src=x> failed"],
    )
    widget = ResultCard(card)
    shown = {label.text(): label.textFormat() for label in widget.findChildren(QLabel)}
    assert shown["<img src=x> failed"] == Qt.TextFormat.PlainText
    assert shown["<b>O'Brien</b>: failed: Can't load A & B."] == Qt.TextFormat.PlainText
    assert shown[widget.audience_label.text()] == Qt.TextFormat.PlainText
    assert "<b>staff</b>" in widget.audience_label.text()


def test_shift_tab_can_leave_each_result_link(real_qgis, qgis_iface):
    from geolens_qgis.dialogs.result_card import Card, ResultCard

    page = f"{SERVER}/datasets/1"
    card = Card(
        server="work",
        title="Parks",
        link=VIEWER,
        datasets=[("parks", None, "pending", ""), ("lakes", None, "failed", "")],
        removed=[("trails", f"{SERVER}/datasets/2")],
    )
    widget = ResultCard(card)
    widget.show()
    widget.activateWindow()
    widget.link_edit.setFocus()
    QApplication.processEvents()

    def backwards():
        reached = []
        for _ in range(12):
            focus = QApplication.focusWidget()
            assert focus is not None and focus.window() is widget
            QTest.keyClick(focus, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
            current = QApplication.focusWidget()
            if current is widget.link_edit:
                return reached
            if isinstance(current, QLabel) and current is not focus:
                reached.append(current.accessibleName())
        pytest.fail("Shift+Tab did not return to the map link")

    try:
        assert backwards() == ["trails"]
        card.datasets[0] = ("parks", page, "published", "")
        card.updates.changed.emit()
        for _ in range(2):
            assert backwards() == ["trails", "parks: published"]
        card.datasets[0] = ("parks", None, "failed", "")
        card.updates.changed.emit()
        assert backwards() == ["trails"]
    finally:
        widget.close()
        widget.deleteLater()


def test_the_dataset_links_are_reached_with_the_keyboard(real_qgis, qgis_iface):
    from geolens_qgis.dialogs.result_card import Card, ResultCard

    page = f"{SERVER}/datasets/1"
    card = Card(
        server="work",
        title="Parks",
        link=VIEWER,
        datasets=[("<parks>", page, "published", ""), ("lakes", None, "failed", "")],
        removed=[("trails", page)],
    )
    widget = ResultCard(card)
    widget.show()
    widget.activateWindow()
    reached = []
    widget.link_edit.setFocus()
    QApplication.processEvents()
    for _ in range(5):
        assert QApplication.focusWidget() is not None
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        reached.append(QApplication.focusWidget())
    labels = {w.accessibleName() for w in reached if isinstance(w, QLabel)}
    # A dataset without a page has nothing to open.
    assert labels == {"<parks>: published", "trails"}
    widget.deleteLater()


def test_the_dock_client_has_its_own_transport():
    from geolens_qgis.connection import QgisTransport, own_client

    from geolens_qgis.client import GeoLensClient

    transport = QgisTransport("cfg1234")
    client = GeoLensClient(SERVER, "", transport)
    other = own_client(client)
    assert other._opener is not transport
    assert isinstance(other._opener, QgisTransport)
    assert other._opener.authcfg == "cfg1234"
    assert (other.base_url, other.api_key) == (client.base_url, client.api_key)


def failed_job_dock(qgis_iface, server):
    from geolens_qgis.client import GeoLensClient
    from geolens_qgis.dialogs.jobs_dock import Run

    dock = JobsDock(qgis_iface)
    run = Run(title="Parks", server="work", client=GeoLensClient(SERVER, "", server))
    run.status = "finished"
    run.jobs["job-9"] = publish_run.JobState("job-9", "parks", "parks", status="failed")
    dock.runs.append(run)
    dock._refresh()
    dock.select(run, "job-9")
    return dock, run


def test_the_dock_never_shows_a_running_publish_at_100_percent(real_qgis, qgis_iface):
    dock, run = failed_job_dock(qgis_iface, PublishServer())
    run.status = "running"
    run.jobs["job-9"].status = "pending"
    run.progress = 55
    dock._refresh()
    assert dock.tree.topLevelItem(0).text(2) == "55 %"
    run.progress = 100
    dock._refresh()
    top = dock.tree.topLevelItem(0)
    assert top.text(1) == "running" and top.text(2) == ""
    assert top.child(0).text(1) == "queued"
    dock.cleanup()
    dock.deleteLater()


def test_cancel_is_sent_once_while_its_request_is_in_flight(real_qgis, qgis_iface):
    server = PublishServer()
    release = threading.Event()
    # test-wait: the request stays in flight while Cancel is pressed again.
    server.on_cancel = lambda: release.wait(10)
    dock, run = failed_job_dock(qgis_iface, server)
    run.jobs["job-9"].status = "running"
    dock._refresh()
    try:
        dock.cancel_selected()
        assert not dock.cancel_button.isEnabled()
        dock.cancel_selected()
    finally:
        release.set()
    wait_for(lambda: not dock._sending)
    assert server.cancelled == ["job-9"]
    assert not any("Couldn't" in m for m in run.messages)
    dock.cleanup()


def test_the_dock_stops_polling_a_server_that_never_answers(real_qgis, qgis_iface):
    server = PublishServer()
    server.status_error = True
    dock, run = failed_job_dock(qgis_iface, server)
    job = run.jobs["job-9"]
    job.status, job.progress = "running", 0.5
    run.jobs["job-10"] = publish_run.JobState("job-10", "lakes", "lakes", "complete")
    run.outcome = publish_run.Outcome(
        applied=True,
        datasets=[
            publish_run.DatasetOutcome(
                "parks", "parks", "create", publish_run.PENDING, job_id="job-9"
            )
        ],
    )
    dock._refresh()
    assert dock.tree.topLevelItem(0).text(1) == "still being written"
    assert dock.tree.topLevelItem(0).child(0).text(2) == "50 %"
    dock.timer.setInterval(10)
    dock._start_polling()
    wait_for(lambda: not dock.timer.isActive())
    assert run.poll_failures == publish_run.MAX_POLL_FAILURES
    assert "didn't answer" in dock.messages_text(run)
    top = dock.tree.topLevelItem(0)
    assert top.text(1) == top.child(0).text(1) == "unknown"
    assert top.child(0).text(2) == ""
    assert top.child(1).text(1) == "complete"
    assert dock.messages_text(run, job) == "parks: unknown"
    dock.cleanup()


@pytest.mark.parametrize("mode", ["map", "layer"])
def test_the_results_follow_status_checks_stopping_and_recovering(request, mode):
    open_dialog = request.getfixturevalue("make_dialog")
    parks = point_layer("parks")
    server = PublishServer()
    server.status_error = True
    if mode == "layer":
        skip_at_apply(server, {})
    dialog, _ = open_dialog(
        server, mode=mode, layers=[parks] if mode == "layer" else None
    )
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    publish(dialog)
    dock = dialog.jobs
    (run,) = dock.runs
    (job,) = run.jobs.values()
    dock.select(run, job.job_id)
    opened = dock.show_result()
    waiting = dialog.status.text()
    dock.timer.setInterval(10)
    wait_for(lambda: not dock.timer.isActive())
    assert not job.ended and not run.outcome.finished
    if mode == "layer":
        assert identity.unconfirmed(QgsProject.instance(), SERVER) == {
            f"dataset:{job.key}"
        }
    reopened = dock.show_result()
    cards = (dialog.result_card, opened, reopened)
    advice = "Check GeoLens before publishing again"
    for card in cards:
        labels = card.findChildren(QLabel)
        assert any(
            label.accessibleName().startswith("parks: unknown") for label in labels
        )
        assert any(advice in label.text() for label in labels)
    assert advice in dialog.status.text()
    for text in (dock.messages_text(run), *(row.message for row in dialog.messages)):
        assert "still writing" not in text and "once the jobs finish" not in text

    server.status_error = False
    server.stuck.add(job.job_id)
    dock._start_polling()
    wait_for(lambda: job.status == "running")
    assert dialog.status.text() == waiting
    assert "stopped checking" not in dock.messages_text(run)
    assert any(
        label.accessibleName().startswith("parks: still being written")
        for label in opened.findChildren(QLabel)
    )
    server.stuck.clear()
    wait_for(lambda: job.ended)
    assert not identity.unconfirmed(QgsProject.instance(), SERVER)
    for card in cards:
        labels = card.findChildren(QLabel)
        assert any(
            label.accessibleName().startswith("parks: published") for label in labels
        )
        assert all(advice not in label.text() for label in labels)
    if mode == "map":
        assert "Run Analyze and publish again." in dialog.status.text()
    else:
        assert dialog.status.text().startswith("Published to")
    opened.close()
    reopened.close()


def two_connections(qgis_iface):
    """A dock following one job on a server that is down and one that is up."""
    from geolens_qgis.client import GeoLensClient
    from geolens_qgis.dialogs.jobs_dock import Run

    down, up = PublishServer(runs=0), PublishServer(runs=0)
    down.status_error = True
    up.stuck.add("job-1")
    dock = JobsDock(qgis_iface)
    for name, server in (("down", down), ("up", up)):
        run = Run(title=name, server=name, client=GeoLensClient(SERVER, "", server))
        run.status = "finished"
        # Both servers may use the same job id.
        run.jobs["job-1"] = publish_run.JobState("job-1", name, name, status="running")
        dock.runs.append(run)
    dock.timer.setInterval(10)
    return dock, down, up


def test_a_connection_that_fails_hides_no_job_of_another(real_qgis, qgis_iface):
    dock, down, up = two_connections(qgis_iface)
    broken, healthy = dock.runs
    dock._start_polling()
    wait_for(lambda: broken.poll_failures == publish_run.MAX_POLL_FAILURES)
    asked = up.polls["job-1"]
    wait_for(lambda: up.polls["job-1"] > asked)
    assert dock.timer.isActive()
    assert "didn't answer" in dock.messages_text(broken)
    assert "didn't answer" not in dock.messages_text(healthy)
    up.extra["job-1"] = {"retention_paused": {"column": "seen_at", "days": 30}}
    up.stuck.clear()
    wait_for(lambda: healthy.jobs["job-1"].ended)
    child = dock.tree.topLevelItem(1).child(0)
    assert child.text(1) == "complete, row retention paused"
    assert broken.jobs["job-1"].status == "running"
    # Only the connection given up on has an open job left.
    wait_for(lambda: not dock.timer.isActive())
    # The next publish asks it again.
    down.status_error = False
    dock._start_polling()
    wait_for(lambda: broken.jobs["job-1"].status == "complete")
    assert "stopped checking" not in dock.messages_text(broken)
    dock.cleanup()
    dock.deleteLater()


def test_a_connection_that_answers_again_is_still_followed(real_qgis, qgis_iface):
    dock, down, _up = two_connections(qgis_iface)
    broken = dock.runs[0]
    dock.timer.stop()
    dock.poll()
    wait_for(lambda: broken.poll_failures == 1 and not dock._polling)
    down.status_error = False
    dock.poll()
    wait_for(lambda: broken.jobs["job-1"].status == "complete")
    assert broken.poll_failures == 0
    assert broken.messages == []
    dock.cleanup()
    dock.deleteLater()


def test_an_answer_older_than_a_cancel_does_not_stay(real_qgis, qgis_iface):
    server = PublishServer()
    server.job_status["job-9"] = "running"
    dock, run = failed_job_dock(qgis_iface, server)
    job = run.jobs["job-9"]
    job.status = "running"
    asked, release = threading.Event(), threading.Event()

    def slow(request, timeout=0):
        answer = server(request, timeout)
        if request.full_url.endswith("/api/jobs/status/") and not asked.is_set():
            asked.set()
            release.wait(10)
        return answer

    run.client._opener = slow
    dock.timer.setInterval(10)
    try:
        dock._start_polling()
        wait_for(asked.is_set)
        dock.cancel_selected()
        wait_for(lambda: job.status == "cancelled")
        # Ticks without an open job must not end the polling here.
        QTest.qWait(100)
        assert dock.timer.isActive()
    finally:
        release.set()
    wait_for(lambda: not dock.timer.isActive())
    assert job.status == "cancelled"
    dock.cleanup()
    dock.deleteLater()


def test_a_publish_ending_after_the_dock_is_gone_still_writes_its_keys(
    make_dialog,
):
    from qgis.PyQt import sip

    parks = point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    server.stuck.add("job-2")
    dialog.publish()
    dock = dialog.jobs
    wait_for(lambda: dock.runs and dock.runs[0].jobs)
    task = dialog._publish_task
    finished = []
    task.taskCompleted.connect(lambda: finished.append(True))
    task.taskTerminated.connect(lambda: finished.append(True))
    sip.delete(dock)
    server.stuck.clear()
    wait_for(lambda: finished)
    QTest.qWait(50)
    assert identity.layer_entry(parks, SERVER)["manifest_key"]


def test_sharing_is_sent_after_a_publish_that_left_the_map_unwritten(
    make_dialog, monkeypatch
):
    # The data took the new level but the map kept the old one, so narrowing
    # again must still be sent.
    monkeypatch.setattr(publish_run, "DEADLINE_SECONDS", 0.3)
    point_layer("parks")
    server = PublishServer(prior={"id": MAP_ID, "visibility": "private", "groups": []})
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData("internal"))
    run_analyze(dialog)
    server.stuck.add("job-2")
    publish(dialog)
    assert not dialog.jobs.runs[0].outcome.map_written
    server.stuck.clear()
    before = len(applies(server))
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData("private"))
    run_analyze(dialog)
    publish(dialog)
    new = applies(server)[before:]
    assert [d.get("visibility") for d in new[0]["datasets"]] == ["private"]
    # The map was never made internal, so it is left as it is.
    assert server.prior["visibility"] == "private"


def test_the_jobs_dock_gets_its_own_client(make_dialog):
    point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    publish(dialog)
    (run,) = dialog.jobs.runs
    assert run.client is not dialog.connection.client
    assert run.client.base_url == dialog.connection.client.base_url


def private_map_republish(make_dialog, **kwargs):
    point_layer("parks")
    server = PublishServer(prior={"id": MAP_ID, "visibility": "private", "groups": []})
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    dialog, _ = make_dialog(server, **kwargs)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    return dialog, server


def choose(dialog, level):
    dialog.sharing_combo.setCurrentIndex(dialog.sharing_combo.findData(level))


def test_a_dialog_opened_while_a_publish_runs_waits_and_sends_what_it_shows(
    make_dialog,
):
    first, server = private_map_republish(make_dialog)
    choose(first, "internal")
    run_analyze(first)
    server.stuck.add("job-2")
    first.publish()
    wait_for(lambda: first.jobs.runs and first.jobs.runs[0].jobs)
    first.done(0)
    second, _ = make_dialog(server, jobs=first.jobs)
    second.overwrite_prompt = lambda info: publish_module.CONTINUE
    assert second.sharing_combo.currentData() == "private"
    run_analyze(second)
    assert not second.publish_allowed()
    assert not second.publish_button.isEnabled()
    assert "still running" in second.publish_button.toolTip()
    server.stuck.clear()
    wait_for(lambda: first.jobs.runs[0].status != "running")
    assert server.prior["visibility"] == "internal"
    assert second.publish_button.isEnabled()
    before = len(applies(server))
    run_analyze(second)
    publish(second)
    new = applies(server)[before:]
    assert new[-1]["maps"][0].get("visibility") == "private"
    assert server.prior["visibility"] == "private"


def test_a_waiting_dialog_stops_if_the_other_apply_loses_its_reply(make_dialog):
    first, server = private_map_republish(make_dialog)
    choose(first, "internal")
    run_analyze(first)
    sent, release = threading.Event(), threading.Event()

    def lose_reply(manifest):
        if manifest["dry_run"]:
            return server.answer(manifest)
        sent.set()
        release.wait(20)  # test-wait: Analyze before the first request reaches its key.
        raise OSError("Connection reset by peer")

    server.response = lose_reply
    first.publish()
    try:
        wait_for(sent.is_set)
        second, _ = make_dialog(server, jobs=first.jobs)
        run_analyze(second)
        assert "still running" in second.publish_button.toolTip()
        assert not second.publish_button.isEnabled()
    finally:
        release.set()
    wait_for(lambda: first.jobs.runs[0].status != "running")
    assert not second.publish_allowed()
    assert not second.publish_button.isEnabled()
    assert "Wait and run Analyze again" in second.messages[0].message
    assert len(applies(server)) == 1


def test_sharing_is_sent_after_an_apply_whose_answer_was_lost(make_dialog):
    dialog, server = private_map_republish(make_dialog)
    choose(dialog, "internal")
    run_analyze(dialog)
    answer = server.response

    def applied_then_dropped(manifest):
        response = answer(manifest)
        if manifest["dry_run"]:
            return response
        # The upload completed despite the lost reply. The retry finds the
        # dataset under the same key and can read its current sharing.
        (created,) = response["results"]
        key = created["dataset_key"]
        existing = dataset_id(created["job_id"])

        def update(entry, job_id):
            if entry["key"] != key:
                return {}
            server.extra[job_id] = {"dataset_id": existing}
            return {"action": "update", "dataset_id": existing}

        def after_create(retry):
            response = answer(retry)
            if retry["dry_run"]:
                for result in response["results"]:
                    if result["dataset_key"] == key:
                        result.update(action="update", dataset_id=existing)
            return response

        server.dataset_override = update
        server.response = after_create
        server.prior = {**server.prior, "visibility": "internal"}
        raise OSError("Connection reset by peer")

    server.response = applied_then_dropped
    publish(dialog)
    assert not dialog.jobs.runs[0].outcome.applied
    (existing,) = server.details
    assert server.details[existing]["visibility"] == "internal"
    before = len(applies(server))
    choose(dialog, "private")
    run_analyze(dialog)
    publish(dialog)
    new = applies(server)[before:]
    assert new[0]["datasets"][0]["key"] == applies(server)[0]["datasets"][0]["key"]
    assert [d.get("visibility") for d in new[0]["datasets"]] == ["private"]
    assert server.details[existing]["visibility"] == "private"
    assert new[-1]["maps"][0].get("visibility") == "private"
    assert server.prior["visibility"] == "private"


def test_a_dataset_an_earlier_publish_left_wider_than_the_map_is_narrowed(
    make_dialog,
):
    # A publish that wrote the data but not the map left the dataset internal
    # under a private map; publishing at the map's level narrows it again.
    parks = point_layer("parks")
    identity.record_layer(
        parks,
        SERVER,
        {
            "manifest_key": "parks-key",
            "dataset_id": "id-parks-key",
            "sent": {"visibility": "internal"},
            "visibility": "internal",
        },
    )
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": "private", "groups": []})
    server.details["id-parks-key"] = {"visibility": "internal", "groups": []}
    dialog, _ = make_dialog(server)
    assert dialog.sharing_combo.currentData() == "private"
    run_analyze(dialog)
    (entry,) = server.manifests[-1]["datasets"]
    assert entry.get("visibility") == "private"
    assert "visibility" not in server.manifests[-1]["maps"][0]


def republish_with_dataset(
    make_dialog, server_state, recorded, sent, map_level="private"
):
    """A map at `map_level` whose parks dataset this project last published at
    `recorded` (sending `sent`), now at `server_state` on the server."""
    parks = point_layer("parks")
    identity.record_layer(
        parks,
        SERVER,
        {
            "manifest_key": "parks-key",
            "dataset_id": "id-parks-key",
            "sent": sent,
            "visibility": recorded,
        },
    )
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": map_level},
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": map_level, "groups": []})
    server.details["id-parks-key"] = server_state
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    return dialog, server


def sent_dataset(server):
    (entry,) = server.manifests[-1]["datasets"]
    return {name: entry[name] for name in ("visibility", "groups") if name in entry}


def test_data_shared_more_widely_in_geolens_is_narrowed_to_the_level_shown(
    make_dialog,
):
    dialog, server = republish_with_dataset(
        make_dialog, {"visibility": "internal", "groups": []}, "private", {}
    )
    assert dialog.sharing_combo.currentData() == "private"
    run_analyze(dialog)
    assert sent_dataset(server)["visibility"] == "private"
    assert "A056" not in [m.code for m in dialog.messages]


def test_data_shared_more_narrowly_in_geolens_is_kept_and_listed(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "private", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    assert sent_dataset(server) == {}
    (kept,) = [m for m in dialog.messages if m.code == "A056"]
    assert kept.message == (
        "Kept narrower sharing set in GeoLens: parks. "
        "The rest of your organization won't see it."
    )
    assert kept.severity == "warning"
    assert kept.action == analyze.FIX_SHARING


def test_a_group_removed_in_geolens_is_kept_off_and_named(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "private", "groups": []},
        "restricted",
        {"visibility": "private", "groups": [GROUP]},
    )
    dialog.groups_list.item(0).setCheckState(Qt.CheckState.Checked)
    run_analyze(dialog)
    assert sent_dataset(server) == {}
    (kept,) = [m for m in dialog.messages if m.code == "A056"]
    assert kept.message == (
        "Kept narrower sharing set in GeoLens: parks. "
        "These groups won't see it: Parks staff."
    )
    assert kept.action == analyze.FIX_SHARING


def test_a_public_level_geolens_fell_back_from_is_not_sent_again(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "public"},
        map_level="internal",
    )
    assert dialog.sharing_combo.currentData() == "internal"
    run_analyze(dialog)
    assert sent_dataset(server).get("visibility") != "public"


HIDDEN = "f00dfeed-0000-4000-8000-000000000001"


def test_groups_the_publisher_isnt_in_are_removed_when_narrowing(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "restricted", "groups": [{"id": GROUP}, {"id": HIDDEN}]},
        "restricted",
        {},
    )
    run_analyze(dialog)
    # GeoLens removes any group an entry leaves off, the publisher's or not.
    assert sent_dataset(server) == {"visibility": "private", "groups": []}


def shown(level, groups=None):
    return Sharing(level=level, groups=groups, changed=True)


def test_a_publisher_in_no_group_still_removes_the_groups_of_a_private_item():
    sent, kept = item_sharing(
        ("restricted", frozenset({HIDDEN})), ("restricted",), {}, shown("private")
    )
    assert sent.fields() == {"visibility": "private", "groups": []}
    assert not kept


def test_a_group_the_dialog_loaded_and_geolens_removed_is_not_added_back():
    current = ("private", frozenset())
    sent, kept = item_sharing(
        current, ("restricted",), None, shown("private", [GROUP]), frozenset({GROUP})
    )
    assert (sent.fields(), kept) == ({}, True)
    sent, kept = item_sharing(current, ("restricted",), None, shown("private", [GROUP]))
    assert sent.fields() == {"visibility": "private", "groups": [GROUP]}


def test_a_group_added_in_the_dialog_is_sent_without_one_removed_in_geolens():
    added = "0dd0dd00-0000-4000-8000-000000000002"
    shown_now = shown("private", [GROUP, added])
    current = ("private", frozenset())
    sent, kept = item_sharing(
        current,
        ("restricted",),
        {"visibility": "private", "groups": [GROUP]},
        shown_now,
    )
    assert sent.fields() == {"visibility": "private", "groups": [added]}
    assert kept
    row = publish_module.kept_message(
        "parks", current, shown_now, sent, {GROUP: "Parks staff", added: "Rangers"}
    )
    assert row.message.endswith("These groups won't see it: Parks staff.")


def test_narrowing_leaves_off_a_group_removed_in_geolens():
    sent, kept = item_sharing(
        ("restricted", frozenset({HIDDEN})),
        ("restricted",),
        {"visibility": "private", "groups": [GROUP]},
        shown("private", [GROUP]),
    )
    assert sent.fields() == {"visibility": "private", "groups": []}
    assert kept


def test_restricted_and_private_are_the_same_known_level():
    sent, kept = item_sharing(
        ("restricted", frozenset({GROUP})), ("private",), {}, shown("internal", [])
    )
    assert sent.fields() == {"visibility": "internal", "groups": []}
    assert not kept


def test_a_malformed_answer_to_the_sharing_read_keeps_analyzes_decision(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)

    def malform():
        server.details["id-parks-key"] = {"visibility": "public", "groups": 7}

    server.on_upload = malform
    publish(dialog)
    first, *_ = applies(server)
    assert [d.get("visibility") for d in first["datasets"]] == ["internal"]
    wait_for(lambda: dialog.jobs.runs[0].status != "running")
    assert dialog.jobs.runs[0].status == "finished"


def test_a_map_widened_in_geolens_after_the_dialog_opened_is_narrowed(make_dialog):
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": "internal"},
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": "internal", "groups": []})
    dialog, _ = make_dialog(server)
    server.prior = {**server.prior, "visibility": "public"}
    run_analyze(dialog)
    assert server.manifests[-1]["maps"][0].get("visibility") == "internal"


def test_a_cancel_during_a_failed_sharing_read_cancels_the_uploads(
    make_dialog, monkeypatch
):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    analyzed = len(server.uploads)

    read = publish_module.read_sharing

    def cancel_and_fail(*args):
        if len(server.uploads) == analyzed:
            return read(*args)
        dialog._publish_task.cancel()
        raise TypeError("malformed")

    monkeypatch.setattr(publish_module, "read_sharing", cancel_and_fail)
    server.cancelled.clear()
    publish(dialog)
    assert applies(server) == []
    assert server.cancelled == server.uploads[analyzed:] != []


def test_a_group_removed_from_the_map_after_the_dialog_opened_stays_off(
    make_dialog,
):
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": "restricted"},
    )
    server = PublishServer(
        prior={"id": MAP_ID, "visibility": "restricted", "groups": [{"id": GROUP}]}
    )
    dialog, _ = make_dialog(server)
    assert dialog.chosen_groups() == [GROUP]
    server.prior = {**server.prior, "visibility": "private", "groups": []}
    run_analyze(dialog)
    map_entry = server.manifests[-1]["maps"][0]
    assert "groups" not in map_entry and "visibility" not in map_entry
    (kept,) = [m for m in dialog.messages if m.code == "A056"]
    assert kept.message.endswith("These groups won't see it: Parks staff.")


def test_sharing_is_read_again_just_before_the_apply(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    assert sent_dataset(server) == {"visibility": "internal"}

    def widen():
        server.details["id-parks-key"] = {"visibility": "public", "groups": []}
        server.prior = {**server.prior, "visibility": "public"}

    server.on_upload = widen
    publish(dialog)
    first = applies(server)[0]
    assert [d.get("visibility") for d in first["datasets"]] == ["internal"]
    assert applies(server)[-1]["maps"][0].get("visibility") == "internal"


def test_sharing_narrowed_in_geolens_during_the_publish_is_kept_and_listed(
    make_dialog,
):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    dialog.name_edit.setText("Parks map")
    run_analyze(dialog)
    assert "A056" not in [m.code for m in dialog.messages]

    def narrow():
        server.details["id-parks-key"] = {"visibility": "private", "groups": []}
        server.prior = {**server.prior, "visibility": "private"}
        server.map_visibility = "private"

    server.on_upload = narrow
    publish(dialog)
    wait_for(lambda: dialog.jobs.runs[0].status != "running")
    apply = applies(server)[0]
    assert "visibility" not in apply["datasets"][0]
    assert "visibility" not in apply["maps"][0]
    kept = [m.message for m in dialog.messages if m.code == "A056"]
    who = "The rest of your organization won't see it."
    assert kept == [
        f"Kept narrower sharing set in GeoLens: parks. {who}",
        f"Kept narrower sharing set in GeoLens: Parks map. {who}",
    ]
    assert dialog.result_card.audience_label.text() == (
        "The owner and GeoLens administrators can open it."
    )


def test_a_copy_of_the_project_cant_publish_the_same_map_meanwhile(make_dialog):
    first, server = private_map_republish(make_dialog)
    choose(first, "internal")
    run_analyze(first)
    server.stuck.add("job-2")
    first.publish()
    wait_for(lambda: first.jobs.runs and first.jobs.runs[0].jobs)
    first.done(0)
    # Opening a copy clears this project; the copy holds the same map keys.
    QgsProject.instance().clear()
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(), SERVER, {"manifest_key": "map-key", "map_id": MAP_ID}
    )
    second, _ = make_dialog(server, jobs=first.jobs)
    choose(second, "internal")
    run_analyze(second)
    assert not second.publish_allowed()
    assert "still running" in second.publish_button.toolTip()
    server.stuck.clear()
    wait_for(lambda: first.jobs.runs[0].status != "running")


def test_an_unreadable_job_status_is_polled_again(make_dialog):
    point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    server.bad_status = 1
    publish(dialog)
    wait_for(lambda: dialog.jobs.runs[0].status != "running")
    (run,) = dialog.jobs.runs
    assert run.status == "finished"
    assert len(applies(server)) == 2


def test_a_dataset_the_read_before_the_apply_cant_see_keeps_analyzes_decision(
    make_dialog,
):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "private", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    assert sent_dataset(server) == {}

    def gone():
        server.details.pop("id-parks-key", None)

    server.on_upload = gone
    publish(dialog)
    assert "visibility" not in applies(server)[0]["datasets"][0]


def test_a_failed_read_at_publish_keeps_analyzes_map_decision(make_dialog):
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": "internal"},
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": "internal", "groups": []})
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    server.prior = {**server.prior, "visibility": "private"}
    run_analyze(dialog)
    assert "visibility" not in server.manifests[-1]["maps"][0]
    server.detail_error = True
    publish(dialog)
    assert "visibility" not in applies(server)[0]["maps"][0]


def test_a_group_a_dataset_had_at_load_and_lost_is_not_added_back(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "restricted", "groups": [{"id": GROUP}]},
        "restricted",
        {},
        map_level="restricted",
    )
    dialog.groups_list.item(0).setCheckState(Qt.CheckState.Checked)
    server.details["id-parks-key"] = {"visibility": "private", "groups": []}
    run_analyze(dialog)
    assert sent_dataset(server) == {}
    assert [m.code for m in dialog.messages].count("A056") == 1


def test_changing_the_map_layers_after_analyze_needs_a_new_analyze(make_dialog):
    point_layer("parks"), point_layer("lakes")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    assert dialog.publish_allowed()
    next(iter(dialog.in_map.values())).setChecked(False)
    assert not dialog.publish_allowed()
    assert dialog.publish_button.toolTip() == "Run Analyze first."


def test_a_level_the_dialog_filled_in_doesnt_undo_a_narrowing_in_geolens(
    make_dialog,
):
    # The project last published the map internal; GeoLens shows it public.
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": "internal"},
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": "public", "groups": []})
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    assert dialog.sharing_combo.currentData() == "public"
    run_analyze(dialog)

    def narrow():
        server.prior = {**server.prior, "visibility": "internal"}

    server.on_upload = narrow
    publish(dialog)
    assert "visibility" not in applies(server)[0]["maps"][0]
    assert any(m.code == "A056" for m in dialog.messages)


def test_a_read_that_is_partly_malformed_still_keeps_what_it_read(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    assert sent_dataset(server) == {"visibility": "internal"}

    def narrow_and_garble():
        server.details["id-parks-key"] = {"visibility": "private", "groups": []}
        server.prior = {**server.prior, "groups": 7}

    server.on_upload = narrow_and_garble
    publish(dialog)
    assert "visibility" not in applies(server)[0]["datasets"][0]
    kept = [m.layer for m in dialog.messages if m.code == "A056"]
    assert kept == ["parks"]


@pytest.mark.parametrize("mode", ["map", "layer"])
def test_a_cancel_while_waiting_keeps_the_statuses_already_seen(make_dialog, mode):
    layers = [point_layer("parks"), point_layer("lakes")]
    server = PublishServer()
    dialog, _ = make_dialog(
        server, mode=mode, layers=layers if mode == "layer" else None
    )
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    server.job_status["job-3"] = "failed"
    server.stuck.add("job-4")
    dialog.publish()
    wait_for(
        lambda: dialog.jobs.runs
        and "job-3" in dialog.jobs.runs[0].jobs
        and dialog.jobs.runs[0].jobs["job-3"].status == "failed"
    )
    dialog._publish_task.cancel()
    settle(dialog)
    states = {d.job_id: d.state for d in dialog.jobs.runs[0].outcome.datasets}
    assert states == {"job-3": publish_run.FAILED, "job-4": publish_run.PENDING}
    if mode == "map":
        assert "the map wasn't updated" in dialog.status.text()
    else:
        assert "Check GeoLens Jobs" in dialog.status.text()
        assert "See Messages." in dialog.status.text()
        assert any(row.severity == analyze.ERROR for row in dialog.messages)


def waiting_map_publish(make_dialog):
    """A public map narrowed to internal by a publish whose new dataset's job
    runs until released."""
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": "public"},
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": "public", "groups": []})
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    choose(dialog, "internal")
    run_analyze(dialog)
    server.stuck.add("job-2")
    dialog.publish()
    wait_for(lambda: dialog.jobs.runs and dialog.jobs.runs[0].jobs)
    return dialog, server


def test_the_map_sent_again_keeps_a_level_narrowed_while_the_jobs_ran(make_dialog):
    dialog, server = waiting_map_publish(make_dialog)
    assert applies(server)[0]["maps"][0]["visibility"] == "internal"
    server.prior = {**server.prior, "visibility": "private"}
    server.stuck.clear()
    settle(dialog)
    first, again = applies(server)
    assert "visibility" not in again["maps"][0]
    assert any(m.code == "A056" for m in dialog.messages)


def test_the_map_isnt_sent_again_when_its_sharing_cant_be_read(make_dialog):
    dialog, server = waiting_map_publish(make_dialog)
    server.detail_error = True
    server.stuck.clear()
    settle(dialog)
    assert len(applies(server)) == 1
    assert dialog.jobs.runs[0].outcome.error is None
    assert dialog.jobs.runs[0].outcome.map_waiting.startswith(
        "GeoLens didn't say who can open the map"
    )


def test_a_cancel_during_an_unanswered_apply_leaves_the_uploads(make_dialog):
    point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyzed = len(server.uploads)
    answer = server.response

    def cancel_then_reset(manifest):
        if not manifest["dry_run"]:
            dialog._publish_task.cancel()
            raise ConnectionResetError("reset")
        return answer(manifest)

    server.response = cancel_then_reset
    server.cancelled.clear()
    publish(dialog)
    assert server.uploads[analyzed:]
    # GeoLens may have taken them, so they aren't cancelled.
    assert server.cancelled == []
    assert dialog.status.text().startswith("GeoLens didn't confirm the publish")


def test_a_dataset_narrowed_before_the_dialog_opened_isnt_widened_to_a_new_level(
    make_dialog,
):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "private", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    choose(dialog, "public")
    run_analyze(dialog)
    assert sent_dataset(server) == {}
    assert [m.layer for m in dialog.messages if m.code == "A056"] == ["parks"]


def test_narrowing_the_map_doesnt_widen_a_dataset_narrowed_in_geolens(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "private", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="public",
    )
    choose(dialog, "internal")
    run_analyze(dialog)
    assert sent_dataset(server) == {}
    assert [m.layer for m in dialog.messages if m.code == "A056"] == ["parks"]


def test_in_layer_mode_the_level_shown_for_the_dataset_can_be_widened(make_dialog):
    parks = point_layer("parks")
    identity.record_layer(
        parks,
        SERVER,
        {
            "manifest_key": "parks-key",
            "dataset_id": "id-parks-key",
            "sent": {"visibility": "internal"},
            "visibility": "internal",
        },
    )
    server = PublishServer()
    server.details["id-parks-key"] = {"visibility": "private", "groups": []}
    dialog, _ = make_dialog(server, mode="layer", layers=[parks])
    assert dialog.sharing_combo.currentData() == "private"
    choose(dialog, "internal")
    run_analyze(dialog)
    assert sent_dataset(server)["visibility"] == "internal"
    assert "A056" not in [m.code for m in dialog.messages]


ANALYZE_STOPPED = (
    "GeoLens didn't say who can open the published items, so Analyze stopped."
)


def test_analyze_stops_when_it_cant_read_sharing(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    server.detail_error = True
    run_analyze(dialog)
    (row,) = dialog.messages
    assert (row.severity, row.message) == ("error", ANALYZE_STOPPED)
    assert server.manifests == []
    assert not dialog.publish_allowed()


@pytest.mark.parametrize(
    "detail",
    [
        {"visibility": "private", "groups": 7},
        {"groups": []},
        {"visibility": "", "groups": []},
        {"visibility": "everyone", "groups": []},
        {"visibility": "restricted", "groups": False},
        {"visibility": "restricted", "groups": [{"name": "Parks staff"}]},
        {"visibility": "restricted", "groups": [{"id": ""}]},
    ],
)
def test_analyze_stops_on_a_detail_whose_sharing_cant_be_read(make_dialog, detail):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    server.details["id-parks-key"] = detail
    run_analyze(dialog)
    assert [m.message for m in dialog.messages] == [ANALYZE_STOPPED]
    assert server.manifests == []


def test_the_map_sent_again_doesnt_wait_on_a_dataset_read(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    server.stuck.add("job-2")
    dialog.publish()
    wait_for(lambda: dialog.jobs.runs and dialog.jobs.runs[0].jobs)
    server.dataset_detail_error = True
    server.stuck.clear()
    settle(dialog)
    wait_for(lambda: dialog.jobs.runs[0].status != "running")
    assert len(applies(server)) == 2


def test_the_map_isnt_sent_again_when_geolens_no_longer_shows_it(make_dialog):
    dialog, server = waiting_map_publish(make_dialog)
    server.prior = None
    server.stuck.clear()
    settle(dialog)
    assert len(applies(server)) == 1
    assert dialog.jobs.runs[0].outcome.map_waiting.startswith(
        "GeoLens didn't say who can open the map"
    )


def test_a_layer_choice_changed_during_analyze_needs_a_new_analyze(make_dialog):
    point_layer("parks"), point_layer("lakes")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    dialog.analyze()
    next(iter(dialog.in_map.values())).setChecked(False)
    settle(dialog)
    assert not dialog.publish_allowed()


def test_restyling_a_layer_after_analyze_needs_a_new_analyze(make_dialog):
    parks = point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    assert dialog.publish_allowed()
    parks.setRenderer(parks.renderer().clone())
    assert not dialog.publish_allowed()


def test_a_refresh_that_fails_partway_changes_nothing(make_dialog, monkeypatch):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    decide = publish_module.item_sharing

    def fail_on_the_map(current, known, sent, *rest):
        if sent is None:
            raise TypeError("map decision failed")
        return decide(current, known, sent, *rest)

    def narrow():
        server.details["id-parks-key"] = {"visibility": "private", "groups": []}
        monkeypatch.setattr(publish_module, "item_sharing", fail_on_the_map)

    server.on_upload = narrow
    publish(dialog)
    assert applies(server)[0]["datasets"][0].get("visibility") == "internal"


def test_an_item_the_refresh_skips_keeps_its_analyze_row(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "private", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    assert [m.layer for m in dialog.messages if m.code == "A056"] == ["parks"]

    def gone():
        server.details.pop("id-parks-key", None)

    server.on_upload = gone
    publish(dialog)
    assert [m.layer for m in dialog.messages if m.code == "A056"] == ["parks"]


def narrower_dataset_kept_at_analyze(make_dialog):
    """Parks, last published internal and private in GeoLens, kept with A056
    by Analyze."""
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "private", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    assert [m.layer for m in dialog.messages if m.code == "A056"] == ["parks"]
    return dialog, server


@pytest.mark.parametrize("when", ["analyze", "upload", "waiting", "unread"])
def test_a_private_layer_never_reaches_the_map_thumbnail(make_dialog, when):
    if when == "analyze":
        dialog, server = narrower_dataset_kept_at_analyze(make_dialog)
    else:
        dialog, server = republish_with_dataset(
            make_dialog,
            {"visibility": "internal", "groups": []},
            "internal",
            {"visibility": "internal"},
            map_level="internal",
        )
        run_analyze(dialog)

    def narrow():
        server.details["id-parks-key"] = {"visibility": "private"}
        if when == "unread":
            server.dataset_detail_error = True

    if when == "waiting":
        server.stuck.add("job-2")
        dialog.publish()
        wait_for(lambda: dialog.jobs.runs and dialog.jobs.runs[0].jobs)
        narrow()
        server.stuck.clear()
        settle(dialog)
    else:
        server.on_upload = narrow
        publish(dialog)
    first, again = applies(server)
    assert ("thumbnail" in first["maps"][0]) == (when == "waiting")
    assert "datasets" not in again and "thumbnail" not in again["maps"][0]


@pytest.mark.parametrize("change", ["private", "failed"])
def test_map_retry_omits_the_thumbnail_of_new_uploads(make_dialog, change):
    point_layer("parks")
    point_layer("lakes")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    choose(dialog, "internal")
    run_analyze(dialog)
    if change == "private":
        server.stuck.add("job-4")
        dialog.publish()
        wait_for(
            lambda: dialog.jobs.runs
            and "job-3" in dialog.jobs.runs[0].jobs
            and dialog.jobs.runs[0].jobs["job-3"].status == "complete"
        )
        server.details[dataset_id("job-3")]["visibility"] = "private"
        server.stuck.clear()
        settle(dialog)
    else:
        server.job_status["job-3"] = "failed"
        publish(dialog)

    first, again = applies(server)
    original = first["maps"][0]
    assert original["thumbnail"].startswith("data:image/")
    assert len(original["layers"]) == 2
    keys = {d["sources"][0]["uri"]: d["key"] for d in first["datasets"]}
    expected = {keys["upload:job-4"]}
    if change == "private":
        expected.add(keys["upload:job-3"])
    assert {layer["dataset_key"] for layer in again["maps"][0]["layers"]} == expected
    assert "datasets" not in again and "thumbnail" not in again["maps"][0]


def kept_layers(dialog):
    return [m.layer for m in dialog.messages if m.code == "A056"]


def test_a_dataset_garbled_before_the_apply_keeps_its_decision_and_row(make_dialog):
    dialog, server = narrower_dataset_kept_at_analyze(make_dialog)

    def garble():
        server.details["id-parks-key"] = {"visibility": "public", "groups": 7}

    server.on_upload = garble
    publish(dialog)
    assert "visibility" not in applies(server)[0]["datasets"][0]
    assert kept_layers(dialog) == ["parks"]


def test_a_failed_read_before_the_apply_keeps_analyzes_rows(make_dialog):
    dialog, server = narrower_dataset_kept_at_analyze(make_dialog)

    def fail():
        server.detail_error = True

    server.on_upload = fail
    publish(dialog)
    assert "visibility" not in applies(server)[0]["datasets"][0]
    assert kept_layers(dialog) == ["parks"]


def test_a_map_the_read_before_the_apply_cant_see_keeps_its_row(make_dialog):
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": "internal"},
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": "internal", "groups": []})
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    dialog.name_edit.setText("Parks map")
    server.prior = {**server.prior, "visibility": "private"}
    run_analyze(dialog)
    assert kept_layers(dialog) == ["Parks map"]

    def gone():
        server.prior = None

    server.on_upload = gone
    publish(dialog)
    assert "visibility" not in applies(server)[0]["maps"][0]
    assert "Parks map" in kept_layers(dialog)


def test_analyze_reports_refused_credentials_from_a_sharing_read(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    server.detail_error = True
    server.detail_status = 401
    run_analyze(dialog)
    assert [m.code for m in dialog.messages] == ["A001"]


def test_analyze_logs_why_it_couldnt_read_sharing(make_dialog, monkeypatch):
    logged = []
    monkeypatch.setattr(
        publish_module.QgsMessageLog,
        "logMessage",
        lambda message, *args, **kwargs: logged.append(message),
    )
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    server.detail_error = True
    run_analyze(dialog)
    assert any("couldn't read sharing" in m and "HTTP 503" in m for m in logged)


def test_a_garbled_read_at_publish_keeps_analyzes_reading(make_dialog):
    dialog, server = narrower_dataset_kept_at_analyze(make_dialog)
    server.details["id-parks-key"] = {"visibility": "public", "groups": 7}
    publish(dialog)
    assert "visibility" not in applies(server)[0]["datasets"][0]
    assert kept_layers(dialog) == ["parks"]


def test_a_detail_without_groups_is_read_as_no_groups(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal"},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    run_analyze(dialog)
    assert sent_dataset(server) == {"visibility": "internal"}


@pytest.mark.parametrize(
    "body",
    [
        {"jobs": [None]},
        {"jobs": [{}]},
        {"jobs": []},
        {"jobs": [{"id": "job-8", "status": "running"}]},
    ],
)
def test_a_job_status_batch_saying_nothing_usable_is_a_failed_poll(body):
    from geolens_qgis.client import GeoLensClient, GeoLensError

    server = PublishServer()
    server.status_body = body
    client = GeoLensClient(SERVER, "", server)
    with pytest.raises(GeoLensError):
        client.job_statuses(["job-9"])
    server.status_body = {"jobs": [{"id": "job-9", "status": "running"}, None]}
    assert [job["id"] for job in client.job_statuses(["job-9", "job-8"])] == ["job-9"]


def published_two_layer_map(make_dialog):
    point_layer("parks"), point_layer("lakes")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": "internal"},
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": "internal", "groups": []})
    dialog, _ = make_dialog(server)
    return dialog, server


def publish_after_a_side_file(
    make_dialog, tmp_path, monkeypatch, mode, after_planning, add
):
    """Analyze a vector layer and a GeoTIFF, then publish them with `add` run
    just before Publish plans its export, or just after."""
    point_layer("parks")
    path = tmp_path / "terrain.tif"
    QgsProject.instance().addMapLayer(geotiff(path))
    dialog, server = make_dialog(PublishServer(), mode)
    dialog.sharing_combo.setCurrentIndex(0)
    run_analyze(dialog)
    assert len(server.manifests[-1]["datasets"]) == 2

    if after_planning:
        plan_export = publish_module.plan_export

        def plan_then_change(*args):
            plan = plan_export(*args)
            assert len(plan.to_export) == 2
            add(path)
            return plan

        with monkeypatch.context() as patch:
            patch.setattr(publish_module, "plan_export", plan_then_change)
            publish(dialog)
    else:
        add(path)
        publish(dialog)
    return dialog, server


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize("after_planning", [False, True])
def test_sidecar_after_analyze_requires_a_new_check(
    make_dialog, tmp_path, monkeypatch, mode, after_planning
):
    dialog, server = publish_after_a_side_file(
        make_dialog, tmp_path, monkeypatch, mode, after_planning, add_no_data
    )
    assert applies(server) == []
    # Analyze uploaded both layers to check them, and Publish nothing.
    assert server.uploads == ["job-1", "job-2"]
    assert not dialog.jobs.runs
    assert not dialog.publish_allowed()
    assert dialog.tabs.currentWidget() is dialog.messages_tab
    assert dialog.messages[0].code == "A099"
    assert "Run Analyze again." in dialog.messages_table.item(0, 3).text()
    assert any(
        m.code == "A030" and m.layer == "terrain" and "sidecar" in m.message
        for m in dialog.messages
    )

    run_analyze(dialog)
    assert any(m.code == "A030" for m in dialog.messages)
    publish(dialog)
    assert [d["title"] for d in applies(server)[0]["datasets"]] == ["parks"]


@pytest.mark.parametrize("mode", ["map", "layer"])
@pytest.mark.parametrize("after_planning", [False, True])
def test_statistics_saved_after_analyze_need_no_new_check(
    make_dialog, tmp_path, monkeypatch, mode, after_planning
):
    dialog, server = publish_after_a_side_file(
        make_dialog, tmp_path, monkeypatch, mode, after_planning, save_statistics
    )
    titles = [d["title"] for d in applies(server)[0]["datasets"]]
    assert sorted(titles) == ["parks", "terrain"]
    assert not any(m.code in ("A030", "A099") for m in dialog.messages)


def test_an_unchanged_raster_repeats_its_entry(make_dialog, tmp_path):
    # GeoLens skips an entry equal to the one it last applied, apart from an
    # omitted publication, and a publish key may not replace a raster.
    path = tmp_path / "terrain.tif"
    QgsProject.instance().addMapLayer(geotiff(path))
    server = PublishServer()
    server.document["server"]["version"] = "1.38.0"
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    publish(dialog)
    (first,) = applies(server)[0]["datasets"]
    # As QGIS does when it draws the layer or closes the project.
    save_statistics(path)
    run_analyze(dialog)
    (second,) = server.manifests[-1]["datasets"]
    assert "publication" not in second
    for entry in (first, second):
        entry.pop("publication", None)
        entry["sources"][0].pop("uri")
    assert second == first


def test_unchecking_a_layer_after_continue_publishes_nothing(make_dialog):
    dialog, server = published_two_layer_map(make_dialog)
    run_analyze(dialog)

    def change_then_continue(info):
        list(dialog.in_map.values())[1].setChecked(False)
        return publish_module.CONTINUE

    dialog.overwrite_prompt = change_then_continue
    dialog.publish()
    settle(dialog)
    assert applies(server) == []
    assert dialog.messages[0].message.startswith("The layers changed after Analyze")
    assert not dialog.publish_allowed()


def test_a_layer_linked_by_another_publish_after_analyze_publishes_nothing(
    make_dialog,
):
    dialog, server = published_two_layer_map(make_dialog)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    # Another dialog's publish of the same project's layer ended meanwhile.
    identity.record_layer(
        dialog.layers[0], SERVER, {"manifest_key": "other-key", "dataset_id": "x"}
    )
    dialog.publish()
    settle(dialog)
    assert applies(server) == []
    assert dialog.messages[0].message.startswith("Another publish linked")
    assert not dialog.publish_allowed()


@pytest.mark.parametrize("failure", ["refused", "job failed"])
def test_a_failed_update_keeps_both_linked_map_layers(make_dialog, failure):
    project = QgsProject.instance()
    prior = {"id": MAP_ID, "visibility": "internal", "groups": []}
    server = PublishServer(prior=prior, dataset_action="update")
    layers = {}
    for name in ("parks", "lakes"):
        key = f"{name}-key"
        published(point_layer(name), key)
        server.details[f"id-{key}"] = {"visibility": "internal", "groups": []}
        layers[key] = {"name": name, "style": "original"}
    before = {"manifest_key": "map-key", "map_id": MAP_ID, "layers": layers}
    identity.record_map(project, SERVER, before)
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)

    def answer(manifest):
        response = server.answer(manifest)
        if manifest.get("datasets"):
            for result in response["results"]:
                key = result["dataset_key"]
                if key == "lakes-key":
                    result.update(completed_skip(key))
                elif failure == "refused":
                    result.clear()
                    result.update(
                        dataset_key=key, action="error", errors=["dataset_busy"]
                    )
                else:
                    result["dataset_id"] = "id-parks-key"
                    server.job_status[result["job_id"]] = "failed"
            waiting = response["maps"][0]["messages"]
            waiting[:] = [row for row in waiting if row["layer"] == "parks-key"]
        return response

    server.response = answer
    publish(dialog)
    (sent,) = applies(server)
    assert {layer["dataset_key"] for layer in sent["maps"][0]["layers"]} == set(layers)
    assert identity.map_entry(project, SERVER) == before
    (run,) = dialog.jobs.runs
    assert not run.outcome.map_written
    assert {d.key: d.state for d in run.outcome.datasets} == {
        "parks-key": publish_run.FAILED,
        "lakes-key": publish_run.UNCHANGED,
    }
    if failure == "refused":
        assert "dataset_busy" in dialog.jobs.messages_text(run)


@pytest.mark.parametrize("omit_id", [False, True])
def test_a_failed_create_doesnt_shorten_an_existing_map(make_dialog, omit_id):
    dialog, server = published_two_layer_map(make_dialog)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)

    def answer(manifest):
        response = server.answer(manifest)
        if omit_id:
            response["maps"][0].pop("map_id", None)
        return response

    server.response = answer
    server.job_status["job-4"] = "failed"
    publish(dialog)
    assert len(applies(server)) == 1
    assert not dialog.jobs.runs[0].outcome.map_written


@pytest.mark.parametrize("create_only", [False, True])
def test_the_map_sent_again_records_only_the_layers_it_held(make_dialog, create_only):
    point_layer("parks"), point_layer("lakes")
    server = PublishServer()
    server.document["publish_create_only"] = create_only
    dialog, _ = make_dialog(server)
    choose(dialog, "internal")
    run_analyze(dialog)
    server.job_status["job-4"] = "failed"
    publish(dialog)
    wait_for(lambda: dialog.jobs.runs[0].status != "running")
    first, again = applies(server)
    assert len(first["maps"][0]["layers"]) == 2
    for manifest in (first, again):
        assert manifest["maps"][0].get("create_only", False) is create_only
    sent = [layer["key"] for layer in again["maps"][0]["layers"]]
    assert len(sent) == 1
    layers = identity.map_entry(QgsProject.instance(), SERVER)["layers"]
    assert list(layers) == sent


@pytest.mark.parametrize("retry", ["held", "missing", "refused", "lost", "written"])
def test_map_retry_keeps_the_first_sharing_change(make_dialog, retry):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "public", "groups": []},
        "public",
        {"visibility": "public"},
        map_level="public",
    )
    server.dataset_action = "update"
    choose(dialog, "internal")
    run_analyze(dialog)
    text = (
        "This publish took readers away from the map. "
        "Its share links and embeds stopped working."
    )

    def answer(manifest):
        response = server.answer(manifest)
        result = response["maps"][0]
        if manifest.get("datasets"):
            server.prior["visibility"] = "internal"
            (dataset,) = response["results"]
            dataset["dataset_id"] = "id-parks-key"
            server.extra[dataset["job_id"]] = {"dataset_id": "id-parks-key"}
            if retry == "held":
                server.job_status[dataset["job_id"]] = "failed"
            result["messages"].append(
                {"code": "A077", "severity": "info", "message": text}
            )
        elif retry == "lost":
            raise OSError("Connection reset by peer")
        elif retry == "missing":
            response["maps"] = []
        elif retry == "refused":
            result.update(action="error", errors=["map_busy"])
        return response

    server.response = answer
    publish(dialog)
    assert len(applies(server)) == (1 if retry == "held" else 2)
    (run,) = dialog.jobs.runs
    assert run.outcome.map_written == (retry == "written")
    assert run.outcome.datasets[0].state == (
        publish_run.FAILED if retry == "held" else publish_run.PUBLISHED
    )
    assert [m.message for m in dialog.messages if m.code == "A077"] == [text]
    assert dialog.jobs.messages_text(run).count(text) == 1
    if retry == "refused":
        assert dialog.jobs.tree.topLevelItem(0).text(1) == "partial success"
        assert any(
            m.code == "A099" and "map_busy" in m.message for m in dialog.messages
        )


def test_the_map_sent_again_drops_a_kept_row_that_no_longer_holds(make_dialog):
    point_layer("parks")
    identity.record_map(
        QgsProject.instance(),
        SERVER,
        {"manifest_key": "map-key", "map_id": MAP_ID, "visibility": "internal"},
    )
    server = PublishServer(prior={"id": MAP_ID, "visibility": "internal", "groups": []})
    dialog, _ = make_dialog(server)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    server.prior = {**server.prior, "visibility": "private"}
    run_analyze(dialog)
    assert [m.code for m in dialog.messages].count("A056") == 1
    server.stuck.add("job-2")
    dialog.publish()
    wait_for(lambda: dialog.jobs.runs and dialog.jobs.runs[0].jobs)
    server.prior = {**server.prior, "visibility": "internal"}
    server.stuck.clear()
    settle(dialog)
    wait_for(lambda: dialog.jobs.runs[0].status != "running")
    assert len(applies(server)) == 2
    assert "A056" not in [m.code for m in dialog.messages]


@pytest.mark.parametrize("failure", ["refused", "crashed"])
def test_a_failed_upload_cancels_the_uploads_before_it(make_dialog, failure):
    point_layer("parks"), point_layer("lakes")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyzed = len(server.uploads)

    def fail_the_second():
        if len(server.uploads) == analyzed + 1:
            if failure == "crashed":
                raise TypeError("transport can't send this body")
            raise HTTPError(f"{SERVER}/api/ingest/upload", 503, "", {}, BytesIO(b"{}"))

    server.on_upload = fail_the_second
    server.cancelled.clear()
    publish(dialog)
    assert applies(server) == []
    assert server.cancelled == server.uploads[analyzed:] != []


def test_uploads_that_cant_be_cancelled_are_logged(make_dialog, monkeypatch):
    logged = []
    monkeypatch.setattr(
        publish_run.QgsMessageLog,
        "logMessage",
        lambda message, *args, **kwargs: logged.append(message),
    )
    point_layer("parks"), point_layer("lakes")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyzed = len(server.uploads)

    def fail_the_second():
        if len(server.uploads) == analyzed + 1:
            raise HTTPError(f"{SERVER}/api/ingest/upload", 503, "", {}, BytesIO(b"{}"))

    server.on_upload = fail_the_second
    server.cancel_aborted = True
    publish(dialog)
    staged = server.uploads[analyzed]
    assert any("Couldn't cancel the uploads" in m and staged in m for m in logged)


@pytest.mark.parametrize("knob", ["map_detail_error", "dataset_detail_error"])
def test_analyze_stops_when_geolens_refuses_a_recorded_item_with_403(make_dialog, knob):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    setattr(server, knob, True)
    server.detail_status = 403
    run_analyze(dialog)
    assert [m.message for m in dialog.messages] == [ANALYZE_STOPPED]
    assert server.manifests == []


def test_a_deleted_map_and_dataset_are_published_at_the_level_shown(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "private",
        {"visibility": "private"},
        map_level="private",
    )
    # GeoLens answers 404 for a deleted item.
    server.details.clear()
    server.prior = None
    choose(dialog, "internal")
    run_analyze(dialog)
    assert ANALYZE_STOPPED not in [m.message for m in dialog.messages]
    assert sent_dataset(server)["visibility"] == "internal"
    assert server.manifests[-1]["maps"][0]["visibility"] == "internal"


def test_publish_asks_nothing_once_another_publish_linked_the_layers(make_dialog):
    dialog, server = published_two_layer_map(make_dialog)
    run_analyze(dialog)
    identity.record_layer(
        dialog.layers[0], SERVER, {"manifest_key": "other-key", "dataset_id": "x"}
    )
    asked = []
    dialog.overwrite_prompt = lambda info: asked.append(info) or publish_module.CONTINUE
    dialog.publish()
    settle(dialog)
    assert asked == []
    assert dialog.messages[0].message.startswith("Another publish linked")


def test_a_403_at_load_opens_the_dialog_and_analyze_stops_on_it(make_dialog):
    dialog, server = republish_with_dataset(
        make_dialog,
        {"visibility": "internal", "groups": []},
        "internal",
        {"visibility": "internal"},
        map_level="internal",
    )
    server.detail_error = True
    server.detail_status = 403
    dialog._connection_chosen()
    settle(dialog)
    assert dialog.document
    assert "permission" not in dialog.status.text()
    run_analyze(dialog)
    assert [m.message for m in dialog.messages] == [ANALYZE_STOPPED]


def test_cancel_during_a_refused_apply_shows_the_refusal(make_dialog):
    class CancelAtApply(PublishServer):
        def __call__(self, request, timeout=0):
            if request.full_url.endswith("/manifest/apply") and not json.loads(
                request.data
            ).get("dry_run"):
                dialog._publish_task.cancel()
                self.apply_status = 422
            return super().__call__(request, timeout)

    point_layer("parks")
    server = CancelAtApply()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    publish(dialog)
    assert dialog.status.text() == "Nothing was published. See Messages."
    assert "A099" in [m.code for m in dialog.messages]


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("status", [408, 504])
def test_a_timeout_after_the_apply_was_sent_is_unconfirmed(make_dialog, cancel, status):
    class ApplyTimeout(PublishServer):
        def __call__(self, request, timeout=0):
            if request.full_url.endswith("/manifest/apply") and not json.loads(
                request.data
            ).get("dry_run"):
                self.manifests.append(json.loads(request.data))
                if cancel:
                    dialog._publish_task.cancel()
                raise HTTPError(request.full_url, status, "", {}, BytesIO(b"{}"))
            return super().__call__(request, timeout)

    point_layer("parks")
    server = ApplyTimeout()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    analyzed = len(server.uploads)
    publish(dialog)
    assert dialog.status.text().startswith("GeoLens didn't confirm the publish")
    sent = server.uploads[analyzed:]
    assert sent and not set(sent) & set(server.cancelled)
    (manifest,) = applies(server)
    assert identity.unconfirmed(QgsProject.instance(), SERVER) == set(
        compare.targets(manifest)
    )
    assert dialog.jobs.runs[0].status == ("cancelled" if cancel else "failed")


def test_cancel_during_a_refused_upload_shows_the_refusal(make_dialog):
    point_layer("parks")
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)

    def refuse():
        dialog._publish_task.cancel()
        raise HTTPError(f"{SERVER}/api/ingest/upload", 503, "", {}, BytesIO(b"{}"))

    server.on_upload = refuse
    publish(dialog)
    assert applies(server) == []
    assert dialog.status.text() == "Nothing was published. See Messages."
    assert dialog.jobs.runs[0].status == "failed"


def test_the_basemap_goes_with_a_new_map_and_again_only_once_it_changes(
    make_dialog,
):
    project = QgsProject.instance()
    project.addMapLayer(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    point_layer("parks")
    offered = [
        {"id": "openstreetmap", "name": "OSM"},
        {"id": "openfreemap-positron", "name": "Positron"},
    ]
    server = PublishServer(capabilities(basemaps=offered))
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    publish(dialog)
    assert applies(server)[0]["maps"][0]["basemap_style"] == "openstreetmap"
    assert identity.map_entry(project, SERVER)["basemap"] == "openstreetmap"
    server.prior = {"id": MAP_ID, "visibility": "internal", "groups": []}
    run_analyze(dialog)
    assert "basemap_style" not in server.manifests[-1]["maps"][0]
    # A new basemap at the bottom of the project is sent.
    positron = QgsVectorTileLayer(POSITRON, "Positron")
    project.addMapLayer(positron, False)
    root = project.layerTreeRoot()
    root.insertLayer(len(root.children()), positron)
    run_analyze(dialog)
    assert server.manifests[-1]["maps"][0]["basemap_style"] == "openfreemap-positron"


def test_the_basemap_is_recorded_only_when_geolens_applied_the_styling(
    make_dialog,
):
    project = QgsProject.instance()
    project.addMapLayer(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    point_layer("parks")
    server = PublishServer(
        capabilities(basemaps=[{"id": "openstreetmap", "name": "OSM"}])
    )
    server.map_styling = "kept"
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    publish(dialog)
    assert applies(server)[0]["maps"][0]["basemap_style"] == "openstreetmap"
    # GeoLens kept the map's styling, its basemap included, so the next
    # publish still differs from what the project last recorded.
    assert identity.map_entry(project, SERVER)["basemap"] is None
    server.map_styling = "applied"
    server.dataset_action = "skip"
    run_analyze(dialog)
    publish(dialog)
    assert identity.map_entry(project, SERVER)["basemap"] == "openstreetmap"


def test_a_basemap_geolens_kept_while_applying_styling_is_not_recorded(
    make_dialog,
):
    project = QgsProject.instance()
    project.addMapLayer(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    point_layer("parks")
    server = PublishServer(
        capabilities(basemaps=[{"id": "openstreetmap", "name": "OSM"}])
    )
    # No severity: the code alone makes it information.
    server.map_messages = [
        {
            "code": "A075",
            "message": "The basemap set in GeoLens was kept.",
            "part": "basemap",
        }
    ]
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    publish(dialog)
    entry = identity.map_entry(project, SERVER)
    assert entry["map_id"] == MAP_ID
    assert entry["basemap"] is None
    (kept,) = [m for m in dialog.messages if m.code == "A075"]
    assert (kept.severity, kept.message) == (
        analyze.INFO,
        "The basemap set in GeoLens was kept.",
    )
    # A kept view leaves the basemap GeoLens took to be recorded.
    server.map_messages = [
        {"code": "A075", "severity": "info", "message": "", "part": "view"}
    ]
    server.dataset_action = "skip"
    run_analyze(dialog)
    publish(dialog)
    assert identity.map_entry(project, SERVER)["basemap"] == "openstreetmap"


def test_the_thumbnail_draws_the_layers_in_the_order_qgis_does(
    make_dialog, monkeypatch
):
    first = point_layer("first")
    second = point_layer("second")
    root = QgsProject.instance().layerTreeRoot()
    root.setCustomLayerOrder([first, second])
    root.setHasCustomLayerOrder(True)
    drawn = []
    real = thumbnail.map_settings

    def record(canvas, layers):
        drawn.append([layer.name() for layer in layers])
        return real(canvas, layers)

    monkeypatch.setattr(thumbnail, "map_settings", record)
    server = PublishServer()
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    run_analyze(dialog)
    publish(dialog)
    assert drawn == [["first", "second"]]


def test_a_map_published_before_basemaps_were_recorded_keeps_its_basemap(
    make_dialog,
):
    project = QgsProject.instance()
    project.addMapLayer(QgsRasterLayer(OSM, "OpenStreetMap", "wms"))
    point_layer("parks")
    identity.record_map(project, SERVER, {"manifest_key": "map-key", "map_id": MAP_ID})
    server = PublishServer(
        capabilities(basemaps=[{"id": "openstreetmap", "name": "OSM"}]),
        prior={"id": MAP_ID, "visibility": "internal", "groups": []},
    )
    dialog, _ = make_dialog(server)
    dialog.sharing_combo.setCurrentIndex(1)
    dialog.overwrite_prompt = lambda info: publish_module.CONTINUE
    run_analyze(dialog)
    assert "basemap_style" not in server.manifests[-1]["maps"][0]
    publish(dialog)
    assert all("basemap_style" not in m["maps"][0] for m in applies(server))
    # Recorded now, so a later change of basemap in QGIS is sent.
    assert identity.map_entry(project, SERVER)["basemap"] == "openstreetmap"
