"""Loss items: what a style conversion could not carry over to GeoLens."""

from __future__ import annotations

from typing import Any

LOSS_KINDS = frozenset(
    {
        "symbol_style",
        "label_style",
        "rule_style",
        "raster_style",
        "computed_fields",
        "excluded_field",
        "filter_not_representable",
        "nested_group",
        "external_layer",
        "basemap",
        "unsupported_layer",
        "non_spatial_layer",
        "file_too_large",
        "scale_range_clamped",
    }
)

_ANALYZE_CODES = {
    "external_layer": "A030",
    "unsupported_layer": "A030",
    "non_spatial_layer": "A032",
    "file_too_large": "A010",
}


def analyze_code(kind: str, path: str = "") -> str:
    """Return the Analyze row code a loss item raises.

    A symbol-style loss at the layer's renderer is the unsupported-renderer
    fallback (A061); every other styling loss is A060.
    """
    if kind not in LOSS_KINDS:
        raise ValueError(f"unknown loss kind: {kind}")
    if kind == "symbol_style" and path.endswith(".renderer"):
        return "A061"
    return _ANALYZE_CODES.get(kind, "A060")


class LossLog:
    """Collects the loss items of one layer under a manifest path prefix."""

    def __init__(self, base_path: str, rule_legends: bool = False):
        self.base_path = base_path
        # Whether the server's legend lists a class for each colour rule.
        self.rule_legends = rule_legends
        self.items: list[dict[str, Any]] = []

    def add(self, kind: str, where: str, detail: str | None = None) -> None:
        if kind not in LOSS_KINDS:
            raise ValueError(f"unknown loss kind: {kind}")
        item = {"path": f"{self.base_path}.{where}", "kind": kind}
        if detail:
            item["detail"] = detail
        if item not in self.items:
            self.items.append(item)
