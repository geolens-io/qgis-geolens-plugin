"""Plugin lifecycle against a real QGIS, through pytest-qgis's interface."""

import pytest

pytest.importorskip("pytest_qgis")

from geolens_qgis import classFactory  # noqa: E402


@pytest.fixture
def plugin(real_qgis, qgis_iface):
    instance = classFactory(qgis_iface)
    yield instance
    instance.unload()


def test_loads_registers_actions_and_unloads(plugin, qgis_iface):
    # The interface lives for the whole session and records every call.
    qgis_iface.addCustomActionForLayerType.reset_mock()
    qgis_iface.removeCustomActionForLayerType.reset_mock()
    plugin.initGui()
    assert [action.text() for action in plugin.actions] == [
        "GeoLens Catalog",
        "Share as Web Map…",
        "Share as Web Layer…",
        "GeoLens Jobs",
        "About GeoLens",
    ]
    layer_action = plugin.layer_action
    assert layer_action.text() == "Share to GeoLens…"
    added = qgis_iface.addCustomActionForLayerType.call_args_list
    assert [call.args[0] for call in added] == [layer_action, layer_action]
    plugin.unload()
    assert plugin.actions == []
    assert plugin.toolbar is None
    assert plugin.layer_action is None
    qgis_iface.removeCustomActionForLayerType.assert_called_with(layer_action)


def test_share_as_web_map_opens_the_dialog_and_unload_closes_it(plugin):
    plugin.initGui()
    plugin.share_map()
    dialog = plugin.publish_dialog
    assert dialog is not None and dialog.mode == "map"
    assert dialog.windowTitle() == "Share as Web Map"
    plugin.unload()
    assert plugin.publish_dialog is None


def test_share_as_web_layer_needs_a_selected_layer(plugin, qgis_iface, monkeypatch):
    monkeypatch.setattr(qgis_iface, "activeLayer", lambda: None)
    plugin.initGui()
    plugin.share_layers()
    assert plugin.publish_dialog is None


def test_geolens_jobs_opens_the_jobs_dock_and_unload_removes_it(plugin):
    plugin.initGui()
    plugin.show_jobs()
    dock = plugin.jobs_dock
    assert dock is not None and dock.windowTitle() == "GeoLens Jobs"
    plugin.share_map()
    assert plugin.publish_dialog.jobs is dock
    plugin.unload()
    assert plugin.jobs_dock is None


def test_opens_the_dock_and_unload_removes_it(plugin):
    plugin.initGui()
    plugin.toggle_dock()
    assert plugin.dock is not None
    assert not plugin.dock.isHidden()
    plugin.unload()
    assert plugin.dock is None


def test_the_first_click_shows_the_dock_and_the_next_hides_it(
    plugin, qgis_iface, monkeypatch, request
):
    # QGIS shows a dock as soon as it is added; pytest-qgis's interface doesn't.
    add = qgis_iface.addDockWidget

    def add_and_show(area, dock):
        add(area, dock)
        dock.show()

    monkeypatch.setattr(qgis_iface, "addDockWidget", add_and_show)
    qgis_iface.mainWindow().show()
    request.addfinalizer(qgis_iface.mainWindow().hide)
    plugin.initGui()
    plugin.toggle_dock()
    assert plugin.dock.isVisible()
    plugin.toggle_dock()
    assert not plugin.dock.isVisible()
    plugin.toggle_dock()
    assert plugin.dock.isVisible()
