"""Build the publish manifest (version 2) for a QGIS project or a set of layers."""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsLayerTree,
    QgsProject,
    QgsProviderRegistry,
)

from ..i18n import tr
from .analyze import note_items
from .export import _SERVICE_RASTER_PROVIDERS, RASTER, TABLE, VECTOR
from .metadata import dataset_metadata
from .style.layer import MAX_NAME, convert_layer
from .style.loss import LossLog
from .style.raster import color_adjustments, raster_losses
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
class Skipped:
    """A layer left out of the map, for the map's loss report."""

    layer_id: str
    name: str
    kind: str
    detail: str = ""


@dataclass
class Draft:
    manifest: dict[str, Any]
    # Layer name by manifest key, for messages the server reports by key.
    names: dict[str, str] = field(default_factory=dict)
    losses: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # The project's basemap layer, matched to a server basemap or not, and
    # what the map lost of it.
    basemap_layer: Any = None
    basemap_losses: list[dict[str, Any]] = field(default_factory=list)
    # The server basemap the project's basemap matched, "" for none; None when
    # the server's basemaps weren't given.
    basemap_id: str | None = None


def one_line(text: str) -> str:
    """`text` with its whitespace collapsed and other control characters
    dropped, as a loss item needs."""
    kept = (c for c in str(text) if c.isspace() or unicodedata.category(c) != "Cc")
    return " ".join("".join(kept).split())


def _note_name(name: str) -> str:
    return one_line(name) or tr("Layer")


def _trim(text: str, limit: int) -> str:
    return (text or "").strip()[:limit]


def map_title(name: str) -> str:
    return _trim(name, MAX_NAME) or "Map"


def _to_wgs84(project, crs):
    return QgsCoordinateTransform(
        crs, QgsCoordinateReferenceSystem(WGS84), project.transformContext()
    )


def _bearing(rotation: float) -> float:
    # QGIS turns the map clockwise; a web map bearing turns the camera.
    return round(((-rotation + 180) % 360) - 180, 2)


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
    if not (abs(center.x()) <= 180 and abs(center.y()) <= 90):
        # Off the edge of the world, where a web map can't be centred.
        return None
    zoom = min(24.0, max(0.0, scale_to_zoom(canvas.scale())))
    view = {
        "center": [round(center.x(), 6), round(center.y(), 6)],
        "zoom": zoom,
    }
    bearing = _bearing(canvas.rotation())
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
            mark = {
                "name": name,
                "extent": [round(v, 6) for v in (west, south, east, north)],
            }
            bearing = _bearing(bookmark.rotation())
            if bearing:
                mark["bearing"] = bearing
            found.append(mark)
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
    losses = LossLog(f"layers[{index}].style")
    if type(layer).__name__ == "QgsRasterLayer":
        raster_losses(layer, losses)
    return entry, losses.items


def _is_vector(layer) -> bool:
    return type(layer).__name__ == "QgsVectorLayer"


def folders(project) -> dict[str, tuple[dict[str, str], list[str]]]:
    """Each grouped layer's folder and the names of its groups, outermost first.

    A GeoLens map has one level of folders, so a layer's top-level group is
    its folder.
    """
    found: dict[str, tuple[dict[str, str], list[str]]] = {}

    def walk(node, folder, names):
        for child in node.children():
            if QgsLayerTree.isGroup(child):
                walk(child, folder, [*names, child.name()])
            elif QgsLayerTree.isLayer(child):
                found[child.layerId()] = (folder, names)

    groups: dict[str, list] = {}
    for group in project.layerTreeRoot().children():
        if QgsLayerTree.isGroup(group):
            layer_ids = [node.layerId() for node in group.findLayers()]
            if layer_ids:
                groups.setdefault(group.name(), []).append((group, layer_ids))

    for name, matches in groups.items():
        for group, layer_ids in matches:
            # QGIS saves layer IDs, so they can distinguish same-named groups
            # across reorders as long as their membership stays the same.
            identity = name
            if len(matches) > 1:
                identity = "\0".join([name, *sorted(layer_ids)])
            digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
            folder = {
                "folder_group_id": f"qgis-group-{digest}",
                "folder_group_name": name[:MAX_NAME] or "Group",
            }
            walk(group, folder, [name])
    return found


def _place_in_folder(entry, index, placement) -> list[dict[str, Any]]:
    folder, names = placement
    config = dict(entry.get("style_config") or {})
    config["builder"] = {**(config.get("builder") or {}), **folder}
    entry["style_config"] = config
    if len(names) < 2:
        return []
    return [
        {
            "path": f"layers[{index}].group",
            "kind": "nested_group",
            "detail": tr('group "{group}" is folded into folder "{folder}"').format(
                group=one_line(names[-1]), folder=one_line(names[0])
            ),
        }
    ]


def draw_rank(project) -> dict[str, int]:
    """Each layer's place in the order QGIS draws the project, top first.

    That is the custom layer order when the project turns one on, and the
    layer tree's order otherwise.
    """
    order = project.layerTreeRoot().layerOrder()
    return {layer.id(): number for number, layer in enumerate(order)}


def _tile_service(layer) -> bool:
    if layer.type() == Qgis.LayerType.VectorTile:
        return True
    return (
        layer.type() == Qgis.LayerType.Raster
        and layer.providerType() in _SERVICE_RASTER_PROVIDERS
    )


def basemap_layer(project, published=frozenset()):
    """The project's basemap: of the tile or map service layers drawn under
    all others that the publish doesn't carry (ids not in `published`), the
    lowest visible one, or the lowest when all are hidden."""
    root = project.layerTreeRoot()
    under = []
    for layer in reversed(root.layerOrder()):
        if layer.id() in published or not _tile_service(layer):
            break
        under.append(layer)
    for layer in under:
        node = root.findLayer(layer.id())
        if node is not None and node.isVisible():
            return layer
    return under[0] if under else None


def _basemap_candidates(layer) -> list[str]:
    parts = QgsProviderRegistry.instance().decodeUri(
        layer.providerType(), layer.source()
    )
    found = []
    urls = [str(parts[k]) for k in ("styleUrl", "url") if parts.get(k)]
    if len({(urlparse(url).hostname or "").lower() for url in urls}) > 1:
        # Another server's tiles in a known style are not that basemap.
        return []
    for url in urls:
        parsed = urlparse(url)
        host, path = (parsed.hostname or "").lower(), parsed.path.lower()
        if host == "tiles.openfreemap.org" and path.startswith("/styles/"):
            name = path[len("/styles/") :].strip("/")
            if name and "/" not in name:
                found.append(f"openfreemap-{name}")
        if host == "tile.openstreetmap.org" or host.endswith(".tile.openstreetmap.org"):
            found.append("openstreetmap")
    return found


def match_basemap(layer, visible: bool, server_ids) -> tuple[str | None, str]:
    """The server basemap id that draws the same map as `layer`, or None and why.

    Only an exact counterpart matches: a basemap that merely looks alike is
    reported, not swapped.
    """
    if not visible:
        # GeoLens maps always draw a basemap; a manifest can't turn it off.
        return None, tr(
            "The project's basemap is hidden. GeoLens always shows a basemap."
        )
    ids = set(server_ids)
    found = next((c for c in _basemap_candidates(layer) if c in ids), None)
    if found:
        return found, ""
    return None, tr("This server does not offer the project's basemap.")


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
    basemaps: list[str] | None = None,
    skipped: list[Skipped] | None = None,
    new_map: bool = True,
    basemap_before: str | None = None,
) -> Draft:
    """A manifest for `choices`, ordered top to bottom as in QGIS.

    `datasets` holds the entries of the layers uploaded for this request. A
    map layer on a referenced dataset names it by id, any other by its key.
    With no `map_key`, the manifest has no map. `basemaps` holds the server's
    basemap ids, which the project's basemap is matched against; None leaves
    the basemap alone. `skipped` names the layers the map leaves out.

    The basemap is sent for a `new_map` or the `replace` styling policy, and
    otherwise only when it differs from `basemap_before`, the id the project's
    last publish matched (None when unknown). With conditional replacement,
    GeoLens can keep a basemap edited there while applying the layer styles.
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
    placements = folders(project)
    # GeoLens draws a map's first layer on top, as QGIS lists them.
    rank = draw_rank(project)
    for choice in sorted(
        (c for c in choices if c.in_map and c.kind != TABLE),
        key=lambda c: rank.get(c.layer.id(), len(rank)),
    ):
        dataset_key = None if choice.dataset_id and not choice.published else choice.key
        index = len(layers)
        entry, losses = map_layer(
            choice, index, dataset_key=dataset_key, rule_legends=rule_legends
        )
        placement = placements.get(choice.layer.id())
        if placement:
            losses = losses + _place_in_folder(entry, index, placement)
        layers.append(entry)
        loss_items.extend(note_items(_note_name(choice.layer.name()), losses))
        if losses:
            result.losses[choice.key] = losses
    if not layers:
        return result
    entry: dict[str, Any] = {"key": map_key, "name": map_title(name)}
    text = _trim(summary, MAX_MAP_DESCRIPTION)
    if text:
        entry["description"] = text
    view = map_view(canvas, project) if canvas is not None else None
    if view:
        entry["view"] = view
    base = None
    if basemaps is not None:
        base = basemap_layer(project, {choice.layer.id() for choice in choices})
    if basemaps is not None:
        result.basemap_id = ""
    if base is not None:
        node = project.layerTreeRoot().findLayer(base.id())
        found, why = match_basemap(base, bool(node and node.isVisible()), basemaps)
        result.basemap_layer = base
        if found:
            result.basemap_id = found
            if (
                new_map
                or styling == "replace"
                or (basemap_before is not None and found != basemap_before)
            ):
                entry["basemap_style"] = found
            # A vector tile layer has none.
            changed = (
                color_adjustments(base) if hasattr(base, "brightnessFilter") else []
            )
            if changed:
                result.basemap_losses = [
                    {
                        "path": "basemap_style.display",
                        "kind": "basemap",
                        "detail": tr(
                            "The basemap is published without its display settings "
                            "({detail})."
                        ).format(detail=", ".join(changed)),
                    }
                ]
        else:
            fallback = (
                tr("The new map uses the server default.")
                if new_map
                else tr("The existing map keeps its basemap.")
            )
            result.basemap_losses = [
                {
                    "path": "basemap_style",
                    "kind": "basemap",
                    "detail": f"{why} {fallback}",
                }
            ]
    if result.basemap_losses:
        loss_items.extend(note_items(_note_name(base.name()), result.basemap_losses))
    for layer in skipped or ():
        if base is None or layer.layer_id != base.id():
            left_out = {"kind": layer.kind, "detail": one_line(layer.detail)}
            loss_items.extend(note_items(_note_name(layer.name), [left_out]))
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
