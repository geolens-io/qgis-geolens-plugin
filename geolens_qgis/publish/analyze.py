"""Analyze: the checks a publish runs before anything is written to GeoLens.

Client checks read the server's capabilities and the export plan. The server
half is a dry run of the publish manifest, whose coded messages are shown as
the server wrote them. Codes the server never sends (A001, A002, A010, A012,
A013, A030 to A036, A055, A060, A061, A080) are raised here only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from ..client import GeoLensError
from ..i18n import tr
from .style.loss import analyze_code

ERROR = "error"
WARNING = "warning"
INFO = "info"

FIX_CONNECTION = "connection"
FIX_LAYER = "layer_properties"
FIX_SYNC = "sync"
FIX_SHARING = "sharing"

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
        "A010": tr("The exported file is larger than the server accepts."),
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
        "A010": tr("Filter features, simplify, or ask the admin"),
        "A030": tr("Remove it, or accept the skip"),
        "A031": tr("Remove it, or accept the skip"),
    }
    return [
        Message(
            issue.code,
            issue.severity,
            texts.get(issue.code, issue.message),
            layer=issue.layer_name,
            layer_id=issue.layer_id,
            fix=fixes.get(issue.code, ""),
            action=FIX_LAYER if issue.code in fixes else "",
        )
        for issue in issues
    ]


def loss_messages(items: Iterable[dict], layer_name: str, layer_id: str) -> list:
    """One row per styling loss item."""
    found = []
    for item in items:
        code = analyze_code(item["kind"], item.get("path", ""))
        detail = f" ({item['detail']})" if item.get("detail") else ""
        text = (
            tr("The renderer isn't supported, so a single symbol is published.")
            if code == "A061"
            else tr("Styling will be simplified: {kind}{detail}.").format(
                kind=item["kind"], detail=detail
            )
        )
        found.append(
            Message(
                code,
                WARNING,
                text,
                layer=layer_name,
                layer_id=layer_id,
                fix=tr("Change the renderer, or accept"),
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
    if status == 413:
        return Message(
            "A010", ERROR, tr("The exported file is larger than the server accepts.")
        )
    text = str(error) if isinstance(error, GeoLensError) else repr(error)
    return Message("A099", ERROR, text)


def _server_message(raw: Any, layer: str, key: str = "") -> Message | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("code"), str):
        return None
    severity = raw.get("severity")
    return Message(
        raw["code"],
        severity if severity in (ERROR, WARNING, INFO) else ERROR,
        str(raw.get("message") or ""),
        layer=layer,
        fix=str(raw.get("fix") or ""),
        action=FIX_SHARING if raw["code"] in ("A020", "A056", "A057") else "",
        key=key,
    )


def server_messages(
    response: dict[str, Any],
    names: dict[str, str],
) -> list[Message]:
    """The dry run's coded messages, with the layer names `names` maps keys to.

    An entry or map refused without a coded error gets one `A099` row with
    the server's text.
    """
    found: list[Message] = []
    for result in response.get("results") or ():
        if not isinstance(result, dict):
            continue
        key = str(result.get("dataset_key") or "")
        layer = names.get(key, key)
        rows = [
            message
            for raw in result.get("messages") or ()
            if (message := _server_message(raw, layer, key))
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
            message = _server_message(raw, names.get(key, key or ""), key or "")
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


def compare(response: dict[str, Any]) -> dict[str, str]:
    """What the dry run says each dataset key and the map would do."""
    words = {
        "create": tr("new"),
        "update": tr("replace"),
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
