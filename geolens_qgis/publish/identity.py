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


def _project_entry(project, name: str) -> dict[str, Any]:
    value, _found = project.readEntry(PROJECT_SCOPE, name, "")
    return _loads(value)


def map_entry(project, server_url: str) -> dict[str, Any]:
    """`{manifest_key, map_id, link, share, embed, visibility}` for this server."""
    return _project_entry(project, MAP_ENTRY.format(server=server_hash(server_url)))


def record_map(project, server_url: str, entry: dict[str, Any]) -> None:
    project.writeEntry(
        PROJECT_SCOPE,
        MAP_ENTRY.format(server=server_hash(server_url)),
        json.dumps(entry, separators=(",", ":")),
    )


def remembered_sharing(project, server_url: str) -> dict[str, Any]:
    """The Sharing level and groups last published from this project, or {}."""
    return _project_entry(project, SHARING_ENTRY.format(server=server_hash(server_url)))


def remember_sharing(project, server_url: str, level: str, groups: list[str]):
    project.writeEntry(
        PROJECT_SCOPE,
        SHARING_ENTRY.format(server=server_hash(server_url)),
        json.dumps({"level": level, "groups": groups}, separators=(",", ":")),
    )


def assign_keys(
    layers: Iterable,
    server_url: str,
    fresh: dict[str, str] | None = None,
    *,
    ignore_stored: bool = False,
) -> tuple[dict[str, str], set[str]]:
    """The manifest key each layer publishes under on this server.

    A layer keeps the key it published under. A copied layer carries its
    original's key, so of two layers with one key the first keeps it and the
    other gets a fresh one, as does a layer never published here. `fresh`
    holds the fresh keys given so far by layer id, and is updated, so a
    layer keeps one fresh key until it is published. With `ignore_stored`
    every layer gets a fresh key, for a publish as new items. Returns the
    keys by layer id, and the ids of layers that got a fresh key because
    their key was a copy.
    """
    fresh = {} if fresh is None else fresh
    keys: dict[str, str] = {}
    copies: set[str] = set()
    taken: set[str] = set()
    for layer in layers:
        key = (
            None
            if ignore_stored
            else layer_entry(layer, server_url).get("manifest_key")
        )
        if isinstance(key, str) and key and key not in taken:
            keys[layer.id()] = key
        else:
            if isinstance(key, str) and key:
                copies.add(layer.id())
            keys[layer.id()] = fresh.setdefault(layer.id(), new_key())
        taken.add(keys[layer.id()])
    return keys, copies
