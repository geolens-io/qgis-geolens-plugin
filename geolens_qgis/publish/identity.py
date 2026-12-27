"""What a project published to each GeoLens server, and the keys it publishes under.

Each layer and the project keep one entry per server, so publishing the same
project to a second server never re-points the first one's keys and links.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, Iterable

from ..client import server_identity

LAYER_PROPERTY = "geolens/publish/{server}"
PROJECT_SCOPE = "geolens"
MAP_ENTRY = "map/{server}"
SHARING_ENTRY = "sharing/{server}"
DETAILS_ENTRY = "details/{server}"
NEW_ENTRY = "new/{server}"
COPY_SOURCES_ENTRY = "copy_sources/{server}"
UNCONFIRMED_ENTRY = "unconfirmed/{server}"


def server_hash(url: str) -> str:
    """A short, stable name for the server `url` names, for property keys."""
    return hashlib.sha256(server_identity(url).encode("utf-8")).hexdigest()[:16]


def new_key(kind: str = "") -> str:
    """A fresh server-unique manifest key, such as `qgis-3f6c...`."""
    return f"qgis-{kind}-{uuid.uuid4()}" if kind else f"qgis-{uuid.uuid4()}"


def _loads(text: Any) -> dict[str, Any]:
    if not isinstance(text, str) or not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def layer_entry(layer, server_url: str) -> dict[str, Any]:
    """`{manifest_key, dataset_id, link}` the layer last published to this server."""
    return _loads(
        layer.customProperty(LAYER_PROPERTY.format(server=server_hash(server_url)))
    )


def record_layer(layer, server_url: str, entry: dict[str, Any]) -> None:
    layer.setCustomProperty(
        LAYER_PROPERTY.format(server=server_hash(server_url)),
        json.dumps(entry, separators=(",", ":")),
    )


def _project_key(template: str, digest: str) -> str:
    # QGIS stores project key components as XML names, which cannot start with digits.
    return template.format(server=f"s{digest}" if digest[0].isdigit() else digest)


def _project_entry(project, template: str, server_url: str) -> dict[str, Any]:
    digest = server_hash(server_url)
    key = _project_key(template, digest)
    value, found = project.readEntry(PROJECT_SCOPE, key, "")
    legacy = template.format(server=digest)
    if not found and key != legacy:
        value, _ = project.readEntry(PROJECT_SCOPE, legacy, "")
    return _loads(value)


def map_entry(project, server_url: str) -> dict[str, Any]:
    """`{manifest_key, map_id, link, share, embed, visibility}` for this server."""
    return _project_entry(project, MAP_ENTRY, server_url)


def record_map(project, server_url: str, entry: dict[str, Any]) -> None:
    project.writeEntry(
        PROJECT_SCOPE,
        _project_key(MAP_ENTRY, server_hash(server_url)),
        json.dumps(entry, separators=(",", ":")),
    )


def remembered_sharing(project, server_url: str) -> dict[str, Any]:
    """The Sharing level and groups last published from this project, or {}."""
    return _project_entry(project, SHARING_ENTRY, server_url)


def remember_sharing(project, server_url: str, level: str, groups: list[str]):
    project.writeEntry(
        PROJECT_SCOPE,
        _project_key(SHARING_ENTRY, server_hash(server_url)),
        json.dumps({"level": level, "groups": groups}, separators=(",", ":")),
    )


def remembered_details(project, server_url: str) -> dict[str, Any]:
    """What the dialog held for the map last published to this server, or {}:
    `name`, `description`, `tags`, `collection` as sent, `collection_name`, and
    `left_out`, the ids of the layers not ticked."""
    return _project_entry(project, DETAILS_ENTRY, server_url)


def remember_details(project, server_url: str, details: dict[str, Any]) -> None:
    project.writeEntry(
        PROJECT_SCOPE,
        _project_key(DETAILS_ENTRY, server_hash(server_url)),
        json.dumps(details, separators=(",", ":")),
    )


def new_items(project, server_url: str) -> dict[str, str]:
    """The keys of the new items a publish began to make in place of the ones
    the project names, by layer id, "" for the map. An item is done once its
    own entry holds that key."""
    found = _project_entry(project, NEW_ENTRY, server_url)
    return {item: key for item, key in found.items() if isinstance(key, str) and key}


def remember_new_items(project, server_url: str, items: dict[str, str]) -> None:
    if items != new_items(project, server_url):
        project.writeEntry(
            PROJECT_SCOPE,
            _project_key(NEW_ENTRY, server_hash(server_url)),
            json.dumps(items, separators=(",", ":")),
        )


def copy_sources(project, server_url: str) -> dict[str, list[str | None]]:
    """Sources of pending copies by layer or map. None means an unresolved source."""
    found = _project_entry(project, COPY_SOURCES_ENTRY, server_url)
    return {
        item: ids
        for item, ids in found.items()
        if isinstance(ids, list)
        and all(i is None or (isinstance(i, str) and i.strip()) for i in ids)
    }


def remember_copy_sources(
    project, server_url: str, sources: dict[str, list[str | None]]
):
    if sources != copy_sources(project, server_url):
        project.writeEntry(
            PROJECT_SCOPE,
            _project_key(COPY_SOURCES_ENTRY, server_hash(server_url)),
            json.dumps(sources, separators=(",", ":")),
        )


def unconfirmed(project, server_url: str) -> set[str]:
    """Map and dataset keys for which a create may still reach GeoLens."""
    keys = _project_entry(project, UNCONFIRMED_ENTRY, server_url).get("keys")
    if isinstance(keys, list):
        return {key for key in keys if isinstance(key, str)}
    # Earlier projects saved reservations without recording the apply's outcome.
    pending = set()
    for item, key in new_items(project, server_url).items():
        if item:
            layer = project.mapLayer(item)
            if layer and layer_entry(layer, server_url).get("manifest_key") != key:
                pending.add(f"dataset:{key}")
        elif map_entry(project, server_url).get("manifest_key") != key:
            pending.add(f"map:{key}")
    return pending


def _reserved(project, server_url: str) -> set[str]:
    return {
        f"{'dataset' if item else 'map'}:{key}"
        for item, key in new_items(project, server_url).items()
    }


def _unused(project, server_url: str) -> set[str]:
    keys = _project_entry(project, UNCONFIRMED_ENTRY, server_url).get("unused")
    if not isinstance(keys, list):
        return set()
    return {key for key in keys if isinstance(key, str)}


def possible_creates(project, server_url: str) -> set[str]:
    """Reserved keys that could name an item, including accepted jobs with no id."""
    return _reserved(project, server_url) - _unused(project, server_url)


def remember_unconfirmed(
    project, server_url: str, keys: set[str], *, unused=()
) -> None:
    state = {"keys": sorted(keys)}
    # A retry can use a refused key. From that point it might have an item.
    empty = (_unused(project, server_url) | set(unused)) - keys
    if empty:
        empty &= _reserved(project, server_url)
    if empty:
        state["unused"] = sorted(empty)
    if state != _project_entry(project, UNCONFIRMED_ENTRY, server_url):
        project.writeEntry(
            PROJECT_SCOPE,
            _project_key(UNCONFIRMED_ENTRY, server_hash(server_url)),
            json.dumps(state, separators=(",", ":")),
        )


def assign_keys(
    layers: Iterable,
    server_url: str,
    fresh: dict[str, str] | None = None,
    *,
    unlinked: Iterable[str] = (),
) -> tuple[dict[str, str], set[str]]:
    """The manifest key each layer publishes under on this server.

    A layer keeps the key it published under. A copied layer carries its
    original's key, so of two layers with one key the first keeps it and the
    other gets a fresh one, as does a layer never published here. `fresh`
    holds the fresh keys given so far by layer id, and is updated, so a
    layer keeps one fresh key until it is published. A layer whose id is in
    `unlinked` gets a fresh key, and no copy takes the key it had. Returns the
    keys by layer id, and the ids of layers that got a fresh key because
    their key was a copy.
    """
    fresh = {} if fresh is None else fresh
    keys: dict[str, str] = {}
    copies: set[str] = set()
    taken: set[str] = set()
    unlinked = set(unlinked)
    entries = [
        (layer, layer_entry(layer, server_url).get("manifest_key")) for layer in layers
    ]
    # A resumed owner keeps its key. Reserve relinquished keys before any
    # remaining duplicates can claim them, regardless of tree order.
    entries.sort(
        key=lambda pair: (
            fresh.get(pair[0].id()) != pair[1],
            pair[0].id() not in unlinked,
        )
    )
    for layer, key in entries:
        if key and layer.id() in unlinked:
            keys[layer.id()] = fresh.setdefault(layer.id(), new_key())
            taken.add(key)
        elif isinstance(key, str) and key and key not in taken:
            keys[layer.id()] = key
        else:
            if isinstance(key, str) and key:
                copies.add(layer.id())
            keys[layer.id()] = fresh.setdefault(layer.id(), new_key())
        taken.add(keys[layer.id()])
    return keys, copies
