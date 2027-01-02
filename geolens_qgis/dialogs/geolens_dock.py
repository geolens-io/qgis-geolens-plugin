"""QGIS user interface and layer integration for GeoLens."""

from __future__ import annotations

import base64
import contextlib
import html
import json
import math
import os
import re
import shutil
import struct
import tempfile
import traceback
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.client import IncompleteRead
from itertools import chain, zip_longest
from threading import Event

from qgis.PyQt.QtCore import (
    QDate,
    QDateTime,
    QEvent,
    QLocale,
    QMetaType,
    QPoint,
    QRectF,
    Qt,
    QSettings,
    QTime,
    QTimer,
    QUrl,
)
from qgis.PyQt.QtGui import (
    QCursor,
    QDesktopServices,
    QImage,
    QPainter,
    QPalette,
    QTextOption,
)
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDockWidget,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QToolTip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDataSourceUri,
    QgsField,
    QgsJsonExporter,
    QgsMessageLog,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsTask,
    QgsVectorLayer,
    QgsVectorTileLayer,
)
from qgis.gui import QgsCollapsibleGroupBox

from ..browser import ROOT_PATH as BROWSER_ROOT_PATH
from ..client import (
    Dataset,
    NOT_GEOLENS,
    GeoLensError,
    check_download_cancelled,
    feature_fingerprint,
    refresh_delay_seconds,
    same_origin,
    same_server,
)
from ..connection import (
    LEGACY_KEY_SETTING,
    GeoLensConnection,
    forget_legacy_key,
    legacy_key_server,
    migrate_plaintext_key,
    origin_label,
    store_api_key,
)
from ..connections import (
    SavedConnection,
    adopt_auth_config,
    current_connection_name,
    host_label,
    normalized_url,
    remove_connection,
    save_connection,
    saved_connections,
    set_current_connection,
    unique_name,
)
from ..i18n import tr
from ..layer_info import RENEWING, build_metadata, fetch_detail
from .connection_dialog import ConnectionDialog

ROLE_DATASET = Qt.ItemDataRole.UserRole
SAMPLE_SERVERS = (
    ("GeoLens demo", "https://demo.getgeolens.com"),
    ("GeoLibre datasets", "https://datasets.geolibre.app"),
)
HELP_URL = "https://docs.getgeolens.com/guides/api/qgis/"
INSTALL_URL = "https://docs.getgeolens.com/guides/quickstart/install/"
SETTING_VIEW_ONLY = "geolens/view_only"
MAX_THUMBNAIL_BYTES = 1_000_000
LOG_TAG = "GeoLens"

_HTTP_ERROR = re.compile(r"GeoLens request failed \(HTTP (\d+)\)(?::.*)?", re.DOTALL)
_UNREACHABLE = re.compile(r"Could not reach GeoLens:.*", re.DOTALL)
_UNREADABLE = re.compile(r"GeoLens [a-z ]*(?:malformed|returned no|contained no)[^.]*")


def _iso_datetime(text):
    """`text` as a datetime, naive when it has no offset, or None when it isn't one.

    Python 3.10's `fromisoformat` rejects `Z` and fractions that aren't 3 or 6
    digits, so those are normalized first.
    """
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    text = re.sub(
        r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1
    )
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _instant(text):
    """`text` as an aware UTC-comparable datetime, or None when it isn't a date.

    A date with no offset counts as UTC.
    """
    moment = _iso_datetime(text)
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _http_failure(code):
    if code in (401, 403):
        return tr(
            "The server refused the request. Check your API key or authentication."
        )
    if code == 404:
        return tr("The server couldn't find that. It may have been removed.")
    if code == 429:
        return tr("The server is busy. Try again in a moment.")
    if code >= 500:
        return tr("The server ran into a problem. Try again later.")
    return tr("The server couldn't complete the request.")


def plain_error(text):
    """`text` with transport and HTTP failure details replaced by plain language."""
    text = _HTTP_ERROR.sub(lambda match: _http_failure(int(match.group(1))), text)
    text = _UNREACHABLE.sub(
        tr("Couldn't reach the server. Check the address and your connection."), text
    )
    text = text.replace(
        NOT_GEOLENS,
        tr("Check the server URL. This response isn't from GeoLens."),
    )
    return _UNREADABLE.sub(
        tr(
            "The server sent a response GeoLens couldn't read. It may run an "
            "incompatible version."
        ),
        text,
    )


def count_text(count, one, many, **fields):
    """`one` or `many` (translated, with a {count} field) for a count."""
    return (one if count == 1 else many).format(
        count=QLocale().toString(count), **fields
    )


def _datasets_text(count):
    if count == 0:
        return tr("No datasets")
    return count_text(count, tr("{count} dataset"), tr("{count} datasets"))


def _kind(dataset):
    """The theme icon file and the plain name for a dataset's type."""
    if dataset.is_raster:
        return "/mIconRaster.svg", tr("Raster")
    if dataset.record_type == "table":
        return "/mIconTableLayer.svg", tr("Table")
    geometry = (dataset.geometry_type or "").upper()
    if "POINT" in geometry:
        return "/mIconPointLayer.svg", tr("Point layer")
    if "LINE" in geometry:
        return "/mIconLineLayer.svg", tr("Line layer")
    if "POLYGON" in geometry:
        return "/mIconPolygonLayer.svg", tr("Polygon layer")
    return "/mIconVectorLayer.svg", tr("Vector layer")


def _size_text(dataset):
    if dataset.is_raster:
        if not dataset.band_count:
            return ""
        return count_text(dataset.band_count, tr("{count} band"), tr("{count} bands"))
    if dataset.feature_count is None:
        return ""
    return count_text(
        dataset.feature_count, tr("{count} feature"), tr("{count} features")
    )


class _ResultsTree(QTreeWidget):
    """A tree that shows `placeholder` in the empty viewport."""

    def __init__(self):
        super().__init__()
        self.placeholder = ""

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.topLevelItemCount() or not self.placeholder:
            return
        painter = QPainter(self.viewport())
        painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
        layout = QTextOption(Qt.AlignmentFlag.AlignCenter)
        layout.setWrapMode(QTextOption.WrapMode.WordWrap)
        painter.drawText(
            QRectF(self.viewport().rect().adjusted(12, 12, -12, -12)),
            self.placeholder,
            layout,
        )
        painter.end()


class GeoLensDock(QDockWidget):
    def __init__(self, iface, opener=None):
        super().__init__("GeoLens", iface.mainWindow())
        self.setObjectName("GeoLensDock")
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.iface = iface
        self._opener = opener
        self.connection: GeoLensConnection | None = None
        # The saved connection that `connection` was opened from.
        self._connected_to: SavedConnection | None = None
        self.client = None
        self.datasets: dict[str, Dataset] = {}
        self.baselines: dict[str, dict[int, dict]] = {}
        # A duplicate may take over writing a file while the layer with its
        # baseline is out of the project.
        self._baseline_layers: dict[str, str] = {}
        self._emptied_layers: set[str] = set()
        self._field_types: dict[str, _FieldTypes] = {}
        self._filtered_deletions: dict[str, set[int]] = {}
        self._storing_ids = None
        # Files that may hold saved edits GeoLens doesn't have, by _file_key.
        self._unsent_files: set[str] = set()
        # How often the user saved each layer, by layer id.
        self._saves: Counter[str] = Counter()
        self.temp_files: list[str] = []
        # The id of the one layer that may change each file, by _file_key.
        self._feature_files: dict[str, str] = {}
        self._conflicted_files: set[str] = set()
        # Ids of the duplicates that are kept read-only.
        self._held: set[str] = set()
        self._copy_dirs: list[tempfile.TemporaryDirectory] = []
        self._edit_copies: list[str] = []
        self._moved_files: dict[tuple[str, str], str] = {}
        self._temporary_copies: set[tuple[str, str]] = set()
        self._moving = None
        self.refresh_timers: dict[str, QTimer] = {}
        self.editing_enabled = False
        # A plain-text key from an older version and its server, kept while
        # the user hasn't typed over it so a return to that server refills it.
        self._legacy_key = ""
        self._legacy_key_server = ""
        # Keys pasted for this session only: connection name to (URL, key).
        # A key comes back only while its connection keeps the same origin.
        self._session_keys: dict[str, tuple[str, str]] = {}
        # The connection whose key the API key field holds.
        self._key_owner: SavedConnection | None = None
        self._loaded: list[Dataset] = []
        self._query = ""
        self._thumbnails: dict[tuple, bytes] = {}
        self._pending: dict[tuple, QgsTask] = {}
        # A request can outlive its layer, even while other layers keep the file.
        self._syncing: dict[str, _SyncOutcome] = {}
        # Replaced tasks by id until they finish: QGIS calls a task's Python
        # callback only while Python still holds a reference to the task.
        self._dropped: dict[int, QgsTask] = {}
        self._work_client = None
        self._hover_pos = QPoint()
        self._build_ui()
        self._restore_settings()

    def _build_ui(self):
        root = QWidget(self)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(8, 8, 8, 8)
        intro = QLabel(tr("Browse and add datasets from a GeoLens server."))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.connection_box = QgsCollapsibleGroupBox(tr("Connection"))
        self.connection_box.setAccessibleName(tr("GeoLens connection"))
        box = QVBoxLayout(self.connection_box)
        self.connection_combo = QComboBox()
        self.connection_combo.setToolTip(tr("Saved GeoLens connections"))
        self.connection_combo.setAccessibleName(tr("Saved connection"))
        self.connection_combo.currentIndexChanged.connect(self._connection_chosen)
        box.addWidget(self.connection_combo)
        chooser = QHBoxLayout()
        self.new_button = QPushButton(tr("New"))
        self.new_button.setToolTip(tr("Add a GeoLens connection"))
        self.new_button.setAccessibleName(tr("New connection"))
        self.new_button.clicked.connect(self.new_connection)
        self.edit_button = QPushButton(tr("Edit"))
        self.edit_button.setToolTip(tr("Edit the selected connection"))
        self.edit_button.setAccessibleName(tr("Edit connection"))
        self.edit_button.clicked.connect(self.edit_connection)
        self.remove_button = QPushButton(tr("Remove"))
        self.remove_button.setToolTip(tr("Remove the selected connection"))
        self.remove_button.setAccessibleName(tr("Remove connection"))
        self.remove_button.clicked.connect(self.remove_connection)
        for button in (self.new_button, self.edit_button, self.remove_button):
            chooser.addWidget(button)
        box.addLayout(chooser)

        self.samples = QComboBox()
        self.samples.addItem(tr("Add a sample server…"), "")
        for label, url in SAMPLE_SERVERS:
            self.samples.addItem(label, url)
        self.samples.setToolTip(
            tr("Add a public GeoLens server as an anonymous connection")
        )
        self.samples.setAccessibleName(tr("Sample server"))
        self.samples.currentIndexChanged.connect(self._choose_sample)
        box.addWidget(self.samples)

        form = QFormLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setPlaceholderText(tr("Optional; kept for this session"))
        self.key_edit.setToolTip(
            tr(
                "An API key for the selected connection. Unless you save it, "
                "it is kept in memory for this session only."
            )
        )
        self.key_edit.setAccessibleName(tr("API key"))
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.textEdited.connect(self._key_typed)
        self.save_key = QCheckBox(
            tr("Save API key in the QGIS authentication database")
        )
        self.save_key.setToolTip(
            tr(
                "The key is encrypted with the QGIS master password and saved "
                "with the selected connection. Unchecked, it is kept in memory "
                "for this session only."
            )
        )
        form.addRow(tr("API key"), self.key_edit)
        form.addRow(self.save_key)
        box.addLayout(form)

        self.connect_button = QPushButton(tr("Connect"))
        self.connect_button.setToolTip(tr("Connect to the selected GeoLens server"))
        self.connect_button.clicked.connect(self._connect_clicked)
        box.addWidget(self.connect_button)
        layout.addWidget(self.connection_box)

        search_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(tr("Search the catalog"))
        self.search_edit.setToolTip(
            tr("Type words from a dataset's title or description.")
        )
        self.search_edit.setAccessibleName(tr("Search the catalog"))
        self.search_edit.returnPressed.connect(self.search)
        self.search_button = QPushButton(tr("Search"))
        self.search_button.setToolTip(tr("Search the connected server's catalog."))
        self.search_button.setAccessibleName(tr("Search"))
        self.search_button.clicked.connect(self.search)
        search_row.addWidget(self.search_edit)
        search_row.addWidget(self.search_button)
        layout.addLayout(search_row)

        view_row = QHBoxLayout()
        self.type_filter = QComboBox()
        self.type_filter.addItem(tr("All types"), "all")
        self.type_filter.addItem(tr("Vector"), "vector")
        self.type_filter.addItem(tr("Raster"), "raster")
        self.type_filter.setToolTip(tr("Show only vector or only raster datasets."))
        self.type_filter.setAccessibleName(tr("Filter by type"))
        self.sort_combo = QComboBox()
        self.sort_combo.addItem(tr("Best match"), "relevance")
        self.sort_combo.addItem(tr("Title A-Z"), "title")
        self.sort_combo.addItem(tr("Newest first"), "newest")
        self.sort_combo.setToolTip(tr("Order the datasets in the list."))
        self.sort_combo.setAccessibleName(tr("Sort datasets"))
        self.type_filter.currentIndexChanged.connect(self._populate)
        self.sort_combo.currentIndexChanged.connect(self._populate)
        view_row.addWidget(self.type_filter)
        view_row.addWidget(self.sort_combo)
        layout.addLayout(view_row)

        self.results = _ResultsTree()
        self.results.setColumnCount(2)
        self.results.setHeaderHidden(True)
        self.results.setRootIsDecorated(False)
        self.results.setUniformRowHeights(True)
        self.results.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self.results.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.results.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.results.setAccessibleName(tr("Datasets"))
        self.results.setAccessibleDescription(
            tr("Press Enter on a dataset to add it to the map as tiles.")
        )
        self.results.itemSelectionChanged.connect(self._update_actions)
        self.iface.currentLayerChanged.connect(self._update_actions)
        self._follow_layers(QgsProject.instance().mapLayers().values())
        QgsProject.instance().layersAdded.connect(self._follow_layers)
        QgsProject.instance().layersRemoved.connect(self._release_copies)
        self.results.itemDoubleClicked.connect(self._add_item)
        self.results.installEventFilter(self)
        self.results.viewport().installEventFilter(self)
        layout.addWidget(self.results, 1)

        options = QFormLayout()
        self.limit = QSpinBox()
        self.limit.setRange(1, 1_000_000)
        self.limit.setValue(10_000)
        self.limit.setToolTip(
            tr(
                "The most features Add features downloads. Tiles are not "
                "limited by this."
            )
        )
        self.limit.setAccessibleName(tr("Feature limit"))
        self.view_only = QCheckBox(tr("Only features in the current map extent"))
        self.view_only.setToolTip(
            tr("Add features downloads only what is visible on the map canvas.")
        )
        self.view_only.setAccessibleName(tr("Only features in the current map extent"))
        self.view_only.setChecked(QSettings().value(SETTING_VIEW_ONLY, True, bool))
        self.view_only.toggled.connect(
            lambda value: QSettings().setValue(SETTING_VIEW_ONLY, value)
        )
        options.addRow(tr("Feature limit"), self.limit)
        options.addRow(self.view_only)
        layout.addLayout(options)

        first_actions = QHBoxLayout()
        self.tiles_button = QPushButton(tr("Add tiles"))
        self.features_button = QPushButton(tr("Add features"))
        self.metadata_button = QPushButton(tr("Metadata"))
        self.tiles_button.setToolTip(
            tr("Add the selected dataset to the map as a tile layer.")
        )
        self.features_button.setToolTip(
            tr("Download the selected vector dataset's features as an editable layer.")
        )
        self.metadata_button.setToolTip(
            tr("Open the selected dataset's page on the server in your browser.")
        )
        for button in (self.tiles_button, self.features_button, self.metadata_button):
            button.setAccessibleName(button.text())
        self.tiles_button.clicked.connect(lambda *_: self._add(self.add_tiles))
        self.features_button.clicked.connect(lambda *_: self._add(self.add_features))
        self.metadata_button.clicked.connect(self.open_metadata)
        first_actions.addWidget(self.tiles_button)
        first_actions.addWidget(self.features_button)
        first_actions.addWidget(self.metadata_button)
        layout.addLayout(first_actions)

        self.sync_button = QPushButton(tr("Sync selected GeoLens layer edits"))
        sync_help = tr(
            "Send edits to the selected layer back to GeoLens. Works for "
            "feature layers added with Add features in this QGIS session."
        )
        sync_help += "\n\n" + _sync_upgrade_warning()
        self.sync_button.setToolTip(sync_help)
        self.sync_button.setAccessibleDescription(sync_help)
        self.sync_button.setAccessibleName(tr("Sync selected GeoLens layer edits"))
        self.sync_button.clicked.connect(self.sync_active_layer)
        layout.addWidget(self.sync_button)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setAccessibleName(tr("Status"))
        layout.addWidget(self.status)

        footer = QHBoxLayout()
        self.help_button = QPushButton(tr("Help"))
        self.help_button.setToolTip(tr("Open the GeoLens documentation."))
        self.help_button.setAccessibleName(tr("Help"))
        self.help_button.clicked.connect(lambda *_: self._open_url(HELP_URL))
        self.no_server_button = QPushButton(tr("No server yet?"))
        self.no_server_button.setToolTip(
            tr("Find out how to run your own GeoLens server.")
        )
        self.no_server_button.setAccessibleName(tr("No server yet?"))
        self.no_server_button.clicked.connect(lambda *_: self._open_url(INSTALL_URL))
        for button in (self.help_button, self.no_server_button):
            button.setFlat(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        footer.addWidget(self.help_button)
        footer.addStretch(1)
        footer.addWidget(self.no_server_button)
        layout.addLayout(footer)
        self.setWidget(root)
        self._update_actions()
        self._populate()

    def _restore_settings(self):
        settings = QSettings()
        moved = migrate_plaintext_key(settings, self._message)
        saved_connections(settings)
        # A key moved while another config was selected still needs a home.
        adopt_auth_config(moved, settings)
        self._restore_legacy_key(settings)
        self._refresh_connections(current_connection_name(settings))
        self.limit.setValue(settings.value("geolens/feature_limit", 10000, int))

    def _restore_legacy_key(self, settings):
        """Remember a key that could not be moved yet, for its own server only."""
        key = settings.value(LEGACY_KEY_SETTING, "", str).strip()
        if not key:
            return
        server = legacy_key_server(settings)
        if not server:
            self._message(
                tr(
                    "An API key saved by an older version of GeoLens doesn't "
                    "record which server it belongs to, so it isn't filled in. "
                    "Paste it again for its server."
                ),
                Qgis.MessageLevel.Warning,
            )
            return
        self._legacy_key, self._legacy_key_server = key, server

    def _key_typed(self, *_):
        # A key the user typed belongs to the selected connection only.
        self._legacy_key = ""
        self._key_owner = self._current_connection()

    def _current_connection(self) -> SavedConnection | None:
        name = self.connection_combo.currentData()
        return next((c for c in saved_connections() if c.name == name), None)

    def _refresh_connections(self, select=""):
        """List the saved connections again and select `select` if it exists."""
        self._stash_session_key()
        self.connection_combo.blockSignals(True)
        self.connection_combo.clear()
        for connection in saved_connections():
            self.connection_combo.addItem(connection.name, connection.name)
            self.connection_combo.setItemData(
                self.connection_combo.count() - 1,
                connection.url,
                Qt.ItemDataRole.ToolTipRole,
            )
        index = self.connection_combo.findData(select) if select else -1
        self.connection_combo.setCurrentIndex(
            index if index >= 0 else min(0, self.connection_combo.count() - 1)
        )
        self.connection_combo.blockSignals(False)
        self._connection_chosen()
        self._refresh_browser()

    def _refresh_browser(self):
        """List the saved connections again in the QGIS Browser panel."""
        self.iface.browserModel().refresh(BROWSER_ROOT_PATH)

    def _stash_session_key(self):
        """Keep the key typed for the connection being left, for that connection."""
        owner, key = self._key_owner, self.key_edit.text().strip()
        if owner is None:
            return
        if key:
            self._session_keys[owner.name] = (owner.url, key)
        else:
            self._session_keys.pop(owner.name, None)

    def _connection_chosen(self, *_):
        self._stash_session_key()
        # A connect still running was asked for the connection being left.
        self._drop(("connect",))
        connection = self._current_connection()
        set_current_connection(connection.name if connection else "")
        connected = self._connected_to
        if connected is not None and (
            connection is None
            or connection.name != connected.name
            or not same_server(connection.url, connected.url)
            or connection.authcfg != connected.authcfg
        ):
            # Search and the dataset actions would still go to the old server,
            # or with credentials the connection no longer names.
            self._disconnect()
        self._key_owner = connection
        self.key_edit.setText(self._key_for(connection))
        for widget in (self.edit_button, self.remove_button):
            widget.setEnabled(connection is not None)
        self.connection_box.setTitle(
            tr("Connection: {name}").format(name=connection.name)
            if connection
            else tr("Connection")
        )
        self._update_actions()

    def _key_for(self, connection) -> str:
        """The session or legacy key saved for `connection`'s origin, or ""."""
        if connection is None:
            return ""
        url, key = self._session_keys.get(connection.name, ("", ""))
        if key and same_origin(url, connection.url):
            return key
        if self._legacy_key and same_origin(self._legacy_key_server, connection.url):
            return self._legacy_key
        return ""

    def session_key_for(self, connection) -> str:
        """The key pasted in the panel for `connection` this session, or ""."""
        if connection is not None and connection == self._key_owner:
            # The field is the owner's key, empty when the user cleared it.
            return self.key_edit.text().strip()
        return self._key_for(connection)

    def has_unsynced_edits(self, layer) -> bool:
        """Whether `layer` holds edits that weren't synchronized to GeoLens yet."""
        baseline = self.baselines.get(layer.id())
        if layer.isModified():
            return True
        if baseline is None:
            # A stopped sync drops its baseline but keeps the edits, so an
            # editable layer without one can't be verified as synchronized.
            return layer.customProperty("geolens/editable") is True
        seen = set()
        for _fid, gid, feature in _exported_features(layer):
            if (
                not _valid_sync_id(gid, seen, baseline)
                or _changes(baseline.get(gid), feature)
                or _removed_properties(baseline.get(gid), feature)
            ):
                return True
            seen.add(gid)
        return seen != set(baseline)

    def use_server(self, url, name=""):
        """Select an anonymous saved connection for `url`, adding one if needed.

        A connection with an auth config is never chosen. A new connection
        is called `name`, or the server's host, made unique. Returns the
        selected connection. Raises ValueError when `url` isn't an HTTP(S)
        server URL.
        """
        url = normalized_url(url)
        connection = next(
            (
                c
                for c in saved_connections()
                if not c.authcfg and same_server(c.url, url)
            ),
            None,
        )
        if connection is None:
            connection = SavedConnection(unique_name(name or host_label(url)), url, "")
            save_connection(connection)
        self._refresh_connections(connection.name)
        return connection

    def new_connection(self):
        dialog = ConnectionDialog(
            self, [c.name for c in saved_connections()], notify=self._message
        )
        if dialog.exec():
            save_connection(dialog.connection())
            self._refresh_connections(dialog.connection().name)

    def edit_connection(self):
        current = self._current_connection()
        if current is None:
            return
        self._stash_session_key()
        others = [c.name for c in saved_connections() if c.name != current.name]
        dialog = ConnectionDialog(self, others, current, self._message)
        if not dialog.exec():
            return
        edited = dialog.connection()
        save_connection(edited, previous_name=current.name)
        # The stashed key keeps the URL it was typed for, so a new origin
        # leaves it out.
        if current.name in self._session_keys:
            self._session_keys[edited.name] = self._session_keys.pop(current.name)
        self._key_owner = None
        self._refresh_connections(edited.name)

    def remove_connection(self):
        current = self._current_connection()
        if current is None:
            return
        answer = QMessageBox.question(
            self,
            tr("Remove GeoLens connection"),
            tr(
                "Remove the connection {name}? Any API key it uses stays in the "
                "QGIS authentication database."
            ).format(name=current.name),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        remove_connection(current.name)
        self._session_keys.pop(current.name, None)
        self._key_owner = None
        self._refresh_connections()

    def _choose_sample(self, index):
        url = self.samples.itemData(index)
        if url:
            connection = self.use_server(url, self.samples.itemText(index))
            # A public sample is for browsing anonymously, so a session that
            # carries a pasted key ends, and an older key for the same server
            # isn't filled in.
            self._disconnect()
            self._session_keys.pop(connection.name, None)
            self.key_edit.clear()
            self.samples.setCurrentIndex(0)

    def _selected_dataset(self) -> Dataset | None:
        items = self.results.selectedItems()
        return items[0].data(0, ROLE_DATASET) if items else None

    def _update_actions(self, *_):
        dataset = self._selected_dataset()
        connected = self.client is not None
        running = {key[0] for key in self._pending}
        adding = self._adding()
        self.connect_button.setEnabled(
            self.connection_combo.currentIndex() >= 0 and "connect" not in running
        )
        # A connect uses the key and save choice it started with.
        for widget in (self.key_edit, self.save_key):
            widget.setEnabled("connect" not in running)
        self.search_button.setEnabled(not running & {"connect", "search"})
        self.tiles_button.setEnabled(connected and dataset is not None and not adding)
        self.features_button.setEnabled(
            connected and dataset is not None and not dataset.is_raster and not adding
        )
        self.metadata_button.setEnabled(connected and dataset is not None)
        self.type_filter.setEnabled(connected)
        self.sort_combo.setEnabled(connected)
        layer = self.iface.activeLayer()
        # Only layers with an in-session baseline can be diffed against the server.
        self.sync_button.setEnabled(
            bool(
                connected
                and self.editing_enabled
                and layer
                and layer.id() in self.baselines
                and "sync" not in running
            )
        )

    def _adding(self):
        """Whether an add started from the panel's buttons is still running."""
        return any(
            key[0] in ("tiles", "features") and key[1] is self.client
            for key in self._pending
        )

    def _message(self, text, level=Qgis.MessageLevel.Info, *, duration=6):
        """Show the result of an action; the status line shows the panel's state.

        With a `duration` of 0 it stays until dismissed, and is logged too.
        """
        shown = plain_error(text)
        if shown != text or not duration:
            QgsMessageLog.logMessage(text, LOG_TAG, Qgis.MessageLevel.Warning)
        self.iface.messageBar().pushMessage(
            "GeoLens", shown, level=level, duration=duration
        )

    def _report(self, error, *, duration=6):
        """Show why a background task failed, logging the traceback of a bug."""
        if not isinstance(error, (GeoLensError, ValueError, OSError)):
            QgsMessageLog.logMessage(
                "".join(
                    traceback.format_exception(type(error), error, error.__traceback__)
                ),
                LOG_TAG,
                Qgis.MessageLevel.Critical,
            )
        self._message(str(error), Qgis.MessageLevel.Critical, duration=duration)

    def _run(
        self,
        key,
        description,
        work,
        done,
        failed=None,
        quiet=False,
        follows=False,
        stop_download=None,
    ):
        """Run `work()` in a QGIS background task and pass its result to `done`.

        `done(result)`, or `failed(error)` when `work` raises, runs on the GUI
        thread; `failed` defaults to reporting the error. A task started later
        under the same `key` replaces this one. With `follows`, the task is
        also dropped when the dock's client changes. A replaced or dropped
        task's result is ignored, as is every result after `cleanup`. Unless
        `quiet`, the status line shows `description` while the task runs.
        """

        def run(_task):
            # QgsTask hands on_finished nothing at all for a falsy result.
            return (work(),)

        def finished(exception, value=None):
            self._dropped.pop(id(task), None)
            if self._pending.get(key) is not task:
                return
            del self._pending[key]
            self._update_actions()
            self._refresh_status()
            if exception is None:
                done(value[0])
            else:
                (failed or self._report)(exception)

        # CanCancel would lose the result of an in-flight write.
        task = QgsTask.fromFunction(
            description, run, on_finished=finished, flags=QgsTask.Flag.Silent
        )
        task.follows_client = follows
        task.stop_download = stop_download
        task.status_text = "" if quiet else description
        self._drop(key)
        self._pending[key] = task
        QgsApplication.taskManager().addTask(task)
        self._update_actions()
        self._refresh_status()

    def _discard_task(self, task):
        if task.stop_download is not None:
            task.stop_download.set()
        task.cancel()
        self._dropped[id(task)] = task

    def _drop(self, *keys):
        """Forget the tasks under `keys`; whatever they return is ignored."""
        for key in keys:
            task = self._pending.pop(key, None)
            if task is not None:
                self._discard_task(task)
        self._update_actions()
        self._refresh_status()

    def _refresh_status(self):
        running = [task.status_text for task in self._pending.values()]
        running = [text for text in running if text]
        if running:
            self.status.setText(running[-1])
            return
        if not self.client:
            self.status.setText(tr("Not connected."))
            return
        total = len(self.datasets)
        shown = self.results.topLevelItemCount()
        server = origin_label(self.client.base_url)
        if shown == total:
            text = tr("{datasets} on {server}.").format(
                datasets=_datasets_text(total), server=server
            )
        else:
            text = tr("{shown} of {datasets} shown on {server}.").format(
                shown=QLocale().toString(shown),
                datasets=_datasets_text(total),
                server=server,
            )
        editing = (
            tr("Editing is enabled.")
            if self.editing_enabled
            else tr("Editing is disabled by this server.")
        )
        self.status.setText(f"{text} {editing}")

    def _connect_clicked(self, *_):
        self.connect_server()

    def _add(self, action):
        if self._selected_dataset() and not self._adding():
            action()

    def _add_item(self, item, *_):
        # Tiles suit every dataset type, so a double-click or Enter uses them.
        if self.client and item.data(0, ROLE_DATASET):
            self.results.setCurrentItem(item)
            self._add(self.add_tiles)

    def _open_url(self, url):
        QDesktopServices.openUrl(QUrl(url))

    def connect_server(self):
        saved = self._current_connection()
        if saved is None:
            self._disconnect()
            self.connection_box.setCollapsed(False)
            self._message(
                tr("Choose a GeoLens connection, or add one with New."),
                Qgis.MessageLevel.Warning,
            )
            return
        key = self.key_edit.text().strip()
        owner = self._key_owner
        if key and (
            owner is None
            or owner.name != saved.name
            or not same_origin(owner.url, saved.url)
        ):
            # The field is refilled whenever the selection changes, so this
            # only guards against a key left over for another connection.
            self.key_edit.clear()
            self._disconnect()
            self.connection_box.setCollapsed(False)
            self._message(
                tr(
                    "The API key in the panel wasn't entered for {name}, so "
                    "GeoLens won't send it to {target}. Paste it again."
                ).format(name=saved.name, target=origin_label(saved.url)),
                Qgis.MessageLevel.Warning,
            )
            return
        try:
            connection = GeoLensConnection(
                saved.url,
                authcfg=saved.authcfg,
                api_key=key,
                opener=self._opener,
            )
        except (ValueError, GeoLensError) as error:
            self._connect_failed(error)
            return
        save = key if self.save_key.isChecked() else ""
        self._run(
            ("connect",),
            tr("Connecting…"),
            connection.connect,
            lambda datasets: self._connected(connection, saved, save, datasets),
            failed=self._connect_failed,
        )

    def _connect_failed(self, error):
        self._disconnect()
        self.connection_box.setCollapsed(False)
        self._report(error)

    def _connected(self, connection, saved, save_key, datasets):
        self.connection = connection
        self._connected_to = saved
        self.client = connection.client
        self.editing_enabled = connection.capabilities["dataset_editing"]
        if save_key:
            self._save_key(save_key, saved)
        self._show_datasets(datasets)
        if self.search_edit.text().strip():
            # The box still holds a query, so the list has to answer it.
            self.search()
        self.connection_box.setCollapsed(True)
        self._message(
            tr("Connected to {server}.").format(
                server=origin_label(connection.base_url)
            ),
            Qgis.MessageLevel.Success,
        )

    def _disconnect(self):
        """Forget the current connection and the catalog it returned."""
        self._drop(("connect",))
        self.connection = None
        self._connected_to = None
        self.client = None
        self.editing_enabled = False
        self._show_datasets([])

    def _save_key(self, key, saved):
        authcfg = store_api_key(
            key,
            saved.url,
            self._message,
            tr("Saving the API key in the QGIS authentication database."),
        )
        if not authcfg:
            self._message(
                tr(
                    "The API key could not be saved in the QGIS authentication "
                    "database. It is kept in memory for this session only."
                ),
                Qgis.MessageLevel.Warning,
            )
            return
        settings = QSettings()
        if settings.value(LEGACY_KEY_SETTING, "", str).strip() == key:
            forget_legacy_key(settings)
            self._legacy_key = ""
        saved = SavedConnection(saved.name, saved.url, authcfg)
        save_connection(saved)
        self._refresh_browser()
        # The live client already sends this key.
        if self._connected_to is not None and self._connected_to.name == saved.name:
            self._connected_to = saved
        self._session_keys.pop(saved.name, None)
        self.key_edit.clear()
        self.save_key.setChecked(False)

    def search(self):
        if not self.client:
            self._connect_clicked()
            return
        query = self.search_edit.text()
        client = self.client
        self._run(
            ("search",),
            tr("Searching…"),
            lambda: client.search(query, 50),
            lambda datasets: self._show_datasets(datasets, query),
            follows=True,
        )

    def _show_datasets(self, datasets, query=""):
        self._forget_work_for_other_client()
        self._loaded = list(datasets)
        self._query = query.strip()
        self.datasets = {dataset.id: dataset for dataset in datasets}
        dated = any(_instant(dataset.updated) for dataset in datasets)
        newest = self.sort_combo.model().item(self.sort_combo.findData("newest"))
        newest.setEnabled(dated)
        if not dated and self.sort_combo.currentData() == "newest":
            self.sort_combo.setCurrentIndex(0)
        self._populate()

    def _forget_work_for_other_client(self):
        """Drop previews and tasks started under a client since replaced.

        The same server may answer differently to other credentials.
        """
        if self.client is self._work_client:
            return
        self._work_client = self.client
        self._thumbnails.clear()
        self._drop(*[key for key, task in self._pending.items() if task.follows_client])

    def _populate(self, *_):
        """Fill the list from the loaded datasets, filtered and sorted here."""
        keep = self._selected_dataset()
        kind = self.type_filter.currentData()
        rows = [
            dataset
            for dataset in self._loaded
            if kind == "all" or dataset.is_raster == (kind == "raster")
        ]
        order = self.sort_combo.currentData()
        if order == "title":
            rows.sort(key=lambda dataset: dataset.title.casefold())
        elif order == "newest":
            dated = [d for d in rows if _instant(d.updated)]
            undated = [d for d in rows if not _instant(d.updated)]
            dated.sort(key=lambda d: _instant(d.updated), reverse=True)
            rows = dated + undated
        self.results.clear()
        for dataset in rows:
            item = self._row(dataset)
            self.results.addTopLevelItem(item)
            if keep and dataset.id == keep.id:
                self.results.setCurrentItem(item)
        self.results.placeholder = self._placeholder()
        self.results.viewport().update()
        self._refresh_status()
        self._update_actions()

    def _placeholder(self):
        if not self.client:
            return tr("Connect to a GeoLens server to browse its datasets.")
        if self._loaded:
            return tr("No datasets match this filter.")
        if self._query:
            return tr('No datasets found for "{query}". Try different words.').format(
                query=self._query
            )
        return tr("This server has no datasets you can see yet.")

    def _row(self, dataset):
        icon, kind = _kind(dataset)
        size = _size_text(dataset)
        item = QTreeWidgetItem([dataset.title, size])
        item.setIcon(0, QgsApplication.getThemeIcon(icon))
        item.setData(0, ROLE_DATASET, dataset)
        item.setTextAlignment(
            1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        item.setForeground(
            1, self.results.palette().color(QPalette.ColorRole.PlaceholderText)
        )
        label = ", ".join(part for part in (dataset.title, kind, size) if part)
        for column in (0, 1):
            item.setToolTip(column, self._tooltip(dataset, kind))
            item.setData(column, Qt.ItemDataRole.AccessibleTextRole, label)
        return item

    def _tooltip(self, dataset, kind, thumbnail=None):
        parts = [f"<b>{html.escape(dataset.title)}</b> ({html.escape(kind)})"]
        if dataset.description and dataset.description != dataset.title:
            parts.append(html.escape(dataset.description[:300]))
        if thumbnail:
            encoded = base64.b64encode(thumbnail).decode("ascii")
            parts.append(f'<img src="data:image/png;base64,{encoded}">')
        parts.append(
            "<i>"
            + html.escape(tr("Double-click or press Enter to add it as tiles."))
            + "</i>"
        )
        return "<p>" + "</p><p>".join(parts) + "</p>"

    def _thumbnail(self, dataset):
        """The cached preview image, starting one background fetch when absent."""
        if not (self.client and dataset.has_quicklook):
            return None
        key = (self.client.base_url, dataset.id, dataset.quicklook_version)
        if key not in self._thumbnails and ("preview", *key) not in self._pending:
            self._fetch_thumbnail(key, dataset, self.client)
        return self._thumbnails.get(key)

    def _fetch_thumbnail(self, key, dataset, client):
        def done(data):
            if (
                data
                and len(data) <= MAX_THUMBNAIL_BYTES
                and not QImage.fromData(data).isNull()
            ):
                self._thumbnails[key] = data
                self._show_thumbnail(key)

        self._run(
            ("preview", *key),
            tr("Loading a dataset preview"),
            lambda: client.quicklook(dataset.id, dataset.quicklook_version),
            done,
            failed=lambda error: QgsMessageLog.logMessage(
                str(error), LOG_TAG, Qgis.MessageLevel.Info
            ),
            quiet=True,
            follows=True,
        )

    def _hovered_dataset_id(self):
        viewport = self.results.viewport()
        item = self.results.itemAt(viewport.mapFromGlobal(QCursor.pos()))
        dataset = item.data(0, ROLE_DATASET) if item else None
        return dataset.id if dataset else None

    def _show_thumbnail(self, key):
        """Show a finished preview if it still matches the row under the pointer.

        The row may have been refreshed since the fetch began, so the text and
        the version come from the current record, not the one captured then.
        """
        current = self.datasets.get(key[1])
        if (
            not self.client
            or key[0] != self.client.base_url
            or current is None
            or not current.has_quicklook
            or current.quicklook_version != key[2]
            or self._hovered_dataset_id() != current.id
        ):
            return
        QToolTip.showText(
            self._hover_pos,
            self._tooltip(current, _kind(current)[1], self._thumbnails[key]),
            self.results.viewport(),
        )

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self.results.viewport() and kind == QEvent.Type.ToolTip:
            item = self.results.itemAt(event.pos())
            dataset = item.data(0, ROLE_DATASET) if item else None
            if dataset:
                self._hover_pos = event.globalPos()
                text = self._tooltip(
                    dataset, _kind(dataset)[1], self._thumbnail(dataset)
                )
                QToolTip.showText(event.globalPos(), text, self.results.viewport())
            else:
                QToolTip.hideText()
            return True
        if watched is self.results and kind == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                item = self.results.currentItem()
                if item:
                    self._add_item(item)
                return True
        return super().eventFilter(watched, event)

    def add_tiles(self):
        dataset = self._selected_dataset()
        if self.client and dataset:
            self.add_dataset_tiles(self.client, dataset)

    def add_dataset_tiles(self, client, dataset):
        """Add `dataset` as a tile layer served, and kept renewed, by `client`."""

        def done(result):
            source, detail = result
            try:
                if source.get("kind") == "raster":
                    self._add_raster(client, dataset, source, detail)
                else:
                    self._add_vector_tiles(client, dataset, source, detail)
            except GeoLensError as error:
                self._message(str(error), Qgis.MessageLevel.Critical)

        self._run(
            ("tiles", client, dataset.id),
            tr("Adding {title}…").format(title=dataset.title),
            lambda: (client.tile_source(dataset.id), fetch_detail(client, dataset.id)),
            done,
            follows=client is self.client,
        )

    def _uri(self, source):
        # Never put an API key in a layer URI: QGIS persists layer sources in
        # project files. The URL carries a short-lived signed tile token
        # instead, which _schedule_refresh keeps renewed.
        uri = QgsDataSourceUri()
        uri.setParam("type", "xyz")
        uri.setParam("url", source["url"])
        if source.get("minzoom") is not None:
            uri.setParam("zmin", str(source["minzoom"]))
        if source.get("maxzoom") is not None:
            uri.setParam("zmax", str(source["maxzoom"]))
        return bytes(uri.encodedUri()).decode()

    def _tag_layer(self, layer, dataset, client, detail):
        """Record where the layer came from and describe it with `detail`."""
        page = client.metadata_url(dataset.id)
        layer.setCustomProperty("geolens/server", client.base_url)
        layer.setCustomProperty("geolens/dataset_id", dataset.id)
        layer.setCustomProperty("geolens/metadata_url", page)
        layer.setMetadata(build_metadata(dataset, detail, page))

    def _add_raster(self, client, dataset, source, detail):
        layer = QgsRasterLayer(self._uri(source), dataset.title, "wms")
        if not layer.isValid():
            raise GeoLensError(
                tr("QGIS could not create the GeoLens raster tile layer")
            )
        self._tag_layer(layer, dataset, client, detail)
        QgsProject.instance().addMapLayer(layer)
        self._schedule_refresh(layer, dataset, source, "wms", client)
        self._zoom_to(dataset)
        self._message(tr("Added raster tiles: {title}").format(title=dataset.title))

    def _add_vector_tiles(self, client, dataset, source, detail):
        layer = QgsVectorTileLayer(self._uri(source), dataset.title)
        if not layer.isValid():
            raise GeoLensError(
                tr("QGIS could not create the GeoLens vector tile layer")
            )
        self._tag_layer(layer, dataset, client, detail)
        layer.setCustomProperty("geolens/source_layer", source.get("source_layer", ""))
        QgsProject.instance().addMapLayer(layer)
        self._schedule_refresh(layer, dataset, source, "vectortile", client)
        self._zoom_to(dataset)
        self._message(tr("Added vector tiles: {title}").format(title=dataset.title))

    def _schedule_refresh(self, layer, dataset, source, provider, client=None):
        # The dock can reconnect to another server while this layer is open;
        # renewals must keep asking the server that issued the layer.
        client = client or self.client
        seconds = refresh_delay_seconds(source.get("expires_in"))
        layer_id = layer.id()
        timer = QTimer(self)
        timer.setSingleShot(True)

        def renewed(renewal):
            # Removing a layer deletes the object behind `layer`, so look it
            # up again instead of touching the stale wrapper.
            live = QgsProject.instance().mapLayer(layer_id)
            if not live:
                self._drop_refresh_timer(layer_id)
                return
            live.setProperty(RENEWING, True)
            live.setDataSource(self._uri(renewal), live.name(), provider)
            live.setProperty(RENEWING, False)
            self._schedule_refresh(live, dataset, renewal, provider, client)

        def retry(_error):
            if self.refresh_timers.get(layer_id) is timer:
                timer.start(60_000)

        def refresh():
            if not QgsProject.instance().mapLayer(layer_id):
                self._drop_refresh_timer(layer_id)
                return
            self._run(
                ("renew", layer_id),
                tr("Renewing tile access: {title}").format(title=dataset.title),
                lambda: client.tile_source(dataset.id),
                renewed,
                failed=retry,
                quiet=True,
            )

        timer.timeout.connect(refresh)
        timer.start(seconds * 1000)
        self._drop_refresh_timer(layer_id)
        self.refresh_timers[layer_id] = timer

    def _drop_refresh_timer(self, layer_id):
        timer = self.refresh_timers.pop(layer_id, None)
        if timer:
            timer.stop()
            timer.deleteLater()

    def _current_bbox(self):
        """The map extent in EPSG:4326, or None when the map shows no area yet."""
        extent = self.iface.mapCanvas().extent()
        if extent.isEmpty():
            return None
        crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        if crs != QgsCoordinateReferenceSystem("EPSG:4326"):
            extent = QgsCoordinateTransform(
                crs, QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance()
            ).transformBoundingBox(extent)
        if extent.isEmpty() or not extent.isFinite():
            return None
        return (
            extent.xMinimum(),
            extent.yMinimum(),
            extent.xMaximum(),
            extent.yMaximum(),
        )

    def add_features(self):
        dataset = self._selected_dataset()
        if self.client and dataset:
            self.add_dataset_features(self.client, dataset)

    def add_dataset_features(self, client, dataset):
        """Download `dataset` from `client` as an editable layer with a sync baseline."""
        bbox = self._current_bbox() if self.view_only.isChecked() else None
        limit = self.limit.value()
        stop = Event()
        self._run(
            ("features", client, dataset.id),
            tr("Adding {title}…").format(title=dataset.title),
            lambda: _download_features(client, dataset.id, limit, bbox, stop),
            lambda download: self._add_feature_layer(client, dataset, limit, download),
            follows=client is self.client,
            stop_download=stop,
        )

    def _add_feature_layer(self, client, dataset, limit, download):
        collection, unidentified, before, after, detail, snapshots = download
        try:
            handle, path = tempfile.mkstemp(prefix="geolens_", suffix=".geojson")
            os.close(handle)
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(collection, stream)
            self.temp_files.append(path)
            layer = QgsVectorLayer(path, dataset.title, "ogr")
            if not layer.isValid():
                raise GeoLensError(
                    tr("QGIS could not create the GeoLens feature layer")
                )
            self._tag_layer(layer, dataset, client, detail)
            # Synchronization matches features by integer server ID. A dataset
            # that uses string or UUID identifiers would look entirely new and
            # be duplicated onto the server, so it is loaded read-only instead.
            syncable = unidentified == 0
            refusal = ""
            if syncable:
                refusal = self._start_sync_baseline(
                    layer, before, after, snapshots, detail
                )
                syncable = not refusal
            layer.setCustomProperty("geolens/editable", syncable)
            if syncable:
                _unset_id_on_copies(layer)
            else:
                layer.setReadOnly(True)
            key = _file_key(layer)
            self._feature_files[key] = layer.id()
            if syncable:
                self._baseline_layers[key] = layer.id()
            QgsProject.instance().addMapLayer(layer)
            self._zoom_to(dataset)
            QSettings().setValue("geolens/feature_limit", limit)
            if syncable:
                self._message(
                    count_text(
                        layer.featureCount(),
                        tr("Added {count} editable feature: {title}"),
                        tr("Added {count} editable features: {title}"),
                        title=dataset.title,
                    )
                )
            elif refusal:
                self._message(
                    tr("Added {count} features: {title}. {reason}").format(
                        count=QLocale().toString(layer.featureCount()),
                        title=dataset.title,
                        reason=refusal,
                    ),
                    Qgis.MessageLevel.Warning,
                    duration=0,
                )
            else:
                reason = count_text(
                    unidentified,
                    tr(
                        "{count} feature has no integer server ID, so "
                        "synchronization is disabled for this layer."
                    ),
                    tr(
                        "{count} features have no integer server ID, so "
                        "synchronization is disabled for this layer."
                    ),
                )
                self._message(
                    tr("Added {count} features: {title}. {reason}").format(
                        count=QLocale().toString(layer.featureCount()),
                        title=dataset.title,
                        reason=reason,
                    ),
                    Qgis.MessageLevel.Warning,
                    duration=0,
                )
        except (GeoLensError, OSError) as error:
            self._message(str(error), Qgis.MessageLevel.Critical)

    def _zoom_to(self, dataset):
        if dataset.bbox:
            rect = QgsRectangle(*dataset.bbox)
            transform = QgsCoordinateTransform(
                QgsCoordinateReferenceSystem("EPSG:4326"),
                self.iface.mapCanvas().mapSettings().destinationCrs(),
                QgsProject.instance(),
            )
            self.iface.mapCanvas().setExtent(transform.transformBoundingBox(rect))
            self.iface.mapCanvas().refresh()

    def open_metadata(self):
        dataset = self._selected_dataset()
        if self.client and dataset:
            self._open_url(self.client.metadata_url(dataset.id))

    def sync_active_layer(self):
        # A render that opens the layer's file while the commit below writes
        # it can leave QGIS reading the features from before the commit.
        self.iface.mapCanvas().stopRendering()
        if any(key[0] == "sync" for key in self._pending):
            return
        layer = self.iface.activeLayer()
        if not self.client or not isinstance(layer, QgsVectorLayer):
            self._message(
                tr("Select an editable feature layer loaded from GeoLens."),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        self._hold_copies()
        if self._managed_file(layer) in self._conflicted_files:
            return
        dataset_id = layer.customProperty("geolens/dataset_id", "")
        baseline = self.baselines.get(layer.id())
        if not dataset_id or baseline is None:
            self._message(
                tr(
                    "Synchronize is off for this layer. Use Add features to load "
                    "a fresh copy, then redo there any edits that weren't sent."
                ),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        origin = str(layer.customProperty("geolens/server", "") or "")
        if not same_server(origin, self.client.base_url):
            # The dataset id and the baseline belong to the server that
            # issued the layer, so its edits go to no other server.
            self._message(
                (
                    tr(
                        "This layer came from {origin}. Connect to that server "
                        "to synchronize its edits."
                    ).format(origin=origin)
                    if origin
                    else tr(
                        "This layer doesn't record which GeoLens server it came "
                        "from, so its edits can't be synchronized."
                    )
                ),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        if layer.subsetString():
            self._message(
                tr(
                    "This layer has a filter in QGIS, so the features it hides "
                    "would look deleted. Clear the filter, then synchronize."
                ),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        editing = layer.isEditable()
        if editing and _edits_change_ids(layer):
            # Keep these edits in the buffer so the user can still undo them.
            self._message(_sync_id_warning(), Qgis.MessageLevel.Warning, duration=0)
            return
        # With buffered groups a layer commit would save other layers, too.
        if editing and _buffered_edits():
            self._message(
                tr("Stop editing the group and save any edits, then synchronize."),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        if editing and not layer.commitChanges():
            self._message(
                tr("Commit the QGIS layer edits before synchronizing."),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        if self.baselines.get(layer.id()) is not baseline:
            return
        saves = self._saves[layer.id()]
        current = {}
        creates = []
        for fid, gid, feature in _exported_features(layer):
            if gid is None:
                creates.append((fid, feature))
            elif _valid_sync_id(gid, current, baseline):
                current[gid] = feature
            else:
                self._message(_sync_id_warning(), Qgis.MessageLevel.Warning, duration=0)
                return
        # GeoJSON can omit an all-null column after deleting every original
        # row. Otherwise a missing column could disguise a mass deletion.
        if (
            creates
            and baseline
            and "_geolens_gid" not in layer.fields().names()
            and layer.id() not in self._emptied_layers
        ):
            self._message(_sync_id_warning(), Qgis.MessageLevel.Warning, duration=0)
            return
        updates = []
        for gid, feature in current.items():
            changes = _changes(baseline.get(gid), feature)
            if changes:
                updates.append((gid, changes))
        deletes = sorted(set(baseline) - set(current))
        saved = _saved_features(layer)
        if saved is None:
            self._message(
                tr(
                    "GeoLens couldn't read this layer's file to check the edits, "
                    "so nothing was sent."
                ),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        if _differs(saved, current, creates):
            _reload(layer)
            self._message(
                tr(
                    "QGIS was still reading an older copy of this layer, so "
                    "nothing was sent. Synchronize again."
                ),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        types = self._field_types[layer.id()]
        types.check(_file_key(layer))
        sent = [changes.get("properties", {}) for _, changes in updates]
        sent += [row["properties"] for _, row in creates]
        inexact = types.inexact(sent)
        altered = [name for name in inexact if name in types.altered]
        misread = [name for name in inexact if name not in types.altered]
        if altered:
            self._message(
                tr(
                    "QGIS may have changed a number you entered in these fields, "
                    "so nothing was sent: {fields}. Your edits are still in this "
                    "layer. Use Add features to load a fresh copy, then redo them "
                    "there."
                ).format(fields=", ".join(altered)),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
        if misread:
            self._message(
                tr(
                    "QGIS can't read the saved values of these fields exactly, so "
                    "nothing was sent: {fields}. Your edits are still in this "
                    "layer. Use Add features to load a fresh copy and redo your "
                    "other edits there. Change these fields in GeoLens."
                ).format(fields=", ".join(misread)),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
        if inexact:
            return
        unstorable = types.unstorable(sent)
        if unstorable:
            self._message(
                tr(
                    "These GeoLens fields can't hold a value you entered, so "
                    "nothing was sent: {fields}. Number fields take only numbers, "
                    "and some only whole numbers of a limited size. Yes/no fields "
                    "take only true or false. Correct the value, then synchronize "
                    "again."
                ).format(fields=", ".join(unstorable)),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        total = len(creates) + len(updates) + len(deletes)
        known = set().union(*(feature["properties"] for feature in baseline.values()))
        # Compare the full file first. A new field can be empty on just
        # some rows, while null on a server field overrides its default.
        for _, feature in creates:
            feature["properties"] = {
                key: value
                for key, value in feature["properties"].items()
                if value is not None or key in known
            }
        # The feature API can't drop a column, and sending nulls would wipe
        # the column on every feature, so a removed field is only reported.
        removed = known - set(layer.fields().names())
        unsynced = (
            tr(
                "Removed fields aren't synchronized, and GeoLens keeps their "
                "values: {fields}."
            ).format(fields=", ".join(sorted(removed)))
            if removed
            else ""
        )
        if not total:
            if unsynced:
                self._message(unsynced, Qgis.MessageLevel.Warning, duration=0)
            else:
                self._unsent_files.discard(self._managed_file(layer))
                self._message(tr("No local changes to synchronize."))
            return
        if (
            deletes
            and QMessageBox.question(
                self,
                tr("Delete GeoLens features"),
                _sync_upgrade_warning()
                + "\n\n"
                + count_text(
                    len(deletes),
                    tr("Synchronizing will delete {count} server feature. Continue?"),
                    tr("Synchronizing will delete {count} server features. Continue?"),
                ),
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        # The confirmation dialog can process a new layer or a source change.
        if self.baselines.get(layer.id()) is not baseline:
            return
        table_id = str(layer.customProperty("geolens/table_id", "") or "")
        layer_id = layer.id()
        client = self.client
        snapshots = {
            gid: (feature.get("feature_version"), feature.get("feature_fingerprint"))
            for gid, feature in baseline.items()
        }
        outcome = _SyncOutcome(self._managed_file(layer), saves)
        self._syncing[layer_id] = outcome

        def finish(_=None, error=None):
            self._syncing.pop(layer_id, None)
            self._synced(layer_id, layer, editing, total, unsynced, outcome, error)

        # Edits made while the writes are in flight would join the edit
        # session that stores the new server IDs.
        layer.setReadOnly(True)
        self._run(
            ("sync", layer_id),
            tr("Synchronizing {title}…").format(title=layer.name()),
            lambda: _send_edits(
                outcome,
                client,
                dataset_id,
                table_id,
                updates,
                deletes,
                creates,
                snapshots,
                types.for_server,
            ),
            finish,
            failed=lambda error: finish(error=error),
        )

    def _synced(self, layer_id, layer, editing, total, unsynced, outcome, error=None):
        """Apply what `_send_edits` got done to the layer and its baseline.

        `error` is what stopped the writes early, if anything.
        """
        # A project opened during the request can reuse the layer ID.
        # Only the original instance was locked while the request ran.
        conflict = outcome.stop.is_set()
        if QgsProject.instance().mapLayer(layer_id) is not layer:
            layer = None
        elif self._managed_file(layer) in self._conflicted_files:
            self._held.add(layer_id)
            conflict = True
        else:
            layer.setReadOnly(False)
            if layer_id not in self.baselines:
                layer = None
        if len(outcome.version_errors) > 1:
            QgsMessageLog.logMessage(
                "\n".join(outcome.version_errors), LOG_TAG, Qgis.MessageLevel.Warning
            )
        if conflict:
            if error is not None:
                self._report(error, duration=0)
            self._report_stopped_sync(outcome, conflict=True)
            return
        if outcome.replaced:
            self._stop_replaced_sync(layer_id, layer if editing else None, outcome)
            return
        baseline = self.baselines.get(layer_id, {})
        # Only the PATCH was accepted. The local export may include empty
        # fields never sent, or omit fields still present on the server.
        for gid, changes in outcome.written:
            feature = baseline.setdefault(gid, {"type": "Feature", "properties": {}})
            feature["properties"].update(changes.get("properties", {}))
            if "geometry" in changes:
                feature["geometry"] = changes["geometry"]
        for gid in outcome.deleted:
            baseline.pop(gid, None)
        created = []
        for fid, gid, feature in outcome.created:
            baseline[gid] = dict(feature)
            created.append((fid, gid))
        for gid, version in outcome.versions.items():
            baseline[gid]["feature_version"] = version
            if version:
                baseline[gid].pop("feature_fingerprint", None)
        errors = outcome.errors
        unaddressable = outcome.unconfirmed is not None
        if created:
            self._emptied_layers.discard(layer_id)
            stored = False
            try:
                if layer is not None:
                    # A render can start while the POSTs are in flight.
                    self.iface.mapCanvas().stopRendering()
                    self._storing_ids = layer
                    try:
                        stored = _store_created_ids(layer, created)
                    finally:
                        self._storing_ids = None
                    if stored and not _created_ids_visible(layer, outcome.created):
                        unaddressable = True
            except Exception as exc:  # broad: a provider failure must not allow a retry
                unaddressable = True
                QgsMessageLog.logMessage(str(exc), LOG_TAG, Qgis.MessageLevel.Warning)
            if not stored:
                unaddressable = True
                errors.insert(
                    0,
                    count_text(
                        len(created),
                        tr(
                            "{count} feature was created, but its server ID "
                            "could not be stored locally. Reload the layer "
                            "before synchronizing again."
                        ),
                        tr(
                            "{count} features were created, but their server "
                            "IDs could not be stored locally. Reload the layer "
                            "before synchronizing again."
                        ),
                    ),
                )
        if unaddressable:
            # Another sync could create the same feature twice.
            self.baselines.pop(layer_id, None)
            self._update_actions()
        if error is not None:
            self._report(error, duration=0)
        sent = len(outcome.written) + len(outcome.deleted) + len(created)
        if outcome.versions_lost and not sent:
            self._message(
                tr(
                    "Nothing was sent, because GeoLens no longer returns feature "
                    "versions for this dataset. The server may have gone back to "
                    "a version before 1.38, or you may have lost edit access. "
                    "Your edits are still local. Export this layer before you "
                    "close QGIS."
                ),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
            return
        if outcome.versions_lost and sent < total:
            self._report_stopped_sync(outcome, conflict=False)
            return
        # The user can unlock the layer and save it again during the requests.
        if (
            sent == total
            and layer is not None
            and not (unaddressable or unsynced)
            and self._saves[layer_id] == outcome.saves
        ):
            self._unsent_files.discard(self._managed_file(layer))
        warnings = outcome.version_errors[:1]
        for gid, version in outcome.versions.items():
            if not version:
                warnings.append(_missing_version(gid))
                break
        if unaddressable:
            self._report_stopped_sync(outcome, conflict=False)
        elif error is not None:
            if warnings:
                self._message(" ".join(warnings), Qgis.MessageLevel.Warning, duration=0)
        elif errors or outcome.version_errors:
            failed = len(errors) + len(outcome.version_errors)
            self._message(
                tr("Synchronized {done}/{total}; {failed} failed. {error}").format(
                    done=total - failed,
                    total=total,
                    failed=failed,
                    error=" ".join(warnings + errors[:1]),
                ),
                Qgis.MessageLevel.Warning,
                duration=0,
            )
        elif unsynced or warnings:
            self._message(
                count_text(
                    total,
                    tr("{unsynced} Synchronized {count} change to GeoLens."),
                    tr("{unsynced} Synchronized {count} changes to GeoLens."),
                    unsynced=" ".join([unsynced, *warnings]).strip(),
                ),
                Qgis.MessageLevel.Warning,
                duration=0 if unsynced else 6,
            )
        else:
            self._message(
                count_text(
                    total,
                    tr("Synchronized {count} change to GeoLens."),
                    tr("Synchronized {count} changes to GeoLens."),
                )
            )

    def _report_stopped_sync(self, outcome, *, conflict):
        """Identify confirmed writes and the feature that needs checking."""
        changes = []
        if outcome.unconfirmed is not None:
            changes.append(
                tr("GeoLens may have saved the feature with QGIS ID {fid}.").format(
                    fid=outcome.unconfirmed
                )
            )
        if outcome.written:
            ids = ", ".join(str(gid) for gid, _ in outcome.written)
            changes.append(tr("Updated (server ID) {ids}.").format(ids=ids))
        if outcome.deleted:
            ids = ", ".join(map(str, outcome.deleted))
            changes.append(tr("Deleted (server ID) {ids}.").format(ids=ids))
        if outcome.created:
            ids = ", ".join(f"{fid} → {gid}" for fid, gid, _ in outcome.created)
            changes.append(tr("Created (QGIS ID → server ID) {ids}.").format(ids=ids))
        if outcome.created_in_replacement:
            changes.append(
                tr(
                    "Only the last new feature went into the replacement dataset. "
                    "Earlier server IDs may now refer to different features."
                )
            )
        elif outcome.replaced:
            changes.append(
                tr(
                    "The dataset was replaced. Any confirmed changes were made "
                    "before replacement. Server IDs may now refer to different "
                    "features."
                )
            )
        if outcome.versions_lost:
            changes.append(
                tr(
                    "GeoLens stopped returning feature versions, so the other "
                    "edits weren't sent."
                )
            )
        changes.extend(outcome.version_errors[:1])
        if outcome.errors:
            # The HTTP error pattern would swallow the recovery instructions.
            changes.append(plain_error(outcome.errors[0]))
        if changes:
            message = (
                tr(
                    "Synchronization stopped. {changes} Do not save either "
                    "layer. Export your edits separately and use Add features to "
                    "check the server before reapplying any edits."
                )
                if conflict
                else tr(
                    "Synchronization stopped. {changes} Use Add features to "
                    "check the server before reapplying any edits."
                )
            )
            self._message(
                message.format(changes=" ".join(changes)),
                Qgis.MessageLevel.Critical,
                duration=0,
            )

    def _start_sync_baseline(self, layer, table_before, table_after, snapshots, detail):
        """Return the reason sync is refused, or "" after recording the baseline.

        QGIS rewrites values on load, so compare edits with its normalized
        export. Keep the matching server versions out of the layer file.
        """
        baseline = {}
        for _, gid, feature in _exported_features(layer):
            if not _valid_sync_id(gid, baseline):
                self.baselines.pop(layer.id(), None)
                return _sync_id_warning()
            baseline[gid] = dict(feature)
        if table_before is None or table_after is None:
            refusal = tr(
                "GeoLens couldn't confirm which version of the dataset was "
                "loaded, so synchronization is disabled for this layer. Add it "
                "again to edit it."
            )
        elif table_before != table_after:
            refusal = tr(
                "The dataset was replaced on the server while it was loading, "
                "so synchronization is disabled for this layer. Add it again "
                "to edit it."
            )
        elif (
            not table_after or snapshots is None or snapshots.keys() != baseline.keys()
        ):
            refusal = tr(
                "GeoLens couldn't verify the feature versions, so the layer is "
                "read-only. To edit it, you need edit access to the dataset, and "
                "all API instances must run GeoLens 1.38 or later. Then use Add "
                "features again."
            )
        else:
            for gid, feature in baseline.items():
                version, fingerprint = snapshots[gid]
                feature["feature_version"] = version
                if fingerprint is not None:
                    feature["feature_fingerprint"] = fingerprint
            self.baselines[layer.id()] = baseline
            self._field_types[layer.id()] = _field_types(layer, baseline, detail)
            layer.setCustomProperty("geolens/table_id", table_after)
            return ""
        self.baselines.pop(layer.id(), None)
        return refusal

    def _follow_layers(self, layers):
        for layer in layers:
            if isinstance(layer, QgsVectorLayer):
                # A project saved before a split still names the old file.
                if self._moved_files and not layer.isEditable():
                    key = self._managed_file(layer)
                    while (layer.id(), key) in self._moved_files:
                        target = self._moved_files[layer.id(), key]
                        self._move_layer(layer, target)
                        key = _path_key(target)
                    if (layer.id(), key) in self._temporary_copies:
                        self._mark_temporary_copy(layer)
                layer.dataSourceChanged.connect(self._source_changed)
                layer.readOnlyChanged.connect(self._check_lock)
                layer.beforeCommitChanges.connect(self._before_commit)
                if hasattr(layer, "beforeCommitChecks"):
                    layer.beforeCommitChecks.connect(self._before_group_commit)
                else:
                    # Older grouped saves have no pre-commit signal. Catch
                    # unsafe edits while the buffer still holds the old IDs.
                    layer.layerModified.connect(self._check_group_edit)
                    layer.attributeValueChanged.connect(self._check_group_value)
                    layer.featureAdded.connect(self._check_group_feature)
                layer.committedFeaturesRemoved.connect(self._record_empty_file)
                layer.afterCommitChanges.connect(self._refresh_copies)
        self._hold_copies()

    def _source_changed(self):
        layer = self.sender()
        if layer is self._moving:
            return
        key = self._managed_file(layer)
        if layer.id() in self.baselines and self._feature_files.get(key) != layer.id():
            self.baselines.pop(layer.id())
            self._update_actions()
        if layer.id() in self._held and key is None:
            self._held.remove(layer.id())
            layer.setReadOnly(False)
        self._release_copies()

    def _check_lock(self):
        if not self.sender().readOnly():
            self._hold_copies()

    def _managed_file(self, layer):
        key = _file_key(layer)
        if not key:
            return None
        if key in self._feature_files:
            return key
        for path in self._feature_files:
            with contextlib.suppress(OSError):
                if os.path.samefile(key, path):
                    return path
        return None

    def _layers_by_file(self) -> dict[str, list]:
        """The project's layers on each file that Add features made, the one
        that may change the file first."""
        found = {}
        if self._feature_files:
            for layer in QgsProject.instance().mapLayers().values():
                key = self._managed_file(layer)
                if key:
                    found.setdefault(key, []).append(layer)
        for key, layers in found.items():
            layers.sort(key=lambda one: one.id() != self._feature_files[key])
        return found

    def _release_copies(self):
        """Let a duplicate be edited once the layer that could be is gone."""
        for key, layers in self._layers_by_file().items():
            self._feature_files[key] = layers[0].id()
        self._hold_copies()

    def _hold_copies(self):
        """Keep all layers but one read-only on each file that Add features made.

        Saving writes the whole file from the features and fields the layer
        opened, so two layers that both save undo each other's edits, and the
        next sync sends what is left.
        """
        for key, (editable, *copies) in self._layers_by_file().items():
            if key in self._conflicted_files:
                for layer in [editable, *copies]:
                    if (
                        not layer.readOnly()
                        and not layer.isEditable()
                        and layer.setReadOnly(True)
                    ):
                        self._held.add(layer.id())
                continue
            # While a project opens, a duplicate can come before that layer.
            chosen = editable.id() == self._feature_files[key]
            if chosen and editable.id() in self._held:
                self._held.discard(editable.id())
                editable.setReadOnly(False)
            for layer in copies:
                if layer.readOnly():
                    # A clone can inherit the sync lock, but a user can also
                    # set it before layersAdded. Only release locks we set.
                    continue
                if layer.isEditable():
                    self._isolate_edits(key, editable, layer, copies)
                    # Another editing duplicate may still be on the old file.
                    return self._hold_copies()
                if not layer.setReadOnly(True) or layer.id() in self._held:
                    continue
                self._held.add(layer.id())
                self._message(
                    tr(
                        "{copy} uses the same file as {layer}, so it is "
                        "read-only. Make your edits in {layer}."
                    ).format(copy=layer.name(), layer=editable.name())
                )

    def _isolate_edits(self, path, owner, layer, copies):
        """Leave a late writer on the provider its edits refer to."""
        # A clone may predate a field deletion or row renumbering. Its buffer
        # addresses the old provider by column index and feature ID. Move the
        # current owner instead, after checking its unedited rows and fields.
        moving = [owner, *(peer for peer in copies if not peer.isEditable())]
        try:
            target = self._copy_file(path)
            if not all(_same_provider(peer, target) for peer in moving):
                raise ValueError
        except (OSError, MemoryError, ValueError, RuntimeError):
            # QGIS can finish a save despite the warning. Even a later reload
            # of a stale provider can overwrite that save.
            self._conflicted_files.add(path)
            for layer_id, sync in self._syncing.items():
                if sync.path == path:
                    sync.stop.set()
                    self.baselines.pop(layer_id, None)
            for peer in [owner, *copies]:
                self.baselines.pop(peer.id(), None)
                if peer.isEditable():
                    peer.editingStopped.connect(self._hold_copies)
            self._update_actions()
            self._message(
                tr(
                    "GeoLens could not separate {layer} from its original. Do not "
                    "save either layer. Synchronization is disabled. Export your "
                    "edits to separate files and verify the field values and "
                    "feature IDs in each export before closing QGIS."
                ).format(layer=layer.name()),
                Qgis.MessageLevel.Critical,
                duration=0,
            )
            return
        target_key = _path_key(target)
        for sync in self._syncing.values():
            if sync.path == path:
                sync.path = target_key
        self._feature_files[target_key] = owner.id()
        self._feature_files[path] = layer.id()
        if path in self._unsent_files:
            self._unsent_files.add(target_key)
        if self._baseline_layers.get(path) in {peer.id() for peer in moving}:
            self._baseline_layers[target_key] = self._baseline_layers.pop(path)
        self._held.discard(layer.id())
        self.baselines.pop(layer.id(), None)
        self._temporary_copies.add((layer.id(), path))
        self._mark_temporary_copy(layer)
        for peer in moving:
            self._moved_files[peer.id(), path] = target
            if (peer.id(), path) in self._temporary_copies:
                self._temporary_copies.add((peer.id(), target_key))
            self._move_layer(peer, target)
        self._message(
            tr(
                "Two layers were editing the same file. Fields in {layer} may "
                "show the wrong values until you save. Save your edits before "
                "making more changes. Export this copy before closing QGIS or "
                "unloading GeoLens. You cannot synchronize or publish it."
            ).format(layer=layer.name()),
            Qgis.MessageLevel.Warning,
            duration=0,
        )

    @staticmethod
    def _mark_temporary_copy(layer):
        layer.removeCustomProperty("geolens/dataset_id")
        if layer.customProperty("geolens/temporary_copy") is not True:
            layer.setCustomProperty("geolens/temporary_copy", True)
            name = tr("{layer} (temporary copy, export before closing)").format(
                layer=layer.name()
            )
            layer.setName(name)

    def _move_layer(self, layer, target):
        self._moving = layer
        try:
            layer.setDataSource(_at_path(layer, target), layer.name(), "ogr")
        finally:
            self._moving = None

    def _copy_file(self, path):
        from osgeo import gdal

        # A previous split can already have moved the owner into GDAL memory.
        data = _file_bytes(path) if path.startswith("/vsimem/") else None
        try:
            folder = tempfile.mkdtemp(prefix="geolens_")
            self._copy_dirs.append(folder)
            target = os.path.join(folder, os.path.basename(path))
            if data is None:
                shutil.copyfile(path, target)
            else:
                with open(target, "wb") as dest:
                    dest.write(data)
        except OSError:
            # An unnamed GeoJSON layer takes its name from the filename.
            target = f"/vsimem/geolens_{uuid.uuid4().hex}/{os.path.basename(path)}"
            if data is None:
                with open(path, "rb") as source:
                    data = source.read()
            gdal.FileFromMemBuffer(target, data)
            self._edit_copies.append(target)
        return target

    def _before_group_commit(self):
        if _buffered_edits() and self.sender().isEditable():
            self._before_commit()

    def _check_group_edit(self):
        layer = self.sender()
        if _buffered_edits() and layer.isEditable():
            self._check_commit_ids(layer, before_save=False)

    def _check_group_value(self, _fid, index, value):
        self._check_group_rows(self.sender(), [{index: value}])

    def _check_group_feature(self, fid):
        layer = self.sender()
        edits = layer.editBuffer()
        # The signal is also sent for a feature that was just saved.
        if edits is not None and edits.isFeatureAdded(fid):
            row = edits.addedFeatures()[fid]
            self._check_group_rows(layer, [dict(enumerate(row.attributes()))])

    def _check_group_rows(self, layer, rows):
        original = self._baseline_layers.get(self._managed_file(layer))
        if _buffered_edits() and layer.isEditable() and original in self.baselines:
            self._field_types[original].check_entered(layer, rows)

    def _before_commit(self):
        self._hold_copies()
        self._check_commit_ids(self.sender(), before_save=True)

    def _check_commit_ids(self, layer, *, before_save):
        key = self._managed_file(layer)
        if key and layer.isModified() and layer is not self._storing_ids:
            self._unsent_files.add(key)
            self._saves[layer.id()] += 1
        original = self._baseline_layers.get(key)
        self._filtered_deletions.pop(layer.id(), None)
        if original in self.baselines:
            self._field_types[original].check(key, if_changed=not before_save)
            if before_save:
                self._field_types[original].check_entered(layer)
        if original not in self.baselines or layer is self._storing_ids:
            return
        if _edits_change_ids(layer):
            # A save can write swapped IDs and then fail at a later stage,
            # in which case QGIS never emits afterCommitChanges.
            self.baselines.pop(original)
            self._update_actions()
            self._message(_sync_id_warning(), Qgis.MessageLevel.Warning, duration=0)
        elif before_save and layer.subsetString():
            deleted = set(layer.editBuffer().deletedFeatureIds())
            if deleted and _deletes_entire_file(layer, deleted):
                self._filtered_deletions[layer.id()] = deleted

    def _record_empty_file(self, _layer_id, deleted):
        # QGIS commits deletions before additions, even in a single save.
        layer = self.sender()
        original = self._baseline_layers.get(self._managed_file(layer))
        expected = self._filtered_deletions.pop(layer.id(), None)
        if original not in self.baselines:
            return
        if layer.subsetString():
            if expected != set(deleted):
                return
        elif layer.dataProvider().featureCount() != 0:
            return
        self._emptied_layers.add(original)

    def _refresh_copies(self):
        """Show a saved layer's edits in the other layers on its file."""
        saved = self.sender()
        for key, layers in self._layers_by_file().items():
            if saved in layers and key not in self._conflicted_files:
                for layer in layers:
                    if layer is not saved and layer.readOnly():
                        _read_file_again(layer)
                        layer.updateFields()

    def _stop_replaced_sync(self, layer_id, layer, outcome):
        # Feature ids may now name other features, so nothing may be written
        # from this layer again.
        self.baselines.pop(layer_id, None)
        self._update_actions()
        if layer is not None:
            layer.startEditing()
        if outcome.unconfirmed is not None:
            self._report_stopped_sync(outcome, conflict=False)
            return
        if outcome.created_in_replacement:
            text = tr(
                "This dataset was replaced on the GeoLens server after the "
                "layer was loaded. One new feature was added to the replacement "
                "before that showed, and nothing more was sent. Load the dataset "
                "again with Add features, check that feature, and redo your "
                "other edits there. This layer keeps them for reference."
            )
        elif outcome.written or outcome.deleted or outcome.created:
            text = tr(
                "This dataset was replaced on the GeoLens server after some edits "
                "were accepted. Server IDs may now refer to different features. "
                "Load the dataset again with Add features and check the changes "
                "before reapplying any edits."
            )
        else:
            text = tr(
                "This dataset was replaced on the GeoLens server after the layer "
                "was loaded, so your edits weren't sent. Load the dataset again "
                "with Add features and redo your edits there. This layer keeps "
                "them for reference."
            )
        self._message(text, Qgis.MessageLevel.Critical, duration=0)

    def cleanup(self):
        """Stop following the active layer, tile refresh timers and background
        tasks, and delete downloaded feature files.

        A file with edits that may not have reached GeoLens stays, so that a
        saved project still shows them.

        Called by the plugin on unload; hiding the dock deliberately keeps
        everything alive so a reopened dock resumes where it left off.
        """
        for sync in self._syncing.values():
            sync.stop.set()
        self.iface.currentLayerChanged.disconnect(self._update_actions)
        QgsProject.instance().layersAdded.disconnect(self._follow_layers)
        QgsProject.instance().layersRemoved.disconnect(self._release_copies)
        for timer in self.refresh_timers.values():
            timer.stop()
        self.refresh_timers.clear()
        # A layer in edit mode saves to its file later, maybe with new edits.
        kept = (
            self._unsent_files
            | self._conflicted_files
            | {
                key
                for key, layers in self._layers_by_file().items()
                if any(layer.isEditable() for layer in layers)
            }
        )
        for path in self.temp_files:
            if _path_key(path) not in kept:
                with contextlib.suppress(OSError):
                    os.unlink(path)
        self.temp_files.clear()
        self._feature_files.clear()
        self._baseline_layers.clear()
        self._emptied_layers.clear()
        self._field_types.clear()
        self._filtered_deletions.clear()
        self._conflicted_files.clear()
        for folder in self._copy_dirs:
            if not any(os.path.dirname(key) == _path_key(folder) for key in kept):
                shutil.rmtree(folder, ignore_errors=True)
        self._copy_dirs.clear()
        self._unsent_files.clear()
        self._moved_files.clear()
        self._temporary_copies.clear()
        if self._edit_copies:
            from osgeo import gdal

            for target in self._edit_copies:
                if target not in kept and gdal.VSIStatL(target) is not None:
                    gdal.Unlink(target)
                    gdal.Rmdir(os.path.dirname(target))
            self._edit_copies.clear()
        for layer_id in self._held:
            layer = QgsProject.instance().mapLayer(layer_id)
            if layer is not None:
                layer.setReadOnly(False)
        self._held.clear()
        # A task that finishes later finds nothing pending and does nothing,
        # so a layer locked for a sync is unlocked here.
        pending, self._pending = self._pending, {}
        for key, task in pending.items():
            self._discard_task(task)
            layer = QgsProject.instance().mapLayer(key[1]) if key[0] == "sync" else None
            if layer is not None:
                layer.setReadOnly(False)

    def closeEvent(self, event):
        # Hiding retains in-memory API keys, baselines, and tile refresh timers.
        event.ignore()
        self.hide()


_DECIMAL_COLUMNS = ("double precision", "real", "numeric")
_INTEGER_LIMITS = {"smallint": 2**15, "integer": 2**31, "bigint": 2**63}


@dataclass
class _FieldTypes:
    """The types of a layer's fields when it was loaded, to find values that
    QGIS no longer reads as they were entered.

    A GeoJSON file names no types. QGIS works them out from all the values each
    time it opens the file, so one edit can change how it reads a whole field.
    """

    # QGIS's name for the type of each field.
    read: dict[str, str]
    # The server's column types.
    declared: dict[str, str]
    misread: set[str] = field(default_factory=set)
    # The fields given a value that QGIS may have saved as another, or as null.
    altered: set[str] = field(default_factory=set)
    # The file's size and time of change when `check` last read it.
    checked: tuple[int, int] | None = None

    def check(self, path, *, if_changed=False):
        """Note the fields that QGIS will now read differently from `path`.

        Run it before each save, too. A save writes the values as QGIS read
        them, and the file then no longer shows that they were changed.
        `if_changed` skips a file that looks the same as at the last check.
        """
        try:
            stat = os.stat(path)
            found = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            found = None
        if if_changed and found is not None and found == self.checked:
            return
        self.checked = found
        self.misread |= _misread_fields(path, self.read)

    def check_entered(self, layer, rows=None):
        """Note the fields with an unsaved value that QGIS would save changed.

        A number field gets a different number, even when QGIS reports a failed
        save. In a field that is too narrow, its form has already rounded or
        cleared what was typed, so no edit there can be trusted, not even a
        null. A text field that QGIS reads as JSON gets its text in quotes.

        `rows` maps field indexes to values. By default it is all the edits.
        """
        if rows is None:
            edits = layer.editBuffer()
            rows = [
                dict(enumerate(row.attributes()))
                for row in edits.addedFeatures().values()
            ]
            rows += edits.changedAttributeValues().values()
        # The layer can list a field as it was before the file was read again.
        listed = [*layer.fields(), *layer.dataProvider().fields()]
        narrow = {one.name() for one in listed if self._is_narrow(one)}
        quoted = {
            one.name()
            for one in listed
            if one.typeName() == "JSON"
            and self.declared.get(one.name(), "json") not in ("json", "jsonb")
        }
        for index, one in enumerate(layer.fields()):
            name = one.name()
            entered = [row[index] for row in rows if index in row]
            if (entered and name in narrow) or not all(
                _holds(one.typeName(), value) for value in entered
            ):
                self.altered.add(name)
            if name in quoted and any(map(_is_set, entered)):
                self.misread.add(name)

    def _is_narrow(self, one):
        name, kind = one.name(), one.typeName()
        if name == "_geolens_gid" or name not in self.read.keys() | self.declared:
            return False
        return kind.startswith("Integer") and (
            not kind.startswith("Integer64")
            or self.declared.get(name) in _DECIMAL_COLUMNS
        )

    def for_server(self, feature):
        """`feature` with its values as the server's columns take them."""
        if "properties" not in feature:
            return feature
        return {
            **feature,
            "properties": {
                name: _server_value(self.declared.get(name), value)
                for name, value in feature["properties"].items()
            },
        }

    def unstorable(self, sent):
        """The columns that `sent` gives a value they can't hold."""
        names = set()
        for properties in sent:
            for name, value in properties.items():
                try:
                    _server_value(self.declared.get(name), value)
                except ValueError:
                    names.add(name)
        return sorted(names)

    def inexact(self, sent):
        """The fields that the property dicts in `sent` give a wrong value."""
        return sorted(
            {
                name
                for properties in sent
                for name, value in properties.items()
                if name in self.altered
                or value is not None
                and (
                    name in self.misread
                    or (
                        self.declared.get(name) not in ("double precision", "real")
                        and _may_be_rounded(value)
                    )
                )
            }
        )


@dataclass
class _SyncOutcome:
    """What `_send_edits` got done, for the dock to apply on the GUI thread."""

    path: str | None
    # The layer's `_saves` when its edits were read.
    saves: int
    stop: Event = field(default_factory=Event)
    written: list[tuple[int, dict]] = field(default_factory=list)
    deleted: list[int] = field(default_factory=list)
    # (QGIS feature id, server gid, feature)
    created: list[tuple[int, int, dict]] = field(default_factory=list)
    versions: dict[int, str | None] = field(default_factory=dict)
    version_errors: list[str] = field(default_factory=list)
    unconfirmed: int | None = None
    errors: list[str] = field(default_factory=list)
    replaced: bool = False
    created_in_replacement: bool = False
    versions_lost: bool = False


def _buffered_edits():
    project = QgsProject.instance()
    return project.transactionMode() == Qgis.TransactionMode.BufferedGroups


def _store_created_ids(layer, created):
    """Save all new IDs together, as each commit rewrites the layer file."""
    # A user may have started editing another layer while the POST ran.
    if _buffered_edits() and QgsProject.instance().editBufferGroup().isEditing():
        return False
    if not layer.startEditing():
        return False
    # An initially empty GeoJSON collection has no fields, even for IDs.
    index = layer.fields().indexOf("_geolens_gid")
    if (
        index >= 0
        and not layer.fields().at(index).isNumeric()
        and all(_feature_gid(row, index) is None for row in layer.getFeatures())
    ):
        # QGIS reads a column with only nulls as text, and would store text.
        # A column that mixes numbers and quoted numbers isn't numeric either,
        # but it holds the IDs of the other rows.
        if not layer.deleteAttribute(index):
            return False
        index = -1
    if index < 0:
        if not layer.addAttribute(QgsField("_geolens_gid", QMetaType.Type.LongLong)):
            return False
        index = layer.fields().indexOf("_geolens_gid")
    for fid, gid in created:
        if _feature_gid(layer.getFeature(fid), index) is not None:
            return False
        if not layer.changeAttributeValue(fid, index, gid):
            return False
    if _buffered_edits():
        group = QgsProject.instance().editBufferGroup()
        if any(peer is not layer for peer in group.modifiedLayers()):
            return False
    return layer.commitChanges()


def _created_ids_visible(layer, created):
    """Check that each new ID is in the file once, on a row with what was sent.

    QGIS can renumber rows when it reads a saved file again, so its own ID
    for the row that was sent can name another row, or none.
    """
    sent = {gid: feature for _fid, gid, feature in created}
    found = []
    for _fid, gid, feature in _exported_features(layer):
        if gid in sent:
            if _changes(sent[gid], feature):
                return False
            found.append(gid)
    return sorted(found) == sorted(gid for _fid, gid, _feature in created)


def _missing_version(gid):
    return tr(
        "GeoLens couldn't verify the new version of feature {gid}. "
        "Use Add features before editing or deleting it again."
    ).format(gid=gid)


def _send_edits(
    outcome,
    client,
    dataset_id,
    table_id,
    updates,
    deletes,
    creates,
    snapshots,
    for_server,
):
    """Send writes against the versions captured when the layer was loaded.

    `for_server` turns a feature as the file holds it into the one to send.
    The worker reads no layer and changes no baseline. Creates carry no
    table id, so they go last, after a guarded write or a fresh table check.
    """
    confirmed = False
    versioned = False
    for gid, changes in chain(updates, ((gid, None) for gid in deletes)):
        if outcome.stop.is_set():
            return outcome
        version, fingerprint = snapshots[gid]
        if not table_id or not version:
            outcome.version_errors.append(_missing_version(gid))
            continue
        if changes and "geometry" in changes and changes["geometry"] is None:
            outcome.errors.append(
                tr(
                    "Feature {gid} lost its geometry, which GeoLens can't "
                    "store. Undo that edit or delete the feature."
                ).format(gid=gid)
            )
            continue
        if not versioned:
            # A server that went back to 1.37 ignores the version and would
            # overwrite or delete newer edits.
            versioned = client.returns_feature_versions(dataset_id)
            if outcome.stop.is_set():
                return outcome
            if not versioned:
                outcome.versions_lost = True
                return outcome
        try:
            if fingerprint is not None:
                matches = client.matches_feature_snapshot(
                    dataset_id, gid, table_id, version, fingerprint
                )
                if outcome.stop.is_set():
                    return outcome
                if matches is not True:
                    outcome.version_errors.append(_missing_version(gid))
                    continue
            if changes is None:
                client.delete_feature(dataset_id, gid, table_id, version)
                outcome.deleted.append(gid)
            else:
                outcome.versions[gid] = client.patch_feature(
                    dataset_id, gid, for_server(changes), table_id, version
                )
                outcome.written.append((gid, changes))
                if outcome.versions[gid] is None:
                    outcome.versions_lost = True
                    return outcome
        except GeoLensError as error:
            if _dataset_replaced(error):
                outcome.replaced = True
                return outcome
            # The snapshot check reads the feature, and a deleted one is gone.
            if error.status == 404 or (
                error.status == 409 and error.code == "feature_changed"
            ):
                outcome.version_errors.append(
                    tr(
                        "Feature {gid} was changed or deleted in GeoLens. Your "
                        "edits are still local. Export this layer, then use Add "
                        "features to load a fresh copy and compare them."
                    ).format(gid=gid)
                )
            else:
                outcome.errors.append(str(error))
            continue
        confirmed = True
    empty = len(outcome.deleted) == len(snapshots)
    if creates and (empty or not confirmed):
        if outcome.stop.is_set():
            return outcome
        probe = None if empty else min(snapshots)
        current = _current_table_id(client, dataset_id, probe)
        if not table_id or not current:
            # One message per refused create keeps the failure count right.
            outcome.errors += [
                tr(
                    "GeoLens couldn't confirm that the dataset is still the "
                    "one this layer was loaded from, so new features weren't "
                    "sent. Try again, or load the dataset again with Add "
                    "features."
                )
            ] * len(creates)
            return outcome
        if current != table_id:
            outcome.replaced = True
            return outcome
    for fid, feature in creates:
        if outcome.stop.is_set():
            return outcome
        # A timeout or an unreadable reply can follow a committed POST.
        # Keep the ID even if the task fails while reading the response.
        outcome.unconfirmed = fid
        try:
            gid, created_in, version = client.create_feature_for_sync(
                dataset_id, for_server(feature)
            )
        except IncompleteRead:
            return outcome
        except GeoLensError as error:
            status = error.status
            if status is None or not 400 <= status < 500 or status == 408:
                return outcome
            outcome.unconfirmed = None
            if _dataset_replaced(error):
                outcome.replaced = True
                return outcome
            outcome.errors.append(str(error))
            continue
        if created_in and table_id and created_in != table_id:
            outcome.replaced = True
        if gid is None:
            return outcome
        outcome.unconfirmed = None
        outcome.created.append((fid, gid, feature))
        outcome.versions[gid] = version
        if outcome.replaced:
            outcome.created_in_replacement = True
            return outcome
    return outcome


def _download_features(client, dataset_id, limit, bbox, stop=None):
    """Bracket the OGC download with matching table and row version reads.

    An unverified collection can still be viewed. Only a verified set of
    versions can be paired with the layer's export for synchronization.
    """
    probe_gid, table_before = _table_id_probe(client, dataset_id, stop)
    options = {"stop": stop} if stop is not None else {}
    # The first gid can be negative and outside a view that includes zero.
    include_zero = probe_gid == 0 or (
        bbox is not None and probe_gid is not None and probe_gid < 0
    )
    version_options = dict(options, include_zero=True) if include_zero else options
    before = (
        client.feature_versions(
            dataset_id, limit, bbox, table_before, **version_options
        )
        if table_before and probe_gid is not None
        else None
    )
    collection = client.features(dataset_id, limit, bbox, **options)
    check_download_cancelled(stop)
    try:
        detail = fetch_detail(client, dataset_id)
    except IncompleteRead:
        detail = {}
    # A view can return to the same version during download. Check a
    # fingerprint of the original OGC values before writing to it.
    managed = detail.get("id") == dataset_id and detail.get("origin") in (
        "upload",
        "service",
        "stac",
        "created",
        "database",
    )
    fingerprints = {}
    gids = []
    unidentified = 0
    for feature in collection["features"]:
        check_download_cancelled(stop)
        # GeoJSON permits "properties": null, which setdefault keeps.
        props = feature.get("properties")
        if not isinstance(props, dict):
            props = {}
        gid = feature.get("id", props.get("gid"))
        if isinstance(gid, int) and not isinstance(gid, bool):
            if not managed:
                fingerprints[gid] = feature_fingerprint(feature)
            props["_geolens_gid"] = gid
            gids.append(gid)
        else:
            unidentified += 1
        feature["properties"] = props
    table_after = None
    snapshots = None
    if not unidentified:
        gid = min(gids, default=probe_gid)
        check_download_cancelled(stop)
        table_after = _current_table_id(client, dataset_id, gid)
        if gid is None:
            # Only a server that returns versions answers with an empty set.
            if table_after:
                snapshots = client.feature_versions(
                    dataset_id, limit, None, table_after, **options
                )
        elif table_before and table_before == table_after and before is not None:
            after = client.feature_versions(
                dataset_id, limit, bbox, table_after, **version_options
            )
            check_download_cancelled(stop)
            if (
                before == after
                and len(gids) == len(before)
                and set(gids) == before.keys()
                and all(fingerprints.values())
            ):
                snapshots = {
                    gid: (version, fingerprints.get(gid))
                    for gid, version in before.items()
                }
    _widen_numbers(collection["features"], _declared_types(detail))
    return collection, unidentified, table_before, table_after, detail, snapshots


def _clean_feature(feature):
    properties = dict(feature.get("properties") or {})
    properties.pop("_geolens_gid", None)
    return {
        "type": "Feature",
        "geometry": feature.get("geometry"),
        "properties": properties,
    }


def _declared_types(detail):
    return {
        column["name"]: column["type"] for column in detail.get("column_info") or []
    }


def _widen_numbers(features, declared):
    """Write whole numbers with a decimal point, such as 1.0, in number fields.

    QGIS reads a field of small whole numbers as 32-bit, whatever the server's
    column is. Its form then saves a typed 2.5 as 3 and a typed 3000000000 as
    null. A GeoJSON file can't name a type, but one decimal point makes QGIS
    read a floating-point field, which keeps whole numbers exact below 2**53.
    Whole-number columns with larger values stay integers.
    """
    skipped = {"_geolens_gid"}
    widened = []
    for feature in features:
        values = {}
        for name, value in feature["properties"].items():
            if name not in skipped:
                try:
                    values[name] = _widened(
                        value, declared.get(name) in _DECIMAL_COLUMNS
                    )
                except (ValueError, OverflowError):
                    skipped.add(name)
        widened.append(values)
    for feature, values in zip(features, widened):
        feature["properties"].update(
            {name: value for name, value in values.items() if name not in skipped}
        )


def _widened(value, decimal):
    if value is None or isinstance(value, float):
        return value
    if isinstance(value, list):
        return [_widened(item, decimal) for item in value]
    if type(value) is not int or (abs(value) >= 2**53 and not decimal):
        raise ValueError(value)
    return float(value)


def _whole(value):
    """`value` with its whole floats as integers."""
    if isinstance(value, list):
        return [_whole(item) for item in value]
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return int(value)
    return value


def _field_types(layer, baseline, detail):
    declared = _declared_types(detail)
    filled = {
        name
        for feature in baseline.values()
        for name, value in feature["properties"].items()
        if value is not None
    }
    kinds = _type_names(layer)
    retyped_text = {
        name: "String"
        for name, kind in kinds.items()
        if kind != "String" and declared.get(name, "").startswith(("text", "char"))
    }
    misread = _misread_fields(_file_key(layer), retyped_text) if retyped_text else set()
    # Without values, QGIS reads a date column as text until it has a date.
    return _FieldTypes(
        {
            name: kind
            for name, kind in kinds.items()
            if name in filled or not declared.get(name, "").startswith(("date", "time"))
        },
        declared,
        misread,
    )


def _type_names(layer):
    return {one.name(): one.typeName() for one in layer.fields()}


def _misread_fields(path, expected):
    """The fields whose type in `path` isn't the `expected` one and whose
    values differ from the text of the file when QGIS reads them."""
    from osgeo import gdal

    # QGIS shares open files by path, so a layer on this one could later be
    # given the contents from before a save.
    copy = f"/vsimem/geolens_{uuid.uuid4().hex}.geojson"
    try:
        data = _file_bytes(path)
        gdal.FileFromMemBuffer(copy, data)
        layer = QgsVectorLayer(copy, "", "ogr")
        if not layer.isValid():
            raise ValueError(path)
        retyped = [
            name
            for name, kind in _type_names(layer).items()
            if expected.get(name, kind) != kind
        ]
        if not retyped:
            return set()
        written = [row["properties"] or {} for row in json.loads(data)["features"]]
        read = [row["properties"] for _, _, row in _exported_features(layer)]
        return {
            name
            for name in retyped
            if Counter(_frozen(row.get(name)) for row in written)
            != Counter(_frozen(row.get(name)) for row in read)
        }
    except (OSError, ValueError, LookupError, TypeError, RuntimeError):
        # The values can't be checked, so none of them may be sent.
        return set(expected)
    finally:
        # Unlink raises for a missing file once a plugin turns on GDAL exceptions.
        if gdal.VSIStatL(copy) is not None:
            gdal.Unlink(copy)


def _server_value(kind, value):
    """`value` as the server takes it in a column of type `kind`.

    Raises ValueError for a value that the column can't hold.
    """
    limit = _INTEGER_LIMITS.get(kind)
    decimal = kind in _DECIMAL_COLUMNS
    if isinstance(value, (str, list, dict)) and (limit or decimal or kind == "boolean"):
        # QGIS reads a field that had no values as text, and saves text in it.
        text = value.strip().lower() if isinstance(value, str) else "[]"
        if not text:
            return None
        value = json.loads(text, parse_float=Decimal)
        if isinstance(value, bool) != (kind == "boolean") or not isinstance(
            value, (bool, int, Decimal)
        ):
            raise ValueError(text)
        if decimal and not math.isfinite(float(Decimal(value))):
            raise ValueError(text)
    elif limit == 2**63 and value in (-limit, limit - 1):
        # The field calculator turns a number that is too large into a limit.
        raise ValueError(value)
    if limit and isinstance(value, (int, float, Decimal)):
        if not (-limit <= value < limit and value % 1 == 0):
            raise ValueError(value)
    if isinstance(value, Decimal):
        return int(value) if limit else float(value)
    return value if decimal else _whole(value)


def _is_set(value):
    from qgis.core import QgsVariantUtils

    return not QgsVariantUtils.isNull(value)


def _holds(kind, value):
    """Whether a QGIS field of type `kind` keeps the number in `value`."""
    bits = {"Integer": 31, "Integer64": 63, "Real": None}
    if kind not in bits or not isinstance(value, (int, float, str)):
        return True
    try:
        number = Decimal(value)
    except InvalidOperation:
        return False
    if not number.is_finite():
        return False
    limit = bits[kind] and 2 ** bits[kind]
    return not limit or (-limit <= number < limit and number % 1 == 0)


def _may_be_rounded(value):
    """Whether `value` holds a float too large to tell from its neighbors."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return any(map(_may_be_rounded, value))
    return isinstance(value, float) and abs(value) >= 2**53


_SENT_DECIMALS = 12


def _file_path(layer):
    return layer.source().split("|")[0]


def _file_key(layer) -> str:
    """The same text for every way to write the path of `layer`'s file, or ""."""
    if not isinstance(layer, QgsVectorLayer) or layer.providerType() != "ogr":
        return ""
    # GDAL also takes the driver's name in front of the path.
    path = re.sub(r"^geojson:", "", _file_path(layer), flags=re.IGNORECASE)
    return _path_key(path)


def _file_bytes(path):
    """The contents of `path`, which can be a file in GDAL's memory."""
    from osgeo import gdal

    if not path.startswith("/vsimem/"):
        with open(path, "rb") as source:
            return source.read()
    stat = gdal.VSIStatL(path)
    source = gdal.VSIFOpenL(path, "rb") if stat else None
    if not source:
        raise OSError(path)
    try:
        data = gdal.VSIFReadL(1, stat.size, source)
    finally:
        gdal.VSIFCloseL(source)
    if not data or len(data) != stat.size:
        raise OSError(path)
    return bytes(data)


def _path_key(path):
    if path.startswith("/vsimem/"):
        return path
    return os.path.normcase(os.path.realpath(path))


def _at_path(layer, target):
    return target + layer.source()[len(_file_path(layer)) :]


def _same_provider(layer, target):
    candidate = QgsVectorLayer(_at_path(layer, target), layer.name(), "ogr")
    if not candidate.isValid():
        return False
    old = layer.dataProvider()
    new = candidate.dataProvider()
    return old.fields() == new.fields() and all(
        left == right
        for left, right in zip_longest(old.getFeatures(), new.getFeatures())
    )


def _saved_features(layer):
    """The features in `layer`'s file, read with OGR outside QGIS's connection
    pool, and the file's fields.

    Features map a server gid to (geometry, values) as `_comparable` gives a
    sync's read, with those that have no gid under None in a list. Fields map
    each name to `date`, `time` or `datetime` for date fields, otherwise None.
    None when OGR can't read the file or a value, or an ID is ambiguous.
    """
    from osgeo import ogr

    try:
        source = ogr.Open(_file_path(layer), 0)
    except RuntimeError:
        source = None
    if source is None:
        return None
    file_layer = source.GetLayer(0)
    kinds = {ogr.OFTDate: date, ogr.OFTTime: time, ogr.OFTDateTime: datetime}
    definition = file_layer.GetLayerDefn()
    fields = {}
    for i in range(definition.GetFieldCount()):
        field_defn = definition.GetFieldDefn(i)
        fields[field_defn.GetName()] = kinds.get(field_defn.GetType())
    features = {None: []}
    try:
        for found in file_layer:
            values = {}
            for i, (name, kind) in enumerate(fields.items()):
                value = found.GetField(i)
                if value is None:
                    pass
                elif kind is not None:
                    value = _file_moment(kind, found.GetFieldAsDateTime(i))
                elif found.GetFieldDefnRef(i).GetSubType() == ogr.OFSTJSON:
                    value = json.loads(value)
                values[name] = value
            geometry = found.GetGeometryRef()
            entry = (_file_geometry(geometry) if geometry else None, values)
            gid = values.pop("_geolens_gid", None)
            if gid is None:
                features[None].append(entry)
            elif not _valid_sync_id(gid, features):
                return None
            else:
                features[gid] = entry
    except ValueError:
        return None
    fields.pop("_geolens_gid", None)
    return features, fields


def _float32(value):
    return struct.unpack("f", struct.pack("f", value))[0]


def _file_moment(kind, parts):
    """An OGR date field's `GetFieldAsDateTime` parts as a `kind` value.

    Raises ValueError for parts that aren't a valid date or time.
    """
    year, month, day, hour, minute, second, zone = parts
    if kind is date:
        return date(year, month, day)
    whole = int(second)
    # QGIS splits OGR's float second in float32, and near a half millisecond
    # double precision rounds the other way.
    milliseconds = int(_half_away(_float32(1000 * _float32(second - whole))))
    try:
        clock = time(hour, minute, whole, milliseconds * 1000)
    except ValueError:
        # QGIS splits the seconds the same way, and gets an invalid QTime from
        # 1000 ms or second 60, which OGR writes for a fraction that rounds up:
        # a time reads as NULL and a datetime as midnight.
        clock = None
    if kind is time:
        return clock
    # OGR's zone flag: 0 unknown and 1 local time, both written with no
    # offset; otherwise 100 plus the offset in quarter hours.
    offset = None if zone <= 1 else timezone(timedelta(minutes=(zone - 100) * 15))
    moment = datetime.combine(date(year, month, day), clock or time(), offset)
    if offset is not None:
        return moment
    # QGIS reads a value with no offset as a local QDateTime, which Qt moves
    # forward, or in Qt 5 makes invalid and exports as "", when it falls in
    # a daylight-saving gap.
    local = QDateTime(
        QDate(moment.year, moment.month, moment.day),
        QTime(moment.hour, moment.minute, moment.second, moment.microsecond // 1000),
    )
    if not local.isValid():
        return ""
    return _iso_datetime(local.toString(Qt.DateFormat.ISODateWithMs))


def _half_away(value):
    """`value` rounded to a whole number half away from zero, as C++'s
    `std::round` does."""
    whole = math.floor(abs(value))
    whole += abs(value) - whole >= 0.5
    return math.copysign(whole, value)


def _file_geometry(geometry):
    """The GeoJSON of OGR's `geometry` with each coordinate rounded as the
    export rounds the one it sends.

    OGR's JSON writer drops digits from some coordinates, so its output gives
    only the shape, and the coordinates come from the geometry itself.
    """
    shape = json.loads(geometry.ExportToJson())

    def fill(shape, geometry):
        if "geometries" in shape:
            for i, member in enumerate(shape["geometries"]):
                fill(member, geometry.GetGeometryRef(i))
        else:
            shape["coordinates"] = _file_coordinates(geometry)

    fill(shape, geometry)
    return shape


def _file_coordinates(geometry):
    from osgeo import ogr

    count = geometry.GetGeometryCount()
    if count:
        return [_file_coordinates(geometry.GetGeometryRef(i)) for i in range(count)]
    points = [[_rounded(n) for n in point] for point in geometry.GetPoints() or []]
    if points and ogr.GT_Flatten(geometry.GetGeometryType()) == ogr.wkbPoint:
        return points[0]
    return points


def _rounded(value):
    """`value` rounded to the decimals the JSON export sends, as QGIS's
    `qgsRound` does."""
    if not math.isfinite(value):
        return value
    scale = 10.0**_SENT_DECIMALS
    return math.copysign(_half_away(abs(value) * scale) / scale, value)


def _comparable(feature, fields):
    """(geometry, values) of a sync's read `feature`, as `_saved_features`
    gives the file's: the file's fields only, with date values parsed.

    Raises ValueError for a date value that doesn't parse.
    """
    values = {}
    for key, value in feature["properties"].items():
        if key not in fields:
            continue
        kind = fields[key]
        # An invalid QDateTime exports as "", which the file's value matches.
        if kind is not None and value not in (None, ""):
            if not isinstance(value, str):
                raise ValueError(value)
            value = (
                _iso_datetime(value) if kind is datetime else kind.fromisoformat(value)
            )
            if value is None:
                raise ValueError(key)
        values[key] = value
    return feature.get("geometry"), values


def _frozen(value):
    """`value` as a hashable that equals another exactly when `==` does."""
    if isinstance(value, dict):
        return frozenset((key, _frozen(item)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(item) for item in value)
    return value


def _differs(saved, current, creates):
    """Whether the features a sync read disagree with the file's `saved`.

    A value the check can't compare counts as a difference.
    """
    features, fields = saved
    if set(features) - {None} != set(current):
        return True
    try:
        for gid, feature in current.items():
            geometry, values = _comparable(feature, fields)
            saved_geometry, saved_values = features[gid]
            if geometry != saved_geometry or any(
                saved_values[key] != value for key, value in values.items()
            ):
                return True
        # New features have no id to pair them by, so they are compared as a
        # multiset of their whole contents.
        new = Counter(
            _frozen(_comparable(feature, fields)) for _fid, feature in creates
        )
    except ValueError:
        return True
    return new != Counter(_frozen(entry) for entry in features[None])


def _reload(layer):
    """Make `layer` read its file again, unless it holds uncommitted edits.

    A map render that opens the GeoJSON file while a commit is writing it
    leaves QGIS's OGR provider a connection holding the features from before
    the commit, which later reads and the canvas may be handed although the
    file holds the new ones. Reloading drops the provider's connections, and
    the selection, which is restored. A connection that render is still
    opening escapes the reload.
    """
    if not layer.isModified():
        _read_file_again(layer)


def _read_file_again(layer):
    selected = layer.selectedFeatureIds()
    layer.dataProvider().reloadData()
    layer.selectByIds(selected)


def _exported_features(layer):
    """Yield each saved feature's QGIS id, server gid (None when new) and GeoJSON."""
    _reload(layer)
    exporter = QgsJsonExporter(layer)
    exporter.setIncludeGeometry(True)
    # The default 6 decimals would move each vertex sent by up to about 8 cm.
    exporter.setPrecision(12)
    # Stored values, not a widget's labels: the file holds stored values and
    # the server takes them.
    exporter.setUseFieldFormatters(False)
    index = layer.fields().indexOf("_geolens_gid")
    for qfeature in layer.getFeatures():
        feature = json.loads(exporter.exportFeature(qfeature))
        # The JSON exporter can round 64-bit integers.
        gid = _feature_gid(qfeature, index)
        yield qfeature.id(), gid, _clean_feature(feature)


def _feature_gid(feature, index):
    from qgis.core import QgsVariantUtils

    if index < 0 or feature.isUnsetValue(index):
        return None
    value = feature.attribute(index)
    return None if QgsVariantUtils.isNull(value) else value


def _unset_id_on_copies(layer):
    """Keep a server ID on one feature only, so a part or copy is a new one."""
    index = layer.fields().indexOf("_geolens_gid")
    if index >= 0:
        layer.setFieldSplitPolicy(index, Qgis.FieldDomainSplitPolicy.UnsetField)
        layer.setFieldDuplicatePolicy(index, Qgis.FieldDuplicatePolicy.UnsetField)


def _deletes_entire_file(layer, deleted):
    """Check the unfiltered file before a save can renumber its features."""
    from osgeo import gdal, ogr

    gdal.ErrorReset()
    try:
        source = ogr.Open(_file_path(layer), 0)
        if source is None:
            return False
        rows = source.GetLayer(0)
        return (
            rows is not None
            and rows.GetFeatureCount() == len(deleted)
            and {row.GetFID() for row in rows} == deleted
            and gdal.GetLastErrorType() < gdal.CE_Failure
        )
    except RuntimeError:
        return False


def _edits_change_ids(layer):
    """Compare IDs while the edit buffer and provider still share feature IDs."""
    edits = layer.editBuffer()
    provider = layer.dataProvider()
    original = provider.fields().indexOf("_geolens_gid")
    fields = layer.fields()
    index = fields.indexOf("_geolens_gid")
    if index < 0 or original < 0:
        # Renaming another field to the ID column need not change any values.
        return index != original
    if (
        original in edits.deletedAttributeIds()
        or fields.fieldOriginIndex(index) != original
    ):
        return True
    if any(_feature_gid(f, index) is not None for f in edits.addedFeatures().values()):
        return True
    changed = {
        fid: values[index]
        for fid, values in edits.changedAttributeValues().items()
        if index in values
    }
    if not changed:
        return False
    from qgis.core import QgsFeatureRequest

    for row in provider.getFeatures(QgsFeatureRequest().setFilterFids(list(changed))):
        if changed.pop(row.id()) != _feature_gid(row, original):
            return True
    return bool(changed)


def _valid_sync_id(gid, seen, baseline=None):
    """Each existing feature must match one distinct ID in the loaded layer."""
    return (
        isinstance(gid, int)
        and not isinstance(gid, bool)
        and gid not in seen
        and (baseline is None or gid in baseline)
    )


def _sync_upgrade_warning():
    return tr(
        "Pause Sync during upgrades and rollbacks. Older servers can "
        "overwrite or delete newer edits without warning."
    )


def _sync_id_warning():
    return tr(
        "GeoLens can't match the feature IDs. Sync stopped. Export your edits "
        "before reloading. Keep _geolens_gid unchanged for existing features "
        "and empty for new features."
    )


def _changes(previous, feature):
    """The PATCH body that turns `previous` into `feature`; empty when equal."""
    previous = previous or {}
    before = previous.get("properties") or {}
    changes = {}
    # QGIS exports null for every row of a new, empty field. Only send
    # null when clearing a value that was present in the baseline.
    properties = {
        key: value
        for key, value in feature["properties"].items()
        if before.get(key) != value
    }
    if properties:
        changes["properties"] = properties
    if previous.get("geometry") != feature.get("geometry"):
        changes["geometry"] = feature.get("geometry")
    return changes


def _removed_properties(previous, feature):
    """The properties `previous` had that `feature` no longer has."""
    before = (previous or {}).get("properties") or {}
    return set(before) - set(feature["properties"])


def _table_id_probe(client, dataset_id, stop=None):
    """(a gid, the table id) read before a load, to bracket it.

    The gid is None for an empty dataset; the table id is None when it
    couldn't be read.
    """
    try:
        options = {"stop": stop} if stop is not None else {}
        first = client.features(dataset_id, 1, **options)["features"]
    except (GeoLensError, ValueError, IncompleteRead):
        return None, None
    check_download_cancelled(stop)
    if not first:
        return None, _current_table_id(client, dataset_id, None)
    props = first[0].get("properties")
    gid = first[0].get("id", props.get("gid") if isinstance(props, dict) else None)
    if not isinstance(gid, int) or isinstance(gid, bool):
        return None, ""
    return gid, _current_table_id(client, dataset_id, gid)


def _current_table_id(client, dataset_id, gid):
    """Read the table id through a feature or the rows endpoint for an empty layer."""
    try:
        if gid is None:
            return client.sync_table_id(dataset_id)
        return client.feature_table_id(dataset_id, gid)
    except (GeoLensError, ValueError, IncompleteRead):
        return None


def _dataset_replaced(error):
    return error.status == 409 and error.code == "dataset_replaced"
