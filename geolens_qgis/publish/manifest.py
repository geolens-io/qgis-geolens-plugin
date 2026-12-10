"""Build the publish manifest (version 2) for a QGIS project or a set of layers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsProject,
)

from .export import RASTER, TABLE, VECTOR
from .metadata import dataset_metadata
from .style.layer import MAX_NAME, convert_layer
from .style.units import scale_to_zoom

CLIENT_ID = "geolens-qgis"
MAX_TITLE = 500
MAX_DESCRIPTION = 5000
MAX_MAP_DESCRIPTION = 2000
MAX_BOOKMARKS = 100
MAX_BOOKMARK_NAME = 120
WGS84 = "EPSG:4326"


@dataclass
class Sharing:
    """The General tab's sharing choice, and whether the user changed it.

    A republish sends the level and groups only when `changed`, so the
    server keeps what the owner set in GeoLens.
    """

    level: str | None = None
    groups: list[str] | None = None
    changed: bool = False
    public_fallback: bool = False

    def fields(self) -> dict[str, Any]:
        if not self.changed:
            return {}
        found: dict[str, Any] = {}
        if self.level:
            found["visibility"] = self.level
        if self.groups is not None:
            found["groups"] = list(self.groups)
        return found


@dataclass
class LayerChoice:
    """What the Configuration tab says about one layer."""

    layer: Any
    key: str
    kind: str | None = None
    dataset_id: str | None = None
    published: bool = False
    in_map: bool = True
    visible: bool = True


@dataclass
class Draft:
    manifest: dict[str, Any]
    # Layer name by manifest key, for messages the server reports by key.
    names: dict[str, str] = field(default_factory=dict)
    losses: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def _trim(text: str, limit: int) -> str:
    return (text or "").strip()[:limit]


def _to_wgs84(project, crs):
    return QgsCoordinateTransform(
        crs, QgsCoordinateReferenceSystem(WGS84), project.transformContext()
    )


def map_view(canvas, project) -> dict[str, Any] | None:
    """The canvas's centre and zoom, or None when it shows nothing yet."""
    extent = canvas.extent()
    if extent.isNull() or extent.isEmpty() or canvas.scale() <= 0:
        return None
    crs = canvas.mapSettings().destinationCrs()
    try:
        center = _to_wgs84(project, crs).transform(extent.center())
    except QgsCsException:
        return None
    zoom = min(24.0, max(0.0, scale_to_zoom(canvas.scale())))
    view = {
        "center": [round(center.x(), 6), round(center.y(), 6)],
        "zoom": zoom,
    }
    # QGIS turns the map clockwise; a web map bearing turns the camera.
    bearing = round(((-canvas.rotation() + 180) % 360) - 180, 2)
    if bearing:
        view["bearing"] = bearing
    return view


def bookmarks(project) -> list[dict[str, Any]]:
    """The project's spatial bookmarks as map bookmarks, in their order."""
    found = []
    for bookmark in project.bookmarkManager().bookmarks()[:MAX_BOOKMARKS]:
        extent = bookmark.extent()
        try:
            box = _to_wgs84(project, extent.crs()).transformBoundingBox(extent)
        except QgsCsException:
            continue
        west, south = max(-180.0, box.xMinimum()), max(-90.0, box.yMinimum())
        east, north = min(180.0, box.xMaximum()), min(90.0, box.yMaximum())
        name = _trim(bookmark.name(), MAX_BOOKMARK_NAME)
        if name and west < east and south < north:
            found.append(
                {
                    "name": name,
                    "extent": [round(v, 6) for v in (west, south, east, north)],
                }
            )
    return found


def dataset_entry(
    choice: LayerChoice,
    exported,
    job_id: str,
    *,
    project,
    intent: str | None,
    tags: list[str],
    collection: dict[str, str] | None,
    sharing: Sharing,
    title: str = "",
    description: str = "",
) -> dict[str, Any]:
    """The `datasets[]` entry for an uploaded layer.

    `intent` is None on an update whose status the server keeps.
    """
    entry: dict[str, Any] = {"key": choice.key}
    metadata = dataset_metadata(choice.layer, project.metadata())
    entry["title"] = _trim(title or metadata.pop("title"), MAX_TITLE)
    metadata.pop("title", None)
    text = _trim(description or metadata.pop("description", ""), MAX_DESCRIPTION)
    metadata.pop("description", None)
    if text:
        entry["description"] = text
    entry["sources"] = [
        {
            "type": "raster_cog" if exported.kind == RASTER else "vector",
            "uri": f"upload:{job_id}",
            "checksum": f"sha256:{exported.sha256}",
        }
    ]
    extra = metadata.pop("metadata", {})
    if tags:
        extra["tags"] = list(dict.fromkeys([*extra.get("tags", []), *tags]))
    if extra:
        entry["metadata"] = extra
    if intent:
        entry["publication"] = {"intent": intent}
    entry.update(sharing.fields())
    if collection:
        entry["collection"] = collection
    entry.update(metadata)
    return entry


def map_layer(choice: LayerChoice, index: int, *, dataset_key: str | None):
    """The `maps[].layers[]` entry for a layer and the styling it lost."""
    layer = choice.layer
    reference = {"dataset_key": dataset_key} if dataset_key else {}
    if not dataset_key:
        reference = {"dataset_id": choice.dataset_id}
    if choice.kind == VECTOR or (choice.kind is None and _is_vector(layer)):
        entry, losses = convert_layer(
            layer,
            key=choice.key,
            visible=choice.visible,
            path=f"layers[{index}]",
            **reference,
        )
        return entry, losses
    entry = {
        "key": choice.key,
        **reference,
        "display_name": layer.name()[:MAX_NAME] or choice.key,
        "visible": choice.visible,
        "opacity": round(layer.opacity(), 3),
    }
    return entry, []


def _is_vector(layer) -> bool:
    return type(layer).__name__ == "QgsVectorLayer"


def client_block(project, plugin_version: str, qgis_version: str) -> dict[str, Any]:
    found = {"id": CLIENT_ID, "version": plugin_version or "unknown"}
    if qgis_version:
        found["app"] = f"QGIS {qgis_version}"[:200]
    name = Path(project.fileName()).name if project.fileName() else ""
    if name:
        found["project"] = name[:500]
    return found


def draft(
    choices: list[LayerChoice],
    *,
    project=None,
    canvas=None,
    map_key: str | None,
    name: str,
    summary: str,
    sharing: Sharing,
    styling: str,
    client: dict[str, Any],
    datasets: list[dict[str, Any]] | None = None,
) -> Draft:
    """A dry-run manifest for `choices`, ordered top to bottom as in QGIS.

    `datasets` holds the entries of the layers uploaded for this request. A
    map layer on a referenced dataset names it by id, any other by its key.
    With no `map_key`, the manifest has no map.
    """
    project = project or QgsProject.instance()
    result = Draft(
        manifest={
            "manifest_version": "2",
            "catalog": {"title": _trim(name, MAX_TITLE) or "QGIS project"},
            "client": client,
            "dry_run": True,
        }
    )
    if summary and not map_key:
        # A layer-only manifest has no map to describe; the catalog takes the text.
        result.manifest["catalog"]["description"] = _trim(summary, MAX_DESCRIPTION)
    if sharing.public_fallback and sharing.changed and sharing.level == "public":
        result.manifest["public_fallback"] = "internal"
    for choice in choices:
        result.names[choice.key] = choice.layer.name()
    if datasets:
        result.manifest["datasets"] = datasets
    if not map_key:
        return result
    layers: list[dict[str, Any]] = []
    loss_items: list[dict[str, Any]] = []
    # GeoLens draws the first layer of a map at the bottom.
    for choice in reversed([c for c in choices if c.in_map and c.kind != TABLE]):
        dataset_key = None if choice.dataset_id and not choice.published else choice.key
        entry, losses = map_layer(choice, len(layers), dataset_key=dataset_key)
        layers.append(entry)
        loss_items.extend(losses)
        if losses:
            result.losses[choice.key] = losses
    if not layers:
        return result
    entry: dict[str, Any] = {"key": map_key, "name": _trim(name, MAX_NAME) or "Map"}
    text = _trim(summary, MAX_MAP_DESCRIPTION)
    if text:
        entry["description"] = text
    view = map_view(canvas, project) if canvas is not None else None
    if view:
        entry["view"] = view
    entry["styling"] = styling
    entry.update(sharing.fields())
    if loss_items:
        summary_counts: dict[str, int] = {}
        for item in loss_items:
            summary_counts[item["kind"]] = summary_counts.get(item["kind"], 0) + 1
        entry["loss_report"] = {"items": loss_items, "summary": summary_counts}
    marks = bookmarks(project)
    if marks:
        entry["bookmarks"] = marks
    entry["layers"] = layers
    result.manifest["maps"] = [entry]
    return result
