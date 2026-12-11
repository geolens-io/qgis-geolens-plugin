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
    """A Sharing level and groups, and whether an entry sends them.

    An entry that doesn't send them keeps the item's sharing on the server.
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


# Who can open an item, narrowest first; a private item with groups is
# restricted.
LEVEL_RANK = {"private": 0, "restricted": 0, "internal": 1, "public": 2}


def _level(value):
    return "private" if value == "restricted" else value


def item_sharing(
    current: tuple | None,
    known: tuple,
    sent: dict | None,
    shown: Sharing,
    known_groups: frozenset = frozenset(),
    chosen: bool = True,
) -> tuple[Sharing, bool]:
    """What an existing item's entry sends, so it is never shared more widely
    than `shown`, and whether it keeps narrower sharing set in GeoLens.

    `current` is the item's (level, group ids) read just now, None when it is
    new. `known` holds the levels, and `known_groups` with the groups `sent`
    names the group ids, this project already knew it at: what its last
    publish sent or left, and what the dialog loaded. `chosen` says the user
    picked the level shown rather than leaving the one the dialog filled in.
    An item shared more widely than `shown`, by its level or by any group
    `shown` leaves off, is narrowed, even one the owner widened in GeoLens:
    GeoLens removes every group an entry leaves off, groups the publisher
    isn't in included, and refuses a publish key's entry that would also add
    one with error A056. A narrower level is kept unless the user chose the
    level shown and the item was known at its level, and a group removed in
    GeoLens since is left off. Otherwise `sent` is repeated while it still
    describes the item, since GeoLens skips an entry identical to the one it
    last applied.
    """
    if current is None:
        return _send(shown, False), False
    level, groups = current
    wanted = frozenset(shown.groups or ())
    rank = LEVEL_RANK.get(level, len(LEVEL_RANK))
    shown_rank = LEVEL_RANK.get(shown.level, len(LEVEL_RANK))
    # A publisher in no group sees no group list, and a private item no group.
    compared = shown.groups is not None or shown_rank == 0
    missing = wanted - groups if compared else frozenset()
    removed = missing & (known_groups | frozenset((sent or {}).get("groups") or ()))
    if rank > shown_rank or (rank == shown_rank and compared and groups - wanted):
        return _send(shown, bool(groups), removed), bool(removed)
    if rank < shown_rank or missing:
        if rank < shown_rank and (
            not chosen or _level(level) not in {_level(k) for k in known}
        ):
            return Sharing(), True
        if removed and not missing - removed:
            return Sharing(), True
        return _send(shown, bool(groups), removed), bool(removed)
    same_level = sent and _level(sent.get("visibility", level)) == _level(level)
    if same_level and frozenset(sent.get("groups", groups) or ()) == groups:
        repeated = Sharing(
            level=sent.get("visibility"), groups=sent.get("groups"), changed=True
        )
        return repeated, False
    # The item already has the level shown; sent fields that no longer
    # describe it, such as a public GeoLens fell back from, aren't repeated.
    return Sharing(), False


def _send(shown: Sharing, has_groups: bool, removed=frozenset()) -> Sharing:
    groups = shown.groups
    if groups is None and has_groups and LEVEL_RANK.get(shown.level) == 0:
        groups = []
    return Sharing(
        level=shown.level,
        groups=None if groups is None else [g for g in groups if g not in removed],
        changed=True,
        public_fallback=shown.public_fallback,
    )


def set_sharing(entry: dict[str, Any], sharing: Sharing) -> None:
    """Replace the sharing fields of a manifest entry with what `sharing` sends."""
    entry.pop("visibility", None)
    entry.pop("groups", None)
    entry.update(sharing.fields())


def set_public_fallback(manifest: dict[str, Any], wanted: bool) -> None:
    """Ask GeoLens to share internally what it can't make public, when an
    entry asks for public."""
    entries = [*(manifest.get("datasets") or ()), *(manifest.get("maps") or ())]
    if wanted and any(e.get("visibility") == "public" for e in entries):
        manifest["public_fallback"] = "internal"
    else:
        manifest.pop("public_fallback", None)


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


def map_layer(
    choice: LayerChoice,
    index: int,
    *,
    dataset_key: str | None,
    rule_legends: bool = False,
):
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
            rule_legends=rule_legends,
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
    dry_run: bool = True,
    rule_legends: bool = False,
) -> Draft:
    """A manifest for `choices`, ordered top to bottom as in QGIS.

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
            "dry_run": dry_run,
        }
    )
    for choice in choices:
        result.names[choice.key] = choice.layer.name()
    if datasets:
        result.manifest["datasets"] = datasets
    set_public_fallback(result.manifest, sharing.public_fallback)
    if not map_key:
        return result
    layers: list[dict[str, Any]] = []
    loss_items: list[dict[str, Any]] = []
    # GeoLens draws the first layer of a map at the bottom.
    for choice in reversed([c for c in choices if c.in_map and c.kind != TABLE]):
        dataset_key = None if choice.dataset_id and not choice.published else choice.key
        entry, losses = map_layer(
            choice, len(layers), dataset_key=dataset_key, rule_legends=rule_legends
        )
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
    set_public_fallback(result.manifest, sharing.public_fallback)
    return result
