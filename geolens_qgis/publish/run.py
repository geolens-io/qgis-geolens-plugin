"""Publish: upload the layers, apply the manifest, wait for the jobs, write the map.

GeoLens writes a map layer only once its dataset's job is complete, so a map
whose datasets this publish creates or replaces answers A052 on the first
apply and is sent again, maps only, when those jobs finish.
"""

from __future__ import annotations

import copy
import shutil
import threading
import time
import traceback
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable
from weakref import WeakValueDictionary

from qgis.core import Qgis, QgsMessageLog, QgsTask
from qgis.PyQt.QtCore import pyqtSignal

from ..client import GeoLensError
from ..i18n import tr
from . import analyze, compare, identity

LOG_TAG = "GeoLens"
POLL_SECONDS = 2.0
DEADLINE_SECONDS = 15 * 60
# Consecutive failed status requests after which waiting stops.
MAX_POLL_FAILURES = 5
ENDED = {"complete", "failed", "cancelled", "fanned_out", "not_found"}
NOT_READY = "A052"

# What became of a dataset entry.
PUBLISHED = "published"
UNCHANGED = "unchanged"
FAILED = "failed"
HELD = "held"
PENDING = "pending"


class Cancelled(Exception):
    """The user cancelled the publish."""


@dataclass
class JobState:
    """One server job the publish follows, as the Jobs dock shows it."""

    job_id: str
    key: str
    name: str
    status: str = "pending"
    progress: float | None = None
    step: str = ""
    # Why it failed, in the server's words, or "".
    error: str = ""
    held: bool = False
    review_reasons: list[str] = field(default_factory=list)
    # The date column of the row retention rule this job paused, or "".
    retention_paused: str = ""

    @property
    def ended(self) -> bool:
        return self.status in ENDED or self.held


@dataclass
class DatasetOutcome:
    key: str
    name: str
    action: str
    state: str
    dataset_id: str | None = None
    page: str | None = None
    job_id: str | None = None
    reason: str = ""
    # Its job ended without publishing it, and whether a cancel ended it.
    job_failed: bool = False
    cancelled: bool = False
    visibility: str | None = None
    groups: list[str] = field(default_factory=list)
    # The date column of the row retention rule its new data paused, or "".
    retention_paused: str = ""
    job_missing: bool = False
    create_failed: bool = False

    @property
    def explanation(self) -> str:
        return review_text(self.reason) if self.state == HELD else self.reason

    def settle(self, job: JobState, client) -> None:
        """Show the result of a job whether the task or the dock saw it end."""
        self.retention_paused = job.retention_paused
        if job.held:
            self.state = HELD
            self.reason = ", ".join(job.review_reasons)
        elif job.status == "complete":
            self.state = PUBLISHED
            if not self.page and self.dataset_id:
                # A new dataset has no page link until its job completes.
                self.page = client.metadata_url(self.dataset_id)
        elif job.status == "not_found" and self.action == "skip":
            # Keep PENDING until the result is known, including for unfinished copies.
            self.job_missing = True
            self.reason = f"{job_reason(job)} {unconfirmed_text()}"
        elif job.ended:
            self.state = FAILED
            self.reason = job_reason(job)
            self.job_failed = True
            self.create_failed = self.action == "create" and job.status in (
                "failed",
                "cancelled",
            )
            self.cancelled = job.status == "cancelled"


def blocked_refresh(entry):
    run = entry.get("refresh_run")
    if isinstance(run, dict) and run.get("status") == "blocked":
        return run
    return None


def review_reasons(result) -> list[str]:
    reasons = result.get("review_reasons")
    return [str(r) for r in reasons] if isinstance(reasons, list) else []


def review_text(reason: str = "") -> str:
    instruction = tr("Review the replacement in GeoLens.")
    return f"{instruction} {reason}".strip()


def job_reason(job: JobState) -> str:
    """Why an ended `job` published nothing, as a sentence."""
    if job.held:
        return review_text(", ".join(job.review_reasons))
    if job.status == "cancelled":
        return tr("The job was cancelled, so this layer's data wasn't published.")
    if job.status == "not_found":
        return tr("GeoLens doesn't list this layer's job any more.")
    if job.status != "failed":
        return ""
    if job.step in ("downloading", "validating"):
        text = tr("GeoLens couldn't read the uploaded file.")
    elif job.step == "ogr2ogr":
        text = tr("GeoLens couldn't load the layer's features.")
    elif job.step == "cog_convert":
        text = tr("GeoLens couldn't read or convert the raster file.")
    elif job.step in ("finalize", "quicklook", "registering", "complete"):
        text = tr("GeoLens couldn't finish saving the layer's data.")
    else:
        text = tr("GeoLens couldn't publish the layer's data.")
    return f"{text} {job.error}" if job.error else text


def failure_fix(cancelled: bool) -> str:
    """The way on from a job that failed or was cancelled. GeoLens runs no
    publish job again by itself."""
    if cancelled:
        return tr("Run Analyze and publish again.")
    return tr("Check the layer in QGIS, then run Analyze and publish again.")


def read_error(client, entry: dict[str, Any]) -> str:
    """Why the job of a status `entry` failed, "" for one that didn't or gives
    no reason."""
    if (
        entry.get("status") != "failed"
        or entry.get("accepted_by_job_id")
        or blocked_refresh(entry)
    ):
        return ""
    try:
        return client.job_error(str(entry.get("id") or ""))
    except Exception as error:  # broad: the step alone still says something
        QgsMessageLog.logMessage(
            f"Couldn't read why a job failed: {error}", LOG_TAG, Qgis.MessageLevel.Info
        )
        return ""


def paused_column(entry: dict[str, Any]) -> str:
    """The date column of the row retention rule a job status `entry` says its
    job paused, or "" for none. Servers before 1.38 don't send the field."""
    paused = entry.get("retention_paused")
    return str(paused.get("column") or "") if isinstance(paused, dict) else ""


def retention_text(name: str, column: str) -> str:
    """The warning that publishing `name` paused its retention rule."""
    return tr(
        "Row retention was paused for {name}, because the new data has rows older "
        "than the rule on {column} keeps. No row was deleted. To turn retention on "
        "again, review it under Structure → Retention on the dataset's page and "
        "save it."
    ).format(name=name, column=column)


@dataclass
class Outcome:
    """What a publish did, read once its task has finished."""

    applied: bool = False
    datasets: list[DatasetOutcome] = field(default_factory=list)
    # The map's last result from the server, or None without a map.
    map: dict[str, Any] | None = None
    messages: list[analyze.Message] = field(default_factory=list)
    # Why the map wasn't written, when it was waiting on its datasets.
    map_waiting: str = ""
    error: Exception | None = None
    cancelled: bool = False
    # Set once an apply was sent; without `applied` its outcome is unknown.
    apply_sent: bool = False
    # Targets without a conclusive reply, including a map-only follow-up.
    unconfirmed: set[str] = field(default_factory=set)
    # The keys of the layers a map sent again held, once GeoLens wrote it.
    resent_layers: list[str] | None = None

    def settle_job(self, dataset: DatasetOutcome, job: JobState, client) -> str | None:
        """Return the provisional create reservation a late reply resolves."""
        dataset.settle(job, client)
        if dataset.action == "skip":
            target = f"dataset:{dataset.key}"
            if (dataset.dataset_id and dataset.state in (PUBLISHED, HELD)) or (
                dataset.state == FAILED and job.status in ("failed", "cancelled")
            ):
                if target in self.unconfirmed:
                    self.unconfirmed.remove(target)
                    return target
            elif dataset.job_missing or not dataset.dataset_id:
                # Jobs may lose sight of an earlier apply's job after the task ends.
                self.unconfirmed.add(target)
                if self.map and only_waiting_on_jobs(self.map):
                    self.map_waiting = unconfirmed_text()
        elif dataset.action == "update" and dataset.state in (FAILED, HELD):
            # A queued replacement's restore advice assumes it overwrote the data.
            self.messages = [
                (
                    replace(row, fix="")
                    if row.key == dataset.key
                    and row.code == compare.EDITED_SINCE_PUBLISH
                    else row
                )
                for row in self.messages
            ]
        return None

    def map_advice(self, fallback: str) -> str:
        if self.unconfirmed:
            return unconfirmed_text()
        if any(d.state == HELD for d in self.datasets):
            return tr("The map wasn't updated. Check GeoLens Jobs.")
        return fallback

    @property
    def map_written(self) -> bool:
        return bool(
            self.map and self.map.get("action") != "error" and self.map.get("map_id")
        )

    @property
    def finished(self) -> bool:
        """Whether all of it is in GeoLens, so nothing is left to publish again."""
        return (
            self.applied
            and not self.unconfirmed
            and not self.cancelled
            and (self.map is None or self.map_written)
            and all(
                d.dataset_id if d.state == HELD else d.state not in (FAILED, PENDING)
                for d in self.datasets
            )
        )

    @property
    def took_something(self) -> bool:
        """Whether GeoLens took the map or a dataset instead of refusing all."""
        return self.applied and (
            self.map_written or any(d.state != FAILED for d in self.datasets)
        )


def _dataset_id(entry) -> str | None:
    identifier = entry.get("dataset_id")
    return identifier if isinstance(identifier, str) and identifier.strip() else None


def update_job(jobs, outcome, entry, error) -> DatasetOutcome | None:
    """Update the matching job and return its dataset when the job ends."""
    job = jobs.get(str(entry.get("id") or ""))
    if job is None:
        return None
    datasets = outcome.datasets if outcome else ()
    dataset = next(
        (d for d in datasets if d.job_id == job.job_id and d.key == job.key), None
    )
    following = entry.get("accepted_by_job_id")
    if isinstance(following, str) and following.strip() and following not in jobs:
        # Someone accepted the held replacement: its new job publishes it.
        del jobs[job.job_id]
        jobs[following] = JobState(following, job.key, job.name)
        if dataset:
            dataset.job_id = following
        return None
    job.status = str(entry.get("status") or job.status)
    job.progress = entry.get("progress")
    job.step = str(entry.get("current_step") or "")
    job.error = error
    job.retention_paused = paused_column(entry)
    if run := blocked_refresh(entry):
        job.held = True
        job.review_reasons = review_reasons(run)
    if dataset and not dataset.dataset_id:
        dataset.dataset_id = _dataset_id(entry)
    return dataset if job.ended else None


# Separate dialogs may publish the same key while Jobs still follows an older run.
_latest_publish = WeakValueDictionary()


@dataclass
class _FollowedCreate:
    job_id: str
    resolved: bool = False
    # A later skip can name the upload a subsequent create claimed.
    claimed_job_id: str | None = None


@dataclass
class Record:
    """What a publish writes to the project once it ends.

    It holds no dialog, so it can write after the dialog has closed. Keys are
    written only for what an accepted apply took: a dataset entry the server
    didn't refuse, and the map once it was written. A new copy of a published
    dataset has to be there too: until then the project names the original,
    which says who may open the copy. Copies of a publish that didn't finish
    are marked `unfinished`, so the next one asks before it opens them wider.
    """

    project: Any
    server_url: str
    # Layer id by manifest key, for layers whose data was uploaded.
    layer_ids: dict[str, str] = field(default_factory=dict)
    # (layer id, dataset id) by map layer key, for layers loaded from GeoLens.
    references: dict[str, tuple[str, str]] = field(default_factory=dict)
    map_key: str | None = None
    map_name: str = ""
    # Name and style fingerprint by map layer key, as sent.
    map_layers: dict[str, dict[str, str]] = field(default_factory=dict)
    # The manifest as sent, whose dataset entries' sharing fields are recorded.
    manifest: dict[str, Any] = field(default_factory=dict)
    sharing_level: str | None = None
    sharing_groups: list[str] = field(default_factory=list)
    # What the dialog held, to show again the next time: a map's, or {} for a
    # publish of layers, and each layer's by manifest key.
    details: dict[str, Any] = field(default_factory=dict)
    layer_details: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The server basemap the project's basemap matched, "" for none; None
    # keeps what the last publish recorded, as does a publish whose basemap
    # GeoLens kept.
    basemap: str | None = None
    # Set when the project is cleared, as opening or starting another one
    # does, so keys aren't written into a project the publish didn't start from.
    moved: bool = field(default=False, init=False)
    started: set[str] = field(default_factory=set, init=False)
    _fresh_creates: set[str] = field(default_factory=set, init=False)
    _previous: dict[str, _FollowedCreate] = field(default_factory=dict, init=False)
    _following: dict[str, _FollowedCreate] = field(default_factory=dict, init=False)

    def _reservation_key(self, target):
        return id(self.project), identity.server_hash(self.server_url), target

    def begin_creates(self, targets: set[str], dry_run=None) -> None:
        """Keep an interrupted publish safe if the project is saved mid-task."""
        # A skip without a dataset ID can turn into a create if the matching
        # upload ends before Apply. Keep Analyze's overwrite decision separate.
        existing = {
            result.get("dataset_key")
            for result in (dry_run or {}).get("results") or ()
            if compare.existing_result(result)
            and isinstance(result.get("dataset_key"), str)
            and (result["action"] != "skip" or _dataset_id(result))
        }
        targets = targets | {
            f"dataset:{entry['key']}"
            for entry in self.manifest.get("datasets") or ()
            if entry["key"] not in existing
        }
        pending = identity.unconfirmed(self.project, self.server_url)
        self.started = targets - pending
        # Refusing a retry cannot establish that an older job wrote nothing.
        self._fresh_creates = self.started - identity.possible_creates(
            self.project, self.server_url
        )
        for target in targets | compare.targets(self.manifest).keys():
            key = self._reservation_key(target)
            previous = _latest_publish.get(key)
            if target in pending and previous is not None and not previous.moved:
                if follow := previous._following.get(target):
                    self._previous[target] = follow
            _latest_publish[key] = self
        identity.remember_unconfirmed(self.project, self.server_url, pending | targets)

    def release_create(self, target: str, job_id: str | None = None) -> None:
        """Release the followed job's reservation without replaying project edits."""
        follow = self._following.get(target)
        if self.moved or follow is None or (job_id and job_id != follow.job_id):
            return
        follow.resolved = True
        latest = _latest_publish.get(self._reservation_key(target))
        if latest is None or latest._following.get(target) is not follow:
            return
        pending = identity.unconfirmed(self.project, self.server_url)
        if target in pending:
            identity.remember_unconfirmed(
                self.project, self.server_url, pending - {target}
            )

    def __post_init__(self):
        self.project.cleared.connect(self._cleared)

    def _cleared(self):
        self.moved = True

    def _layer(self, layer_id):
        return self.project.mapLayer(layer_id) if layer_id else None

    @staticmethod
    def _unfinished(outcome, before, copied) -> dict[str, bool]:
        if not outcome.finished and (copied or before.get("unfinished")):
            return {"unfinished": True}
        return {}

    def _resolved_creates(self, outcome: Outcome) -> set[str]:
        # A create acknowledges our upload. It doesn't settle the earlier job
        # that Jobs may still be following, or invalidate its answer.
        resolved = self.started - outcome.unconfirmed
        for dataset in outcome.datasets:
            target = f"dataset:{dataset.key}"
            if dataset.dataset_id and dataset.state != FAILED:
                resolved.add(target)
            follow = self._previous.get(target)
            if follow and dataset.action == "create":
                follow.claimed_job_id = dataset.job_id
            if dataset.action != "skip" or not dataset.job_id:
                continue
            self._previous.pop(target, None)
            if target in self.started and target in outcome.unconfirmed:
                self._following[target] = _FollowedCreate(dataset.job_id)
            elif follow and dataset.job_id in (follow.job_id, follow.claimed_job_id):
                if follow.resolved or (
                    follow.job_id == dataset.job_id
                    and target not in outcome.unconfirmed
                ):
                    resolved.add(target)
                else:
                    self._following[target] = follow
        for target, follow in self._previous.items():
            if target not in outcome.unconfirmed:
                if follow.resolved:
                    resolved.add(target)
                else:
                    self._following[target] = follow
        if outcome.map_written:
            resolved.add(f"map:{self.map_key}")
        return {
            target
            for target in resolved
            if _latest_publish.get(self._reservation_key(target)) is self
        }

    def write(self, outcome: "Outcome") -> None:
        if not self.moved:
            resolved = self._resolved_creates(outcome)
            if resolved:
                pending = identity.unconfirmed(self.project, self.server_url)
                unused = self._fresh_creates & resolved
                if outcome.map_written:
                    unused.discard(f"map:{self.map_key}")
                for dataset in outcome.datasets:
                    if dataset.action != "error" and not dataset.create_failed:
                        unused.discard(f"dataset:{dataset.key}")
                identity.remember_unconfirmed(
                    self.project, self.server_url, pending - resolved, unused=unused
                )
        if not outcome.applied:
            return
        if self.moved:
            link = ((outcome.map or {}).get("links") or {}).get("viewer")
            text = tr(
                "Another project was opened while this publish ran, so its keys "
                "weren't saved to the project it started from."
            )
            if outcome.map_written and link:
                text += " " + tr("The map is at {link}.").format(link=link)
            outcome.messages.append(analyze.Message("A099", analyze.WARNING, text))
            return
        url = self.server_url
        sent = {
            entry.get("key"): {
                name: entry[name] for name in ("visibility", "groups") if name in entry
            }
            for entry in self.manifest.get("datasets") or ()
        }
        sources = identity.copy_sources(self.project, url)
        new_items = identity.new_items(self.project, url) if sources else {}

        def recovered_copy(item, key):
            # A pending job can save the copy's key before it returns an id.
            return bool(sources.get(item)) and new_items.get(item) == key

        for dataset in outcome.datasets:
            item = self.layer_ids.get(dataset.key)
            layer = self._layer(item)
            if layer is None or dataset.state == FAILED:
                continue
            before = identity.layer_entry(layer, url)
            same = before.get("manifest_key") == dataset.key
            changed = bool(
                not same
                and not before.get("reference")
                and (before.get("dataset_id") or before.get("manifest_key"))
            )
            recovered = recovered_copy(item, dataset.key)
            if changed and (dataset.state == PENDING or not dataset.dataset_id):
                # Keep the original link, or its key if that's all we have.
                if before.get("dataset_id") or not recovered or None in sources[item]:
                    continue
            copied = bool(dataset.dataset_id and (changed or recovered))
            identity.record_layer(
                layer,
                url,
                {
                    **self._unfinished(outcome, before, copied),
                    "manifest_key": dataset.key,
                    "dataset_id": dataset.dataset_id
                    or (before.get("dataset_id") if same else None),
                    "link": dataset.page or (before.get("link") if same else None),
                    # What it sent and what GeoLens made of it: a republish
                    # repeats an unchanged entry exactly, so GeoLens skips it.
                    "sent": sent.get(dataset.key, {}),
                    "visibility": dataset.visibility,
                    "details": self.layer_details.get(dataset.key, {}),
                },
            )
            if recovered and dataset.dataset_id:
                sources.pop(item)
        before = identity.map_entry(self.project, url) if self.map_key else {}
        same = before.get("manifest_key") == self.map_key
        if self.details and outcome.took_something:
            details = self.details
            if self.map_key and same and not outcome.map_written:
                # An unwritten update leaves the linked map's details alone.
                # A new copy needs its proposed name and description to resume.
                details = dict(details)
                details.pop("name", None)
                details.pop("description", None)
                details = {**identity.remembered_details(self.project, url), **details}
            identity.remember_details(self.project, url, details)
        if self.sharing_level and outcome.took_something:
            identity.remember_sharing(
                self.project, url, self.sharing_level, self.sharing_groups
            )
        recovered_map = (
            self.map_key and outcome.map_written and recovered_copy("", self.map_key)
        )
        if recovered_map:
            sources.pop("")
        if new_items:
            identity.remember_copy_sources(self.project, url, sources)
        if not (outcome.map_written and self.map_key):
            return
        for key, (layer_id, dataset_id) in self.references.items():
            layer = self._layer(layer_id)
            if layer is not None:
                identity.record_layer(
                    layer,
                    url,
                    {"manifest_key": key, "dataset_id": dataset_id, "reference": True},
                )
        result = outcome.map or {}
        links = result.get("links") if isinstance(result.get("links"), dict) else {}
        copied = recovered_map or bool(
            not same and (before.get("map_id") or before.get("manifest_key"))
        )
        # Share and embed links come back once, from the publish that made them.
        identity.record_map(
            self.project,
            url,
            {
                **self._unfinished(outcome, before, copied),
                "manifest_key": self.map_key,
                "map_id": str(result.get("map_id")),
                "name": self.map_name,
                "link": links.get("viewer"),
                "share": links.get("share") or (before.get("share") if same else None),
                "embed": links.get("embed") or (before.get("embed") if same else None),
                "visibility": result.get("visibility"),
                "groups": list(result.get("groups") or ()),
                "basemap": (
                    self.basemap
                    if self.basemap is not None and not _basemap_kept(result)
                    else (before.get("basemap") if same else None)
                ),
                "layers": {
                    key: layer
                    for key, layer in self.map_layers.items()
                    if outcome.resent_layers is None or key in outcome.resent_layers
                },
            },
        )


def unconfirmed_text() -> str:
    return tr(
        "GeoLens didn't confirm the publish, so it may have taken some of "
        "it. Check GeoLens before publishing again."
    )


def _answered(kind, result) -> bool:
    """Whether this result settles the entry or gives us a job to follow."""
    action = result.get("action")
    if action == "error":
        return True
    if action == "blocked" and kind == "dataset":
        identifier = result.get("dataset_id")
    elif action not in ("create", "update", "skip"):
        return False
    elif kind == "map":
        identifier = result.get("map_id")
    elif action == "skip" and result.get("job_pending") is False:
        identifier = result.get("dataset_id")
    else:
        # Older servers omit job_pending even when a skip matches a running job.
        identifier = result.get("job_id")
    return isinstance(identifier, str) and bool(identifier.strip())


def _conflicting_jobs(results, uploads) -> set[str]:
    """Keys whose jobs can't be safely followed or cancelled."""
    owners: dict[str, set[str]] = {}
    conflicts = set()
    for key, job_id in uploads.items():
        owners.setdefault(job_id, set()).add(key)
    for result in results:
        if not isinstance(result, dict):
            continue
        key = result.get("dataset_key")
        job_id = result.get("job_id")
        if not isinstance(key, str) or not isinstance(job_id, str):
            continue
        if not job_id.strip():
            continue
        owners.setdefault(job_id, set()).add(key)
        # Creates claim the staged upload. Sharing-only updates and skips
        # can legitimately name another job for the same key.
        ours = uploads.get(key)
        if ours and result.get("action") == "create" and ours != job_id:
            conflicts.add(key)
    for keys in owners.values():
        if len(keys) > 1:
            conflicts.update(keys)
    return conflicts


def apply_refused(error) -> bool:
    """A timeout or proxy failure may arrive after GeoLens applied the manifest."""
    status = getattr(error, "status", None)
    return status is not None and 400 <= status < 500 and status != 408


def _basemap_kept(map_result: dict[str, Any]) -> bool:
    """Whether GeoLens kept the map's basemap instead of the one sent."""
    return map_result.get("styling") == "kept" or any(
        isinstance(m, dict)
        and m.get("code") == analyze.KEPT_PART
        and m.get("part") == "basemap"
        for m in map_result.get("messages") or ()
    )


def only_waiting_on_jobs(map_result: dict[str, Any]) -> bool:
    """Whether the map failed only because datasets were still being written."""
    errors = [
        m
        for m in map_result.get("messages") or ()
        if isinstance(m, dict) and m.get("severity") == "error"
    ]
    return bool(errors) and all(m.get("code") == NOT_READY for m in errors)


def _text(result: dict[str, Any]) -> str:
    for message in result.get("messages") or ():
        if isinstance(message, dict) and message.get("severity") == "error":
            return str(message.get("message") or "")
    errors = [str(e) for e in result.get("errors") or () if e]
    return "; ".join(errors) or str(result.get("message") or "")


class PublishRun:
    """The steps of one publish, apart from the task that runs them.

    `uploads` pairs each dataset entry in `manifest` with its exported file;
    the entry's source gets the upload's job id. `names` maps manifest keys
    to layer names.
    """

    def __init__(
        self,
        client,
        manifest: dict[str, Any],
        uploads: list[tuple[dict[str, Any], Path]],
        names: dict[str, str],
        *,
        poll_seconds: float | None = None,
        deadline_seconds: float | None = None,
        refresh: Callable[..., list] | None = None,
        confirm: Callable[[Callable[[], bool], dict[str, Any]], None] | None = None,
        layer_ids: dict[str, str] | None = None,
    ):
        self.client = client
        self.manifest = manifest
        self.uploads = uploads
        self.names = names
        # Project layer ids by manifest key, so a message's fix finds its layer.
        self.layer_ids = layer_ids or {}
        self.poll_seconds = POLL_SECONDS if poll_seconds is None else poll_seconds
        self.deadline_seconds = (
            DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds
        )
        # Decides the manifest's sharing again from a new read, just before
        # the apply; the decision made at Analyze stands if the read fails.
        self.refresh = refresh
        # Called with the cancel check and the manifest about to be sent.
        # Raises a GeoLensError to stop the publish.
        self.confirm = confirm
        self.upload_jobs: dict[str, str] = {}
        self.jobs: dict[str, JobState] = {}
        self.outcome = Outcome()
        # Held while an apply is in flight, which a cancel must not abort.
        self.lock = threading.Lock()
        self.applying = False
        # Set once an apply is sent: GeoLens may then hold the uploads.
        self.apply_sent = False
        self.map_kept: list[analyze.Message] = []

    # Steps

    def execute(
        self,
        canceled: Callable[[], bool],
        progress: Callable[[float], None],
        report: Callable[[list[JobState]], None],
    ) -> Outcome:
        outcome = self.outcome
        total = max(1, len(self.uploads))
        for index, (entry, path) in enumerate(self.uploads):
            self._check(canceled)
            job_id = self.client.upload(path)
            self.upload_jobs[entry["key"]] = job_id
            entry["sources"][0]["uri"] = f"upload:{job_id}"
            progress(50 * (index + 1) / total)
        self._check(canceled)
        kept = []
        if self.refresh is not None:
            try:
                kept = self.refresh(self.manifest)
            except Exception as error:  # noqa: BLE001  # broad: Analyze's choice stands
                QgsMessageLog.logMessage(
                    f"Sharing wasn't read again before the publish: {error}",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )
        # The map's own A056 rows, which a map sent again replaces.
        self.map_kept = [row for row in kept if not row.layer_id]
        if self.confirm is not None:
            self.confirm(canceled, self.manifest)
        self._check(canceled)
        try:
            response = self._apply(self.manifest, canceled)
        except GeoLensError as error:
            # A refusal leaves the uploads unclaimed. Otherwise the server may
            # have taken them, so they stay.
            if apply_refused(error):
                self.cancel_uploads(self.upload_jobs)
            raise
        outcome.applied = bool(response["results"] or response["maps"])
        progress(55)
        outcome.messages = [
            *analyze.server_messages(
                {"results": response["results"]},
                self.names,
                self.layer_ids,
            ),
            *kept,
        ]
        self._read_datasets(response)
        first_map = outcome.map = next(iter(response["maps"]), None)
        rows = analyze.server_messages(
            {"maps": response["maps"]}, self.names, self.layer_ids
        )
        # A077 describes a change already made, even if waiting or the next
        # apply fails and we never get another map result.
        lowered = next((row for row in rows if row.code == "A077"), None)
        if lowered:
            outcome.messages.append(lowered)
        report(self.snapshot())
        try:
            self._wait(canceled, progress, report)
            if not outcome.unconfirmed:
                self._send_map_again(canceled)
        except Cancelled:
            outcome.cancelled = True
            if outcome.map is not None and only_waiting_on_jobs(outcome.map):
                outcome.map_waiting = tr(
                    "The publish was cancelled while GeoLens wrote the data, so "
                    "the map wasn't updated. Publish again once the jobs finish."
                )
        if outcome.map is not None:
            if outcome.map is not first_map:
                rows = analyze.server_messages(
                    {"maps": [outcome.map]}, self.names, self.layer_ids
                )
            if lowered:
                rows = [row for row in rows if row.code != "A077"]
            if outcome.map_waiting:
                outcome.map_waiting = outcome.map_advice(outcome.map_waiting)
                # Said once for the map, not again for each of its layers.
                rows = [row for row in rows if row.code != NOT_READY]
                rows.append(
                    analyze.Message(NOT_READY, analyze.ERROR, outcome.map_waiting)
                )
            outcome.messages += rows
        progress(100)
        return outcome

    def _apply(self, manifest, canceled) -> dict[str, Any]:
        targets = compare.targets(manifest)
        with self.lock:
            # Checked under the lock, so a cancel lands either before the
            # apply starts or after its answer.
            self._check(canceled)
            self.applying = True
            self.apply_sent = self.outcome.apply_sent = True
            self.outcome.unconfirmed.update(targets)
        try:
            response = self.client.apply_manifest(manifest)
            confirmed = {"results": [], "maps": []}
            for kind, collection in (("dataset", "results"), ("map", "maps")):
                results = response.get(collection)
                if not isinstance(results, list) or response.get("dry_run") is True:
                    continue
                matches = {}
                for result in results:
                    if isinstance(result, dict):
                        key = result.get(f"{kind}_key")
                        target = f"{kind}:{key}"
                        if isinstance(key, str) and target in targets:
                            matches[target] = None if target in matches else result
                if kind == "dataset":
                    for key in _conflicting_jobs(results, self.upload_jobs):
                        matches.pop(f"dataset:{key}", None)
                for target, result in matches.items():
                    if result and _answered(kind, result):
                        self.outcome.unconfirmed.discard(target)
                        confirmed[collection].append(result)
            if self.outcome.unconfirmed:
                self.outcome.error = GeoLensError(unconfirmed_text())
            return confirmed
        except GeoLensError as error:
            if apply_refused(error):
                self.outcome.unconfirmed.difference_update(targets)
            raise
        finally:
            with self.lock:
                self.applying = False

    @staticmethod
    def _check(canceled):
        if canceled():
            raise Cancelled()

    def cancel_uploads(self, jobs: dict[str, str]) -> list[str]:
        """Cancel `jobs`; returns the ids that couldn't be cancelled."""
        failed = []
        for job_id in jobs.values():
            try:
                self.client.cancel_job(job_id)
            except Exception:  # broad: keep cancelling the others
                failed.append(job_id)
        return failed

    def _read_datasets(self, response: dict[str, Any]) -> None:
        unused: dict[str, str] = {}
        for result in response["results"]:
            key = result["dataset_key"]
            ours = self.upload_jobs.get(key)
            job_id = str(result["job_id"]) if result.get("job_id") else None
            # The server answered with another job (an unchanged dataset, a
            # refused entry, an earlier apply's job still running), so the
            # upload staged for this entry is not needed.
            if ours and job_id != ours:
                unused[key] = ours
            action = str(result.get("action") or "")
            links = result.get("links") if isinstance(result.get("links"), dict) else {}
            dataset = DatasetOutcome(
                key=key,
                name=self.names.get(key, key),
                action=action,
                state=PENDING,
                dataset_id=_dataset_id(result),
                page=links.get("page"),
                job_id=job_id,
                visibility=result.get("visibility"),
                groups=[str(g) for g in result.get("groups") or ()],
            )
            if action == "error":
                dataset.state = FAILED
                dataset.reason = _text(result)
            elif action == "blocked":
                dataset.state = HELD
                dataset.reason = ", ".join(review_reasons(result))
            elif action == "skip" and result.get("job_pending") is False:
                dataset.state = UNCHANGED
            else:
                self.jobs[job_id] = JobState(job_id, key, dataset.name)
            self.outcome.datasets.append(dataset)
        uncancelled = self.cancel_uploads(unused)
        if uncancelled:
            QgsMessageLog.logMessage(
                "Couldn't cancel the uploads GeoLens didn't need: "
                + ", ".join(uncancelled)
                + ". GeoLens removes them in its daily cleanup.",
                LOG_TAG,
                Qgis.MessageLevel.Warning,
            )

    def snapshot(self) -> list[JobState]:
        return [copy.copy(job) for job in self.jobs.values()]

    def _wait(self, canceled, progress, report) -> None:
        try:
            self._poll(canceled, progress, report)
        finally:
            # A cancel keeps the statuses already seen.
            self._settle_datasets()

    def _poll(self, canceled, progress, report) -> None:
        deadline = time.monotonic() + self.deadline_seconds
        failures = 0
        while True:
            open_jobs = [job for job in self.jobs.values() if not job.ended]
            if not open_jobs:
                break
            self._check(canceled)
            if time.monotonic() >= deadline:
                break
            try:
                entries = self.client.job_statuses([job.job_id for job in open_jobs])
            except GeoLensError:
                failures += 1
                if failures >= MAX_POLL_FAILURES:
                    break
                entries = []
            else:
                failures = 0
            for entry in entries:
                self._check(canceled)
                update_job(
                    self.jobs, self.outcome, entry, read_error(self.client, entry)
                )
            done = sum(1 for job in self.jobs.values() if job.ended)
            progress(55 + 40 * done / max(1, len(self.jobs)))
            report(self.snapshot())
            if all(job.ended for job in self.jobs.values()):
                break
            self._sleep(canceled)

    def _settle_datasets(self) -> None:
        for dataset in self.outcome.datasets:
            job = self.jobs.get(dataset.job_id or "")
            if job is None:
                continue
            self.outcome.settle_job(dataset, job, self.client)

    def _sleep(self, canceled):
        end = time.monotonic() + self.poll_seconds
        while time.monotonic() < end:
            self._check(canceled)
            time.sleep(min(0.1, self.poll_seconds))

    def _send_map_again(self, canceled) -> None:
        outcome = self.outcome
        result = outcome.map
        sent = [m for m in self.manifest.get("maps") or () if isinstance(m, dict)]
        if not result or not sent or result.get("action") != "error":
            return
        if not only_waiting_on_jobs(result):
            return
        if any(d.state == PENDING for d in outcome.datasets):
            outcome.map_waiting = tr(
                "GeoLens is still writing some of the data, so the map wasn't "
                "updated. Publish again once the jobs finish."
            )
            return
        layers = sent[0].get("layers") or []
        keys = {layer.get("dataset_key") for layer in layers}
        failed = {
            d.key: d for d in outcome.datasets if d.state == FAILED and d.key in keys
        }
        if failed:
            # Omitting a layer can remove it from an existing map. A refusal
            # can omit even an existing dataset's id. Only a new map can omit
            # a failed create, and A052 names an existing map or sends null.
            if (
                "map_id" not in result
                or result["map_id"] is not None
                or any(row.code == "A077" for row in outcome.messages)
                or any(d.action != "create" or d.dataset_id for d in failed.values())
            ):
                outcome.map_waiting = tr("Run Analyze and publish again.")
                return
            layers = [
                layer for layer in layers if layer.get("dataset_key") not in failed
            ]
        if not layers:
            outcome.map_waiting = tr(
                "None of the map's layers could be published, so the map wasn't "
                "written."
            )
            return
        self._check(canceled)
        manifest = {
            key: value
            for key, value in self.manifest.items()
            if key not in ("datasets", "maps")
        }
        manifest["maps"] = [{**sent[0], "layers": layers}]
        # A layer may have failed or become private since QGIS drew the image.
        manifest["maps"][0].pop("thumbnail", None)
        if self.refresh is not None:
            try:
                kept = self.refresh(manifest, hold_unread=True)
            except Exception as error:  # noqa: BLE001  # broad: the map stays as is
                QgsMessageLog.logMessage(
                    f"Sharing wasn't read again before the map was sent: {error}",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )
                # The level decided before the jobs ran may be wider than the
                # map's now.
                outcome.map_waiting = tr(
                    "GeoLens didn't say who can open the map, so the map wasn't "
                    "updated. Publish again."
                )
                return
        if self.confirm is not None:
            try:
                self.confirm(canceled, manifest)
            except GeoLensError:
                self._check(canceled)
                outcome.map_waiting = tr(
                    "Who can open the original items changed or couldn't be read, "
                    "so the new map wasn't created. The copied data stays in "
                    "GeoLens. Run Analyze again."
                )
                return
        response = self._apply(manifest, canceled)
        outcome.map = next(iter(response["maps"]), None)
        if outcome.map_written:
            outcome.resent_layers = [layer["key"] for layer in layers]
            if self.refresh is not None:
                kept_now = [m for m in outcome.messages if m not in self.map_kept]
                outcome.messages = [*kept_now, *(m for m in kept if m not in kept_now)]


class PublishTask(QgsTask):
    """Runs a `PublishRun` in the background; read `outcome` once it finishes.

    `jobs_changed` carries a snapshot of the jobs followed, for the Jobs dock.
    """

    jobs_changed = pyqtSignal(object)

    def __init__(self, run: PublishRun, description, folder=None, transport=None):
        super().__init__(description, QgsTask.Flag.CanCancel)
        self.publish = run
        self.folder = folder
        self._transport = transport

    @property
    def outcome(self) -> Outcome:
        return self.publish.outcome

    def cancel(self):
        super().cancel()
        abort = getattr(self._transport, "abort", None)
        with self.publish.lock:
            # The apply in flight is never stopped: only its answer says
            # what the server took.
            if abort is not None and not self.publish.applying:
                abort()

    def _release_uploads(self) -> None:
        """Cancel the uploads of a publish that stopped before its apply was
        sent; once sent, GeoLens may hold them."""
        if self.outcome.applied or self.publish.apply_sent:
            return
        failed = self.publish.cancel_uploads(self.publish.upload_jobs)
        if failed:
            QgsMessageLog.logMessage(
                "Couldn't cancel the uploads of a publish that stopped: "
                + ", ".join(failed)
                + ". GeoLens removes them in its daily cleanup.",
                LOG_TAG,
                Qgis.MessageLevel.Warning,
            )

    def run(self) -> bool:
        transport = self._transport
        tracks_upload = transport is not None and hasattr(transport, "upload_progress")
        restore = getattr(transport, "upload_progress", None)
        total = max(1, len(self.publish.uploads))

        def upload_progress(sent, size):
            if size and size > 0:
                share = (len(self.publish.upload_jobs) + min(1.0, sent / size)) / total
                self.setProgress(50 * share)

        if tracks_upload:
            transport.upload_progress = upload_progress
        try:
            self.publish.execute(
                self.isCanceled, self.setProgress, self.jobs_changed.emit
            )
            return self.outcome.error is None
        except Cancelled:
            self.outcome.cancelled = True
            self._release_uploads()
            return False
        except (GeoLensError, OSError, ValueError) as error:
            refused = (
                apply_refused(error)
                if self.publish.apply_sent
                else getattr(error, "status", None) is not None
            )
            if self.isCanceled() and not self.outcome.applied and not refused:
                # A request stopped by Cancel is a cancellation, not a failure;
                # an HTTP refusal is GeoLens's answer.
                self.outcome.cancelled = True
            else:
                self.outcome.error = error
            self._release_uploads()
            return False
        except Exception as error:  # noqa: BLE001  # broad: run() must not raise
            # An exception escaping a task's run() aborts QGIS.
            QgsMessageLog.logMessage(
                "".join(traceback.format_exception(error)),
                LOG_TAG,
                Qgis.MessageLevel.Critical,
            )
            self.outcome.error = error
            self._release_uploads()
            return False
        finally:
            if tracks_upload:
                transport.upload_progress = restore
            if self.folder is not None:
                shutil.rmtree(self.folder, ignore_errors=True)
