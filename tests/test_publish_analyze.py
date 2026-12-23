"""Analyze's client checks and its reading of a dry run, without QGIS."""

from pathlib import Path
from xml.etree import ElementTree

import pytest

pytest.importorskip("qgis.PyQt.QtCore", exc_type=ImportError)

from geolens_qgis.client import GeoLensError  # noqa: E402
from geolens_qgis.publish import analyze  # noqa: E402


def document(
    version="1.36.0", scope="publish", permissions=("upload", "edit_metadata"), **flags
):
    return {
        "server": {"version": version},
        "publish_contract": 2,
        "flags": flags,
        "status_order": ["draft", "ready", "published"],
        "me": {"permissions": list(permissions), "key": {"scope": scope}},
    }


def codes(rows):
    return [row.code for row in rows]


@pytest.mark.parametrize("version", ["1.34.2", "1.6.1", ""])
def test_servers_before_1_35_are_too_old(version):
    assert codes(analyze.connection_checks(document(version), map_publish=True)) == [
        "A080"
    ]


def test_a_server_without_publish_contract_2_is_too_old():
    old = document()
    del old["publish_contract"]
    assert codes(analyze.connection_checks(old, map_publish=False)) == ["A080"]


def test_anonymous_capabilities_mean_not_connected():
    anonymous = document()
    del anonymous["me"]
    assert codes(analyze.connection_checks(anonymous, map_publish=False)) == ["A001"]


def test_a_read_only_key_cannot_publish():
    rows = analyze.connection_checks(document(scope="read_only"), map_publish=False)
    assert codes(rows) == ["A002"]


def test_a_map_needs_edit_metadata():
    rows = analyze.connection_checks(
        document(permissions=("upload",)), map_publish=True
    )
    assert codes(rows) == ["A003"]
    assert (
        analyze.connection_checks(document(permissions=("upload",)), map_publish=False)
        == []
    )


def test_everyone_is_refused_to_a_publish_key_and_on_restricted_servers():
    assert analyze.public_refused(document(scope="publish"))
    assert not analyze.public_refused(document(scope="full"))
    assert analyze.public_refused(
        document(scope="full", restrict_public_visibility=True)
    )
    admin = document(
        scope="full",
        permissions=("upload", "manage_settings"),
        restrict_public_visibility=True,
    )
    assert not analyze.public_refused(admin)


def test_intent_is_the_last_status_unless_metadata_is_required():
    assert analyze.intent(document()) == "published"
    assert analyze.intent(document(require_metadata_for_publish=True)) == "draft"


@pytest.mark.parametrize(
    "status, code, expected",
    [
        (401, "", "A001"),
        (403, "api_key_scope", "A002"),
        (403, "", "A003"),
        (413, "", "A010"),
        (422, "file_size_exceeded", "A010"),
        (422, "", "A099"),
        (500, "", "A099"),
    ],
)
def test_http_refusals_map_to_codes(status, code, expected):
    error = GeoLensError(f"GeoLens request failed (HTTP {status})", status, code)
    assert analyze.error_message(error).code == expected


def test_server_messages_keep_the_servers_text_and_name_the_layer():
    response = {
        "results": [
            {
                "dataset_key": "k1",
                "action": "update",
                "messages": [
                    {
                        "code": "A053",
                        "severity": "warning",
                        "message": "Features in Parks were edited in GeoLens.",
                        "fix": "Publish as new, or continue.",
                    }
                ],
            }
        ],
        "maps": [
            {
                "map_key": "m",
                "action": "update",
                "messages": [
                    {
                        "code": "A059",
                        "severity": "info",
                        "message": "gone",
                        "layer": "k2",
                    },
                    {"code": "A059", "severity": "info", "message": "x", "layer": "k3"},
                ],
            }
        ],
    }
    rows = analyze.server_messages(
        response, {"k1": "Parks", "k2": "Trails", "k3": "Roads"}
    )
    assert [(r.code, r.layer, r.message) for r in rows] == [
        ("A053", "Parks", "Features in Parks were edited in GeoLens."),
        ("A059", "Trails", "gone"),
        ("A059", "Roads", "x"),
    ]


def test_an_uncoded_refusal_shows_as_a099_with_the_servers_text():
    response = {
        "results": [
            {
                "dataset_key": "k1",
                "action": "error",
                "errors": ["dataset_busy"],
                "messages": None,
            }
        ]
    }
    (row,) = analyze.server_messages(response, {"k1": "Parks"})
    assert (row.code, row.severity, row.message) == ("A099", "error", "dataset_busy")


def test_a_coded_error_is_not_doubled():
    response = {
        "results": [
            {
                "dataset_key": "k1",
                "action": "error",
                "errors": ["The key belongs to another owner."],
                "messages": [{"code": "A050", "severity": "error", "message": "No."}],
            }
        ]
    }
    assert codes(analyze.server_messages(response, {})) == ["A050"]


def test_a_held_entry_reports_a051_with_its_reasons():
    response = {
        "results": [
            {
                "dataset_key": "k1",
                "action": "blocked",
                "review_reasons": ["column removed: ACRES"],
            }
        ]
    }
    (row,) = analyze.server_messages(response, {})
    assert row.code == "A051"
    assert "column removed: ACRES" in row.message


def test_compare_reads_actions_as_the_dialog_words_them():
    response = {
        "results": [
            {"dataset_key": "a", "action": "create"},
            {"dataset_key": "b", "action": "update"},
            {"dataset_key": "c", "action": "skip"},
        ],
        "maps": [{"map_key": "m", "action": "update"}],
    }
    assert analyze.compare(response) == {
        "a": "new",
        "b": "replace",
        "c": "unchanged",
        "m": "replace",
    }


def test_an_uncoded_map_refusal_keeps_the_servers_reason():
    response = {"maps": [{"action": "error", "errors": ["map_busy"]}]}
    (row,) = analyze.server_messages(response, {})
    assert row.code == "A099" and "map_busy" in row.message
    (row,) = analyze.server_messages({"maps": [{"action": "error"}]}, {})
    assert row.message == "GeoLens refused the map."


def test_only_expression_labels_suggest_labelling_with_a_field():
    items = [
        {
            "path": "layers[0].style.labeling.fieldName",
            "kind": "label_style",
            "detail": "labels built from an expression are not published",
        },
        {"path": "layers[0].style.labeling", "kind": "label_style", "detail": "x"},
    ]
    rows = analyze.loss_messages(items, "parks", "layer-1")
    assert [row.fix for row in rows] == [
        "Label with a field, or accept",
        "Accept, or restyle the layer in GeoLens",
    ]


def test_analyze_names_the_changes_without_showing_internal_loss_kinds():
    items = [
        {
            "kind": "label_style",
            "path": "layers[0].style.labeling.format.buffer",
            "detail": "halo width limited to 20 pixels",
        },
        {
            "kind": "raster_style",
            "path": "layers[0].style.renderer",
            "detail": "band combination 3,2,1, brightness, contrast or gamma",
        },
        {
            "kind": "nested_group",
            "path": "layers[0].group",
            "detail": 'group "Trails" is folded into folder "Parks"',
        },
    ]
    rows = analyze.loss_messages(items, "Paths", "layer-1")
    assert codes(rows) == ["A060", "A060", "A060"]
    for row, item in zip(rows, items):
        assert item["kind"] not in row.message
        assert row.action == analyze.FIX_LAYER and row.layer_id == "layer-1"
    label, raster, group = [row.message for row in rows]
    assert "halo" in label.lower() and "20 pixels" in label
    assert "3,2,1" in raster and "brightness, contrast or gamma" in raster
    assert "Trails" in group and "Parks" in group


@pytest.mark.parametrize(
    "where, detail, suggestion",
    [
        (
            "fieldName.length",
            "field name exceeds 255 characters, labels omitted",
            "Choose a field with a shorter name, or accept",
        ),
        (
            "scaleVisibility",
            "no visible zoom range for labels",
            "Adjust the label scale range, or accept",
        ),
    ],
)
def test_label_suggestions_match_the_reason_labels_are_missing(
    where, detail, suggestion
):
    item = {
        "kind": "label_style",
        "path": f"layers[0].style.labeling.{where}",
        "detail": detail,
    }
    (row,) = analyze.loss_messages([item], "Paths", "layer-1")
    assert detail in row.message and row.fix == suggestion


def test_analyze_keeps_translated_settings_and_translates_map_units(monkeypatch):
    catalog = Path(__file__).parents[1] / "geolens_qgis" / "i18n" / "geolens_es.ts"
    translations = {
        message.findtext("source"): message.findtext("translation")
        for message in ElementTree.parse(catalog).iter("message")
    }
    monkeypatch.setattr(analyze, "tr", translations.__getitem__)
    items = [
        {
            "kind": "label_style",
            "path": "layers[0].style.labeling.format.size",
            "detail": "MapUnits kept as pixels",
        },
        {
            "kind": "raster_style",
            "path": "layers[1].style.renderer",
            "detail": "banda 1 en escala de grises",
        },
    ]
    label, raster = analyze.loss_messages(items, "Paths", "layer-1")
    assert "unidades del mapa" in label.message and "píxeles" in label.message
    assert "estilo ráster predeterminado" in raster.message
    assert "banda 1 en escala de grises" in raster.message
