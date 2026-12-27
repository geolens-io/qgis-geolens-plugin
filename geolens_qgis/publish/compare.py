"""What a republish replaces, for the warning shown before it overwrites anything.

ArcGIS Pro warns before an overwrite and lists what changes. Here the
changes come from the last dry run (data replaced or new, layers the server
removes) and from what the project last published to the server (layers
added, restyled).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from .analyze import REMOVED_LAYER

EDITED_SINCE_PUBLISH = "A053"

ADDED = "added"
REMOVED = "removed"
RESTYLED = "restyled"
MOVED = "moved"
REPLACED = "replaced"
NEW = "new"

# Fields of a map layer that say which data it shows, not how it looks.
_IDENTITY_FIELDS = {"key", "dataset_key", "dataset_id"}


def style_print(layer: dict[str, Any]) -> str:
    """A short fingerprint of how a manifest map layer looks."""
    look = {k: v for k, v in layer.items() if k not in _IDENTITY_FIELDS}
    text = json.dumps(look, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def map_layers(manifest: dict[str, Any] | None) -> list[dict[str, Any]]:
    maps = [m for m in (manifest or {}).get("maps") or () if isinstance(m, dict)]
    return [layer for layer in maps[0].get("layers") or ()] if maps else []


def published_layers(manifest, names: dict[str, str]) -> dict[str, dict[str, str]]:
    """The map entry's record of each layer sent: its name and fingerprint."""
    return {
        layer["key"]: {
            "name": names.get(layer["key"], layer["key"]),
            "style": style_print(layer),
        }
        for layer in map_layers(manifest)
    }


@dataclass
class Overwrite:
    """What a publish would replace on one server."""

    # The map's name in GeoLens, and the one this publish gives it if that differs.
    map_name: str = ""
    new_name: str = ""
    # The name of the map this publish creates instead of replacing one.
    created_map: str = ""
    datasets: list[str] = field(default_factory=list)
    # The server's A053 warnings: data edited in GeoLens since the last publish.
    edited: list[str] = field(default_factory=list)
    styling: str = ""
    changes: list[tuple[str, str]] = field(default_factory=list)
    reused: list[str] = field(default_factory=list)
    # Layers Analyze expects to skip or hold for review. Apply can still replace them.
    skipped: list[str] = field(default_factory=list)


def _dataset_inputs(entry: dict, manifest: dict) -> tuple[dict, str | None]:
    # Analyze and Publish stage separate uploads. GeoLens compares their checksums.
    sources = [{**s, "uri": s["checksum"]} for s in entry["sources"]]
    # Even a fallback requested only by a map applies to every dataset job.
    return {**entry, "sources": sources}, manifest.get("public_fallback")


def targets(manifest) -> dict[str, dict]:
    """Entries by target. Maps and datasets have separate key spaces."""
    return {
        f"{kind}:{entry['key']}": entry
        for kind in ("dataset", "map")
        for entry in manifest.get(kind + "s") or ()
    }


def existing_result(result) -> bool:
    """Whether the dry run found an existing item under this key."""
    return isinstance(result, dict) and result.get("action") in (
        "update",
        "skip",
        "blocked",
    )


def creations(manifest, response) -> dict[str, dict]:
    """Entries Analyze expects to create, including fresh keys chosen afterward."""
    entries = targets(manifest)
    for kind, collection in (("dataset", "results"), ("map", "maps")):
        for result in (response or {}).get(collection) or ():
            if existing_result(result):
                key = result.get(f"{kind}_key")
                entries.pop(f"{kind}:{key}", None)
    return entries


def guarded_datasets(manifest, response) -> dict[str, tuple[dict, str | None]]:
    """Inputs that must match for GeoLens to skip or hold a replacement."""
    guarded = {
        r.get("dataset_key")
        for r in (response or {}).get("results") or ()
        if isinstance(r, dict) and r.get("action") in ("skip", "blocked")
    }
    return {
        entry["key"]: _dataset_inputs(entry, manifest)
        for entry in (manifest or {}).get("datasets") or ()
        if entry["key"] in guarded
    }


def changed_inputs(guarded, manifest) -> set[str]:
    """Entries that could now replace data. Publish as new uses different keys."""
    return {
        d["key"]
        for d in (manifest or {}).get("datasets") or ()
        if d["key"] in guarded and _dataset_inputs(d, manifest) != guarded[d["key"]]
    }


def updated_keys(response: dict[str, Any]) -> list[str]:
    """Datasets the dry run would update, including copies finished after a cancel."""
    return [
        str(r["dataset_key"])
        for r in response.get("results") or ()
        if isinstance(r, dict) and r.get("action") == "update" and r.get("dataset_key")
    ]


def updated_map_id(response: dict[str, Any], key: str | None) -> str:
    """The map GeoLens would update under this manifest key, if any."""
    for result in response.get("maps") or ():
        if (
            isinstance(result, dict)
            and key
            and result.get("map_key") == key
            and result.get("action") == "update"
        ):
            return str(result.get("map_id") or "")
    return ""


def _all_unchanged(manifest, response, published_keys) -> bool:
    """The dry run confirmed a completed skip for every uploaded dataset."""
    datasets = manifest.get("datasets") or []
    results = response.get("results")
    if (
        not datasets
        or response.get("accepted") is not True
        or response.get("dry_run") is not True
        or not isinstance(results, list)
        or len(results) != len(datasets)
    ):
        return False
    # A skip can also match a queued or running job.
    completed = {
        r["dataset_key"]
        for r in results
        if isinstance(r, dict)
        and r.get("action") == "skip"
        and r.get("job_pending") is False
        and all(
            isinstance(v, str) and v.strip()
            for v in (r.get("dataset_key"), r.get("job_id"), r.get("dataset_id"))
        )
        and r.get("errors") == []
        and not r.get("run_id")
        and not r.get("review_reasons")
        and isinstance(r.get("messages"), list)
        and all(
            isinstance(m, dict) and m.get("severity") == "info" for m in r["messages"]
        )
    }
    return (
        len(completed) == len(datasets)
        and completed == {d["key"] for d in datasets}
        and completed.issuperset(published_keys)
    )


def overwrite(
    *,
    manifest: dict[str, Any] | None,
    response: dict[str, Any] | None,
    names: dict[str, str],
    map_entry: dict[str, Any],
    published_keys: list[str],
    styling: str,
    map_name: str = "",
) -> Overwrite | None:
    """What publishing `manifest` could replace, or None when nothing is at risk.

    `response` is the dry run of `manifest`. `map_entry` records the linked map
    or is empty for an unlinked map. `map_name` is the linked map's name on the
    server. `published_keys` are the dataset keys the project published there.
    """
    manifest = manifest or {}
    response = response or {}
    results = [r for r in response.get("results") or () if isinstance(r, dict)]
    edited = [
        str(m.get("message") or "")
        for r in results
        for m in r.get("messages") or ()
        if isinstance(m, dict)
        and m.get("code") == EDITED_SINCE_PUBLISH
        and m.get("severity") != "info"
    ]
    maps = [m for m in response.get("maps") or () if isinstance(m, dict)]
    sent = [m for m in manifest.get("maps") or () if isinstance(m, dict)]
    map_key = sent[0].get("key") if sent else None
    map_id = updated_map_id(response, map_key)
    if map_id and map_id != map_entry.get("map_id"):
        # A lost reply leaves the original linked, so its name cannot identify the copy.
        map_entry = {"map_id": map_id}
        map_name = map_id
    replaces_map = bool(map_entry.get("map_id")) and bool(map_layers(manifest))
    updated = updated_keys(response)
    # Apply compares with the latest job under each key. Another publish
    # can supersede a completed skip or a review hold after Analyze.
    skipped = [
        str(r["dataset_key"])
        for r in results
        if r.get("action") in ("skip", "blocked") and r.get("dataset_key")
    ]
    if not (replaces_map or published_keys or updated or skipped or edited):
        return None
    found = Overwrite(edited=edited, styling=styling if replaces_map else "")
    if sent and not replaces_map:
        found.created_map = str(sent[0].get("name") or "")
    if replaces_map:
        name = str(sent[0].get("name") or "")
        found.map_name = map_name or str(map_entry.get("name") or "") or name
        found.new_name = name if name != found.map_name else ""
    keys = updated if results else published_keys
    found.datasets = [names.get(key, key) for key in keys]
    new_map = (
        not map_entry
        and response.get("accepted") is True
        and response.get("dry_run") is True
        and len(sent) == len(maps) == 1
        and response.get("maps") == maps
        and bool(map_key)
        and maps[0].get("map_key") == map_key
        and maps[0].get("action") == "create"
        and maps[0].get("map_id") is None
    )
    found.changes = changes(manifest, results, maps, names, map_entry, new_map=new_map)
    if (
        new_map
        and _all_unchanged(manifest, response, published_keys)
        and found.created_map
        and not maps[0].get("errors")
        and isinstance(maps[0].get("messages"), list)
        and all(
            isinstance(m, dict) and m.get("severity") in ("info", "warning")
            for m in maps[0]["messages"]
        )
        and not any(kind == REMOVED for kind, _ in found.changes)
    ):
        found.reused = [names.get(d["key"], d["key"]) for d in manifest["datasets"]]
    else:
        found.skipped = [names.get(key, key) for key in skipped]
    return found


def changes(
    manifest, results, maps, names, map_entry, *, new_map=False
) -> list[tuple[str, str]]:
    """(kind, name) for each layer added, removed, restyled or moved and data
    changed."""
    found: list[tuple[str, str]] = []
    for result in results:
        key = str(result.get("dataset_key") or "")
        action = result.get("action")
        if action == "update":
            found.append((REPLACED, names.get(key, key)))
        elif action == "create":
            found.append((NEW, names.get(key, key)))
    before = map_entry.get("layers") if map_entry.get("map_id") else None
    if not isinstance(before, dict):
        before = None
    current = {layer["key"]: layer for layer in map_layers(manifest)}
    removed: dict[str, str] = {}
    for result in maps:
        for message in result.get("messages") or ():
            if isinstance(message, dict) and message.get("code") == REMOVED_LAYER:
                key = str(message.get("layer") or "")
                removed[key] = _name(before, key) or str(message.get("message") or key)
        for layer in result.get("removed_layers") or ():
            if isinstance(layer, dict) and layer.get("key"):
                removed.setdefault(layer["key"], _name(before, layer["key"]))
    if new_map and not removed:
        before = {}
    if before is not None:
        for key, layer in current.items():
            if key not in before:
                found.append((ADDED, names.get(key, key)))
            elif before[key].get("style") != style_print(layer):
                found.append((RESTYLED, names.get(key, key)))
        for key in before:
            if key not in current:
                removed.setdefault(key, _name(before, key))
        # The record lists the layers in the order they were sent, top first.
        kept_before = [key for key in before if key in current]
        kept_now = [key for key in current if key in before]
        found += [
            (MOVED, names.get(key, key))
            for key, was in zip(kept_now, kept_before)
            if key != was
        ]
    found += [(REMOVED, name or key) for key, name in removed.items()]
    return found


def _name(before, key) -> str:
    if isinstance(before, dict) and isinstance(before.get(key), dict):
        return str(before[key].get("name") or "")
    return ""
