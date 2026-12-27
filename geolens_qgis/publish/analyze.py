"""Analyze: the checks a publish runs before anything is written to GeoLens.

Client checks read the server's capabilities and the export plan. The server
half is a dry run of the publish manifest, whose coded messages are shown as
the server wrote them. Codes the server never sends (A001, A002, A010, A012,
A013, A030, A031, A034, A035, A036, A051, A055, A060, A061, A080) are raised
here only; A003 and A032 are raised here too, before a request, with the
meaning the server gives them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from qgis.PyQt.QtCore import QLocale

from ..client import GeoLensError
from ..i18n import tr
from .style.loss import analyze_code

ERROR = "error"
WARNING = "warning"
INFO = "info"
# A part of the map (view, basemap or bookmarks) edited in GeoLens that the
# publish kept while applying the rest: information, never a stop.
KEPT_PART = "A075"
REMOVED_LAYER = "A059"
NOT_OWNED = "A050"
RASTER_NOT_REPLACED = "A054"
# A dataset entry without the status a new dataset needs. The plugin leaves it
# out only for a dataset it updates, so that dataset was deleted meanwhile.
STATUS_MISSING = "A021"

FIX_CONNECTION = "connection"
FIX_LAYER = "layer_properties"
FIX_SYNC = "sync"
FIX_SHARING = "sharing"
FIX_AS_NEW = "layer_as_new"
FIX_MAP_AS_NEW = "map_as_new"

MIN_SERVER_VERSION = (1, 35, 0)
# From this version an update may leave `publication` out and keep the status.
PUBLICATION_OPTIONAL_FROM = (1, 37, 0)
# The first version whose legend lists a class for each rule of a colour `case`.
RULE_LEGENDS_FROM = (1, 37, 0)
PUBLISH_SCOPES = {"publish", "full"}
MAX_DATASETS = 100
MAX_MAP_LAYERS = 200


@dataclass(frozen=True)
class Message:
    code: str
    severity: str
    message: str
    layer: str = ""
    layer_id: str = ""
    fix: str = ""
    # One of the FIX_* names, for a fix the plugin can run itself.
    action: str = ""
    # Map layer key, for messages about a layer the server reports by key.
    key: str = ""


def version_tuple(text: Any) -> tuple[int, ...]:
    """`"1.36.0"` as `(1, 36, 0)`; anything unreadable as `()`."""
    numbers = re.findall(r"\d+", str(text or "").split("-", 1)[0].split("+", 1)[0])
    return tuple(int(number) for number in numbers[:3])


def intent(document: dict[str, Any]) -> str:
    """The workflow status a new dataset is published with.

    The last status, unless the server requires metadata to publish, when the
    first one leaves the owner to complete it in GeoLens.
    """
    order = [s for s in document.get("status_order") or () if isinstance(s, str)]
    flags = document.get("flags") or {}
    if not order:
        return "published"
    return order[0] if flags.get("require_metadata_for_publish") else order[-1]


def connection_checks(document: dict[str, Any], *, map_publish: bool) -> list[Message]:
    """What the capabilities say about publishing with this connection."""
    found: list[Message] = []
    version = version_tuple((document.get("server") or {}).get("version"))
    contract = document.get("publish_contract")
    if not isinstance(contract, int) or contract < 2 or version < MIN_SERVER_VERSION:
        found.append(
            Message(
                "A080",
                ERROR,
                tr(
                    "This GeoLens server is too old to publish to. Version "
                    "1.35.0 or later is needed."
                ),
                fix=tr("Upgrade GeoLens"),
            )
        )
        return found
    me = document.get("me")
    if not isinstance(me, dict):
        found.append(
            Message(
                "A001",
                ERROR,
                tr(
                    "Not connected. Publishing needs an API key or a QGIS "
                    "authentication configuration."
                ),
                fix=tr("Connect with an API key"),
                action=FIX_CONNECTION,
            )
        )
        return found
    key = me.get("key") if isinstance(me.get("key"), dict) else None
    if key is not None and key.get("scope") not in PUBLISH_SCOPES:
        found.append(
            Message(
                "A002",
                ERROR,
                tr("This API key's scope can't publish."),
                fix=tr("Create a key with the Publish scope in Settings > API keys"),
                action=FIX_CONNECTION,
            )
        )
    permissions = set(me.get("permissions") or ())
    if "upload" not in permissions:
        found.append(
            Message(
                "A003",
                ERROR,
                tr("Your GeoLens account doesn't have the upload permission."),
                fix=tr("Ask an admin"),
            )
        )
    if map_publish and "edit_metadata" not in permissions:
        found.append(
            Message(
                "A003",
                ERROR,
                tr("Publishing a map needs the edit_metadata permission."),
                fix=tr("Ask an admin"),
            )
        )
    return found


def public_refused(document: dict[str, Any]) -> str:
    """Why Everyone can't be chosen with this connection, or ""."""
    flags = document.get("flags") or {}
    me = document.get("me") or {}
    key = me.get("key") if isinstance(me.get("key"), dict) else None
    if key is not None and key.get("scope") == "publish":
        return tr("A Publish API key can't make anything public.")
    if flags.get("restrict_public_visibility") and "manage_settings" not in set(
        me.get("permissions") or ()
    ):
        return tr("This GeoLens server lets only admins make items public.")
    return ""


def issue_messages(issues: Iterable[Any]) -> list[Message]:
    """The export plan's issues as Analyze rows."""
    texts = {
        "A030": tr("This layer can't be published and will be skipped."),
        "A031": tr("This layer is empty and will be skipped."),
        "A032": tr(
            "Table without geometry: published as a table, not shown on the map."
        ),
        "A034": tr(
            "Loaded from this GeoLens, so the map references its dataset and "
            "nothing is uploaded."
        ),
    }
    fixes = {
        "A030": tr("Remove it, or accept the skip"),
        "A031": tr("Remove it, or accept the skip"),
    }

    def text(issue):
        if issue.has_sidecars:
            return tr("This GeoTIFF will be skipped because it has sidecar files.")
        if issue.code == "A010":
            size = QLocale().formattedDataSize
            return tr(
                "The file to upload is {size}. The server accepts {limit} at most."
            ).format(size=size(issue.size), limit=size(issue.limit))
        return texts.get(issue.code, issue.message)

    def fix(issue):
        if issue.has_sidecars:
            return tr("Export a self-contained GeoTIFF and use that copy")
        if issue.code == "A010" and issue.is_raster:
            return tr(
                "Clip, compress or resample the raster, or ask an admin to raise "
                "the limit"
            )
        if issue.code == "A010":
            return tr(
                "Filter or simplify the features, or ask an admin to raise the limit"
            )
        return fixes.get(issue.code, "")

    return [
        Message(
            issue.code,
            issue.severity,
            text(issue),
            layer=issue.layer_name,
            layer_id=issue.layer_id,
            fix=fix(issue),
            action=FIX_LAYER if issue.code in fixes or issue.code == "A010" else "",
        )
        for issue in issues
    ]


def _loss_fix(kind: str, path: str) -> str:
    if kind == "label_style" and path.endswith(".labeling.fieldName"):
        return tr("Label with a field, or accept")
    if kind == "label_style" and path.endswith(".labeling.fieldName.length"):
        return tr("Choose a field with a shorter name, or accept")
    if kind == "label_style" and path.endswith(".labeling.scaleVisibility"):
        return tr("Adjust the label scale range, or accept")
    if kind == "basemap" and path.endswith(".display"):
        return tr("Reset these settings in QGIS, or accept")
    fixes = {
        "label_style": tr("Accept, or restyle the layer in GeoLens"),
        "nested_group": tr("Move the layer into a top-level group, or accept"),
        "basemap": tr("Use a basemap this server offers, or accept"),
        "raster_style": tr("Accept, or restyle the layer in GeoLens"),
    }
    return fixes.get(kind, tr("Change the renderer, or accept"))


def kind_text(kind: str) -> str:
    """What a loss of `kind` is about, in the words of the dialog."""
    names = {
        "symbol_style": tr("symbols"),
        "rule_style": tr("styling rules"),
        "computed_fields": tr("calculated fields"),
        "excluded_field": tr("fields in popups"),
        "filter_not_representable": tr("filters"),
        "scale_range_clamped": tr("visible scale range"),
        "label_style": tr("labels"),
        "raster_style": tr("raster display"),
        "nested_group": tr("nested groups"),
        "basemap": tr("basemap"),
        "external_layer": tr("not published"),
        "unsupported_layer": tr("not published"),
        "non_spatial_layer": tr("table, not shown on the map"),
    }
    return names.get(kind, tr("layer display"))


def detail_text(kind: str, detail: str) -> str:
    """`detail` as the user reads it."""
    units = {
        "MapUnits kept as pixels": tr("map units treated as pixels"),
        "MetersInMapUnits kept as pixels": tr("metres treated as pixels"),
        "Percentage kept as pixels": tr("percentages treated as pixels"),
    }
    return units.get(detail, detail)


def joined_details(items) -> str:
    """The details of the same kind of loss, each once."""
    found = [detail_text(i["kind"], i["detail"]) for i in items if i.get("detail")]
    return "; ".join(dict.fromkeys(found))


def by_kind(items, key=lambda item: item["kind"]) -> list[list[dict[str, Any]]]:
    """`items` gathered by `key`, in the order each first occurs."""
    found: dict[Any, list[dict[str, Any]]] = {}
    for item in items:
        found.setdefault(key(item), []).append(item)
    return list(found.values())


def note_items(name: str, items) -> list[dict[str, Any]]:
    """One line of the map's notes for each kind of loss of the layer `name`."""
    found = []
    for same in by_kind(items):
        item = {"path": name, "kind": kind_text(same[0]["kind"])}
        detail = joined_details(same)
        if detail:
            item["detail"] = detail
        found.append(item)
    return found


def _loss_text(code: str, kind: str, detail: str) -> str:
    if code == "A061":
        return tr("The renderer isn't supported, so a single symbol is published.")
    if kind in {"basemap", "nested_group"} and detail:
        return detail
    if kind == "label_style" and detail:
        return tr("GeoLens can't keep these label settings ({detail}).").format(
            detail=detail
        )
    if kind == "raster_style" and detail:
        return tr(
            "GeoLens will use its default raster style and drop these settings "
            "({detail})."
        ).format(detail=detail)
    return tr("Styling will be simplified: {kind}{detail}.").format(
        kind=kind_text(kind),
        detail=f" ({detail})" if detail else "",
    )


def loss_messages(items: Iterable[dict], layer_name: str, layer_id: str) -> list:
    """One row for each problem of the layer, with all its details."""

    def problem(item):
        kind, path = item["kind"], item.get("path", "")
        return analyze_code(kind, path), kind, _loss_fix(kind, path)

    found = []
    for same in by_kind(items, problem):
        code, kind, fix = problem(same[0])
        found.append(
            Message(
                code,
                WARNING,
                _loss_text(code, kind, joined_details(same)),
                layer=layer_name,
                layer_id=layer_id,
                fix=fix,
                action=FIX_LAYER,
            )
        )
    return found


def error_message(error: Exception) -> Message:
    """A failed request as an Analyze row."""
    status = getattr(error, "status", None)
    code = getattr(error, "code", "")
    if status == 401:
        return Message(
            "A001",
            ERROR,
            tr("GeoLens didn't accept the credentials."),
            fix=tr("Connect with an API key"),
            action=FIX_CONNECTION,
        )
    if status == 403 and code == "api_key_scope":
        return Message(
            "A002",
            ERROR,
            tr("This API key's scope can't publish."),
            fix=tr("Create a key with the Publish scope in Settings > API keys"),
            action=FIX_CONNECTION,
        )
    if status == 403:
        return Message(
            "A003",
            ERROR,
            tr("Your GeoLens account doesn't have the upload permission."),
            fix=tr("Ask an admin"),
        )
    if status == 413 or (status == 422 and code == "file_size_exceeded"):
        return Message(
            "A010",
            ERROR,
            tr("The exported file is larger than the server accepts."),
            fix=tr("Publish less data, or ask an admin to raise the limit"),
        )
    if code == "not_geolens":
        return Message(
            "A099",
            ERROR,
            tr("The answer from this address isn't GeoLens's. Check the server URL."),
            fix=tr("Check the connection"),
            action=FIX_CONNECTION,
        )
    text = str(error) if isinstance(error, GeoLensError) else repr(error)
    return Message("A099", ERROR, text)


def _server_message(
    raw: Any, layer: str, key: str = "", layer_id: str = "", is_map: bool = False
) -> Message | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("code"), str):
        return None
    severity = raw.get("severity")
    if raw["code"] == KEPT_PART:
        severity = INFO
    if raw["code"] == STATUS_MISSING:
        return Message(
            STATUS_MISSING,
            ERROR,
            tr("This layer's dataset was deleted in GeoLens after Analyze."),
            layer=layer,
            fix=tr("Run Analyze again to publish it as a new dataset."),
            key=key,
            layer_id=layer_id,
        )
    if is_map and raw["code"] == NOT_OWNED:
        return Message(
            NOT_OWNED,
            ERROR,
            str(raw.get("message") or ""),
            fix=tr("Publish as a new map"),
            action=FIX_MAP_AS_NEW,
        )
    if not is_map and layer_id and raw["code"] in (NOT_OWNED, RASTER_NOT_REPLACED):
        return Message(
            raw["code"],
            ERROR,
            str(raw.get("message") or ""),
            layer=layer,
            layer_id=layer_id,
            fix=tr("Publish this layer as a new dataset"),
            action=FIX_AS_NEW,
            key=key,
        )
    return Message(
        raw["code"],
        severity if severity in (ERROR, WARNING, INFO) else ERROR,
        str(raw.get("message") or ""),
        layer=layer,
        layer_id=layer_id,
        fix=str(raw.get("fix") or ""),
        action=FIX_SHARING if raw["code"] in ("A020", "A056", "A057") else "",
        key=key,
    )


def server_messages(
    response: dict[str, Any],
    names: dict[str, str],
    layer_ids: dict[str, str] | None = None,
) -> list[Message]:
    """The dry run's coded messages, with the layer names `names` maps keys to
    and the project layers `layer_ids` maps them to.

    An entry or map refused without a coded error gets one `A099` row with
    the server's text.
    """
    found: list[Message] = []
    layer_ids = layer_ids or {}
    for result in response.get("results") or ():
        if not isinstance(result, dict):
            continue
        key = str(result.get("dataset_key") or "")
        layer = names.get(key, key)
        rows = [
            message
            for raw in result.get("messages") or ()
            if (message := _server_message(raw, layer, key, layer_ids.get(key, "")))
        ]
        if result.get("action") == "error" and not any(
            row.severity == ERROR for row in rows
        ):
            texts = [str(e) for e in result.get("errors") or () if e]
            rows.append(
                Message(
                    "A099",
                    ERROR,
                    "; ".join(texts) or str(result.get("message") or ""),
                    layer=layer,
                    key=key,
                )
            )
        if result.get("action") == "blocked":
            reasons = ", ".join(str(r) for r in result.get("review_reasons") or ())
            rows.append(
                Message(
                    "A051",
                    WARNING,
                    tr("Replacing this data needs review: {reasons}").format(
                        reasons=reasons
                    ),
                    layer=layer,
                    key=key,
                )
            )
        found.extend(rows)
    for result in response.get("maps") or ():
        if not isinstance(result, dict):
            continue
        rows = []
        for raw in result.get("messages") or ():
            key = raw.get("layer") if isinstance(raw, dict) else None
            message = _server_message(
                raw,
                names.get(key, key or ""),
                key or "",
                layer_ids.get(key, ""),
                is_map=True,
            )
            if message:
                rows.append(message)
        if result.get("action") == "error" and not any(
            row.severity == ERROR for row in rows
        ):
            texts = [str(e) for e in result.get("errors") or () if e]
            reason = "; ".join(texts) or str(result.get("message") or "")
            rows.append(
                Message("A099", ERROR, reason or tr("GeoLens refused the map."), key="")
            )
        found.extend(rows)
    return found


def explain_removals(
    rows: list[Message], left_out: dict[str, tuple[str, str]]
) -> list[Message]:
    """`rows` with the server's removal rows reworded for `left_out`, the
    (name, id) of each unticked layer by manifest key."""
    return [
        (
            Message(
                row.code,
                row.severity,
                tr(
                    "This layer isn't ticked under Include in map, so it leaves the "
                    "map. Its dataset and sharing in GeoLens stay as they are."
                ),
                layer=left_out[row.key][0],
                layer_id=left_out[row.key][1],
                key=row.key,
            )
            if row.code == REMOVED_LAYER and row.key in left_out
            else row
        )
        for row in rows
    ]


def explain_gone(
    rows: list[Message], response: dict[str, Any], gone: dict[str, tuple[str, str]]
) -> list[Message]:
    """`rows` with what the dry run's `response` says became of each dataset
    that answered 404: created again when it was deleted, refused when it only
    is hidden. `gone` holds the layer's (name, id) by manifest key."""
    found = [
        (
            Message(
                row.code,
                row.severity,
                tr(
                    "This layer's dataset is still in GeoLens, but it belongs to "
                    "someone else now, so nothing replaces it and no copy is made."
                ),
                layer=gone[row.key][0],
                layer_id=gone[row.key][1],
                fix=row.fix,
                action=row.action,
                key=row.key,
            )
            if row.code == NOT_OWNED and row.key in gone
            else row
        )
        for row in rows
    ]
    for result in response.get("results") or ():
        key = result.get("dataset_key") if isinstance(result, dict) else None
        if key in gone and result.get("action") == "create":
            found.append(
                Message(
                    "A035",
                    WARNING,
                    tr(
                        "The dataset this layer was published to no longer exists "
                        "in GeoLens, so the layer is published as a new dataset."
                    ),
                    layer=gone[key][0],
                    layer_id=gone[key][1],
                    key=key,
                )
            )
    return found


def new_map_messages(response: dict[str, Any]) -> list[Message]:
    """The row for a dry run that creates the map the project published before."""
    if not any(
        isinstance(result, dict) and result.get("action") == "create"
        for result in response.get("maps") or ()
    ):
        return []
    return [
        Message(
            "A035",
            WARNING,
            tr(
                "The map this project was published to no longer exists in GeoLens, "
                "so this publish makes a new one."
            ),
        )
    ]


def compare(response: dict[str, Any]) -> dict[str, str]:
    """What the dry run says each dataset key and the map would do."""
    words = {
        "create": tr("new"),
        "update": tr("update"),
        "skip": tr("unchanged"),
        "blocked": tr("held for review"),
        "error": tr("refused"),
    }
    found = {}
    for result in response.get("results") or ():
        if isinstance(result, dict) and result.get("dataset_key"):
            found[result["dataset_key"]] = words.get(result.get("action"), "")
    for result in response.get("maps") or ():
        if isinstance(result, dict) and result.get("map_key"):
            found[result["map_key"]] = words.get(result.get("action"), "")
    return found


def blocks_publish(messages: Iterable[Message]) -> bool:
    return any(message.severity == ERROR for message in messages)
