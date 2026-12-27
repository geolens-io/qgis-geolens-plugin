"""Share to GeoLens: the publish dialog and its Analyze step."""

from __future__ import annotations

import shutil
import threading
import traceback
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsMessageLog,
    QgsProject,
    QgsTask,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import Qt, QTimer, QUrl, pyqtSlot
from qgis.PyQt.QtGui import QDesktopServices, QFont
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..client import GeoLensError, same_server
from ..connection import GeoLensConnection, own_client
from ..connections import current_connection_name, saved_connections
from ..i18n import tr
from ..layer_info import RENEWING
from ..publish import analyze, compare, identity, thumbnail
from ..publish import run as publish_run
from ..publish.export import RASTER, TABLE, ExportTask, joined_layers, plan_export
from ..publish.manifest import (
    LEVEL_RANK,
    LayerChoice,
    Sharing,
    Skipped,
    basemap_layer,
    client_block,
    dataset_entry,
    draft,
    draw_rank,
    folders,
    item_sharing,
    map_title,
    match_basemap,
    set_public_fallback,
    set_sharing,
)
from ..publish.metadata import dataset_metadata, layer_title, layer_words
from ..publish.style.layer import hidden_fields
from .jobs_dock import RUNNING, JobsDock, Run
from .result_card import ResultCard, card_for

INSTALL_URL = "https://docs.getgeolens.com/guides/quickstart/install/"
LOG_TAG = "GeoLens"
# A sharing read that failed, as opposed to an item that has none.
UNREAD = object()
# (level, group ids) of an item only its owner and administrators can open.
NARROWEST = ("private", frozenset())
LEVELS = ("private", "internal", "public")
# Share of the dialog the Content tab's Item column may take; longer names elide.
ITEM_COLUMN_SHARE = 0.4
SEVERITY_ORDER = {analyze.ERROR: 0, analyze.WARNING: 1, analyze.INFO: 2}
# The most collections one request for them returns.
COLLECTIONS_LISTED = 200
# The overwrite warning's answers.
CONTINUE = "continue"
AS_NEW = "as_new"
CANCEL = "cancel"
# The other answers about copies that would open to more people.
KEEP = "keep"
WIDEN = "widen"


class DryRunTask(QgsTask):
    """Uploads the exported files, sends one dry run, then cancels the uploads.

    The server judges a dataset only against bytes staged for it, so Analyze
    has to upload. Nothing reuses those uploads: every one is cancelled
    however the task ends, and the export folder is removed. Read `response`,
    or `error`, once the task finishes.
    """

    def __init__(self, client, manifest, uploads, folder, description, abort=None):
        super().__init__(description, QgsTask.Flag.CanCancel)
        self.client = client
        self.manifest = manifest
        # (dataset entry, exported file) pairs; each entry's source gets its job id.
        self.uploads = uploads
        self.folder = folder
        # Stops the request in flight; the transport can do it between chunks.
        self._abort = abort
        # Once cleanup starts, an abort would kill the cancel request in flight.
        self._cleaning = False
        self._lock = threading.Lock()
        self.response: dict | None = None
        self.error: Exception | None = None
        self.job_ids: list[str] = []
        self.uncancelled: list[str] = []

    def cancel(self):
        super().cancel()
        with self._lock:
            if self._abort is not None and not self._cleaning:
                self._abort()

    def run(self) -> bool:
        steps = len(self.uploads) + 1
        try:
            for index, (entry, path) in enumerate(self.uploads):
                if self.isCanceled():
                    return False
                job_id = self.client.upload(path)
                self.job_ids.append(job_id)
                entry["sources"][0]["uri"] = f"upload:{job_id}"
                self.setProgress(100 * (index + 1) / steps)
            if self.isCanceled():
                return False
            self.response = self.client.apply_manifest(self.manifest)
            return True
        except (GeoLensError, OSError, ValueError) as error:
            # A request stopped by Cancel is a cancellation, not a failure.
            if not self.isCanceled():
                self.error = error
            return False
        except Exception as error:  # noqa: BLE001  # broad: run() must not raise
            # An exception escaping a task's run() aborts QGIS.
            QgsMessageLog.logMessage(
                "".join(traceback.format_exception(error)),
                LOG_TAG,
                Qgis.MessageLevel.Critical,
            )
            self.error = error
            return False
        finally:
            with self._lock:
                self._cleaning = True
            for job_id in self.job_ids:
                try:
                    self.client.cancel_job(job_id)
                except Exception:  # broad: keep cancelling; keep the first error
                    self.uncancelled.append(job_id)
            if self.folder is not None:
                shutil.rmtree(self.folder, ignore_errors=True)


class SharingUnread(GeoLensError):
    """GeoLens didn't say who can open an item a publish would change."""

    def __init__(self):
        super().__init__("GeoLens didn't say who can open a published item")


def raw_sharing(detail):
    """(level, group ids) of a map or dataset `detail` as the server holds
    them; None without a detail, UNREAD for one whose sharing can't be read."""
    if detail is None:
        return None
    level = detail.get("visibility") if isinstance(detail, dict) else None
    if not isinstance(level, str) or level not in LEVEL_RANK:
        return UNREAD
    groups = detail.get("groups")
    if groups is None:
        groups = []
    if not isinstance(groups, list):
        return UNREAD
    ids = [g.get("id") if isinstance(g, dict) else None for g in groups]
    if not all(isinstance(i, str) and i for i in ids):
        return UNREAD
    return detail["visibility"], frozenset(ids)


def included_by_default(hidden: bool, published: bool) -> bool:
    """Whether Include in map starts ticked for a layer the user made no choice
    about: a hidden one only when it was published to this server before."""
    return published or not hidden


def read_failed_message(error) -> analyze.Message:
    """The Analyze row for a failed read, naming a failed sharing read."""
    if not isinstance(error, SharingUnread):
        return analyze.error_message(error)
    return analyze.Message(
        "A099",
        analyze.ERROR,
        tr("GeoLens didn't say who can open the published items, so Analyze stopped."),
        fix=tr("Try Analyze again."),
    )


def kept_message(
    name: str, current: tuple, shown: Sharing, sent: Sharing, names: dict, layer_id=""
) -> analyze.Message:
    """Warning A056: `name`, at `current` (level, group ids), keeps narrower
    sharing set in GeoLens than `shown` while its entry sends `sent`; it says
    who won't see the item, naming groups by `names`."""
    level, groups = current
    rank = LEVEL_RANK.get(level, 0)
    shown_rank = LEVEL_RANK.get(shown.level, 0)
    if not sent.changed and rank < shown_rank:
        if rank == 1:
            who = tr("People outside your organization won't see it.")
        elif shown_rank == 1:
            who = tr("The rest of your organization won't see it.")
        else:
            who = tr(
                "The rest of your organization and people outside it won't see it."
            )
    else:
        left_out = frozenset(shown.groups or ()) - groups - frozenset(sent.groups or ())
        who = tr("These groups won't see it: {groups}.").format(
            groups=", ".join(sorted(names.get(g, g) for g in left_out))
        )
    return analyze.Message(
        "A056",
        analyze.WARNING,
        tr("Kept narrower sharing set in GeoLens: {item}. {who}").format(
            item=name, who=who
        ),
        layer=name,
        layer_id=layer_id,
        fix=tr("Share it in GeoLens, or lower the Sharing level."),
        action=analyze.FIX_SHARING,
    )


def sharing_refresh(
    client,
    mode,
    map_entry,
    layer_entries,
    specs,
    map_spec,
    shown,
    chosen,
    names,
    analyzed,
):
    """A function that decides a manifest's sharing fields again from a new
    read of the server, for the publish task to call just before an apply,
    and returns the A056 rows for the items that keep narrower sharing.

    `specs` holds each dataset entry's (dataset id, known levels, sent fields,
    known groups, layer name, layer id) by key, and `map_spec` the map's
    (known levels, known groups, name) or None; neither holds a new copy of
    something published before. `chosen` says the
    user picked the level shown, and `analyzed` holds Analyze's A056 rows by
    entry key (None for the map). An existing item the read can't see or
    parse keeps the decision made before and its row; so does every item
    when the read fails. With `hold_unread`, as for a map sent again after
    its data's jobs, an unread map raises `SharingUnread` instead. Sharing
    changes only if every decision succeeds. A preview needs readable grants.
    """

    def refresh(manifest, hold_unread=False):
        datasets = manifest.get("datasets") or ()
        # The task keeps the previous sharing decision on a failed refresh.
        # Leave the image out unless all its visible layers still allow it.
        maps = manifest.get("maps") or ()
        image = maps[0].pop("thumbnail", None) if maps else None
        visible = {
            layer.get("dataset_key")
            for layer in compare.map_layers(manifest)
            if layer.get("visible", True)
        }
        try:
            prior, states = read_sharing(
                client, mode, map_entry, layer_entries if datasets else []
            )
        except Exception as error:  # broad: unread sharing keeps Analyze's
            if hold_unread:
                raise SharingUnread() from error
            QgsMessageLog.logMessage(
                f"Sharing wasn't read again before the publish: {error}",
                LOG_TAG,
                Qgis.MessageLevel.Info,
            )
            return list(analyzed.values())
        decisions, rows = [], []
        for entry in datasets:
            spec = specs.get(entry.get("key"))
            if spec is None:
                continue
            dataset_id, known, sent, known_groups, name, layer_id = spec
            current = states.get(dataset_id) if dataset_id else None
            if dataset_id and (current is None or current is UNREAD):
                if entry["key"] in visible:
                    image = None
                if entry.get("key") in analyzed:
                    rows.append(analyzed[entry["key"]])
                continue
            decided, kept = item_sharing(
                current, known, sent, shown, known_groups, chosen
            )
            decisions.append((entry, decided))
            if kept:
                if entry["key"] in visible:
                    image = None
                rows.append(
                    kept_message(name, current, shown, decided, names, layer_id)
                )
        if map_spec is not None:
            known, known_groups, name = map_spec
            current = raw_sharing(prior)
            if map_entry.get("map_id") and (current is None or current is UNREAD):
                if hold_unread:
                    raise SharingUnread()
                image = None
                if None in analyzed:
                    rows.append(analyzed[None])
            else:
                decided, kept = item_sharing(
                    current, known, None, shown, known_groups, chosen
                )
                decisions += [(entry, decided) for entry in manifest.get("maps") or ()]
                if kept:
                    rows.append(kept_message(name, current, shown, decided, names))
        for entry, decided in decisions:
            set_sharing(entry, decided)
        set_public_fallback(manifest, shown.public_fallback)
        if image:
            maps[0]["thumbnail"] = image
        return rows

    return refresh


def last_known(level, groups) -> tuple | None:
    """(level, group ids) the project recorded for an item, or None."""
    if level not in LEVEL_RANK:
        return None
    return level, frozenset(groups if isinstance(groups, list) else ())


def opens_wider(state, shown: Sharing) -> bool:
    """Whether a new item shared as `shown` opens to more people than `state`
    (level, group ids) of the item it copies. An item whose sharing nobody
    knows counts as open to its owner and administrators only."""
    state = NARROWEST if state in (None, UNREAD) else state
    rank = LEVEL_RANK.get(shown.level, 0)
    now = LEVEL_RANK.get(state[0], 0)
    groups = frozenset(shown.groups or ())
    return rank > now or (rank == now == 0 and bool(groups - state[1]))


def copy_sharing(state, shown: Sharing, own_groups) -> Sharing:
    """What a new copy of an item open to `state` (level, group ids) is shared
    as by default: `shown`, unless that opens it to more people than the item.
    Of the item's groups only the caller's own, `own_groups`, can be sent."""
    if not opens_wider(state, shown):
        return shown
    level, groups = NARROWEST if state in (None, UNREAD) else state
    return Sharing(
        level="private" if level == "restricted" else level,
        groups=None if shown.groups is None else sorted(groups & own_groups),
        changed=True,
        public_fallback=shown.public_fallback,
    )


def keep_target(state, proposed: Sharing) -> Sharing:
    """Keep the target's grants only where the source also allows them."""
    level, groups = state
    if level == "restricted" and not groups:
        # Omission would inherit grants the publisher cannot see.
        return Sharing(level="private", groups=[], changed=True)
    if proposed.level == "private":
        common = groups.intersection(proposed.groups or ())
        if LEVEL_RANK[level] == 0 and common != groups:
            return replace(proposed, groups=sorted(common))
        if groups and proposed.groups is None:
            return replace(proposed, groups=[])
    return Sharing() if opens_wider(state, proposed) else proposed


def who_opens(level, groups, names: dict) -> str:
    """Who can open an item at `level`, naming its `groups` by `names`."""
    rank = LEVEL_RANK.get(level, 0)
    if rank == 2:
        return tr("everyone")
    if rank == 1:
        return tr("your organization")
    if groups:
        return ", ".join(sorted(names.get(g, g) for g in groups))
    return tr("owner and administrators")


def copies_changed_text(originals: bool) -> str:
    """Why a publish of new copies stopped: the sharing of the `originals`
    changed, or the sharing chosen for the copies did."""
    if originals:
        return tr(
            "Who can open the original items changed or couldn't be read, so "
            "nothing was published. Run Analyze again."
        )
    return tr(
        "The Sharing level or groups changed after you were asked about the new "
        "copies, so nothing was published. Run Analyze again."
    )


@dataclass(frozen=True)
class Original:
    """An item being copied, or with `made` an existing copy being updated."""

    # The layer it came from, "" for the map.
    item: str
    # A stopped publish can leave a manifest key without a server id.
    id: str | None
    label: str
    # Only current sharing can authorize a copy. The project history is for display.
    state: tuple | None
    remembered: tuple | None
    made: bool = False

    @property
    def seen(self) -> bool:
        return self.state is not None

    @property
    def private_default(self) -> bool:
        # A reader can see a restricted dataset without seeing its group grants.
        return not self.seen or self.state == ("restricted", frozenset())

    def audience(self, names: dict) -> str:
        state = self.state or self.remembered
        if state is None:
            return tr("unknown")
        audience = (
            tr("restricted (groups unavailable)")
            if state == ("restricted", frozenset())
            else who_opens(*state, names)
        )
        if not self.seen:
            return tr("last known access ({audience})").format(audience=audience)
        return audience


def layers_changed_text() -> str:
    return tr(
        "The layers changed after Analyze, so nothing was published. "
        "Run Analyze again."
    )


def read_copy(client, item, target, *, made=False):
    if not isinstance(target, str) or not target.strip():
        raise SharingUnread()
    read = client.dataset_detail if item else client.map_detail
    try:
        state = raw_sharing(read(target))
    except GeoLensError as error:
        # An absent source defaults to private. An update still needs its target.
        if made or error.status != 404:
            raise
        state = None
    else:
        if state is None or state is UNREAD:
            raise SharingUnread()
    label = target if item else tr("Map: {name}").format(name=target)
    return Original(item, target, label, state, None, made=made)


def existing_copies(client, response, keys, *, made=True):
    """Read copies Analyze found, as targets or as sources for new copies."""
    targets = {}
    for collection, kind in (("results", "dataset"), ("maps", "map")):
        for result in response.get(collection) or ():
            if not compare.existing_result(result):
                continue
            item = keys.get((kind, result.get(f"{kind}_key")))
            if item is None:
                continue
            target = result.get(f"{kind}_id")
            targets[item] = read_copy(client, item, target, made=made)
    return targets


def copy_audience(entry, current):
    """The audience a manifest entry writes or inherits from its target."""
    level, groups = current or NARROWEST
    if "groups" not in entry and level == "restricted" and not groups:
        raise GeoLensError(copies_changed_text(originals=True))
    return Sharing(
        level=entry.get("visibility", level),
        groups=list(entry.get("groups", groups)),
    )


def apply_check(client, originals, owners, first_datasets, shown, agreed, guarded):
    """Check the outgoing entries against the dry run and copy consent.

    `owners` maps dataset keys to layer ids. A map-only retry still checks
    the sources of new copies against the dataset entries already sent.
    `agreed` records the states the user saw by item and server id, since
    both the original and a copy found by the dry run can need consent.
    """

    text = copies_changed_text(originals=True)
    changed = layers_changed_text()
    selected = (shown.level, frozenset(shown.groups or ()))
    keeping = {
        o.item
        for o in originals
        if o.item not in agreed and opens_wider(o.state, shown)
    }

    def check(canceled, manifest):
        datasets = manifest.get("datasets") or ()
        if compare.changed_inputs(guarded, manifest):
            raise GeoLensError(changed)
        entries = {owners[d["key"]]: d for d in datasets or first_datasets}
        if manifest.get("maps"):
            entries[""] = manifest["maps"][0]
        checks, targets = [], {}
        for original in originals:
            if canceled():
                return
            item = original.item
            if item not in entries or (not datasets and item and original.made):
                continue
            if original.id is None:
                checks.append((original, None))
                continue
            read = client.dataset_detail if item else client.map_detail
            try:
                state = raw_sharing(read(original.id))
            except Exception as error:  # broad: any failure leaves it unread
                if canceled():
                    return
                if not original.seen and getattr(error, "status", None) == 404:
                    state = None
                else:
                    QgsMessageLog.logMessage(
                        f"Couldn't read who can open a copied item: {error}",
                        LOG_TAG,
                        Qgis.MessageLevel.Info,
                    )
                    raise GeoLensError(text) from error
            else:
                if state is None or state is UNREAD:
                    raise GeoLensError(text)
            if original.made:
                targets[item] = state
            checks.append((original, state))

        for original, state in checks:
            item = original.item
            audience = copy_audience(entries[item], targets.get(item))
            approvals = agreed.get(item, {})
            approved = original.id in approvals and approvals[original.id] == state
            if not approved and opens_wider(state, audience):
                raise GeoLensError(text)
            if item in keeping:
                if opens_wider(original.state, audience):
                    raise GeoLensError(text)
            elif original.made:
                # Refresh can omit sharing after the copy was narrowed.
                # The level the user chose still needs consent in that case.
                if opens_wider(selected, audience) or (
                    not approved and opens_wider(state, shown)
                ):
                    raise GeoLensError(text)

    return check


def server_sharing(detail) -> tuple | None:
    """(level, group ids) of a map or dataset `detail` as the Sharing controls
    show it, or None without one or when it is unreadable."""
    state = raw_sharing(detail)
    if state is None or state is UNREAD:
        return None
    level, groups = state
    return ("private" if level == "restricted" else level), groups


def read_sharing(client, mode, entry, layer_entries) -> tuple:
    """The detail whose sharing the dialog shows (the map's, or in layer mode
    the first published dataset's) and each published dataset's state."""
    prior = None
    try:
        if mode == "map" and entry.get("map_id"):
            prior = client.map_detail(entry["map_id"])
        elif mode == "layer":
            published = next((e for e in layer_entries if e.get("dataset_id")), None)
            if published:
                prior = client.dataset_detail(published["dataset_id"])
    except GeoLensError as error:
        # A deleted or hidden item (404) has no prior: GeoLens refuses a key
        # whose item the caller can't see and creates a deleted one anew. A
        # 403 says nothing about the item, so its sharing is unread.
        if getattr(error, "status", None) != 404:
            raise
    return prior, dataset_states(client, layer_entries)


def dataset_states(client, entries) -> dict:
    """(visibility, group ids) of each published dataset in `entries`, or
    UNREAD for one whose detail can't be read."""
    found = {}
    for entry in entries:
        dataset_id = entry.get("dataset_id")
        if not dataset_id or entry.get("reference") or dataset_id in found:
            continue
        try:
            detail = client.dataset_detail(dataset_id)
        except GeoLensError as error:
            # A deleted or hidden dataset has no state; see read_sharing.
            if getattr(error, "status", None) != 404:
                raise
            continue
        found[dataset_id] = raw_sharing(detail)
    return found


class MessagesTable(QTableWidget):
    """Analyze rows; Enter or a double-click runs the row's fix."""

    COLUMNS = 5

    def __init__(self, run_fix):
        super().__init__(0, self.COLUMNS)
        self._run_fix = run_fix
        self.setHorizontalHeaderLabels(
            [tr("Type"), tr("Code"), tr("Layer"), tr("Message"), tr("Fix")]
        )
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setTabKeyNavigation(False)
        self.setWordWrap(True)
        self.verticalHeader().setVisible(False)
        header = self.horizontalHeader()
        for column in (3, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        # Each row is as high as its whole text, measured once all columns have
        # their new width. A scroll bar that came and went would change it again.
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        header.sectionResized.connect(
            self._fit_rows, Qt.ConnectionType.QueuedConnection
        )
        self.setAccessibleName(tr("Analyze messages"))
        self.cellDoubleClicked.connect(lambda row, _column: self._run_fix(row))

    @pyqtSlot(int, int, int)
    def _fit_rows(self, *_):
        self.resizeRowsToContents()

    def fit_columns(self):
        """Give the short columns their text's width, a layer's name at most
        a quarter of the table's, and the messages the rest."""
        for column in range(3):
            self.resizeColumnToContents(column)
        self.setColumnWidth(2, min(self.columnWidth(2), max(self.width() // 4, 80)))
        self.resizeRowsToContents()

    def keyPressEvent(self, event):
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and self.currentRow() >= 0
        ):
            self._run_fix(self.currentRow())
            event.accept()
            return
        super().keyPressEvent(event)


def change_text(kind: str) -> str:
    return {
        compare.ADDED: tr("Layer added to the map"),
        compare.REMOVED: tr("Layer removed from the map; its data stays on the server"),
        compare.RESTYLED: tr("Layer styling changed"),
        compare.MOVED: tr("Layer order changed"),
        compare.REPLACED: tr("Data replaced or sharing updated"),
        compare.NEW: tr("New data"),
    }.get(kind, kind)


# The most of the replaced items the warning shows without scrolling, and the
# least of the Compare list, in pixels.
SUMMARY_HEIGHT = 260
CHANGES_HEIGHT = 140


def _add_cancel_button(box):
    button = box.addButton(QDialogButtonBox.StandardButton.Cancel)
    if button.text() == "Cancel":
        # The Jobs mnemonic conflicts with Continue, including Chinese (&C).
        button.setText(tr("&Cancel").split("(&")[0].replace("&", ""))
    return button


class OverwriteDialog(QDialog):
    """Warns before a publish replaces what is on the server, as Pro does.

    `choice` is CONTINUE, AS_NEW or CANCEL once the dialog closes.
    """

    def __init__(self, info: compare.Overwrite, server: str, parent=None):
        super().__init__(parent)
        self.choice = CANCEL
        layout = QVBoxLayout(self)
        if info.reused:
            self.setWindowTitle(tr("Publish a new map?"))
            lines = [
                tr(
                    'Continue creates the map "{name}" on {server}. '
                    "Analyze expects to reuse the existing data for these layers:"
                ).format(name=info.created_map, server=server)
            ]
            lines += ["• " + name for name in info.reused]
            lines.append(tr("Continue may overwrite edits made since Analyze."))
            summary_name = tr("New map and existing data")
            copy_note = tr(
                "Publish as new creates the map and a new dataset for each listed "
                "layer. This project uses the copies for future publishes."
            )
        else:
            self.setWindowTitle(tr("Overwrite on GeoLens?"))
            if info.skipped and not (info.map_name or info.datasets):
                lines = [tr("Connected to {server}.").format(server=server)]
                summary_name = self.windowTitle()
            else:
                lines = [
                    tr("This publish replaces or updates items on {server}:").format(
                        server=server
                    )
                ]
                summary_name = tr("What this publish replaces")
            copy_note = tr(
                "Publish as new keeps those items as they are and publishes "
                "new ones instead."
            )
        if info.map_name:
            text = tr("Map: {name}").format(name=info.map_name)
            if info.new_name:
                text = tr('Map: {name}, which will be called "{new_name}"').format(
                    name=info.map_name, new_name=info.new_name
                )
            lines.append("• " + text)
        for name in info.datasets:
            lines.append("• " + tr("Data: {name}").format(name=name))
        if info.skipped:
            lines.append(tr("Continue may overwrite edits made since Analyze."))
            lines += [
                "• " + tr("Data: {name}").format(name=name) for name in info.skipped
            ]
        lines += ["• " + text for text in info.edited]
        if info.created_map and not info.reused:
            lines.append(
                tr("It creates a new map: {name}").format(name=info.created_map)
            )
        if info.styling == "replace_if_unedited":
            lines.append(
                tr(
                    "If layer styling changed in GeoLens since it was last published, "
                    "the map keeps all its styling. Otherwise GeoLens applies the "
                    "project's layer styling and keeps edits to the view, basemap "
                    "or bookmarks."
                )
            )
        elif info.styling == "replace":
            lines.append(
                tr(
                    "The map's styling is replaced with this project's, "
                    "including edits made in GeoLens."
                )
            )
        self.summary = QLabel("\n".join(lines))
        # Names are shown as written, never as markup.
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.summary.setAlignment(Qt.AlignmentFlag.AlignTop)
        # A map can replace more items than fit on a screen.
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidget(self.summary)
        self.scroll.setAccessibleName(summary_name)
        layout.addWidget(self.scroll, 1)
        self.as_new_note = QLabel(copy_note)
        self.as_new_note.setWordWrap(True)
        layout.addWidget(self.as_new_note)
        self.changes = QTreeWidget()
        self.changes.setHeaderLabels([tr("Change"), tr("Item")])
        self.changes.setAccessibleName(tr("What changes"))
        self.changes.setRootIsDecorated(False)
        for kind, name in info.changes:
            item = QTreeWidgetItem([change_text(kind), name])
            for column in range(2):
                item.setToolTip(column, item.text(column))
            self.changes.addTopLevelItem(item)
        if not info.changes:
            empty = QTreeWidgetItem([tr("No layer comparison available.")])
            self.changes.addTopLevelItem(empty)
            empty.setFirstColumnSpanned(True)
        # Let the spanned prompt fill the row, but scroll long item names.
        self.changes.header().setStretchLastSection(not info.changes)
        self.changes.header().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.changes.setMinimumHeight(CHANGES_HEIGHT)
        self.changes.hide()
        layout.addWidget(self.changes, 1)
        box = QDialogButtonBox()
        self.compare_button = box.addButton(
            tr("C&ompare"), QDialogButtonBox.ButtonRole.ActionRole
        )
        self.new_button = box.addButton(
            tr("Publish as &new"), QDialogButtonBox.ButtonRole.ActionRole
        )
        self.continue_button = box.addButton(
            tr("&Continue"), QDialogButtonBox.ButtonRole.AcceptRole
        )
        self.cancel_button = _add_cancel_button(box)
        for button in (self.compare_button, self.new_button, self.continue_button):
            button.setAccessibleName(button.text().replace("&", ""))
        self.compare_button.setCheckable(True)
        self.compare_button.toggled.connect(self._show_changes)
        self.new_button.clicked.connect(lambda *_: self._close(AS_NEW))
        self.continue_button.clicked.connect(lambda *_: self._close(CONTINUE))
        box.rejected.connect(self.reject)
        layout.addWidget(box)
        self.continue_button.setDefault(True)
        self.resize(560, self.sizeHint().height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # The Compare list would squeeze the text below its height otherwise.
        needed = self.summary.heightForWidth(self.scroll.viewport().width())
        self.scroll.setMinimumHeight(min(needed, SUMMARY_HEIGHT))

    def _show_changes(self, shown):
        self.changes.setVisible(shown)
        # The list gets the height the text has no use for.
        self.layout().setStretchFactor(self.scroll, 0 if shown else 1)
        if shown:
            # Room for the list beside the text, as far as the screen allows.
            screen = self.screen().availableGeometry().height()
            wanted = max(self.height(), self.sizeHint().height()) + CHANGES_HEIGHT
            self.resize(self.width(), min(wanted, int(screen * 0.9)))

    def _close(self, choice):
        self.choice = choice
        self.accept()

    def ask(self) -> str:
        self.exec()
        return self.choice


class WiderCopiesDialog(QDialog):
    """Asks before a new copy opens to more people than its original.

    `copies` lists (item, who can open it, who could open the copy). `choice`
    is KEEP, WIDEN or CANCEL once the dialog closes.
    """

    def __init__(self, copies, parent=None, *, groups_unavailable=False):
        super().__init__(parent)
        self.choice = CANCEL
        self.setWindowTitle(tr("Share the copies with more people?"))
        layout = QVBoxLayout(self)
        if groups_unavailable:
            summary = tr(
                "The sharing on the General tab could give more people access. "
                "When the original's groups are unavailable, only the owner and "
                "administrators can open the new copy by default."
            )
            keep = tr("&Use default sharing")
        else:
            summary = tr(
                "With the sharing on the General tab, more people could open "
                "these new copies than can open the originals. By default each "
                "copy is shared like its original."
            )
            keep = tr("&Share like the originals")
        self.summary = QLabel(summary)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.items = QTreeWidget()
        self.items.setHeaderLabels([tr("Item"), tr("Original"), tr("New copy")])
        self.items.setAccessibleName(tr("Who could open the new copies"))
        self.items.setAccessibleDescription(self.summary.text())
        self.items.setRootIsDecorated(False)
        for texts in copies:
            row = QTreeWidgetItem(list(texts))
            for column, text in enumerate(texts):
                row.setToolTip(column, text)
            self.items.addTopLevelItem(row)
        self.items.header().setStretchLastSection(False)
        self.items.header().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.items.setMinimumHeight(CHANGES_HEIGHT)
        layout.addWidget(self.items, 1)
        box = QDialogButtonBox()
        self.keep_button = box.addButton(keep, QDialogButtonBox.ButtonRole.AcceptRole)
        self.widen_button = box.addButton(
            tr("Share with &more people"), QDialogButtonBox.ButtonRole.ActionRole
        )
        self.cancel_button = _add_cancel_button(box)
        for button in (self.keep_button, self.widen_button):
            button.setAccessibleName(button.text().replace("&", ""))
        self.keep_button.clicked.connect(lambda *_: self._close(KEEP))
        self.widen_button.clicked.connect(lambda *_: self._close(WIDEN))
        box.rejected.connect(self.reject)
        layout.addWidget(box)
        self.keep_button.setDefault(True)
        self.resize(560, self.sizeHint().height())

    def _close(self, choice):
        self.choice = choice
        self.accept()

    def ask(self) -> str:
        self.exec()
        return self.choice


class PublishDialog(QDialog):
    """Share a project as a web map, or layers as web layers, to GeoLens.

    `mode` is "map" or "layer". `layers` are the layers to share, top to
    bottom; a map shares the project's layers when it is None. `jobs` is the
    Jobs dock that follows a publish once it starts. `opener` replaces the
    QGIS transport in tests.
    """

    def __init__(
        self,
        iface,
        mode="map",
        layers=None,
        dock=None,
        opener=None,
        plugin_version="",
        project=None,
        jobs=None,
    ):
        super().__init__(iface.mainWindow())
        self.iface = iface
        self.mode = mode
        self.dock = dock
        if jobs is None:
            jobs = JobsDock(iface)
            iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, jobs)
            jobs.hide()
        self.jobs = jobs
        self._opener = opener
        self.plugin_version = plugin_version
        self.project = project or QgsProject.instance()
        self.layers = list(layers) if layers is not None else self._project_layers()
        # Item column: its width fitted to the rows, and the width last set here.
        self._item_natural = 0
        self._item_auto: int | None = None
        self.connection: GeoLensConnection | None = None
        self.document: dict = {}
        self.messages: list[analyze.Message] = []
        self.analyzed = False
        # Layer choices and styles changed, and their count when Analyze began.
        self._layer_edits = 0
        self._analyze_edits = 0
        self._analyzed_layout: tuple = ()
        self._analyzed_details: tuple = ()
        self._analyzed_fields: dict[str, dict] = {}
        self._check_wider: set[str] = set()
        self._check_kept: dict[str, Original] = {}
        # The keys the project linked to GeoLens when Analyze built its draft.
        self._analyzed_keys: tuple | None = None
        self._analyzed_selection: tuple | None = None
        self.last_manifest: dict | None = None
        # The map's (level, group ids) on the server, read just before each
        # Analyze and publish; None when unknown.
        self._map_state: tuple | None = None
        # Its name there, read with it.
        self._map_name = ""
        self._loaded_level: str | None = None
        # Layers the user unticked, which stay out whichever server is chosen.
        self._left_out: set[str] = set()
        self._setting_includes = False
        # The sharing level Analyze's messages were written for.
        self._analyzed_level: str | None = None
        # Whether it found fields hidden in QGIS among the published data.
        self._analyzed_hidden_fields = False
        # The dataset each included layer updates, by layer id.
        self._analyzed_updates: dict[str, str] = {}
        # The same for datasets GeoLens no longer shows: deleted, or hidden.
        self._analyzed_gone: dict[str, str] = {}
        # The published dataset each included layer gets a new copy of.
        self._analyzed_copies: dict[str, str] = {}
        # A selection copies its source even on the layer's first publish.
        self._analyzed_sources: dict[str, str] = {}
        self._loaded_groups: frozenset = frozenset()
        self._prefilled_groups: frozenset = frozenset()
        self._loaded_states: dict[str, tuple] = {}
        self._loaded_id: str | None = None
        self._tasks: list[QgsTask] = []
        # The next step, waiting for QGIS to clear the finished task.
        self._pending_step = None
        self._export_folder: Path | None = None
        self._generation = 0
        # The Name Analyze submitted, which Content lists even if the field changes.
        self._analyzed_name = ""
        # Layer names by key as Analyze saw them: a layer may be removed mid-run.
        self._choice_names: dict[str, str] = {}
        # Keys given to layers and the map not yet published, per server URL,
        # so each Analyze and the publish after it use the same ones.
        self._fresh_keys: dict[str, dict[str, str]] = {}
        self._key_owners: dict[str, str] = {}
        # Analyze can find a target the project hasn't recorded yet. It
        # becomes a source if Publish as new discards its manifest key.
        self._unsent_sources: dict[str, dict[str, dict[str, str]]] = {}
        self._recovered: list[Original] = []
        # The server the General fields and the ticks belong to, what they were
        # filled with there, and what the user changed since, by server.
        self._shown_server = ""
        self._filled: dict[str, str] = {}
        self._typed: dict[str, dict[str, str]] = {}
        self._ticked: dict[str, set[str]] = {}
        # The fields whose remembered values differ between the layers.
        self._differing: set[str] = set()
        # The ids of all collections there, or None when they aren't known.
        self._collection_ids: set[str] | None = None
        # The collection as last sent there.
        self._sent_collection: dict | None = None
        # Copies shared like their original instead of as shown, by layer id, ""
        # the map: no later publish from this dialog opens them wider by itself.
        self._kept_copies: set[str] = set()
        # What it and _fresh_keys held before the overwrite warning's answer.
        self._before_as_new: tuple | None = None
        # What is published as new, per server URL: layer ids, "" the map.
        self._as_new: dict[str, set[str]] = {}
        # The last dry run's answer, which the overwrite warning compares from.
        self._dry_run: dict | None = None
        # Each published dataset's (visibility, group ids), read with it.
        self._dataset_states: dict[str, tuple] = {}
        self._dry_names: dict[str, str] = {}
        self._publish_task: publish_run.PublishTask | None = None
        self._publish_run: Run | None = None
        self._displayed_run: Run | None = None
        self._thumbnail_job = None
        self.result_card: ResultCard | None = None
        self.result_tab: QWidget | None = None
        # Ask before a publish replaces anything, and before a copy opens to
        # more people; tests replace them.
        self.overwrite_prompt = self._ask_overwrite
        self.wider_prompt = None
        self.setWindowTitle(
            tr("Share as Web Map") if mode == "map" else tr("Share as Web Layer")
        )
        self.setObjectName("GeoLensPublishDialog")
        self._build_ui()
        self._fill_connections()
        self.project.layersWillBeRemoved.connect(self._layers_removed)
        self.project.cleared.connect(self._stop_following)
        self.project.layerTreeRoot().visibilityChanged.connect(self._show_layer_names)
        self.jobs.run_finished.connect(self._run_finished)

    # Layout

    def _build_ui(self):
        root = QVBoxLayout(self)
        server_row = QHBoxLayout()
        self.connection_combo = QComboBox()
        server_label = QLabel(tr("&Server:"))
        server_label.setBuddy(self.connection_combo)
        self.no_server_button = QPushButton(tr("No server yet?"))
        self.no_server_button.setFlat(True)
        self.no_server_button.setToolTip(
            tr("Find out how to run your own GeoLens server.")
        )
        self.no_server_button.setAccessibleName(tr("No server yet?"))
        self.no_server_button.clicked.connect(
            lambda *_: QDesktopServices.openUrl(QUrl(INSTALL_URL))
        )
        server_row.addWidget(server_label)
        server_row.addWidget(self.connection_combo, 1)
        server_row.addWidget(self.no_server_button)
        root.addLayout(server_row)

        self.tabs = QTabWidget()
        self.tabs.setAccessibleName(tr("Share settings"))
        self.general_tab = self._build_general()
        self.configuration_tab = self._build_configuration()
        self.content_tab = self._build_content()
        self.messages_tab = self._build_messages()
        self.tabs.addTab(self.general_tab, tr("General"))
        self.tabs.addTab(self.configuration_tab, tr("Configuration"))
        self.tabs.addTab(self.content_tab, tr("Content"))
        root.addWidget(self.tabs, 1)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setAccessibleName(tr("Status"))
        progress_row = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setAccessibleName(tr("Analyze progress"))
        self.cancel_button = QPushButton(tr("&Cancel Analyze"))
        self.cancel_button.setAccessibleName(tr("Cancel Analyze"))
        self.cancel_button.clicked.connect(self.cancel_running)
        progress_row.addWidget(self.progress, 1)
        progress_row.addWidget(self.cancel_button)
        self.progress.hide()
        self.cancel_button.hide()
        root.addWidget(self.status)
        root.addLayout(progress_row)

        buttons = QHBoxLayout()
        self.analyze_button = QPushButton(tr("&Analyze"))
        self.analyze_button.setToolTip(
            tr(
                "Check what would be published. The files uploaded for the "
                "check are removed afterwards."
            )
        )
        self.analyze_button.clicked.connect(self.analyze)
        self.publish_button = QPushButton(tr("&Publish"))
        self.publish_button.setEnabled(False)
        self.publish_button.clicked.connect(self.publish)
        self.jobs_button = QPushButton(tr("&Jobs"))
        self.jobs_button.setToolTip(tr("Show the GeoLens Jobs panel."))
        self.jobs_button.clicked.connect(self.show_jobs)
        self.close_button = QPushButton(tr("Close"))
        self.close_button.clicked.connect(self.reject)
        self.as_new_box = QCheckBox(tr("Publish as &new"))
        self.as_new_box.setAccessibleName(tr("Publish as new"))
        self.as_new_box.setToolTip(
            tr(
                "Leave what this project published to this server before as it is, "
                "and publish new items instead."
            )
        )
        self.as_new_box.toggled.connect(self._as_new_toggled)
        buttons.addWidget(self.as_new_box)
        buttons.addStretch(1)
        for button in (
            self.analyze_button,
            self.publish_button,
            self.jobs_button,
            self.close_button,
        ):
            button.setAccessibleName(button.text().replace("&", ""))
            buttons.addWidget(button)
        root.addLayout(buttons)

        QWidget.setTabOrder(self.connection_combo, self.no_server_button)
        QWidget.setTabOrder(self.no_server_button, self.tabs)
        QWidget.setTabOrder(self.close_button, self.connection_combo)
        self.connection_combo.currentIndexChanged.connect(self._connection_chosen)
        self.resize(640, 560)
        self._update_publish()

    def _build_general(self):
        page = QWidget()
        form = QFormLayout(page)
        self.name_edit = QLineEdit(self._default_name())
        self.summary_edit = QPlainTextEdit()
        self.summary_edit.setTabChangesFocus(True)
        self.summary_edit.setFixedHeight(64)
        self.tags_edit = QLineEdit()
        self.tags_edit.setPlaceholderText(tr("Comma-separated"))
        self.collection_combo = QComboBox()
        self.collection_combo.setEditable(True)
        self.collection_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.collection_combo.addItem("", None)
        if self.mode == "layer" and len(self.layers) != 1:
            self.name_edit.setEnabled(False)
            self.name_edit.setToolTip(tr("Each layer is published under its own name."))
        self.sharing_combo = QComboBox()
        self.sharing_combo.addItem(tr("Private (owner and administrators)"), "private")
        self.sharing_combo.addItem(tr("Organization"), "internal")
        self.sharing_combo.addItem(tr("Everyone (public)"), "public")
        self.sharing_combo.setPlaceholderText(tr("Choose who can open it"))
        self.sharing_combo.setCurrentIndex(-1)
        self.groups_list = QListWidget()
        self.groups_list.setFixedHeight(80)
        self.groups_list.setEnabled(False)
        self.groups_list.setToolTip(
            tr("Connect to list the groups you can share with.")
        )
        self.public_fallback = QCheckBox(tr("If Everyone is refused, use Organization"))
        rows = (
            (tr("&Name:"), self.name_edit),
            (tr("&Description:"), self.summary_edit),
            (tr("&Tags:"), self.tags_edit),
            (tr("C&ollection:"), self.collection_combo),
            (tr("S&haring level:"), self.sharing_combo),
            (tr("&Groups:"), self.groups_list),
        )
        for text, widget in rows:
            label = QLabel(text)
            label.setBuddy(widget)
            form.addRow(label, widget)
            widget.setAccessibleName(text.replace("&", "").rstrip(":"))
        form.addRow(self.public_fallback)
        order = [widget for _, widget in rows] + [self.public_fallback]
        for first, second in zip(order, order[1:]):
            QWidget.setTabOrder(first, second)
        self.sharing_combo.currentIndexChanged.connect(self._sharing_changed)
        self.groups_list.itemChanged.connect(self._sharing_changed)
        return page

    def _build_configuration(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.layers_table = QTableWidget(len(self.layers), 3)
        self.layers_table.setHorizontalHeaderLabels(
            [tr("Layer"), tr("Selected features only"), tr("Include in map")]
        )
        self.layers_table.setAccessibleName(tr("Layers to share"))
        self.layers_table.verticalHeader().setVisible(False)
        self.layers_table.setTabKeyNavigation(False)
        self.layers_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.layers_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.selected_only: dict[str, QCheckBox] = {}
        self.in_map: dict[str, QCheckBox] = {}
        for row, layer in enumerate(self.layers):
            name_item = QTableWidgetItem()
            name_item.setData(Qt.ItemDataRole.UserRole, layer.id())
            self.layers_table.setItem(row, 0, name_item)
            selected = QCheckBox()
            has_selection = (
                hasattr(layer, "selectedFeatureCount")
                and layer.selectedFeatureCount() > 0
            )
            selected.setEnabled(has_selection)
            self.layers_table.setCellWidget(row, 1, selected)
            self.selected_only[layer.id()] = selected
            selected.toggled.connect(self._layers_changed)
            include = QCheckBox()
            include.setEnabled(self.mode == "map")
            self.layers_table.setCellWidget(row, 2, include)
            self.in_map[layer.id()] = include
            include.toggled.connect(partial(self._include_toggled, layer.id()))
            for signal, slot in self._layer_signals(layer):
                signal.connect(slot)
        self._show_layer_names()
        layout.addWidget(self.layers_table, 1)
        form = QFormLayout()
        self.editing_label = QLabel(tr("Unknown until connected."))
        editing_caption = QLabel(tr("Feature editing on the server:"))
        form.addRow(editing_caption, self.editing_label)
        self.styling_combo = QComboBox()
        self.styling_combo.addItem(
            tr("Keep styling edited in GeoLens"), "replace_if_unedited"
        )
        self.styling_combo.addItem(tr("Replace styling with this project's"), "replace")
        self.styling_combo.setEnabled(self.mode == "map")
        styling_label = QLabel(tr("St&yling on republish:"))
        styling_label.setBuddy(self.styling_combo)
        self.styling_combo.setAccessibleName(tr("Styling on republish"))
        form.addRow(styling_label, self.styling_combo)
        layout.addLayout(form)
        return page

    def _show_layer_names(self, *_):
        """List each layer by its name, and say which ones the project hides."""
        layers = {layer.id(): layer for layer in self.layers}
        visible = self._tree_visibility()
        for row in range(self.layers_table.rowCount()):
            item = self.layers_table.item(row, 0)
            layer_id = item.data(Qt.ItemDataRole.UserRole)
            if layer_id not in layers:
                continue
            name = layers[layer_id].name()
            if not visible.get(layer_id, True):
                name = tr("{layer} (hidden)").format(layer=name)
            item.setText(name)
            for column, text in (
                (1, tr("Selected features only: {layer}")),
                (2, tr("Include in map: {layer}")),
            ):
                box = self.layers_table.cellWidget(row, column)
                box.setAccessibleName(text.format(layer=name))

    def _include_toggled(self, layer_id, checked):
        if not self._setting_includes:
            if checked:
                self._left_out.discard(layer_id)
                self._ticked.setdefault(self._shown_server, set()).add(layer_id)
            else:
                self._left_out.add(layer_id)
                for ticked in self._ticked.values():
                    ticked.discard(layer_id)
        self._layers_changed()

    def _set_default_includes(self):
        """Tick the layers to include on the chosen server: those last published
        there and new visible ones. A layer the user unticked stays out; ticking
        one counts for one server only."""
        if self.mode != "map":
            return
        saved = self._saved()
        visible = self._tree_visibility()
        copies = (
            identity.assign_keys(
                self.layers, saved.url, dict(self._fresh_keys.get(saved.url, {}))
            )[1]
            if saved is not None
            else set()
        )
        remembered = (
            identity.remembered_details(self.project, saved.url) if saved else {}
        )
        left_out = self._left_out | set(remembered.get("left_out") or ())
        ticked = self._ticked.get(self._shown_server, ())
        self._setting_includes = True
        for layer in self.layers:
            lid = layer.id()
            published = (
                saved is not None
                and lid not in copies
                and bool(identity.layer_entry(layer, saved.url).get("manifest_key"))
            )
            self.in_map[lid].setChecked(
                lid in ticked
                or (
                    lid not in left_out
                    and included_by_default(not visible.get(lid, True), published)
                )
            )
        self._setting_includes = False

    def _layer_signals(self, layer):
        """The signals that say `layer` no longer is what Analyze read, and the
        slot for each."""
        found = [
            (layer.styleChanged, self._style_changed),
            (layer.nameChanged, self._name_changed),
        ]
        if isinstance(layer, QgsVectorLayer) or not layer.customProperty(
            "geolens/dataset_id"
        ):
            # A GeoLens tile layer gets a new source whenever its token renews.
            found.append((layer.dataSourceChanged, self._source_changed))
        if isinstance(layer, QgsVectorLayer):
            found += [
                (layer.selectionChanged, self._selection_changed),
                (layer.subsetStringChanged, self._source_changed),
                (layer.layerModified, self._source_changed),
                (layer.afterCommitChanges, self._source_changed),
            ]
        return found

    def _build_content(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.content_tree = QTreeWidget()
        self.content_tree.setHeaderLabels(
            [tr("Item"), tr("Action"), tr("Size"), tr("Compare"), tr("Key")]
        )
        self.content_tree.setAccessibleName(tr("What will be published"))
        placeholder = QTreeWidgetItem(
            [tr("Run Analyze to list what would be published.")]
        )
        self.content_tree.addTopLevelItem(placeholder)
        placeholder.setFirstColumnSpanned(True)
        layout.addWidget(self.content_tree)
        return page

    def _build_messages(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.messages_table = MessagesTable(self.run_fix)
        layout.addWidget(self.messages_table, 1)
        self.no_messages = QLabel(tr("Analyze found nothing to report."))
        self.no_messages.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.no_messages.hide()
        layout.addWidget(self.no_messages)
        row = QHBoxLayout()
        self.fix_button = QPushButton(tr("&Run fix"))
        self.fix_button.setAccessibleName(tr("Run fix"))
        self.fix_button.setToolTip(tr("Run the fix of the selected message."))
        self.fix_button.clicked.connect(
            lambda *_: self.run_fix(self.messages_table.currentRow())
        )
        row.addStretch(1)
        row.addWidget(self.fix_button)
        layout.addLayout(row)
        self.messages_table.itemSelectionChanged.connect(self._fix_available)
        self._fix_available()
        return page

    # State

    def _project_layers(self):
        root = self.project.layerTreeRoot()
        return [node.layer() for node in root.findLayers() if node.layer()]

    def _included(self) -> list:
        """The layers to share: in a map, only the ones ticked under Include in
        map. Nothing about any other layer may reach the server."""
        if self.mode != "map":
            return list(self.layers)
        return [layer for layer in self.layers if self.in_map[layer.id()].isChecked()]

    def _default_name(self):
        if self.mode == "layer":
            return layer_title(self.layers[0]) if len(self.layers) == 1 else ""
        title = self.project.metadata().title() or self.project.title()
        if title:
            return title
        name = Path(self.project.fileName()).stem if self.project.fileName() else ""
        return name

    # What the General tab holds, kept for each server

    def _fields(self) -> dict[str, str]:
        return {
            "name": self.name_edit.text(),
            "description": self.summary_edit.toPlainText(),
            "tags": self.tags_edit.text(),
            "collection": self.collection_combo.currentText(),
        }

    def _show_field(self, field, text):
        if field == "name":
            self.name_edit.setText(text)
        elif field == "description":
            self.summary_edit.setPlainText(text)
        elif field == "tags":
            self.tags_edit.setText(text)
        else:
            self.collection_combo.setCurrentText(text)

    def _refill(self, field, text):
        """Show `text`, which GeoLens gives a field, unless the user changed it."""
        untouched = self._fields()[field] == self._filled.get(field)
        self._filled[field] = text
        if untouched and field not in self._typed.get(self._shown_server, {}):
            self._show_field(field, text)

    def _last_details(self, saved) -> dict:
        """What the dialog held when this last was published to `saved`, or {}."""
        if self.mode == "map":
            details = identity.remembered_details(self.project, saved.url)
            name = identity.map_entry(self.project, saved.url).get("name")
            return {"name": name, **details}
        own = [self._own_details(layer, saved) for layer in self.layers]
        if len(own) == 1:
            return own[0]
        return {
            field: value
            for field, value in (own[0] if own else {}).items()
            if field != "name" and all(o.get(field) == value for o in own)
        }

    def _own_details(self, layer, saved) -> dict:
        """What was last published to `saved` for `layer` alone. A name or
        description typed there ends when the layer's own changes in QGIS."""
        stored = identity.layer_entry(layer, saved.url).get("details")
        details = dict(stored) if isinstance(stored, dict) else {}
        before = details.pop("of", None)
        for field, text in layer_words(layer).items():
            if not isinstance(before, dict) or before.get(field) != text:
                details.pop(field, None)
        return details

    def _differing_fields(self, saved) -> set[str]:
        """The General fields whose remembered values differ between layers."""
        if self.mode == "layer" and len(self.layers) > 1:
            own = [self._own_details(layer, saved) for layer in self.layers]
            parts = {
                "description": ("description",),
                "tags": ("tags",),
                "collection": ("collection", "collection_name"),
            }
            return {
                field
                for field, stored in parts.items()
                if any(
                    (o.get(s) or "") != (own[0].get(s) or "")
                    for o in own
                    for s in stored
                )
            }
        return set()

    def _show_differing(self, saved):
        self._differing = self._differing_fields(saved)
        typed = self._typed.get(self._shown_server, {})
        for field, box in (
            ("description", self.summary_edit),
            ("tags", self.tags_edit),
            ("collection", self.collection_combo.lineEdit()),
        ):
            # Clearing a shared value before a partial publish is a draft,
            # even though the mixed values now have a blank placeholder.
            if field in self._differing and typed.get(field) == "":
                self._differing.remove(field)
                self._filled.pop(field)
            text = tr("Each layer keeps its own") if field in self._differing else ""
            box.setPlaceholderText(text)

    def _keeps_own(self, field) -> bool:
        """Whether each layer keeps its own remembered `field`: they differ,
        and the user typed nothing for all of them."""
        if field == "name":
            return self.mode == "layer" and len(self.layers) > 1
        return field in self._differing and self._fields()[field] == self._filled.get(
            field
        )

    def _remembered_fields(self, saved) -> tuple[dict[str, str], dict | None]:
        details = self._last_details(saved)
        collection = details.get("collection")
        fields = {
            "name": str(details.get("name") or "") or self._default_name(),
            "description": str(details.get("description") or ""),
            "tags": str(details.get("tags") or ""),
            "collection": str(details.get("collection_name") or ""),
        }
        return fields, collection if isinstance(collection, dict) else None

    def _keep_edits(self):
        if self._shown_server:
            # Until the publish finishes, either baseline could apply. Even
            # clearing a submitted field back to its old value can be an edit.
            run = self._publish_run
            pending = (
                self._submitted_fields
                if run and identity.server_hash(run.server_url) == self._shown_server
                else self._filled
            )
            self._typed[self._shown_server] = {
                field: text
                for field, text in self._fields().items()
                if text != self._filled.get(field) or text != pending.get(field)
            }

    def _show_server_fields(self, saved):
        """Fill the General fields for `saved` with what was last published
        there, or the project's own values, and with what the user typed for it
        before; what was typed for the server shown until now is kept."""
        self._keep_edits()
        server = identity.server_hash(saved.url)
        if self._shown_server and server != self._shown_server:
            self._drop_result()
        self._shown_server = server
        self._filled, self._sent_collection = self._remembered_fields(saved)
        self._show_differing(saved)
        for field, text in {**self._filled, **self._typed.get(server, {})}.items():
            self._show_field(field, text)

    def _drop_result(self):
        """Take away what the last publish and Analyze said of another server."""
        for tab in (self.result_tab, self.messages_tab):
            index = self.tabs.indexOf(tab) if tab is not None else -1
            if index >= 0:
                self.tabs.removeTab(index)
        if self.result_tab is not None:
            self.result_tab.deleteLater()
        self.result_tab = self.result_card = None

    def _fill_connections(self):
        self.connection_combo.blockSignals(True)
        self.connection_combo.clear()
        for saved in saved_connections():
            self.connection_combo.addItem(saved.name, saved)
        index = self.connection_combo.findText(current_connection_name())
        self.connection_combo.setCurrentIndex(
            max(0, index) if self.connection_combo.count() else -1
        )
        self.connection_combo.blockSignals(False)
        self._connection_chosen()

    def _saved(self):
        return self.connection_combo.currentData()

    def _connection_chosen(self, *_):
        self._stop_following()
        self._generation += 1
        self.connection = None
        self.document = {}
        self._map_state = None
        self._loaded_level = None
        self._loaded_groups = frozenset()
        self._loaded_states = {}
        self._loaded_id = None
        self._kept_copies = set()
        self._check_wider.clear()
        self._check_kept.clear()
        self.analyzed = False
        saved = self._saved()
        if saved is not None:
            self._show_server_fields(saved)
            if saved.url not in self._as_new:
                self._resume_as_new(saved, identity.new_items(self.project, saved.url))
        self._show_as_new()
        self._set_default_includes()
        if saved is None:
            self.status.setText(
                tr("Add a GeoLens connection in the GeoLens panel first.")
            )
            self._update_publish()
            return
        key = self.dock.session_key_for(saved) if self.dock is not None else ""
        try:
            self.connection = GeoLensConnection(
                saved.url, authcfg=saved.authcfg, api_key=key, opener=self._opener
            )
        except ValueError as error:
            self.status.setText(str(error))
            return
        client = self.connection.client
        layers = list(self.layers)
        entry = identity.map_entry(self.project, saved.url)
        layer_entries = [identity.layer_entry(layer, saved.url) for layer in layers]
        mode = self.mode
        # In layer mode, the dataset whose level the dialog shows.
        self._loaded_id = (
            next((e["dataset_id"] for e in layer_entries if e.get("dataset_id")), None)
            if mode == "layer"
            else None
        )

        def load():
            document = client.capabilities(strict=True)["document"]
            collections = client.collections() if document.get("me") else []
            prior, states = None, {}
            if document.get("me"):
                try:
                    prior, states = read_sharing(client, mode, entry, layer_entries)
                except GeoLensError as error:
                    # A 403 here is about the credential, not the items: the
                    # dialog opens without a prefill and Analyze stops on it.
                    if getattr(error, "status", None) != 403:
                        raise
            return document, collections, prior, states

        self._run(
            tr("Reading the server's capabilities…"),
            load,
            self._loaded,
            failed=self._load_failed,
        )

    def _loaded(self, value):
        document, collections, prior, states = value
        self.document = document
        self._loaded_states = {k: v for k, v in states.items() if v is not UNREAD}
        loaded = raw_sharing(prior)
        self._loaded_groups = frozenset() if loaded in (None, UNREAD) else loaded[1]
        self.status.setText("")
        flags = document.get("flags") or {}
        self.editing_label.setText(
            tr("On") if flags.get("enable_dataset_editing") else tr("Off")
        )
        # GeoLens lists at most this many.
        listed = bool(document.get("me")) and len(collections) < COLLECTIONS_LISTED
        self._collection_ids = {c["id"] for c in collections} if listed else None
        current = self.collection_combo.currentText()
        self.collection_combo.clear()
        self.collection_combo.addItem("", None)
        for collection in collections:
            self.collection_combo.addItem(collection["name"], collection["id"])
        self.collection_combo.setCurrentText(current)
        sent = (self._sent_collection or {}).get("id")
        name = next((c["name"] for c in collections if sent and c["id"] == sent), None)
        if name is not None:
            self._refill("collection", name)
        if self.mode == "map" and prior and self._linked_map(self._saved()):
            # Another name or description there is a change somebody made in
            # GeoLens, which the next publish must not undo by itself.
            if prior.get("name"):
                self._refill("name", str(prior["name"]))
            self._refill("description", str(prior.get("description") or ""))
        self._fill_groups((document.get("me") or {}).get("groups") or [])
        refused = analyze.public_refused(document)
        item = self.sharing_combo.model().item(LEVELS.index("public"))
        item.setEnabled(not refused)
        item.setToolTip(refused)
        self._prefill(prior)
        self._update_publish()

    def _load_failed(self, error):
        self.status.setText(analyze.error_message(error).message)
        self._update_publish()

    def _fill_groups(self, groups):
        self.groups_list.blockSignals(True)
        self.groups_list.clear()
        for group in groups:
            if not isinstance(group, dict) or not group.get("id"):
                continue
            item = QListWidgetItem(str(group.get("name") or group["id"]))
            item.setData(Qt.ItemDataRole.UserRole, group["id"])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.groups_list.addItem(item)
        self.groups_list.setEnabled(self.groups_list.count() > 0)
        self.groups_list.setToolTip(
            ""
            if self.groups_list.count()
            else tr("You aren't a member of any sharing group on this server.")
        )
        self.groups_list.blockSignals(False)

    def _prefill(self, prior):
        """Show the server's current sharing on a republish; else what this project chose."""
        saved = self._saved()
        level, groups = None, []
        current = server_sharing(prior)
        if current is not None:
            level, groups = current[0], list(current[1])
        else:
            remembered = identity.remembered_sharing(self.project, saved.url)
            level = remembered.get("level")
            groups = remembered.get("groups") or []
            # Only the project's own choice is dropped: the server's current
            # sharing stays as it is, or a republish would change it.
            if (
                level in LEVELS
                and not self.sharing_combo.model().item(LEVELS.index(level)).isEnabled()
            ):
                level = None
        self.sharing_combo.blockSignals(True)
        self.sharing_combo.setCurrentIndex(
            LEVELS.index(level) if level in LEVELS else -1
        )
        self.sharing_combo.blockSignals(False)
        self.groups_list.blockSignals(True)
        for row in range(self.groups_list.count()):
            item = self.groups_list.item(row)
            checked = item.data(Qt.ItemDataRole.UserRole) in groups
            item.setCheckState(
                Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )
        self.groups_list.blockSignals(False)
        self._loaded_level = self.sharing_combo.currentData()
        self._prefilled_groups = frozenset(self.chosen_groups())

    def chosen_groups(self) -> list[str]:
        return [
            self.groups_list.item(row).data(Qt.ItemDataRole.UserRole)
            for row in range(self.groups_list.count())
            if self.groups_list.item(row).checkState() == Qt.CheckState.Checked
        ]

    def sharing(self) -> Sharing:
        level = self.sharing_combo.currentData()
        groups = self.chosen_groups()
        if groups and level is None:
            level = "private"
        return Sharing(
            level=level,
            groups=groups if self.groups_list.count() else None,
            changed=True,
            public_fallback=self.public_fallback.isChecked(),
        )

    def _sharing_changed(self, *_):
        # Unticking and ticking a prefilled group is an explicit addition.
        self._prefilled_groups &= frozenset(self.chosen_groups())
        self._kept_copies.clear()
        self._check_wider.clear()
        self._check_kept.clear()
        rank = LEVEL_RANK.get(self.sharing().level, 0)
        if self._analyzed_hidden_fields and rank and not self._analyzed_level_rank():
            # Analyze has to warn that others could now read hidden fields.
            self._layers_changed()
        if self.sharing().level == "public" and self._analyzed_level != "public":
            # Analyze has to say which hidden layers Everyone could now see.
            visible = self._tree_visibility()
            if self.mode == "map" and any(
                not visible.get(layer.id(), True) for layer in self._included()
            ):
                self._layers_changed()
        self._update_publish()

    def _analyzed_level_rank(self) -> int:
        return LEVEL_RANK.get(self._analyzed_level, 0)

    @pyqtSlot()
    def _selection_changed(self):
        # Let the export take the only copy of the selected feature ids.
        box = self.selected_only.get(self.sender().id())
        if box is not None and box.isChecked():
            self._source_changed()

    @pyqtSlot()
    def _name_changed(self):
        self._show_layer_names()
        self._source_changed()

    @pyqtSlot()
    def _source_changed(self):
        box = self.in_map.get(self.sender().id())
        if self.mode == "map" and (box is None or not box.isChecked()):
            # The values of a table joined to an included layer go with it.
            changed = self.sender().id()
            if not any(
                changed in joined_layers(layer)
                for layer in self._included()
                if isinstance(layer, QgsVectorLayer)
            ):
                return
        warn = (
            self.analyzed
            and not self.busy
            and not analyze.blocks_publish(self.messages)
        )
        self._layers_changed()
        if warn:
            self._stale(self._saved())

    @pyqtSlot()
    def _style_changed(self):
        if not self.sender().property(RENEWING):
            self._layers_changed()

    def _layers_changed(self, *_):
        # Analyze's draft, and the Compare built from it, no longer match.
        self._layer_edits += 1
        self._check_kept.clear()
        self.analyzed = False
        self._update_publish()

    def sharing_chosen(self) -> bool:
        return self.sharing_combo.currentIndex() >= 0 or bool(self.chosen_groups())

    def publish_allowed(self) -> bool:
        """Whether Publish could run: a Sharing choice, an Analyze without
        errors, and no other publish from this project to this server running."""
        return (
            self.sharing_chosen()
            and self.analyzed
            and not analyze.blocks_publish(self.messages)
            and not self.publish_running()
        )

    def publish_running(self) -> bool:
        """Whether the Jobs dock runs a publish to this server from this project,
        or of the same map or data from a copy of it: a second publish would
        race it for the same items."""
        saved = self._saved()
        if saved is None:
            return False
        server = identity.server_hash(saved.url)
        keys = self._item_keys(saved)
        return any(
            run.status == RUNNING
            and identity.server_hash(run.server_url) == server
            and (
                (run.record is not None and not run.record.moved)
                or bool(run.keys & keys)
            )
            for run in self.jobs.runs
        )

    def _item_keys(self, saved) -> frozenset:
        """The map id and manifest keys a publish from this dialog would write."""
        entry = identity.map_entry(self.project, saved.url)
        found = {entry.get("manifest_key"), entry.get("map_id")}
        found.update(self._fresh_keys.get(saved.url, {}).values())
        for layer in self.layers:
            found.add(identity.layer_entry(layer, saved.url).get("manifest_key"))
        return frozenset(key for key in found if key)

    def _update_publish(self):
        if not self.sharing_chosen():
            reason = tr("Choose who can open it under Sharing level first.")
        elif not self.analyzed:
            reason = tr("Run Analyze first.")
        elif analyze.blocks_publish(self.messages):
            reason = tr("Fix the errors Analyze found first.")
        elif self.publish_running():
            reason = tr(
                "A publish from this project to this server is still running. "
                "Publish again once it finishes in GeoLens Jobs."
            )
        else:
            reason = tr("Publish to GeoLens. Its progress shows in GeoLens Jobs.")
        self.publish_button.setEnabled(self.publish_allowed() and not self.busy)
        self.publish_button.setToolTip(reason)

    # Tasks

    def _run(
        self, description, work, done, failed=None, *, defer=False, publishing=False
    ):
        generation = self._generation

        def run(_task):
            return (work(),)

        def report(error):
            if not isinstance(error, (ValueError, OSError)) and not hasattr(
                error, "status"
            ):
                QgsMessageLog.logMessage(
                    "".join(traceback.format_exception(error)),
                    LOG_TAG,
                    Qgis.MessageLevel.Critical,
                )
            (failed or self._load_failed)(error)

        def finished(exception, value=None):
            self._tasks.remove(task)
            if generation != self._generation:
                return
            if defer and task.isCanceled():
                self._export_cancelled(publishing)
                return

            if defer and exception is None:

                def resume():
                    self._set_busy(False)
                    try:
                        done(value[0])
                    except Exception as error:  # broad: Qt slots must not raise
                        report(error)

                self._after_task(resume, publishing)
                return
            self._set_busy(False)
            if exception is None:
                done(value[0])
            else:
                report(exception)

        task = QgsTask.fromFunction(
            description, run, on_finished=finished, flags=QgsTask.Flag.Silent
        )
        self._tasks.append(task)
        self._set_busy(True, description)
        if defer:
            self._track(task, publishing=publishing)
        QgsApplication.taskManager().addTask(task)

    def _after_task(self, resume, publishing):
        """Run `resume`, which starts the next step, once QGIS is done with the
        task that just finished. QGIS can drop a task added from another one's
        finish handler. An export is removed if the dialog moves on instead."""
        generation = self._generation
        pending = (resume, publishing)
        self._pending_step = pending

        def later():
            if self._pending_step is not pending:
                return
            self._pending_step = None
            if generation != self._generation:
                self._remove_export()
                return
            resume()

        QTimer.singleShot(0, later)

    @property
    def busy(self) -> bool:
        return (
            bool(self._tasks)
            or self._pending_step is not None
            or self._publish_task is not None
            or self._thumbnail_job is not None
        )

    def _set_busy(self, busy, text=""):
        self.analyze_button.setEnabled(not busy)
        if busy:
            self.status.setText(text)
        else:
            self.progress.hide()
            self.cancel_button.hide()
        self._update_publish()

    def _track(self, task, publishing=False):
        """Show `task`'s progress with a Cancel button while it runs."""
        text = tr("&Cancel Publish") if publishing else tr("&Cancel Analyze")
        self.cancel_button.setText(text)
        self.cancel_button.setAccessibleName(text.replace("&", ""))
        self.progress.setAccessibleName(
            tr("Publish progress") if publishing else tr("Analyze progress")
        )
        self.progress.setValue(0)
        # A bound slot, not a lambda: the task reports progress from its own
        # thread, and only a slot on this dialog is queued to the GUI thread.
        task.progressChanged.connect(self._show_progress)
        self.progress.show()
        self.cancel_button.show()

    @pyqtSlot(float)
    def _show_progress(self, value):
        self.progress.setValue(int(value))

    def _export_cancelled(self, publishing):
        self._forget_as_new()
        self._set_busy(False)
        self.status.setText(
            tr("The publish was cancelled. Nothing was sent.")
            if publishing
            else tr("Analyze was cancelled.")
        )

    def cancel_analyze(self):
        if self._pending_step is not None:
            _, publishing = self._pending_step
            self._pending_step = None
            self._remove_export()
            self._export_cancelled(publishing)
        for task in self._tasks:
            task.cancel()

    def cancel_running(self):
        """Cancel Analyze, or the publish this dialog started."""
        self.cancel_analyze()
        if self._publish_task is not None:
            self._publish_task.cancel()

    # Analyze

    def analyze(self):
        self._start()

    def _selection_source(self, layer, saved):
        """The same-server dataset being uploaded as a selection, if any."""
        if saved is None or not self.selected_only[layer.id()].isChecked():
            return None
        dataset_id = layer.customProperty("geolens/dataset_id")
        server = layer.customProperty("geolens/server")
        if dataset_id and same_server(str(server), saved.url):
            return str(dataset_id)
        return None

    def _upload_id(self, layer, stored, saved):
        """A source id cannot identify the dataset holding an uploaded subset."""
        dataset_id = stored.get("dataset_id")
        if stored.get("reference") or dataset_id == self._selection_source(
            layer, saved
        ):
            return None
        return dataset_id

    def _start(self, publish=None):
        """Check the connection and export; then a dry run, or with `publish`
        (a dict its steps keep their answers in) the publish itself."""
        if self.busy:
            return
        self._stop_following()
        self._show_layer_names()
        if publish is None:
            # An Analyze that is cancelled takes nothing back.
            self._before_as_new = None
            self.analyzed = False
            self._analyze_edits = self._layer_edits
            self._analyzed_layout = self._map_layout()
            self._analyzed_details = self._layer_details()
        saved = self._saved()
        if saved is None or self.connection is None:
            self._show_messages(
                [
                    analyze.Message(
                        "A001",
                        analyze.ERROR,
                        tr("Not connected. Choose or add a GeoLens connection."),
                        fix=tr("Connect with an API key"),
                        action=analyze.FIX_CONNECTION,
                    )
                ]
            )
            return
        client = self.connection.client
        mode = self.mode
        # Of items published as new too: a copy may open no wider unasked.
        entry = identity.map_entry(self.project, saved.url)
        included = self._included()
        layer_entries = [identity.layer_entry(layer, saved.url) for layer in included]
        fresh = self._fresh_keys.get(saved.url, {})
        resumed = {
            ("dataset", fresh[layer.id()]): layer.id()
            for layer, stored in zip(included, layer_entries)
            if layer.id() in fresh and self._publishes_as_new(layer.id(), stored, saved)
        }
        # A stopped upload can leave just the key or a reference's source
        # id in the project. The dry run identifies what the key now updates.
        response = self._dry_run or {}
        found = {
            r["dataset_key"]: r.get("dataset_id")
            for r in response.get("results") or ()
            if isinstance(r, dict) and isinstance(r.get("dataset_key"), str)
        }
        for layer, stored in zip(included, layer_entries):
            key = stored.get("manifest_key")
            if self._key_owners.get(key) != layer.id() or self._publishes_as_new(
                layer.id(), stored, saved
            ):
                continue
            linked = self._upload_id(layer, stored, saved)
            if not linked or (found.get(key) and found[key] != linked):
                resumed["dataset", key] = layer.id()
        entries = {layer.id(): stored for layer, stored in zip(included, layer_entries)}
        if mode == "map":
            entries[""] = entry
            if self._publishes_as_new("", entry, saved):
                if "" in fresh:
                    resumed["map", fresh[""]] = ""
            elif key := entry.get("manifest_key"):
                # A lost reply can leave just the key or a deleted map's id.
                # Without a map at Analyze, an update must identify its target.
                linked = entry.get("map_id")
                map_id = compare.updated_map_id(response, key)
                if self._map_state is None or (map_id and map_id != linked):
                    resumed["map", key] = ""
        retry = self._retry_sources(saved, entries)
        originals = []
        if publish is None and self._check_kept:
            if self._linked_keys(saved) != self._analyzed_keys:
                self._check_kept.clear()
            for key, target in self._check_kept.items():
                if resumed.get(("dataset", key)) == target.item:
                    layer_entries.append({"dataset_id": target.id})
        for layer in included:
            source = self._selection_source(layer, saved)
            if source:
                layer_entries.append({"dataset_id": source})

        def read():
            document = client.capabilities(strict=True)["document"]
            if not document.get("me"):
                return document, None, {}, ""
            try:
                originals.extend(
                    read_copy(client, item, target) for item, target in retry
                )
                if publish is not None:
                    publish["targets"] = existing_copies(client, response, resumed)
            except GeoLensError as error:
                if error.status == 401:
                    raise
                raise GeoLensError(copies_changed_text(originals=True)) from error
            try:
                prior, states = read_sharing(client, mode, entry, layer_entries)
            except Exception as error:  # broad: unread sharing must not be guessed
                if publish is None:
                    if getattr(error, "status", None) == 401:
                        raise
                    QgsMessageLog.logMessage(
                        f"Analyze couldn't read sharing from GeoLens: {type(error).__name__}: {error}",
                        LOG_TAG,
                        Qgis.MessageLevel.Info,
                    )
                    raise SharingUnread() from error
                # Analyze's reading stands; the read before the apply retries.
                return document, UNREAD, None, ""
            map_state = raw_sharing(prior) if mode == "map" else None
            unread = map_state is UNREAD or UNREAD in states.values()
            if publish is None and unread:
                QgsMessageLog.logMessage(
                    "Analyze couldn't read sharing from GeoLens: a map or dataset "
                    "detail didn't hold a readable visibility and group list.",
                    LOG_TAG,
                    Qgis.MessageLevel.Info,
                )
                raise SharingUnread()
            name = str((prior or {}).get("name") or "") if mode == "map" else ""
            return document, map_state, states, name

        def failed(error):
            self._forget_as_new()
            self._show_messages([read_failed_message(error)])

        self._run(
            tr("Analyzing…") if publish is None else tr("Preparing the publish…"),
            read,
            lambda value: self._checked_connection(saved, value, publish, originals),
            failed=failed,
            defer=True,
            publishing=publish is not None,
        )

    def _checked_connection(self, saved, value, publish, originals):
        document, map_state, states, map_name = value
        self.document = document
        if (
            publish is not None
            and states is not None
            and self._existence_changed(saved, map_state, states)
        ):
            self._forget_as_new()
            return
        # Compared with what the server holds now, not when the dialog opened:
        # another publish, or one whose answer was lost, may have changed it.
        # An item a publish's read misses keeps what Analyze read.
        if publish is None:
            self._map_state, self._dataset_states = map_state, states
            self._map_name = map_name
        else:
            if map_state is not None and map_state is not UNREAD:
                self._map_state = map_state
            read = {k: v for k, v in (states or {}).items() if v is not UNREAD}
            self._dataset_states = {**self._dataset_states, **read}
        rows = analyze.connection_checks(document, map_publish=self.mode == "map")
        if any(row.code in ("A080", "A001") for row in rows):
            self._forget_as_new()
            self._show_messages(rows)
            return
        self._recovered = originals
        if publish is not None and not self._ask_about_copies(saved, publish):
            self._forget_as_new()
            self.status.setText(tr("The publish was cancelled. Nothing was sent."))
            return
        layers = self._included()
        selected = [lid for lid, box in self.selected_only.items() if box.isChecked()]
        plan = plan_export(layers, saved.url, selected)
        upload = document.get("upload") or {}
        task = ExportTask(
            plan,
            None,
            self.project.transformContext(),
            upload.get("max_file_size_bytes"),
            tr("Export layers for GeoLens"),
        )
        self._export_folder = task.folder
        generation = self._generation

        def finished(*_):
            self._tasks.remove(task)
            if generation != self._generation:
                shutil.rmtree(task.folder, ignore_errors=True)
                return
            if task.isCanceled():
                self._remove_export()
                self._export_cancelled(publish is not None)
                return
            # QGIS deletes the task before the next step runs.
            result, error = task.result, task.error
            self._after_task(
                lambda: self._exported(saved, document, rows, result, error, publish),
                publish is not None,
            )

        task.taskCompleted.connect(finished)
        task.taskTerminated.connect(finished)
        self._tasks.append(task)
        self._set_busy(True, tr("Exporting layers…"))
        self._track(task, publishing=publish is not None)
        QgsApplication.taskManager().addTask(task)

    def _existence_changed(self, saved, map_state, states) -> bool:
        """Whether the map or a dataset was deleted or came back since Analyze,
        by what was read now; says so in Messages. A deleted dataset's entry
        needs what a new one's does, and the user was told what is replaced."""
        linked = {
            layer.id() for layer in self._included() if self._linked_layer(layer, saved)
        }
        updates = {i for lid, i in self._analyzed_updates.items() if lid in linked}
        gone = {i for lid, i in self._analyzed_gone.items() if lid in linked}
        same_map = (map_state is None) == (self._map_state is None)
        if (
            (same_map or not self._linked_map(saved))
            and updates <= set(states)
            and not (gone & set(states))
        ):
            return False
        text = tr(
            "The map or a dataset this publish updates was deleted in GeoLens "
            "after Analyze, or who can open it changed, so nothing was published. "
            "Run Analyze again."
        )
        self._show_messages([analyze.Message("A099", analyze.ERROR, text)])
        self.analyzed = False
        self._update_publish()
        return True

    def _exported(self, saved, document, rows, result, error, publish=None):
        if error:
            rows.append(analyze.Message("A099", analyze.ERROR, error))
        # A layer can be unticked while the export runs.
        included = self._included()
        included_ids = {layer.id() for layer in included}
        issues = [i for i in result.issues if i.layer_id in included_ids]
        rows += analyze.issue_messages(issues)
        exported = {
            item.layer_id: item
            for item in result.exported
            if item.layer_id in included_ids
        }
        references = {ref.layer_id: ref for ref in result.references}
        if publish is None:
            self._analyzed_keys = self._linked_keys(saved)
            self._analyzed_level = self.sharing().level
            self._analyzed_fields.clear()
        fresh = self._fresh_keys.setdefault(saved.url, {})
        unlinked = {
            layer.id()
            for layer in self.layers
            if self._publishes_as_new(
                layer.id(), identity.layer_entry(layer, saved.url), saved
            )
        }
        # Every layer, so a copy never takes the key of a layer left out.
        keys, copies = identity.assign_keys(
            self.layers,
            saved.url,
            fresh,
            unlinked=unlinked,
        )
        self._key_owners = {key: item for item, key in keys.items()}
        shown = self.sharing()
        group_names = self._group_names()
        # A dry run can contradict the note for all items (None), the map ("")
        # or a particular dataset key when an earlier publish finished unseen.
        new_item_notes = {}
        if self.as_new_box.isChecked():
            new_item_notes[None] = analyze.Message(
                "A035",
                analyze.WARNING,
                tr(
                    "This publishes new items. The ones published before "
                    "stay in GeoLens."
                ),
            )
        elif (
            self.mode == "map"
            and identity.map_entry(self.project, saved.url).get("map_id")
            and not self._linked_map(saved)
        ):
            new_item_notes[""] = analyze.Message(
                "A035",
                analyze.WARNING,
                tr(
                    "This publish makes a new map. The map published before "
                    "stays in GeoLens."
                ),
            )
        choices = []
        gone: dict[str, str] = {}
        hidden_found = False
        visible = self._tree_visibility()
        for layer in included:
            entry = self._linked_layer(layer, saved)
            reference = references.get(layer.id())
            item = exported.get(layer.id())
            if reference is None and item is None:
                continue
            published = (
                bool(self._upload_id(layer, entry, saved))
                and layer.id() not in copies
                and reference is None
            )
            if published and entry["dataset_id"] not in self._dataset_states:
                # Sent as a new dataset under the key it had: GeoLens creates a
                # deleted one again, and refuses the key of one it only hides.
                gone[layer.id()] = entry["dataset_id"]
                published = False
            if (
                item is not None
                and layer.id() in unlinked
                and identity.layer_entry(layer, saved.url).get("dataset_id")
                and not self.as_new_box.isChecked()
            ):
                new_item_notes[keys[layer.id()]] = analyze.Message(
                    "A035",
                    analyze.WARNING,
                    tr(
                        "This layer is published as a new dataset. The "
                        "dataset published before stays in GeoLens."
                    ),
                    layer=layer.name(),
                    layer_id=layer.id(),
                )
            choices.append(
                LayerChoice(
                    layer=layer,
                    key=keys[layer.id()],
                    kind=item.kind if item else None,
                    dataset_id=reference.dataset_id if reference else None,
                    published=published,
                    in_map=self.mode == "map",
                    visible=visible.get(layer.id(), True),
                )
            )
            if item is not None and item.kind != RASTER and layer.subsetString():
                rows.append(
                    analyze.Message(
                        "A035",
                        analyze.INFO,
                        tr(
                            "Only the features matching this layer's filter "
                            "are published."
                        ),
                        layer=layer.name(),
                        layer_id=layer.id(),
                    )
                )
            hidden = (
                hidden_fields(layer) if item is not None and item.kind != RASTER else []
            )
            if hidden:
                hidden_found = True
                others = LEVEL_RANK.get(shown.level, 0) > 0
                rows.append(
                    analyze.Message(
                        "A035",
                        analyze.WARNING if others else analyze.INFO,
                        tr(
                            "Fields hidden in QGIS are published with the data, and "
                            "whoever can open the dataset can read them: {fields}."
                        ).format(fields=", ".join(hidden)),
                        layer=layer.name(),
                        layer_id=layer.id(),
                        fix=tr("Remove the fields from the layer, or accept"),
                    )
                )
            if item is not None and item.kind != RASTER and layer.isModified():
                rows.append(
                    analyze.Message(
                        "A035",
                        analyze.WARNING,
                        tr(
                            "This layer has edits you haven't saved in QGIS. They "
                            "are published too."
                        ),
                        layer=layer.name(),
                        layer_id=layer.id(),
                        fix=tr("Save or discard the edits first, or accept"),
                    )
                )
            if item is not None and item.kind != RASTER:
                for table in joined_layers(layer).values():
                    if table.id() in exported:
                        continue
                    rows.append(
                        analyze.Message(
                            "A035",
                            analyze.WARNING,
                            tr(
                                'The fields joined from "{table}" and their '
                                "values will be published with this layer. "
                                "Removing the join leaves them out."
                            ).format(table=table.name()),
                            layer=layer.name(),
                            layer_id=layer.id(),
                            fix=tr("Remove the join, or accept"),
                        )
                    )
            if reference and isinstance(layer, QgsVectorLayer) and layer.subsetString():
                rows.append(
                    analyze.Message(
                        "A035",
                        analyze.WARNING,
                        tr(
                            "This layer's filter isn't published. It was loaded "
                            "from this GeoLens, so the map shows its whole dataset."
                        ),
                        layer=layer.name(),
                        layer_id=layer.id(),
                        fix=tr("Filter the layer in GeoLens, or accept"),
                    )
                )
            if reference and reference.editable and self.dock is not None:
                if layer.id() not in self.dock.baselines:
                    rows.append(
                        analyze.Message(
                            "A055",
                            analyze.ERROR,
                            tr(
                                "GeoLens can't confirm this layer's edits are synced, "
                                "so it won't be published as a reference."
                            ),
                            layer=layer.name(),
                            layer_id=layer.id(),
                            fix=tr("Add the dataset again with Add features"),
                        )
                    )
                elif self.dock.has_unsynced_edits(layer):
                    rows.append(
                        analyze.Message(
                            "A055",
                            analyze.ERROR,
                            tr("This layer has edits that aren't synced to GeoLens."),
                            layer=layer.name(),
                            layer_id=layer.id(),
                            fix=tr("Sync your edits to GeoLens first"),
                            action=analyze.FIX_SYNC,
                        )
                    )
        if publish is None:
            self._analyzed_updates = {
                c.layer.id(): self._linked_layer(c.layer, saved)["dataset_id"]
                for c in choices
                if c.published
            }
            self._analyzed_gone = gone
            before = {
                c.layer.id(): identity.layer_entry(c.layer, saved.url)
                for c in choices
                if not c.published and c.dataset_id is None
            }
            self._analyzed_copies = {
                layer_id: entry["dataset_id"]
                for layer_id, entry in before.items()
                if entry.get("dataset_id")
                and not entry.get("reference")
                and layer_id not in gone
            }
            self._analyzed_sources = {
                c.layer.id(): source
                for c in choices
                if c.dataset_id is None
                and (source := self._selection_source(c.layer, saved))
            }
            self._analyzed_hidden_fields = hidden_found
        originals = [*self._originals(saved), *self._recovered]
        agreed = publish["agreed"] if publish else {}
        copies_sent = {}
        for original in originals:
            item = original.item
            if (
                original.made
                and item not in copies_sent
                and not original.private_default
                and not opens_wider(original.state, shown)
            ):
                # Keep the normal update, but check the chosen audience again
                # before Apply in case someone narrows access during upload.
                continue
            if item in agreed or (
                publish is None and keys.get(item) in self._check_wider
            ):
                copies_sent[item] = shown
            elif original.made and original.seen:
                copies_sent[item] = keep_target(
                    original.state, copies_sent.get(item, shown)
                )
            else:
                # A new copy of an earlier selection must respect both the
                # source dataset and the subset already published.
                proposed = copies_sent.get(item, shown)
                groups = frozenset(group_names)
                if proposed is not shown and proposed.level == "private":
                    groups &= frozenset(proposed.groups or ())
                copies_sent[item] = copy_sharing(original.state, proposed, groups)
        if publish is None:
            self._check_kept = {
                key: target
                for key, target in self._check_kept.items()
                if keys.get(target.item) == key
                and self._dataset_states.get(target.id) == target.state
            }
            targets = {t.item: t for t in self._check_kept.values()}
        else:
            targets = publish["targets"]
        for item, target in targets.items():
            proposed = copies_sent.get(item, shown)
            if item not in agreed:
                proposed = keep_target(target.state, proposed)
            copies_sent[item] = proposed
        kept_copies = {i for i, sent in copies_sent.items() if sent is not shown}
        if publish is not None:
            self._kept_copies |= kept_copies
        for original in originals:
            item = original.item
            if item in kept_copies:
                if item not in targets and not opens_wider(original.state, shown):
                    continue
                if item in targets and not copies_sent[item].changed:
                    rows.append(
                        kept_message(
                            original.label,
                            targets[item].state,
                            shown,
                            copies_sent[item],
                            group_names,
                            item,
                        )
                    )
                    continue
                if original.private_default:
                    warning = tr(
                        "The original's groups are unavailable. By default, only "
                        "the owner and administrators can open the new copy. "
                        "Publish asks before sharing it with more people ({level})."
                    )
                else:
                    warning = tr(
                        "The new copy is shared like the original ({now}). "
                        "Publish asks before it shares the copy with more "
                        "people ({level})."
                    )
                rows.append(
                    analyze.Message(
                        "A035",
                        analyze.WARNING,
                        warning.format(
                            now=original.audience(group_names),
                            level=who_opens(shown.level, shown.groups, group_names),
                        ),
                        layer=original.label,
                        layer_id=item,
                    )
                )
        rows += self._count_checks(choices)
        rows += self._quota_check(
            choices, document, saved, self._dry_run if publish is not None else None
        )
        if self.mode == "map" and self.project.layoutManager().layouts():
            rows.append(
                analyze.Message(
                    "A035",
                    analyze.INFO,
                    tr(
                        "Print layouts have no GeoLens equivalent and aren't published."
                    ),
                )
            )
        uploads = []
        datasets = []
        intent = analyze.intent(document)
        version = analyze.version_tuple((document.get("server") or {}).get("version"))
        if version >= analyze.PUBLICATION_OPTIONAL_FROM:
            update_intent = None
        else:
            update_intent = intent
        specs: dict[str, tuple] = {}
        analyzed_rows: dict = {}
        hidden_public = 0
        # A narrower level is widened only when the user picked the level
        # shown, not when the dialog filled it in.
        chosen = self._loaded_level is None or LEVEL_RANK.get(
            shown.level
        ) != LEVEL_RANK.get(self._loaded_level)
        for choice in choices:
            item = exported.get(choice.layer.id())
            if item is None or choice.dataset_id is not None:
                continue
            stored = self._linked_layer(choice.layer, saved)
            # New items, as new ones too, have no sharing to compare with.
            dataset_id = stored.get("dataset_id") if choice.published else None
            loaded_level, loaded_groups = self._loaded_states.get(
                dataset_id, (None, frozenset())
            )
            # Prefill reflects the map or first layer, not permission
            # to grant its groups access to the other datasets.
            loaded_groups |= self._prefilled_groups
            shown_here = dataset_id is not None and dataset_id == self._loaded_id
            known = (stored.get("visibility"), loaded_level if shown_here else None)
            if choice.layer.id() in self._kept_copies:
                known, loaded_groups = (), frozenset(shown.groups or ())
            specs[choice.key] = (
                dataset_id,
                known,
                stored.get("sent"),
                loaded_groups,
                choice.layer.name(),
                choice.layer.id(),
            )
            entry_sharing, kept = item_sharing(
                self._dataset_states.get(dataset_id) if dataset_id else None,
                *specs[choice.key][1:3],
                shown,
                loaded_groups,
                chosen,
            )
            if choice.layer.id() in copies_sent:
                # The sharing read again before the apply is the original's.
                entry_sharing = copies_sent[choice.layer.id()]
                del specs[choice.key]
            if kept:
                analyzed_rows[choice.key] = kept_message(
                    choice.layer.name(),
                    self._dataset_states[dataset_id],
                    shown,
                    entry_sharing,
                    group_names,
                    choice.layer.id(),
                )
                rows.append(analyzed_rows[choice.key])
            state = self._dataset_states.get(dataset_id) if dataset_id else None
            if (
                self.mode == "map"
                and not choice.visible
                and entry_sharing.level == "public"
                and (state is None or state[0] != "public")
            ):
                hidden_public += 1
            fields = self._dataset_fields(choice.layer, saved)
            if publish is None:
                self._analyzed_fields[choice.layer.id()] = fields
            entry = dataset_entry(
                choice,
                item,
                "",
                project=self.project,
                intent=update_intent if choice.published else intent,
                sharing=entry_sharing,
                **fields,
            )
            datasets.append(entry)
            uploads.append((entry, item.path))
        if hidden_public:
            text = (
                tr("{count} hidden layer will become public.")
                if hidden_public == 1
                else tr("{count} hidden layers will become public.")
            )
            rows.append(
                analyze.Message(
                    "A035",
                    analyze.WARNING,
                    text.format(count=hidden_public),
                    fix=tr("Untick hidden layers under Include in map, or accept"),
                )
            )
        map_key = None
        self._analyzed_name = (
            publish["name"]
            if publish is not None and self.mode == "map"
            else self.name_edit.text()
        )
        map_sharing, map_spec = shown, None
        new_map, basemap_before = True, None
        if self.mode == "map":
            stored_map = self._linked_map(saved)
            # GeoLens creates a map again when the linked one was deleted.
            new_map = not stored_map.get("map_id") or self._map_state is None
            basemap_before = stored_map.get("basemap")
            map_key = stored_map.get("manifest_key") or fresh.setdefault(
                "", identity.new_key("map")
            )
            kept = False
            if "" in copies_sent:
                map_sharing = replace(copies_sent[""])
            else:
                # Levels nobody would mistake for a change made in GeoLens.
                known = (stored_map.get("visibility"), self._loaded_level)
                map_spec = (known, self._loaded_groups)
                if "" in self._kept_copies:
                    map_spec = ((), frozenset(shown.groups or ()))
                map_sharing, kept = item_sharing(
                    self._map_state if stored_map else None,
                    map_spec[0],
                    None,
                    shown,
                    map_spec[1],
                    chosen,
                )
            if kept:
                analyzed_rows[None] = kept_message(
                    self._analyzed_name or tr("Map"),
                    self._map_state,
                    shown,
                    map_sharing,
                    group_names,
                )
                rows.append(analyzed_rows[None])
        map_sharing.public_fallback = shown.public_fallback
        result_draft = draft(
            choices,
            project=self.project,
            canvas=self.iface.mapCanvas(),
            map_key=map_key,
            name=self._analyzed_name,
            summary=self.summary_edit.toPlainText(),
            sharing=map_sharing,
            styling=self.styling_combo.currentData(),
            client=client_block(self.project, self.plugin_version, Qgis.version()),
            datasets=datasets,
            dry_run=publish is None,
            rule_legends=version >= analyze.RULE_LEGENDS_FROM,
            basemaps=self._basemaps(document, choices),
            skipped=[
                Skipped(
                    issue.layer_id, issue.layer_name, issue.loss_kind, issue.loss_detail
                )
                for issue in issues
                if issue.loss_kind
            ],
            new_map=new_map,
            basemap_before=basemap_before,
        )
        if map_key:
            # The server names a layer the map no longer lists by its key.
            previous = self._linked_map(saved).get("layers")
            for key, layer in (previous if isinstance(previous, dict) else {}).items():
                if isinstance(layer, dict) and layer.get("name"):
                    result_draft.names.setdefault(key, str(layer["name"]))
        by_key = {choice.key: choice.layer for choice in choices}
        for key, items in result_draft.losses.items():
            layer = by_key[key]
            rows += analyze.loss_messages(items, layer.name(), layer.id())
        base = basemap_layer(self.project) if self.mode == "map" else None
        if (
            base is not None
            and self._basemap_excluded(base)
            and not visible.get(base.id(), True)
            # A dataset's tiles are a layer, even at the bottom.
            and not base.customProperty("geolens/dataset_id")
        ):
            # A hidden basemap starts unticked, so the draft doesn't report it.
            rows += analyze.loss_messages(
                [
                    {
                        "path": "basemap_style",
                        "kind": "basemap",
                        "detail": match_basemap(base, False, ())[1],
                    }
                ],
                base.name(),
                base.id(),
            )
        base = result_draft.basemap_layer
        if base is not None:
            # A basemap mismatch has its own warning below.
            rows = [
                row
                for row in rows
                if not (row.code == "A030" and row.layer_id == base.id())
            ]
            rows += analyze.loss_messages(
                result_draft.basemap_losses, base.name(), base.id()
            )
        # An export can skip a layer without a QGIS edit. Publish as New
        # changes manifest keys, so compare the actual choices by layer id.
        selection = (
            tuple((c.layer.id(), c.kind, c.dataset_id, c.in_map) for c in choices),
            result_draft.basemap_id,
        )
        if publish is None:
            self._analyzed_selection = selection
            self._check_wider.clear()
        elif self._stale(
            saved,
            selection=selection,
            manifest=result_draft.manifest,
            rows=rows,
            publish=publish,
        ):
            self._remove_export()
            self._set_busy(False)
            return
        self.last_manifest = result_draft.manifest
        self._choice_names = dict(result_draft.names)
        sizes = {
            c.key: exported[c.layer.id()].size
            for c in choices
            if c.layer.id() in exported
        }
        if analyze.blocks_publish(rows) or not (
            result_draft.manifest.get("maps") or result_draft.manifest.get("datasets")
        ):
            self._remove_export()
            rows.extend(new_item_notes.values())
            self._finish(rows, choices, map_key, {}, sizes)
            return
        if publish is not None:
            refresh = sharing_refresh(
                self.connection.client,
                self.mode,
                self._linked_map(saved),
                [self._linked_layer(layer, saved) for layer in included],
                specs,
                (
                    (*map_spec, self._analyzed_name or tr("Map"))
                    if map_spec is not None
                    else None
                ),
                shown,
                chosen,
                group_names,
                analyzed_rows,
            )
            confirm = None
            if originals or targets or publish["guarded"]:
                confirm = apply_check(
                    self.connection.client,
                    [*originals, *targets.values()],
                    self._key_owners,
                    datasets,
                    shown,
                    agreed,
                    publish["guarded"],
                )
            self._send_publish(
                saved,
                choices,
                map_key,
                result_draft,
                uploads,
                shown,
                publish,
                {"refresh": refresh, "confirm": confirm},
            )
            return
        folder, self._export_folder = self._export_folder, None
        task = DryRunTask(
            self.connection.client,
            result_draft.manifest,
            uploads,
            folder,
            tr("Check a publish with GeoLens"),
            abort=getattr(self.connection.transport, "abort", None),
        )
        generation = self._generation
        left_out = {
            keys[layer.id()]: (layer.name(), layer.id())
            for layer in self.layers
            if layer.id() not in included_ids
        }
        map_deleted = (
            self.mode == "map"
            and self._map_state is None
            and bool(self._linked_map(saved).get("map_id"))
        )
        # A layer can be removed from the project while the check runs.
        layer_ids = {c.key: c.layer.id() for c in choices}
        gone_layers = {
            c.key: (c.layer.name(), c.layer.id())
            for c in choices
            if c.layer.id() in gone
        }

        def finished(*_):
            self._tasks.remove(task)
            # Also the path of a task cancelled before it ran, which skips run().
            if task.folder is not None:
                shutil.rmtree(task.folder, ignore_errors=True)
            if task.uncancelled:
                QgsMessageLog.logMessage(
                    "Couldn't cancel the uploads made for Analyze: "
                    + ", ".join(task.uncancelled)
                    + ". GeoLens removes them in its daily cleanup.",
                    LOG_TAG,
                    Qgis.MessageLevel.Warning,
                )
            if generation != self._generation:
                return
            self._set_busy(False)
            self._dry_run = task.response
            self._dry_names = dict(result_draft.names)
            if task.response is not None:
                response = task.response
                self._remember_found(saved, response, layer_ids, map_key)
                rows.extend(self._quota_check(choices, document, saved, response))
                # A running task marks its creates provisionally. Check its
                # outcome once the Jobs dock has recorded the answer.
                if not self.publish_running():
                    rows.extend(
                        self._unconfirmed_creates(
                            saved, compare.creations(result_draft.manifest, response)
                        )
                    )
                if compare.updated_map_id(response, map_key):
                    new_item_notes.pop(None, None)
                    new_item_notes.pop("", None)
                for key in compare.updated_keys(response):
                    if layer_ids.get(key) not in unlinked:
                        continue
                    new_item_notes.pop(None, None)
                    new_item_notes[key] = analyze.Message(
                        "A035",
                        analyze.WARNING,
                        change_text(compare.REPLACED),
                        layer=result_draft.names.get(key, key),
                        layer_id=layer_ids[key],
                    )
                rows.extend(new_item_notes.values())
                self._finish(
                    rows
                    + analyze.explain_gone(
                        analyze.explain_removals(
                            analyze.server_messages(
                                response, result_draft.names, layer_ids
                            ),
                            left_out,
                        ),
                        response,
                        gone_layers,
                    )
                    + (analyze.new_map_messages(response) if map_deleted else []),
                    choices,
                    map_key,
                    analyze.compare(response),
                    sizes,
                )
            elif task.error is not None:
                rows.extend(new_item_notes.values())
                self._finish(
                    rows + [analyze.error_message(task.error)],
                    choices,
                    map_key,
                    {},
                    sizes,
                )
            else:
                self.status.setText(tr("Analyze was cancelled."))

        task.taskCompleted.connect(finished)
        task.taskTerminated.connect(finished)
        self._tasks.append(task)
        self._set_busy(True, tr("Uploading layers for the check…"))
        self._track(task)
        QgsApplication.taskManager().addTask(task)

    # Publish

    def publish(self):
        """Publish what Analyze checked, after warning when it replaces anything."""
        if self.busy or not self.publish_allowed():
            return
        saved = self._saved()
        if saved is None or self.connection is None:
            return
        if self._stale(saved):
            return
        # The name can change without another Analyze, even during export.
        name = self.name_edit.text()
        info = self.overwrite_info(saved, name)
        self._before_as_new = None
        if info is not None:
            choice = self.overwrite_prompt(info)
            if choice not in (CONTINUE, AS_NEW):
                return
            if choice == AS_NEW:
                url = saved.url
                self._before_as_new = (
                    url,
                    set(self._as_new.get(url, ())),
                    dict(self._fresh_keys.get(url, {})),
                )
                self._put_up_as_new(saved)
                self._show_as_new()
        guarded = compare.guarded_datasets(self.last_manifest, self._dry_run)
        self._start({"name": name, "agreed": {}, "shown": None, "guarded": guarded})

    def _forget_as_new(self):
        """Take back the overwrite warning's Publish as new when the publish is
        cancelled before it sends anything."""
        if self._before_as_new is not None:
            url, items, fresh = self._before_as_new
            self._as_new[url], self._fresh_keys[url] = items, fresh
            self._before_as_new = None
            self._show_as_new()

    def _ask_about_copies(self, saved, publish) -> bool:
        """Ask before widening access beyond the original or an existing copy.
        Record consent in `publish` and return False on cancellation."""
        shown = self.sharing()
        checks = [
            *self._originals(saved),
            *self._recovered,
            *publish["targets"].values(),
        ]
        wider = [o for o in checks if opens_wider(o.state, shown)]
        if not wider:
            return True
        names = self._group_names()
        who = who_opens(shown.level, shown.groups, names)
        # One question per item and audience, even if the original and copy match.
        questions = {}
        for o in wider:
            questions.setdefault((o.item, o.state), (o.label, o.audience(names), who))
        copies = list(questions.values())
        if self.wider_prompt is None:
            choice = WiderCopiesDialog(
                copies,
                self,
                groups_unavailable=any(o.private_default for o in wider),
            ).ask()
        else:
            choice = self.wider_prompt(copies)
        if choice == WIDEN:
            for o in wider:
                publish["agreed"].setdefault(o.item, {})[o.id] = o.state
            publish["shown"] = (shown.level, shown.groups)
        return choice in (KEEP, WIDEN)

    def _group_names(self) -> dict[str, str]:
        """The names of the caller's groups by id."""
        return {
            g["id"]: str(g.get("name") or g["id"])
            for g in (self.document.get("me") or {}).get("groups") or ()
            if isinstance(g, dict) and g.get("id")
        }

    def _publishes_as_new(self, item, stored, saved) -> bool:
        """Whether `item`, a layer id or "" for the map, is to get a new one
        that no publish has `stored` in the project yet."""
        fresh = self._fresh_keys.get(saved.url, {}).get(item)
        return item in self._as_new.get(saved.url, ()) and (
            not fresh or stored.get("manifest_key") != fresh
        )

    def _linked_layer(self, layer, saved) -> dict:
        """What this publish updates for `layer`, or {} for a new dataset."""
        stored = identity.layer_entry(layer, saved.url)
        return {} if self._publishes_as_new(layer.id(), stored, saved) else stored

    def _linked_map(self, saved) -> dict:
        """The map this publish updates, or {} for a new one."""
        stored = identity.map_entry(self.project, saved.url)
        return {} if self._publishes_as_new("", stored, saved) else stored

    def _linked_keys(self, saved) -> tuple:
        entry = identity.map_entry(self.project, saved.url)
        return (
            entry.get("manifest_key"),
            entry.get("map_id"),
            tuple(
                identity.layer_entry(layer, saved.url).get("manifest_key")
                for layer in self.layers
            ),
        )

    def _discarded_keys(self, saved):
        """Reservations dropped before Analyze could resolve their sharing."""
        fresh = self._fresh_keys.get(saved.url, {})
        found = self._unsent_sources.get(saved.url, {})
        possible = identity.possible_creates(self.project, saved.url)
        return {
            item: key
            for item, key in identity.new_items(self.project, saved.url).items()
            if key != fresh.get(item)
            and key not in found.get(item, {})
            and f"{'dataset' if item else 'map'}:{key}" in possible
        }

    def _copy_without_id(self, item, entry, saved, unknown) -> bool:
        """Whether a source is unresolved, even alongside an older linked item."""
        if not entry:
            return item in unknown
        if not self._publishes_as_new(item, entry, saved):
            return False
        key = entry.get("manifest_key")
        return (item in unknown and unknown[item] != key) or bool(
            isinstance(key, str)
            and key
            and not entry.get("dataset_id" if item else "map_id")
            and key not in self._unsent_sources.get(saved.url, {}).get(item, {})
        )

    def _originals(self, saved) -> list[Original]:
        """Items to check before copying, hidden layers first and the map last.
        A selection can have both a source and a previously published subset.
        Recreating a deleted item under its stored key has no original.
        Unfinished copies stay listed for the sharing check on their writes."""
        visible = self._tree_visibility()
        unknown = self._discarded_keys(saved)
        sources = identity.copy_sources(self.project, saved.url)
        unknown.update((item, None) for item, ids in sources.items() if None in ids)
        hidden, items = [], []
        for layer in self._included():
            entry = identity.layer_entry(layer, saved.url)
            dataset_id = self._analyzed_copies.get(layer.id())
            if self._publishes_as_new(layer.id(), entry, saved):
                dataset_id = (
                    dataset_id
                    or self._analyzed_updates.get(layer.id())
                    or self._analyzed_gone.get(layer.id())
                )
            groups = (entry.get("sent") or {}).get("groups")
            known = last_known(entry.get("visibility"), groups)
            source = self._analyzed_sources.get(layer.id())
            made = not dataset_id and bool(
                entry.get("unfinished")
                or (source and layer.id() in self._analyzed_updates)
            )
            if made:
                dataset_id = entry.get("dataset_id")
            shown = visible.get(layer.id(), True)
            label = (
                layer.name()
                if shown
                else tr("{layer} (hidden)").format(layer=layer.name())
            )
            origins = [source] if source else []
            if dataset_id:
                origins.append(dataset_id)
            if self._copy_without_id(layer.id(), entry, saved, unknown):
                origins.append(None)
            for origin in dict.fromkeys(origins):
                (items if shown else hidden).append(
                    Original(
                        item=layer.id(),
                        id=origin,
                        label=label,
                        state=self._dataset_states.get(origin),
                        remembered=known if origin == dataset_id else None,
                        made=made and origin == dataset_id,
                    )
                )
        entry = identity.map_entry(self.project, saved.url)
        made = bool(self._linked_map(saved) and entry.get("unfinished"))
        if (
            self.mode == "map"
            and entry.get("map_id")
            and (made or not self._linked_map(saved))
        ):
            name = self._map_name or self._analyzed_name or tr("Map")
            items.append(
                Original(
                    item="",
                    id=entry["map_id"],
                    label=tr("Map: {name}").format(name=name),
                    state=self._map_state,
                    remembered=last_known(entry.get("visibility"), entry.get("groups")),
                    made=made,
                )
            )
        if self.mode == "map" and self._copy_without_id("", entry, saved, unknown):
            name = self.name_edit.text() or tr("Map")
            label = tr("Map: {name}").format(name=name)
            items.append(Original("", None, label, None, None))
        return hidden + items

    def _stale(
        self, saved, *, selection=None, manifest=None, rows=(), publish=None
    ) -> bool:
        """Whether what Analyze compared no longer describes the publish, so
        Analyze must run again; says why in Messages. `publish` holds what the
        user agreed to about copies."""
        shown = self.sharing()
        changed = (
            compare.changed_inputs(publish["guarded"], manifest) if publish else set()
        )
        if changed:
            # Analyze must check the same sharing fields that invalidated
            # the skip or hold. Publish still reads the targets and asks for consent.
            self._check_wider = {
                key for key in changed if self._key_owners[key] in publish["agreed"]
            }
            self._check_kept = {
                key: publish["targets"][self._key_owners[key]]
                for key in changed - self._check_wider
                if self._key_owners[key] in publish["targets"]
            }
        if (
            changed
            or self._layer_edits != self._analyze_edits
            or self._map_layout() != self._analyzed_layout
            or self._layer_details() != self._analyzed_details
            or any(
                self._dataset_fields(layer, saved) != self._analyzed_fields[layer.id()]
                for layer in self._included()
                if layer.id() in self._analyzed_fields
            )
            or (selection is not None and selection != self._analyzed_selection)
        ):
            text = layers_changed_text()
        elif self._linked_keys(saved) != self._analyzed_keys:
            text = tr(
                "Another publish linked these layers or this map to GeoLens after "
                "Analyze, so nothing was published. Run Analyze again."
            )
        elif (
            publish
            and publish["agreed"]
            and publish["shown"] != (shown.level, shown.groups)
        ):
            text = copies_changed_text(originals=False)
        else:
            return False
        self._show_messages([analyze.Message("A099", analyze.ERROR, text), *rows])
        self.analyzed = False
        self._update_publish()
        return True

    def overwrite_info(self, saved, name=None) -> compare.Overwrite | None:
        """What a publish to `saved` would replace, or None when nothing."""
        published = []
        for layer in self._included():
            entry = self._linked_layer(layer, saved)
            if (
                entry.get("dataset_id")
                and entry.get("manifest_key")
                and not entry.get("reference")
                and layer.id() not in self._analyzed_gone
            ):
                published.append(entry["manifest_key"])
        manifest = self.last_manifest
        if manifest and manifest.get("maps"):
            if name is None:
                name = self.name_edit.text()
            entry = {**manifest["maps"][0], "name": map_title(name)}
            manifest = {**manifest, "maps": [entry]}
        return compare.overwrite(
            manifest=manifest,
            response=self._dry_run,
            names=self._dry_names or self._choice_names,
            map_entry=(
                self._linked_map(saved)
                if self.mode == "map" and self._map_state is not None
                else {}
            ),
            map_name=self._map_name,
            published_keys=list(dict.fromkeys(published)),
            styling=self.styling_combo.currentData() or "",
        )

    def _ask_overwrite(self, info) -> str:
        saved = self._saved()
        return OverwriteDialog(info, saved.name if saved else "", self).ask()

    def show_jobs(self):
        self.jobs.show()
        self.jobs.raise_()

    def _unconfirmed_creates(self, saved, creations):
        """Offer a fresh key when an earlier create could still win the race."""
        if self.document.get("publish_create_only") is True:
            return []
        pending = identity.unconfirmed(self.project, saved.url)
        rows = []
        for target, entry in creations.items():
            if target not in pending:
                continue
            is_map = target.startswith("map:")
            key = entry["key"]
            rows.append(
                analyze.Message(
                    "A099",
                    analyze.ERROR,
                    tr(
                        "GeoLens didn't confirm the earlier publish. Wait and run "
                        "Analyze again, or publish a new copy. You may get two copies."
                    ),
                    layer=entry.get("name" if is_map else "title", ""),
                    key=key,
                    layer_id="" if is_map else self._key_owners[key],
                    fix=(
                        tr("Publish as a new map")
                        if is_map
                        else tr("Publish this layer as a new dataset")
                    ),
                    action=analyze.FIX_MAP_AS_NEW if is_map else analyze.FIX_AS_NEW,
                )
            )
        return rows

    def _send_publish(
        self, saved, choices, map_key, result_draft, uploads, sharing, publish, checks
    ):
        manifest = result_draft.manifest
        has_map = bool(manifest.get("maps"))
        self._submitted_fields = self._fields()
        if self.mode == "map":
            self._submitted_fields["name"] = publish["name"]
        details, layer_details = self._details(self._submitted_fields)
        self._submitted_server = saved
        record = publish_run.Record(
            project=self.project,
            server_url=saved.url,
            layer_ids={c.key: c.layer.id() for c in choices if c.dataset_id is None},
            references={
                c.key: (c.layer.id(), c.dataset_id)
                for c in choices
                if c.dataset_id and not c.published
            },
            map_key=map_key if has_map else None,
            map_name=manifest["maps"][0]["name"] if has_map else "",
            map_layers=compare.published_layers(manifest, result_draft.names),
            manifest=manifest,
            sharing_level=sharing.level,
            sharing_groups=list(sharing.groups or ()),
            details=details,
            layer_details={c.key: layer_details.get(c.layer.id(), {}) for c in choices},
            basemap=result_draft.basemap_id,
        )
        folder, self._export_folder = self._export_folder, None
        names = dict(result_draft.names)
        title = (
            record.map_name
            or self._analyzed_name
            or next(iter(names.values()), tr("Map"))
        )

        drawn = []

        def start(uri=None):
            drawn.append(True)
            self._thumbnail_job = None
            if generation != self._generation or self._stale(saved, publish=publish):
                if folder is not None:
                    shutil.rmtree(folder, ignore_errors=True)
                self._set_busy(False)
                return
            if uri:
                manifest["maps"][0]["thumbnail"] = uri
            creations = compare.creations(manifest, self._dry_run)
            blocked = self._unconfirmed_creates(saved, creations)
            if blocked:
                if folder is not None:
                    shutil.rmtree(folder, ignore_errors=True)
                self._set_busy(False)
                self._show_messages(blocked)
                return
            if self.document.get("publish_create_only") is True:
                for entry in creations.values():
                    entry["create_only"] = True
            record.begin_creates(set(creations), self._dry_run)
            self._start_publish(
                saved, manifest, uploads, names, folder, record, title, checks
            )

        generation = self._generation
        # The renderer draws every feature of a layer, including unselected
        # ones. A reference or a kept copy can also be private on a wider map.
        visible = [c for c in choices if c.in_map and c.kind != TABLE and c.visible]
        if has_map and not any(
            c.dataset_id
            or self.selected_only[c.layer.id()].isChecked()
            or c.layer.id() in self._kept_copies
            for c in visible
        ):
            rank = draw_rank(self.project)
            layers = sorted(
                (c.layer for c in visible),
                key=lambda layer: rank.get(layer.id(), len(rank)),
            )
            self._set_busy(True, tr("Drawing the map thumbnail…"))
            job = thumbnail.render(
                thumbnail.map_settings(self.iface.mapCanvas(), layers), start
            )
            if not drawn:
                self._thumbnail_job = job
        else:
            start()

    def _start_publish(
        self, saved, manifest, uploads, names, folder, record, title, checks
    ):
        self._before_as_new = None
        self._check_kept.clear()
        # Before the first request: whether this publish ends with an error, a
        # cancel or QGIS itself, the next one goes on with the same new items.
        self._remember_as_new(saved, record)
        connection = self.connection
        task = publish_run.PublishTask(
            publish_run.PublishRun(
                connection.client,
                manifest,
                uploads,
                names,
                layer_ids=record.layer_ids,
                **checks,
            ),
            tr("Publish to GeoLens"),
            folder=folder,
            transport=connection.transport,
        )
        run = Run(
            title=title,
            server=saved.name,
            client=own_client(connection.client),
            server_url=saved.url,
            record=record,
            keys=self._item_keys(saved) | {record.map_key, *record.layer_ids} - {None},
        )
        project, url, server = self.project, saved.url, saved.name

        # Runs from the Jobs dock, so it writes the keys even after this
        # dialog has closed.
        def finished(run):
            record.write(run.outcome)
            kept = {} if record.moved else identity.map_entry(project, url)
            run.card = card_for(server, title, run.outcome, kept, names)

        self._publish_task = task
        self._publish_run = run
        self.jobs.add_run(run, task, finished)
        self._set_busy(True, tr("Publishing…"))
        self._track(task, publishing=True)
        QgsApplication.taskManager().addTask(task)

    @pyqtSlot(object)
    def _run_finished(self, run):
        server = identity.server_hash(run.server_url)
        if run is not getattr(self, "_publish_run", None):
            saved = self._saved()
            if (
                saved is not None
                and server == self._shown_server
                and self.analyzed
                and self.last_manifest
                and self._dry_run
                and not self.publish_running()
                and not analyze.blocks_publish(self.messages)
            ):
                blocked = self._unconfirmed_creates(
                    saved, compare.creations(self.last_manifest, self._dry_run)
                )
                if blocked:
                    self._show_messages([*self.messages, *blocked])
                    return
            self._update_publish()
            return
        self._keep_edits()
        self._publish_task = None
        self._publish_run = None
        outcome = run.outcome
        if outcome.took_something and not run.record.moved:
            filled, collection = self._remembered_fields(self._submitted_server)
            if self.mode == "map" and not outcome.map_written:
                # A pending copy remembers its submitted fields for retry.
                # An unwritten update still uses the linked map's remote values.
                linked_key = identity.map_entry(self.project, run.server_url).get(
                    "manifest_key"
                )
                if not run.record.map_key or run.record.map_key == linked_key:
                    del filled["name"], filled["description"]
            if server == self._shown_server:
                self._filled.update(filled)
                self._sent_collection = collection
                self._show_differing(self._submitted_server)
            else:
                differing = self._differing_fields(self._submitted_server)
                self._typed[server] = {
                    field: text
                    for field, text in self._typed.get(server, {}).items()
                    if text != filled.get(field) or field in differing
                }
        if server != self._shown_server:
            self._set_busy(False)
            self.status.setText(
                tr("The publish to {server} ended. See GeoLens Jobs.").format(
                    server=run.server
                )
            )
            return
        self._set_busy(False)
        self._show_outcome(run)
        # What Analyze found no longer describes the server.
        self.analyzed = False
        self._dry_run = None
        self._show_as_new()
        if run.card is not None and outcome.applied:
            self._show_result(run.card)
            if not run.record.moved and any(not job.ended for job in run.jobs.values()):
                self._displayed_run = run
                run.card.updates.changed.connect(self._refresh_outcome)
        self._update_publish()

    @pyqtSlot()
    def _stop_following(self):
        if self._displayed_run is not None:
            self._displayed_run.card.updates.changed.disconnect(self._refresh_outcome)
            self._displayed_run = None

    @pyqtSlot()
    def _refresh_outcome(self):
        if self._displayed_run is not None:
            self._show_outcome(self._displayed_run, refresh=True)

    @staticmethod
    def _outcome_messages(outcome):
        rows = list(outcome.messages)
        if outcome.error is not None:
            rows.append(analyze.error_message(outcome.error))
        for dataset in outcome.datasets:
            held = dataset.state == publish_run.HELD
            if not (held or dataset.job_missing or dataset.state == publish_run.FAILED):
                continue
            # Refused and blocked apply entries already have a server message.
            if dataset.action in ("error", "blocked") or not dataset.explanation:
                continue
            if any(
                r.key == dataset.key and r.message == dataset.explanation for r in rows
            ):
                continue
            rows.append(
                analyze.Message(
                    "A051" if held else "A099",
                    analyze.WARNING if held or dataset.cancelled else analyze.ERROR,
                    dataset.explanation,
                    layer=dataset.name,
                    fix=(
                        publish_run.failure_fix(dataset.cancelled)
                        if dataset.job_failed
                        else ""
                    ),
                    key=dataset.key,
                )
            )
        return rows

    def _show_outcome(self, run, *, refresh=False):
        outcome = run.outcome
        rows = self._outcome_messages(outcome)
        self._show_messages(rows, refresh=refresh)
        unanswered = outcome.apply_sent and not publish_run.apply_refused(outcome.error)
        pending = any(d.state == publish_run.PENDING for d in outcome.datasets)
        problems = (
            outcome.error is not None
            or any(d.state == publish_run.FAILED for d in outcome.datasets)
            or (outcome.map is not None and not outcome.map_written)
        )
        if (
            run.unknown_jobs
            or outcome.unconfirmed
            or any(d.job_missing for d in outcome.datasets)
            or (not outcome.applied and unanswered)
        ):
            text = publish_run.unconfirmed_text()
        elif outcome.cancelled and not outcome.applied:
            text = tr("The publish was cancelled. Nothing was published.")
        elif not outcome.took_something:
            text = tr("Nothing was published. See Messages.")
        elif any(d.state == publish_run.HELD for d in outcome.datasets):
            text = f"{outcome.map_waiting} {publish_run.review_text()}".strip()
        elif outcome.map_waiting:
            text = outcome.map_waiting
        elif pending:
            text = tr(
                "QGIS stopped waiting, but GeoLens may still be writing data. "
                "Check GeoLens Jobs before publishing again."
            )
            if problems or any(row.severity == analyze.WARNING for row in rows):
                text += " " + tr("See Messages.")
        elif problems:
            text = tr("Published with problems. See Messages.")
        else:
            text = tr("Published to {server}.").format(server=run.server)
        if outcome.took_something and self.project.isDirty() and not run.record.moved:
            if pending:
                text += " " + tr("Save the project to keep track of this publish.")
            else:
                text += " " + tr(
                    "Save the project, so the next publish updates these items."
                )
        self.status.setText(text)

    def _show_result(self, card):
        if self.result_tab is not None:
            index = self.tabs.indexOf(self.result_tab)
            if index >= 0:
                self.tabs.removeTab(index)
            self.result_tab.deleteLater()
        self.result_card = ResultCard(card)
        self.result_tab = self.result_card
        self.tabs.addTab(self.result_tab, tr("Result"))
        self.tabs.setCurrentWidget(self.result_tab)

    def collection(self) -> dict[str, str] | None:
        text = self.collection_combo.currentText().strip()
        if not text:
            return None
        if text == self._filled.get("collection"):
            # GeoLens takes an entry naming it otherwise for a changed one.
            if self._still_there(self._sent_collection):
                return dict(self._sent_collection)
        index = self.collection_combo.findText(text)
        found = self.collection_combo.itemData(index) if index >= 0 else None
        return {"id": found} if found else {"name": text}

    def _still_there(self, collection) -> bool:
        """Whether `collection`, as sent before, can be sent again: one deleted
        in GeoLens has to be named, or the data goes in without it."""
        if not isinstance(collection, dict) or not collection:
            return False
        found = collection.get("id")
        return (
            not found or self._collection_ids is None or found in self._collection_ids
        )

    def _details_for(self, layer, saved) -> dict:
        """What the entry of `layer` takes from the dialog or from what was
        published for the layer before: `name` and `description`, "" where the
        layer gives them, `tags`, `collection` as sent and `collection_name`.
        A map repeats the name and description typed for the layer alone."""
        own = self._own_details(layer, saved)
        fields = self._fields()
        found = {
            field: (
                str(own.get(field) or "")
                if self.mode == "map" or self._keeps_own(field)
                else fields[field].strip()
            )
            for field in ("name", "description")
        }
        found["tags"] = (
            str(own.get("tags") or "") if self._keeps_own("tags") else fields["tags"]
        )
        found["collection"] = self.collection()
        found["collection_name"] = fields["collection"].strip()
        if self._keeps_own("collection"):
            name = str(own.get("collection_name") or "")
            sent = own.get("collection")
            if not self._still_there(sent):
                sent = {"name": name} if name else None
            found.update(collection=sent, collection_name=name)
        return found

    def _dataset_fields(self, layer, saved) -> dict:
        """General fields that can turn an unchanged upload into a replacement."""
        typed = self._details_for(layer, saved)
        return {
            "title": typed["name"],
            "description": typed["description"],
            "tags": [t.strip() for t in typed["tags"].split(",") if t.strip()],
            "collection": typed["collection"],
        }

    def _details(self, fields) -> tuple[dict, dict]:
        """What the dialog submitted, to remember: for the project, {} when it
        publishes layers, and for each included layer by id."""
        saved = self._saved()
        included = self._included()
        layers = {
            layer.id(): {**self._details_for(layer, saved), "of": layer_words(layer)}
            for layer in included
        }
        if self.mode != "map":
            return {}, layers
        ids = {layer.id() for layer in included}
        return {
            "name": fields["name"],
            "description": fields["description"],
            "tags": fields["tags"],
            "collection": self.collection(),
            "collection_name": fields["collection"].strip(),
            "left_out": [layer.id() for layer in self.layers if layer.id() not in ids],
        }, layers

    def _basemap_excluded(self, layer):
        box = self.in_map.get(layer.id())
        return box is not None and not box.isChecked()

    def _basemaps(self, document, choices):
        if self.mode != "map":
            return None
        base = basemap_layer(self.project, {c.layer.id() for c in choices})
        if base is not None and self._basemap_excluded(base):
            return None
        return [
            str(b["id"])
            for b in document.get("basemaps") or ()
            if isinstance(b, dict) and b.get("id")
        ]

    def _layer_details(self):
        """Each included layer's metadata and fields, with where joined and
        virtual fields come from. A join added to a joined table changes the
        fields without a signal from the layer."""
        details = []
        saved = self._saved()
        for layer in self._included():
            fields = joins = ()
            if isinstance(layer, QgsVectorLayer):
                fields = tuple(
                    (field.name(), field.typeName(), layer.expressionField(index))
                    for index, field in enumerate(layer.fields())
                )
                joins = tuple(
                    (join.joinLayerId(), join.joinFieldName(), join.targetFieldName())
                    for source in (layer, *joined_layers(layer).values())
                    for join in source.vectorJoins()
                )
            metadata = dataset_metadata(layer, self.project.metadata())
            source = self._selection_source(layer, saved)
            details.append((layer.id(), metadata, fields, joins, source))
        return tuple(details)

    def _map_layout(self):
        if self.mode != "map":
            return ()
        visible = self._tree_visibility()
        placement = folders(self.project)
        rank = draw_rank(self.project)
        included = [layer.id() for layer in self._included()]
        # QGIS has no signal for a layer's scale range.
        scales = {
            layer.id(): (
                layer.hasScaleBasedVisibility(),
                layer.minimumScale(),
                layer.maximumScale(),
            )
            for layer in self.layers
        }
        layers = tuple(
            (lid, visible.get(lid, True), placement.get(lid), scales.get(lid))
            for lid in sorted(included, key=lambda lid: rank.get(lid, len(rank)))
        )
        # The project can gain a basemap after the dialog lists its layers.
        base = basemap_layer(self.project)
        if base is None or self._basemap_excluded(base):
            return layers, None
        # A GeoLens tile layer gets a new source whenever its token renews.
        tiles = base.customProperty("geolens/dataset_id")
        source = "" if tiles else base.source()
        return layers, (base.id(), visible.get(base.id(), False), source)

    def _tree_visibility(self):
        root = self.project.layerTreeRoot()
        return {
            node.layerId(): node.isVisible()
            for node in root.findLayers()
            if node.layer()
        }

    def _count_checks(self, choices):
        rows = []
        if not choices:
            ticked = bool(self._included()) or not self.layers
            rows.append(
                analyze.Message(
                    "A036",
                    analyze.ERROR,
                    (
                        tr("Nothing to publish: every layer is skipped or empty.")
                        if ticked
                        else tr(
                            "Nothing to publish: no layer is ticked under "
                            "Include in map."
                        )
                    ),
                    fix=(
                        tr("Add or enable a layer")
                        if ticked
                        else tr("Tick a layer under Include in map")
                    ),
                )
            )
        uploads = [c for c in choices if c.dataset_id is None]
        in_map = [c for c in choices if c.in_map and c.kind != TABLE]
        if len(uploads) > analyze.MAX_DATASETS or len(in_map) > analyze.MAX_MAP_LAYERS:
            rows.append(
                analyze.Message(
                    "A013",
                    analyze.ERROR,
                    tr(
                        "GeoLens takes at most 100 datasets and 200 map layers "
                        "in one publish."
                    ),
                    fix=tr("Publish fewer layers, or split into several maps"),
                )
            )
        return rows

    def _quota_check(self, choices, document, saved, response=None):
        quota = (document.get("me") or {}).get("remaining_dataset_quota")
        if not isinstance(quota, int):
            return []
        new = {c.key for c in choices if c.dataset_id is None and not c.published}
        if response is None:
            # Only the dry run can tell whether these keys already have data.
            new.difference_update(identity.new_items(self.project, saved.url).values())
            for choice in choices:
                stored = self._linked_layer(choice.layer, saved)
                if not self._upload_id(choice.layer, stored, saved):
                    new.discard(stored.get("manifest_key"))
        else:
            new.difference_update(
                r.get("dataset_key")
                for r in response.get("results") or ()
                if compare.existing_result(r)
            )
        rows = []
        if len(new) > quota:
            rows.append(
                analyze.Message(
                    "A012",
                    analyze.ERROR,
                    tr(
                        "This publish creates {count} datasets, and your quota "
                        "allows {quota} more."
                    ).format(count=len(new), quota=quota),
                    fix=tr("Remove datasets or ask the admin"),
                )
            )
        return rows

    def _remove_export(self):
        folder, self._export_folder = self._export_folder, None
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)

    def _finish(self, rows, choices, map_key, compared, sizes):
        self._set_busy(False)
        self._fill_content(choices, map_key, compared, sizes)
        # Keep showing results for layers removed during the upload. Publish
        # checks the project's links again before it can use those results.
        saved = self._saved()
        if (
            saved is not None
            and self._linked_keys(saved) == self._analyzed_keys
            and self._stale(saved, rows=rows)
        ):
            return
        self._show_messages(rows)

    def _fill_content(self, choices, map_key, compared, sizes):
        tree = self.content_tree
        tree.clear()
        locale = self.locale()
        for choice in choices:
            if choice.dataset_id and not choice.published:
                action = tr("reference")
            elif choice.published:
                action = tr("update")
            else:
                action = tr("upload")
            size = sizes.get(choice.key)
            compare = compared.get(choice.key, "")
            name = self._choice_names.get(choice.key, choice.key)
            row = QTreeWidgetItem(
                [
                    name,
                    action,
                    locale.formattedDataSize(size) if size else "",
                    compare,
                    choice.key,
                ]
            )
            row.setToolTip(0, name)
            tree.addTopLevelItem(row)
        if map_key:
            item = QTreeWidgetItem(
                [
                    self._analyzed_name or tr("Map"),
                    tr("map"),
                    "",
                    compared.get(map_key, ""),
                    map_key,
                ]
            )
            item.setToolTip(0, item.text(0))
            tree.insertTopLevelItem(0, item)
        for column in range(tree.columnCount() - 1):
            tree.resizeColumnToContents(column)
        # Key is not resized to its contents: it is last, and elides when long.
        self._item_natural = tree.columnWidth(0)
        self._item_auto = None
        self._cap_item_column()

    def _cap_item_column(self):
        # The dialog's width, not the tree's: the tree is hidden while Analyze runs.
        tree = self.content_tree
        if self._item_natural == 0:
            return
        cap = int(ITEM_COLUMN_SHARE * self.width())
        width = tree.columnWidth(0)
        if self._item_auto is None or width == self._item_auto:
            target = min(self._item_natural, cap)
        else:
            # The user dragged it: a narrower width stays, a wider one snaps to the cap.
            target = min(width, cap)
        if target != width:
            tree.setColumnWidth(0, target)
        self._item_auto = target

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._cap_item_column()

    def _show_messages(self, rows, *, refresh=False):
        rows = sorted(rows, key=lambda row: SEVERITY_ORDER.get(row.severity, 3))
        self.messages = rows
        self.analyzed = not refresh and self._layer_edits == self._analyze_edits
        table = self.messages_table
        table.setRowCount(0)
        style = self.style()
        icons = {
            analyze.ERROR: style.standardIcon(
                QStyle.StandardPixmap.SP_MessageBoxCritical
            ),
            analyze.WARNING: style.standardIcon(
                QStyle.StandardPixmap.SP_MessageBoxWarning
            ),
            analyze.INFO: style.standardIcon(
                QStyle.StandardPixmap.SP_MessageBoxInformation
            ),
        }
        names = {
            analyze.ERROR: tr("Error"),
            analyze.WARNING: tr("Warning"),
            analyze.INFO: tr("Information"),
        }
        bold = QFont()
        bold.setBold(True)
        for row, message in enumerate(rows):
            table.insertRow(row)
            kind = QTableWidgetItem(
                icons.get(message.severity), names.get(message.severity, "")
            )
            fix = QTableWidgetItem(message.fix)
            if message.action:
                fix.setFont(bold)
            for column, item in enumerate(
                (
                    kind,
                    QTableWidgetItem(message.code),
                    QTableWidgetItem(message.layer),
                    QTableWidgetItem(message.message),
                    fix,
                )
            ):
                item.setToolTip(item.text())
                table.setItem(row, column, item)
        table.fit_columns()
        table.setVisible(bool(rows))
        self.fix_button.setVisible(bool(rows))
        self.no_messages.setVisible(not rows)
        if self.tabs.indexOf(self.messages_tab) < 0:
            self.tabs.addTab(self.messages_tab, tr("Messages"))
        if not refresh:
            self.tabs.setCurrentWidget(self.messages_tab)
        if rows:
            table.setCurrentCell(0, 0)
        counts = [sum(1 for r in rows if r.severity == s) for s in SEVERITY_ORDER]
        self.status.setText(
            tr("Errors: {errors}. Warnings: {warnings}. Information: {infos}.").format(
                errors=counts[0], warnings=counts[1], infos=counts[2]
            )
        )
        self._fix_available()
        self._update_publish()

    # Fixes

    def _fix_available(self):
        row = self.messages_table.currentRow()
        message = self.messages[row] if 0 <= row < len(self.messages) else None
        self.fix_button.setEnabled(bool(message and message.action))

    def run_fix(self, row):
        if not 0 <= row < len(self.messages):
            return
        message = self.messages[row]
        layer = self.project.mapLayer(message.layer_id) if message.layer_id else None
        if message.action == analyze.FIX_LAYER and layer is not None:
            self.iface.showLayerProperties(layer)
        elif message.action == analyze.FIX_SYNC and layer is not None and self.dock:
            self.iface.setActiveLayer(layer)
            self.dock.sync_active_layer()
        elif message.action == analyze.FIX_CONNECTION and self.dock is not None:
            self.dock.show()
            self.dock.raise_()
            self.dock.connection_box.setCollapsed(False)
        elif message.action in (analyze.FIX_AS_NEW, analyze.FIX_MAP_AS_NEW):
            self._publish_item_as_new(
                "" if message.action == analyze.FIX_MAP_AS_NEW else message.layer_id
            )
        elif message.action == analyze.FIX_SHARING:
            self.tabs.setCurrentWidget(self.general_tab)
            self.sharing_combo.setFocus()

    def _publish_item_as_new(self, item):
        """Leave the item a layer, or with "" the map, was published to as it is
        and analyze again with a new one in its place."""
        saved = self._saved()
        if saved is None or self.busy or self.publish_running():
            return
        self._as_new.setdefault(saved.url, set()).add(item)
        # A key it already published under would name the same item again.
        self._fresh_keys.get(saved.url, {}).pop(item, None)
        self._show_as_new()
        self.analyze()

    def _show_as_new(self):
        """Offer Publish as new where this project published something, ticked
        while anything still waits to be published as new."""
        saved = self._saved()
        stored = {}
        if saved is not None:
            for layer in self.layers:
                entry = identity.layer_entry(layer, saved.url)
                if not entry.get("reference"):
                    stored[layer.id()] = entry
            if self.mode == "map":
                stored[""] = identity.map_entry(self.project, saved.url)
        linked = {item for item, entry in stored.items() if entry.get("manifest_key")}
        self.as_new_box.blockSignals(True)
        self.as_new_box.setEnabled(bool(linked))
        self.as_new_box.setChecked(
            bool(linked)
            and all(
                self._publishes_as_new(item, stored[item], saved) for item in linked
            )
        )
        self.as_new_box.blockSignals(False)

    def _as_new_toggled(self, checked):
        saved = self._saved()
        if saved is None:
            return
        if checked:
            self._put_up_as_new(saved)
        else:
            self._as_new[saved.url] = set()
        self._layers_changed()

    def _put_up_as_new(self, saved):
        """Leave everything published to `saved` as it is and publish new items."""
        items = self._items()
        self._as_new[saved.url] = items
        fresh = self._fresh_keys.get(saved.url, {})
        for item in items:
            fresh.pop(item, None)

    def _items(self) -> set[str]:
        """What this dialog can publish: layer ids, and "" for the map."""
        items = {layer.id() for layer in self.layers}
        return items | {""} if self.mode == "map" else items

    def _remember_found(self, saved, response, layer_ids, map_key):
        """Keep ids across a change of keys, never the sharing read for them."""
        found = self._unsent_sources.setdefault(saved.url, {})
        for result in response.get("results") or ():
            if not compare.existing_result(result) or not result.get("dataset_id"):
                continue
            key = result.get("dataset_key")
            if isinstance(key, str) and key in layer_ids:
                found.setdefault(layer_ids[key], {})[key] = result["dataset_id"]
        map_id = compare.updated_map_id(response, map_key)
        if map_id:
            found.setdefault("", {})[map_key] = map_id

    def _retry_sources(self, saved, entries):
        """Extra sources of included copies the project hasn't linked yet."""
        pending = identity.new_items(self.project, saved.url)
        sources = identity.copy_sources(self.project, saved.url)
        unsent = self._unsent_sources.get(saved.url, {})
        retry = []
        for item, stored in entries.items():
            # Apply can record a new key before the job returns its dataset id.
            same = item in pending and pending[item] == stored.get("manifest_key")
            waiting = same and item != "" and not stored.get("dataset_id")
            new = self._publishes_as_new(item, stored, saved)
            if not waiting and not new:
                continue
            # A completed copy is now the original for a fresh publish.
            ids = [] if same and not waiting else sources.get(item, [])
            key = (
                self._fresh_keys.get(saved.url, {}).get(item)
                if new
                else stored.get("manifest_key")
            )
            linked = stored.get("dataset_id" if item else "map_id")
            if stored.get("reference"):
                linked = None
            for previous, target in unsent.get(item, {}).items():
                if previous != key and target != linked and target not in ids:
                    ids.append(target)
            retry.extend((item, target) for target in ids if target is not None)
        return retry

    def _remember_as_new(self, saved, record):
        """Save the new keys so a lost reply doesn't cause a second copy."""
        sent = {item: key for key, item in record.layer_ids.items()}
        if record.map_key:
            sent[""] = record.map_key
        items = identity.new_items(self.project, saved.url)
        sources = identity.copy_sources(self.project, saved.url)
        unsent = self._unsent_sources.get(saved.url, {})
        entries = {
            layer.id(): identity.layer_entry(layer, saved.url) for layer in self.layers
        }
        entries[""] = identity.map_entry(self.project, saved.url)
        unknown = {o.item for o in self._originals(saved) if o.id is None}
        # A second lost reply must retain both the original and the retry key.
        for item, key in self._discarded_keys(saved).items():
            if item not in sent or entries[item]:
                continue
            if not item:
                identity.record_map(self.project, saved.url, {"manifest_key": key})
            elif layer := self.project.mapLayer(item):
                identity.record_layer(layer, saved.url, {"manifest_key": key})
        for item in sent:
            if item in unknown:
                sources[item] = [None]
            else:
                sources.pop(item, None)
            unsent.pop(item, None)
        for original in self._recovered:
            if original.item in sent and original.id is not None:
                sources.setdefault(original.item, []).append(original.id)
        for item, key in sent.items():
            if item in sources or entries[item].get("manifest_key") != key:
                items[item] = key
            else:
                items.pop(item, None)
        identity.remember_copy_sources(self.project, saved.url, sources)
        # A pending copy still carries its original's key, even if this
        # publish left the copy unticked or opened only the original.
        for item in items.keys() - {""}:
            entry = entries.get(item)
            if entry is None:
                layer = self.project.mapLayer(item)
                if layer is None:
                    continue
                entry = identity.layer_entry(layer, saved.url)
            original = entry.get("manifest_key")
            if (
                entry.get("dataset_id")
                and isinstance(original, str)
                and original != items[item]
                and original in self._key_owners
            ):
                items.setdefault(self._key_owners[original], original)
        identity.remember_new_items(self.project, saved.url, items)
        # A retry in this dialog needs the same reservations as a reopened one.
        self._resume_as_new(saved, items)

    def _resume_as_new(self, saved, items):
        """Go on with the new items an earlier publish didn't finish."""
        mine = self._items()
        items = {item: key for item, key in items.items() if item in mine}
        self._as_new[saved.url] = set(items)
        self._fresh_keys.setdefault(saved.url, {}).update(items)

    def _layers_removed(self, layer_ids):
        """Forget layers the project is about to delete; their wrappers die with them."""
        gone = set(layer_ids)
        self.layers = [layer for layer in self.layers if layer.id() not in gone]
        for layer_id in gone:
            self.selected_only.pop(layer_id, None)
            self.in_map.pop(layer_id, None)
            self._left_out.discard(layer_id)
        for row in reversed(range(self.layers_table.rowCount())):
            item = self.layers_table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) in gone:
                self.layers_table.removeRow(row)

    def done(self, result):
        self._stop_following()
        try:
            self.project.layersWillBeRemoved.disconnect(self._layers_removed)
        except TypeError:
            pass
        try:
            self.project.layerTreeRoot().visibilityChanged.disconnect(
                self._show_layer_names
            )
        except (TypeError, RuntimeError):
            pass
        for layer in self.layers:
            try:
                for signal, slot in self._layer_signals(layer):
                    signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        # A closed dialog's layers may be deleted; its publishes show in the dock.
        try:
            self.jobs.run_finished.disconnect(self._run_finished)
        except (TypeError, RuntimeError):
            pass
        self._generation += 1
        # Each task still cancels its own uploads as it stops.
        self.cancel_analyze()
        self._remove_export()
        super().done(result)
