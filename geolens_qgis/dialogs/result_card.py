"""The link card a finished publish shows: where the map is and who can open it."""

from __future__ import annotations

import html
from dataclasses import dataclass, field

from qgis.PyQt.QtCore import QObject, Qt, QUrl, pyqtSignal
from qgis.PyQt.QtGui import QDesktopServices, QGuiApplication
from qgis.PyQt.QtWidgets import (
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..i18n import tr
from ..publish import run as publish_run
from ..publish.manifest import LEVEL_RANK


class _Updates(QObject):
    changed = pyqtSignal()


@dataclass
class Card:
    server: str
    title: str
    link: str | None = None
    share: str | None = None
    embed: str | None = None
    visibility: str | None = None
    groups: list[str] = field(default_factory=list)
    # (name, page link, state, reason) per dataset.
    datasets: list[tuple[str, str | None, str, str]] = field(default_factory=list)
    # (name, dataset link) per layer no longer in the map.
    removed: list[tuple[str, str | None]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    updates: _Updates = field(default_factory=_Updates)


def audience(visibility: str | None, groups: list[str]) -> str:
    """Who can open an item, in one plain line."""
    if visibility == "public":
        return tr("Anyone with the link can open it.")
    if visibility == "internal":
        return tr("Everyone in your organization can open it.")
    if groups:
        return tr(
            "The owner, GeoLens administrators, and these groups can open it: {groups}."
        ).format(groups=", ".join(groups))
    if visibility in ("private", "restricted"):
        return tr("The owner and GeoLens administrators can open it.")
    return ""


CANCELLED = "cancelled"
UNKNOWN = "unknown"
STATE_TEXT = {
    publish_run.PUBLISHED: lambda: tr("published"),
    publish_run.UNCHANGED: lambda: tr("unchanged"),
    publish_run.FAILED: lambda: tr("failed"),
    publish_run.HELD: lambda: tr("held for review"),
    publish_run.PENDING: lambda: tr("still being written"),
    UNKNOWN: lambda: tr("unknown"),
    CANCELLED: lambda: tr("cancelled"),
}


def card_for(
    server: str, title: str, outcome, map_entry: dict, names: dict | None = None
) -> Card:
    """The card for `outcome`; `map_entry` holds the links kept from earlier,
    and `names` the layer names by key, for layers no longer in the map."""
    result = outcome.map or {}
    links = result.get("links") if isinstance(result.get("links"), dict) else {}
    card = Card(server=server, title=title)
    if outcome.map_written:
        card.link = links.get("viewer") or map_entry.get("link")
        card.visibility = result.get("visibility")
        card.groups = [str(g) for g in result.get("groups") or ()]
        if card.visibility == "public":
            card.share = links.get("share") or map_entry.get("share")
            card.embed = links.get("embed") or map_entry.get("embed")
        for layer in result.get("removed_layers") or ():
            if isinstance(layer, dict):
                key = str(layer.get("key") or "")
                card.removed.append(((names or {}).get(key) or key, layer.get("link")))
    update_status(card, outcome)
    return card


def _dataset_audience(outcome: publish_run.Outcome) -> tuple[str | None, list[str]]:
    # Apply reports intended sharing even if a job later rolls back.
    if not outcome.finished or outcome.error is not None:
        return None, []
    audiences = set()
    for dataset in outcome.datasets:
        if (
            dataset.state not in (publish_run.PUBLISHED, publish_run.UNCHANGED)
            or not dataset.dataset_id
            or not isinstance(dataset.visibility, str)
            or dataset.visibility not in LEVEL_RANK
            or any(not name.strip() for name in dataset.groups)
        ):
            return None, []
        audiences.add((dataset.visibility, frozenset(dataset.groups)))
    if len(audiences) != 1:
        return None, []
    level, groups = audiences.pop()
    return level, sorted(groups)


def update_status(card: Card, outcome, unknown_jobs=()) -> None:
    if not outcome.map_written:
        card.visibility, card.groups = _dataset_audience(outcome)
    card.datasets.clear()
    for dataset in outcome.datasets:
        state = CANCELLED if dataset.cancelled else dataset.state
        if dataset.job_missing or dataset.job_id in unknown_jobs:
            state = UNKNOWN
        reason = dataset.explanation
        if dataset.job_id in unknown_jobs and not outcome.map_waiting:
            reason = publish_run.unconfirmed_text()
        if dataset.job_failed:
            reason = f"{reason} {publish_run.failure_fix(dataset.cancelled)}".strip()
        card.datasets.append((dataset.name, dataset.page, state, reason))
    card.notes = [
        publish_run.retention_text(dataset.name, dataset.retention_paused)
        for dataset in outcome.datasets
        if dataset.retention_paused
    ]
    if outcome.map_waiting:
        card.notes.append(
            publish_run.unconfirmed_text() if unknown_jobs else outcome.map_waiting
        )
    if outcome.error is not None:
        card.notes.append(str(outcome.error))
    card.updates.changed.emit()


class _ItemLabel(QLabel):
    def focusNextPrevChild(self, forward):
        # Qt can reselect the same anchor indefinitely on Shift+Tab. Each
        # row has just one link, so once selected we can leave the label.
        if not forward and self.hasSelectedText():
            return QWidget.focusNextPrevChild(self, False)
        return super().focusNextPrevChild(forward)


class ResultCard(QWidget):
    """Shows a `Card`, with Copy and Open for each link."""

    def __init__(self, card: Card, parent=None):
        super().__init__(parent)
        self.card = card
        self.setAccessibleName(tr("Publish result"))
        layout = QVBoxLayout(self)
        heading = QLabel(
            "<b>{}</b>".format(
                html.escape(
                    tr("{title} on {server}").format(
                        title=card.title, server=card.server
                    )
                )
            )
        )
        heading.setWordWrap(True)
        layout.addWidget(heading)
        form = QFormLayout()
        self.link_edit = None
        if card.link:
            self.link_edit = self._link_row(form, tr("Map link:"), card.link, True)
        self.audience_label = QLabel()
        # Group names and notes come from the server or an error: never markup.
        self.audience_label.setTextFormat(Qt.TextFormat.PlainText)
        self.audience_label.setWordWrap(True)
        form.addRow(self.audience_label)
        self.share_edit = self.embed_edit = None
        if card.share:
            self.share_edit = self._link_row(form, tr("Share link:"), card.share, True)
        if card.embed:
            self.embed_edit = self._link_row(form, tr("Embed code:"), card.embed, False)
        layout.addLayout(form)
        self._datasets = []
        if card.datasets:
            layout.addWidget(QLabel(tr("Data:")))
            for _ in card.datasets:
                label = _ItemLabel()
                self._datasets.append(label)
                layout.addWidget(label)
        if card.removed:
            layout.addWidget(QLabel(tr("No longer in the map, still on the server:")))
            for name, link in card.removed:
                label = _ItemLabel()
                self._set_item(label, name, link, "")
                layout.addWidget(label)
        self._notes = QVBoxLayout()
        layout.addLayout(self._notes)
        layout.addStretch(1)

        card.updates.changed.connect(self._refresh)
        self._refresh()

    def _refresh(self):
        who = audience(self.card.visibility, self.card.groups)
        self.audience_label.setText(who)
        self.audience_label.setVisible(bool(who))
        for label, (name, page, state, reason) in zip(
            self._datasets, self.card.datasets
        ):
            text = STATE_TEXT.get(state, lambda: state)()
            if reason:
                text = f"{text}: {reason}"
            self._set_item(label, name, page, text)
        # A job can pause retention after the card has opened.
        for index, note in enumerate(self.card.notes):
            if index == self._notes.count():
                label = QLabel()
                label.setTextFormat(Qt.TextFormat.PlainText)
                label.setWordWrap(True)
                self._notes.addWidget(label)
            self._notes.itemAt(index).widget().setText(note)

    def _set_item(self, label, name, link, text):
        plain = f"{name}: {text}" if text else name
        label.setWordWrap(True)
        label.setAccessibleName(plain)
        if link:
            shown = f'<a href="{html.escape(link, quote=True)}">{html.escape(name)}</a>'
            label.setTextFormat(Qt.TextFormat.RichText)
            label.setText(f"{shown}: {html.escape(text)}" if text else shown)
            label.setOpenExternalLinks(True)
            # Tab reaches the link, and Enter opens it.
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        else:
            label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setText(plain)

    def _link_row(self, form, caption, value, openable):
        edit = QLineEdit(value)
        edit.setReadOnly(True)
        edit.setCursorPosition(0)
        name = caption.rstrip(":")
        edit.setAccessibleName(name)
        label = QLabel(caption)
        label.setBuddy(edit)
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        copy = QPushButton(tr("Copy"))
        copy.setAccessibleName(tr("Copy {item}").format(item=name))
        copy.clicked.connect(lambda *_: QGuiApplication.clipboard().setText(value))
        row.addWidget(copy)
        if openable:
            button = QPushButton(tr("Open"))
            button.setAccessibleName(tr("Open {item}").format(item=name))
            button.clicked.connect(lambda *_: QDesktopServices.openUrl(QUrl(value)))
            row.addWidget(button)
        form.addRow(label, row)
        return edit
