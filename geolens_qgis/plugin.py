"""Main QGIS plugin lifecycle and menu integration."""

from __future__ import annotations

import configparser
import os

from qgis.core import Qgis, QgsApplication, QgsSettings
from qgis.PyQt.QtCore import QCoreApplication, QLocale, Qt, QTranslator
from qgis.PyQt.QtGui import QGuiApplication, QIcon
from qgis.PyQt.QtWidgets import QAction, QMessageBox

from .browser import GeoLensDataItemProvider, GeoLensDropHandler
from .i18n import tr

DOCS_URL = "https://docs.getgeolens.com/guides/api/qgis/"
REPOSITORY_URL = "https://github.com/geolens-io/qgis-geolens-plugin"
ISSUES_URL = f"{REPOSITORY_URL}/issues"


def user_language():
    """Language code of the QGIS interface locale, e.g. "es" for "es_ES".

    Traditional Chinese locales return "" because only Simplified is translated.
    """
    settings = QgsSettings()
    locale = ""
    if settings.value("locale/overrideFlag", False, type=bool):
        locale = settings.value("locale/userLocale", "", type=str)
    locale = locale or QLocale().name()
    language, *subtags = locale.replace("-", "_").lower().split("_")
    if language == "zh" and {"tw", "hk", "mo", "hant"} & set(subtags):
        return ""
    return language


def uses_dark_palette():
    window = QGuiApplication.palette().window().color()
    return window.lightness() < 128


class GeoLensPlugin:
    """Register GeoLens actions and manage its dock widget."""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.toolbar = None
        self.dock = None
        self.translator = None
        self.browser_provider = None
        self.drop_handler = None
        self.layer_action = None
        self.publish_dialog = None
        self.jobs_dock = None

    def _install_translator(self):
        path = os.path.join(self.plugin_dir, "i18n", f"geolens_{user_language()}.qm")
        if not os.path.isfile(path):
            return
        translator = QTranslator()
        if translator.load(path):
            QCoreApplication.installTranslator(translator)
            self.translator = translator

    def _icon(self, name):
        """Brand icon in the variant that suits the current light or dark palette."""
        suffix = "-dark" if uses_dark_palette() else ""
        return QIcon(os.path.join(self.plugin_dir, "icons", f"{name}{suffix}.svg"))

    def version(self):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(os.path.join(self.plugin_dir, "metadata.txt"), encoding="utf-8")
        return parser.get("general", "version", fallback="")

    def initGui(self):
        self._install_translator()
        self.toolbar = self.iface.addToolBar("GeoLens")
        self.toolbar.setObjectName("GeoLensToolbar")
        self._add_action(
            "toolbar",
            tr("GeoLens Catalog"),
            self.toggle_dock,
            tr("Browse datasets hosted by GeoLens"),
            toolbar=True,
        )
        self._add_action(
            "/mActionAddMap.svg",
            tr("Share as Web Map…"),
            self.share_map,
            tr("Publish this project's layers and a map to GeoLens"),
        )
        self._add_action(
            "/mActionAddLayer.svg",
            tr("Share as Web Layer…"),
            self.share_layers,
            tr("Publish the selected layers to GeoLens"),
        )
        self._add_action(
            "/mActionHistory.svg",
            tr("GeoLens Jobs"),
            self.show_jobs,
            tr("Show what is being published to GeoLens"),
        )
        self._add_action(
            "/mActionHelpAbout.svg",
            tr("About GeoLens"),
            self.show_about,
            tr("About the GeoLens QGIS plugin"),
        )
        self.browser_provider = GeoLensDataItemProvider(
            self._ensure_dock, self._icon("icon")
        )
        QgsApplication.dataItemProviderRegistry().addProvider(self.browser_provider)
        self.drop_handler = GeoLensDropHandler(self._ensure_dock)
        self.iface.registerCustomDropHandler(self.drop_handler)
        self.layer_action = QAction(
            self._icon("toolbar"), tr("Share to GeoLens…"), self.iface.mainWindow()
        )
        self.layer_action.triggered.connect(self.share_layers)
        for layer_type in (Qgis.LayerType.Vector, Qgis.LayerType.Raster):
            self.iface.addCustomActionForLayerType(
                self.layer_action, "", layer_type, True
            )

    def _add_action(self, icon_name, text, callback, status_tip, toolbar=False):
        # A name with a slash is one of the QGIS theme's icons.
        icon = (
            QgsApplication.getThemeIcon(icon_name)
            if icon_name.startswith("/")
            else self._icon(icon_name)
        )
        action = QAction(icon, text, self.iface.mainWindow())
        action.setStatusTip(status_tip)
        action.setToolTip(status_tip)
        action.triggered.connect(callback)
        self.iface.addPluginToWebMenu("GeoLens", action)
        if toolbar:
            self.toolbar.addAction(action)
        self.actions.append(action)
        return action

    def unload(self):
        if self.browser_provider:
            # The registry owns and deletes the provider.
            QgsApplication.dataItemProviderRegistry().removeProvider(
                self.browser_provider
            )
            self.browser_provider = None
        if self.drop_handler:
            self.iface.unregisterCustomDropHandler(self.drop_handler)
            self.drop_handler = None
        if self.publish_dialog:
            self.publish_dialog.close()
            self.publish_dialog.deleteLater()
            self.publish_dialog = None
        if self.jobs_dock:
            self.jobs_dock.cleanup()
            self.iface.removeDockWidget(self.jobs_dock)
            self.jobs_dock.deleteLater()
            self.jobs_dock = None
        if self.layer_action:
            self.iface.removeCustomActionForLayerType(self.layer_action)
            self.layer_action.deleteLater()
            self.layer_action = None
        for action in self.actions:
            self.iface.removePluginWebMenu("GeoLens", action)
            self.iface.removeToolBarIcon(action)
        self.actions.clear()
        if self.toolbar:
            self.toolbar.deleteLater()
            self.toolbar = None
        if self.dock:
            self.dock.cleanup()
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        if self.translator:
            QCoreApplication.removeTranslator(self.translator)
            self.translator = None

    def toggle_dock(self):
        if self.dock is None:
            from .dialogs import GeoLensDock

            self.dock = GeoLensDock(self.iface)
            self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        elif self.dock.isVisible():
            self.dock.hide()
            return
        self.dock.show()
        self.dock.raise_()

    def _ensure_dock(self):
        """The dock, created hidden on first use from the Browser panel."""
        if self.dock is None:
            from .dialogs import GeoLensDock

            self.dock = GeoLensDock(self.iface)
            self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
            self.dock.hide()
        return self.dock

    def _ensure_jobs_dock(self):
        """The Jobs dock, created hidden on first use."""
        if self.jobs_dock is None:
            from .dialogs.jobs_dock import JobsDock

            self.jobs_dock = JobsDock(self.iface)
            self.iface.addDockWidget(
                Qt.DockWidgetArea.RightDockWidgetArea, self.jobs_dock
            )
            self.jobs_dock.hide()
        return self.jobs_dock

    def show_jobs(self):
        dock = self._ensure_jobs_dock()
        dock.show()
        dock.raise_()

    def share_map(self):
        self._open_publish("map", None)

    def share_layers(self):
        view = self.iface.layerTreeView()
        layers = list(view.selectedLayers()) if view is not None else []
        if not layers and self.iface.activeLayer() is not None:
            layers = [self.iface.activeLayer()]
        if not layers:
            self.iface.messageBar().pushMessage(
                "GeoLens",
                tr("Select the layers to share in the Layers panel first."),
                level=Qgis.MessageLevel.Warning,
                duration=6,
            )
            return
        self._open_publish("layer", layers)

    def _open_publish(self, mode, layers):
        from .dialogs.publish_dialog import PublishDialog

        if self.publish_dialog:
            self.publish_dialog.close()
            self.publish_dialog.deleteLater()
        self.publish_dialog = PublishDialog(
            self.iface,
            mode,
            layers,
            dock=self._ensure_dock(),
            plugin_version=self.version(),
            jobs=self._ensure_jobs_dock(),
        )
        self.publish_dialog.show()
        return self.publish_dialog

    def about_box(self):
        box = QMessageBox(self.iface.mainWindow())
        box.setWindowTitle(tr("About GeoLens"))
        box.setIconPixmap(self._icon("icon").pixmap(64, 64))
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(
            "<h3>{title}</h3><p>{version}</p><p>{description}</p>"
            '<p><a href="{docs}">{docs_text}</a><br>'
            '<a href="{repo}">{repo_text}</a><br>'
            '<a href="{issues}">{issues_text}</a></p>'.format(
                title=tr("GeoLens for QGIS"),
                version=tr("Version {version}").format(version=self.version()),
                description=tr(
                    "Browse, visualize, and edit datasets hosted by a GeoLens server."
                ),
                docs=DOCS_URL,
                docs_text=tr("Documentation"),
                repo=REPOSITORY_URL,
                repo_text=tr("Source code"),
                issues=ISSUES_URL,
                issues_text=tr("Report an issue"),
            )
        )
        return box

    def show_about(self):
        self.about_box().exec()
