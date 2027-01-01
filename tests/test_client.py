import json
import unittest
from concurrent.futures import CancelledError
from http.client import IncompleteRead
from io import BytesIO
from threading import Event
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from geolens_qgis.client import (
    GeoLensError,
    GeoLensClient,
    feature_fingerprint,
    parse_dataset,
    parse_tile_scope,
    refresh_delay_seconds,
    same_origin,
    same_server,
    server_identity,
)


class Response:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self.body


class Recorder:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def __call__(self, request, timeout=0):
        self.requests.append(request)
        return Response(next(self.responses))


class Routes:
    """An opener answering by path; a missing path is a 404."""

    def __init__(self, bodies):
        self.bodies = bodies
        self.paths = []

    def __call__(self, request, timeout=0):
        path = urlparse(request.full_url).path
        self.paths.append(path)
        if path not in self.bodies:
            raise HTTPError(request.full_url, 404, "Not Found", {}, BytesIO(b"{}"))
        return Response(self.bodies[path])


class ClientTests(unittest.TestCase):
    def test_sends_identifying_user_agent(self):
        recorder = Recorder([{"features": []}])
        client = GeoLensClient("example.com", opener=recorder)
        client.search()
        agent = recorder.requests[0].get_header("User-agent")
        self.assertIsNotNone(agent)
        self.assertTrue(agent.startswith("qgis-geolens-plugin/"))
        self.assertNotIn("Python-urllib", agent)

    def test_normalizes_url_and_sends_api_key(self):
        recorder = Recorder([{"features": []}])
        client = GeoLensClient(" example.com/ ", "secret", recorder)
        self.assertEqual(client.search(), [])
        request = recorder.requests[0]
        self.assertEqual(request.get_header("X-api-key"), "secret")
        self.assertEqual(urlparse(request.full_url).netloc, "example.com")

    def test_capabilities_come_from_the_capabilities_endpoint(self):
        document = {"publish_contract": 2, "flags": {"enable_dataset_editing": True}}
        routes = Routes({"/api/capabilities": document})
        capabilities = GeoLensClient("example.com", opener=routes).capabilities()
        self.assertTrue(capabilities["dataset_editing"])
        self.assertEqual(capabilities["publish_contract"], 2)
        self.assertEqual(capabilities["document"], document)
        self.assertEqual(routes.paths, ["/api/capabilities"])

    def test_capabilities_fall_back_to_feature_flags_on_older_servers(self):
        routes = Routes(
            {"/api/settings/feature-flags/": {"enable_dataset_editing": True}}
        )
        capabilities = GeoLensClient("example.com", opener=routes).capabilities()
        self.assertTrue(capabilities["dataset_editing"])
        self.assertIsNone(capabilities["publish_contract"])
        self.assertEqual(
            routes.paths, ["/api/capabilities", "/api/settings/feature-flags/"]
        )

    def test_capabilities_without_either_endpoint_disable_editing(self):
        capabilities = GeoLensClient("example.com", opener=Routes({})).capabilities()
        self.assertFalse(capabilities["dataset_editing"])

    def test_parses_vector_and_raster_datasets(self):
        vector = parse_dataset(
            {
                "id": "roads",
                "properties": {
                    "title": "Roads",
                    "geometry_type": "LINESTRING",
                    "feature_count": 2,
                },
            }
        )
        raster = parse_dataset(
            {
                "id": "dem",
                "properties": {"record_type": "raster_dataset", "band_count": 1},
            }
        )
        self.assertEqual(vector.title, "Roads")
        self.assertFalse(vector.is_raster)
        self.assertTrue(raster.is_raster)

    def test_builds_signed_vector_tile_source(self):
        recorder = Recorder(
            [
                {
                    "kind": "vector",
                    "sig": "abc",
                    "exp": 42,
                    "scope": "roads",
                    "expires_in": 60,
                }
            ]
        )
        source = GeoLensClient("https://example.com", opener=recorder).tile_source(
            "id with space"
        )
        self.assertEqual(source["source_layer"], "data.roads")
        self.assertIn("/api/tiles/data.roads/{z}/{x}/{y}.pbf?", source["url"])
        self.assertEqual(parse_qs(urlparse(source["url"]).query)["sig"], ["abc"])
        self.assertIn("id%20with%20space", recorder.requests[0].full_url)

    def test_vector_tile_source_strips_partition_and_tenant_from_the_path(self):
        for scope, table in (
            ("roads:p3", "roads"),
            ("tenant_a:roads:p3", "roads"),
            ("roads", "roads"),
        ):
            with self.subTest(scope=scope):
                recorder = Recorder(
                    [{"kind": "vector", "sig": "abc", "exp": 42, "scope": scope}]
                )
                source = GeoLensClient(
                    "https://example.com", opener=recorder
                ).tile_source("d")
                url = urlparse(source["url"])
                query = parse_qs(url.query)
                self.assertEqual(
                    url.path, f"/api/tiles/data.{table}/{{z}}/{{x}}/{{y}}.pbf"
                )
                self.assertEqual(source["source_layer"], f"data.{table}")
                self.assertEqual(query["scope"], [scope])
                self.assertEqual(query.get("pv"), ["3"] if ":p3" in scope else None)

    def test_same_server_ignores_case_default_port_and_trailing_slash(self):
        for other in (
            "https://gis.example.org",
            "HTTPS://GIS.Example.org/",
            "https://gis.example.org:443",
        ):
            with self.subTest(other=other):
                self.assertTrue(same_server("https://gis.example.org", other))
        self.assertTrue(
            same_server("http://gis.example.org:80/geo/", "http://gis.example.org/geo")
        )

    def test_same_server_tells_servers_apart(self):
        for other in (
            "https://other.example.org",
            "http://gis.example.org",
            "https://gis.example.org:8443",
            "https://gis.example.org/other",
            "",
            "gis.example.org",
        ):
            with self.subTest(other=other):
                self.assertFalse(same_server("https://gis.example.org", other))
        self.assertFalse(same_server("", ""))

    def test_same_origin_ignores_paths_but_not_scheme_host_or_port(self):
        for other in (
            "HTTPS://GIS.Example.org:443/geolens/",
            "gis.example.org/other",
        ):
            with self.subTest(other=other):
                self.assertTrue(same_origin("https://gis.example.org", other))
        for other in (
            "http://gis.example.org",
            "https://gis.example.org:8443",
            "https://other.example.org",
            "",
            "https://[",
        ):
            with self.subTest(other=other):
                self.assertFalse(same_origin("https://gis.example.org", other))
        self.assertFalse(same_origin("", ""))
        self.assertFalse(same_server("https://[::1", "https://[::1"))

    def test_ipv6_hosts_and_ports_do_not_collapse_into_one_identity(self):
        self.assertNotEqual(
            server_identity("http://[::1]:8080"), server_identity("http://[::1:8080]")
        )
        self.assertEqual(server_identity("http://[::1]:8080"), "http://[::1]:8080")

    def test_parses_tile_scopes(self):
        self.assertEqual(parse_tile_scope("roads:p3"), ("roads", "3"))
        self.assertEqual(parse_tile_scope("t:roads:p12"), ("roads", "12"))
        self.assertEqual(parse_tile_scope("roads"), ("roads", None))

    def test_refresh_follows_each_tokens_lifetime(self):
        # Tokens last from 61 seconds to 16 minutes; a fixed interval would
        # let the shortest one expire before it is renewed.
        self.assertLess(refresh_delay_seconds(61), 61)
        self.assertLess(refresh_delay_seconds(900), 900)
        self.assertGreater(refresh_delay_seconds(960), refresh_delay_seconds(61))
        self.assertEqual(refresh_delay_seconds(None), 30)
        self.assertEqual(refresh_delay_seconds("junk"), 30)
        self.assertEqual(refresh_delay_seconds(5), 10)

    def test_raster_tile_source_keeps_signed_template_and_lifetime(self):
        recorder = Recorder(
            [
                {
                    "kind": "raster",
                    "tile_url": "/raster-tiles/d/tiles/{z}/{x}/{y}.png?sig=s&exp=9&pv=0",
                    "expires_in": 61,
                }
            ]
        )
        source = GeoLensClient("https://example.com", opener=recorder).tile_source("d")
        self.assertEqual(
            source["url"],
            "https://example.com/raster-tiles/d/tiles/{z}/{x}/{y}.png?sig=s&exp=9&pv=0",
        )
        self.assertEqual(source["expires_in"], 61)

    def test_follows_next_links_but_rebases_origin(self):
        recorder = Recorder(
            [
                {
                    "type": "FeatureCollection",
                    "features": [{"id": 1}],
                    "links": [
                        {
                            "rel": "next",
                            "href": "http://localhost:8080/api/items?page=2",
                        }
                    ],
                },
                {"type": "FeatureCollection", "features": [{"id": 2}], "links": []},
            ]
        )
        collection = GeoLensClient("https://example.com", opener=recorder).features(
            "roads", 2
        )
        self.assertEqual([item["id"] for item in collection["features"]], [1, 2])
        self.assertEqual(urlparse(recorder.requests[1].full_url).netloc, "example.com")

    def test_a_page_that_is_not_json_is_said_to_be_no_geolens(self):
        client = GeoLensClient(
            "https://example.com", opener=lambda *_, **__: BytesIO(b"<html></html>")
        )
        with self.assertRaises(GeoLensError) as raised:
            client.capabilities(strict=True)
        self.assertEqual(raised.exception.code, "not_geolens")
        self.assertIn("isn't GeoLens's", str(raised.exception))

    def test_versions_page_by_gid_up_to_the_layer_limit(self):
        recorder = Recorder(
            [
                {
                    "table_id": "7",
                    "rows": [{"gid": gid} for gid in range(2, 502)],
                    "feature_versions": [str(gid) for gid in range(2, 502)],
                    "next_cursor": 501,
                },
                {
                    "table_id": "7",
                    "rows": [{"gid": 504}],
                    "feature_versions": ["latest"],
                    "next_cursor": 504,
                },
            ]
        )
        client = GeoLensClient("example.com", opener=recorder)
        versions = client.feature_versions("a/b", 501, (170, -2, -175, 3), "7")
        expected = {i: str(i) for i in range(2, 502)}
        expected[504] = "latest"
        self.assertEqual(versions, expected)
        self.assertEqual(len(recorder.requests), 2)
        for request, limit, after in zip(recorder.requests, ["500", "1"], ["0", "501"]):
            url = urlparse(request.full_url)
            self.assertEqual(url.path, "/api/datasets/a%2Fb/rows/")
            query = parse_qs(url.query)
            self.assertEqual(query["with_feature_versions"], ["true"])
            self.assertEqual(query["limit"], [limit])
            self.assertEqual(query["after"], [after])
            view = json.loads(query["filter"][0])
            self.assertEqual(view["op"], "or")
            left, right = view["args"]
            for clause, west, east in [(left, 170, 180), (right, -180, -175)]:
                self.assertEqual(clause["op"], "s_intersects")
                prop, polygon = clause["args"]
                self.assertEqual(prop, {"property": "geometry"})
                self.assertEqual(polygon["type"], "Polygon")
                self.assertEqual(
                    polygon["coordinates"],
                    [[[west, -2], [east, -2], [east, 3], [west, 3], [west, -2]]],
                )

    def test_zero_counts_towards_the_limit_only_inside_the_view(self):
        zero = {
            "table_id": "7",
            "rows": [{"gid": 0}],
            "feature_versions": ["zero"],
            "next_cursor": 0,
        }
        first = {
            "table_id": "7",
            "rows": [{"gid": i} for i in range(1, 501)],
            "feature_versions": [str(i) for i in range(1, 501)],
            "next_cursor": 500,
        }
        last = {
            "table_id": "7",
            "rows": [{"gid": 503}],
            "feature_versions": ["last"],
            "next_cursor": None,
        }
        outside = dict(zero, rows=[], feature_versions=[], next_cursor=None)
        for page, remaining in [(zero, 1), (outside, 2)]:
            with self.subTest(page=page):
                recorder = Recorder([page, first, last])
                client = GeoLensClient("example.com", opener=recorder)
                versions = client.feature_versions(
                    "roads", 502, (1, 2, 3, 4), "7", include_zero=True
                )
                expected = {i: str(i) for i in range(1, 501)}
                expected[503] = "last"
                if page is zero:
                    expected[0] = "zero"
                self.assertEqual(versions, expected)
                probe, start, end = [
                    parse_qs(urlparse(r.full_url).query) for r in recorder.requests
                ]
                self.assertEqual(probe["gid"], ["0"])
                self.assertEqual(probe["limit"], ["1"])
                self.assertEqual(probe["with_feature_versions"], ["true"])
                self.assertEqual(probe["filter"], start["filter"])
                self.assertEqual(probe["filter"], end["filter"])
                self.assertNotIn("gid", start)
                self.assertNotIn("gid", end)
                self.assertEqual(start["after"], ["0"])
                self.assertEqual(start["limit"], ["500"])
                self.assertEqual(end["after"], ["500"])
                self.assertEqual(end["limit"], [str(remaining)])

    def test_stopping_a_zero_lookup_does_not_stop_another_download(self):
        stop = Event()
        page = {
            "table_id": "7",
            "rows": [{"gid": 0}],
            "feature_versions": ["zero"],
            "next_cursor": 0,
        }
        recorder = Recorder([page, page])

        def serve(request, timeout):
            stop.set()
            return recorder(request, timeout)

        client = GeoLensClient("example.com", opener=serve)
        with self.assertRaises(CancelledError):
            client.feature_versions("roads", 2, None, "7", include_zero=True, stop=stop)
        self.assertEqual(len(recorder.requests), 1)
        versions = client.feature_versions("roads", 1, None, "7", include_zero=True)
        self.assertEqual(versions, {0: "zero"})

    def test_zero_alone_needs_one_exact_match(self):
        page = {
            "table_id": "7",
            "rows": [{"gid": 0}],
            "feature_versions": ["zero"],
            "next_cursor": 0,
        }
        for reply in (
            page,
            dict(page, table_id="9"),
            dict(page, rows=[{"gid": False}]),
            dict(page, rows=[{"gid": 1}]),
            dict(page, rows=[], feature_versions=[], next_cursor=None),
            dict(page, rows=[{"gid": 0}] * 2, feature_versions=["a", "b"]),
            dict(page, feature_versions=[]),
            dict(page, feature_versions=[None]),
            dict(page, next_cursor=False),
            dict(page, next_cursor=1),
        ):
            with self.subTest(reply=reply):
                recorder = Recorder([reply])
                client = GeoLensClient("example.com", opener=recorder)
                versions = client.feature_versions(
                    "roads", 1, None, "7", include_zero=True
                )
                self.assertEqual(versions, {0: "zero"} if reply is page else None)
                self.assertEqual(len(recorder.requests), 1)

    def test_a_boolean_cannot_identify_zero_on_read_or_write(self):
        reply = {"id": False, "table_id": "7", "feature_version": "next"}
        client = GeoLensClient("example.com", opener=Recorder([reply, reply]))
        self.assertEqual(client.feature_table_id("roads", 0), "")
        self.assertIsNone(client.patch_feature("roads", 0, {}, "7", "old"))

    def test_bad_page_discards_all_versions(self):
        first = {
            "table_id": "7",
            "rows": [{"gid": 1}],
            "feature_versions": ["a"],
            "next_cursor": 1,
        }
        last = dict(first, rows=[{"gid": 2}], next_cursor=None)
        for bad in (
            None,
            first,
            dict(last, table_id="8"),
            dict(last, rows=[{"gid": True}]),
            dict(last, rows=[{"gid": "2"}]),
            dict(last, feature_versions=None),
            dict(last, feature_versions=[]),
            dict(last, feature_versions=[None]),
            dict(last, feature_versions=[" "]),
            dict(last, feature_versions=["x" * 129]),
            dict(last, next_cursor=3),
            dict(last, rows=[], feature_versions=[], next_cursor=1),
            dict(last, rows=[{"gid": 3}, {"gid": 2}], feature_versions=["a", "b"]),
        ):
            with self.subTest(page=bad):
                recorder = Recorder([first, bad])
                client = GeoLensClient("example.com", opener=recorder)
                self.assertIsNone(client.feature_versions("places", 3, None, "7"))
                self.assertEqual(len(recorder.requests), 2)

    def test_version_reads_are_optional(self):
        routes = Routes({})
        client = GeoLensClient("example.com", opener=routes)
        self.assertIsNone(client.feature_versions("places", 3, None, ""))
        self.assertIsNone(client.feature_versions("places", 3, None, "7"))
        self.assertEqual(routes.paths, ["/api/datasets/places/rows/"])

    def test_table_probe_includes_empty_tables(self):
        for rows in ([], [{"gid": 2}]):
            recorder = Recorder([{"table_id": "7", "rows": rows}])
            client = GeoLensClient("example.com", opener=recorder)
            self.assertEqual(client.sync_table_id("a/b"), "7")
            (request,) = recorder.requests
            url = urlparse(request.full_url)
            self.assertEqual(url.path, "/api/datasets/a%2Fb/rows/")
            self.assertEqual(parse_qs(url.query), {"limit": ["1"]})

    def test_table_probe_requires_a_valid_single_page(self):
        for bad in (
            None,
            {"rows": []},
            {"table_id": "7"},
            {"table_id": " ", "rows": []},
            {"table_id": 7, "rows": []},
            {"table_id": "7", "rows": [], "next_cursor": 1},
            {"table_id": "7", "rows": [{"gid": True}]},
            {"table_id": "7", "rows": [{"gid": 1}, {"gid": 2}]},
            {"table_id": "7", "rows": [{"gid": 1}], "next_cursor": 2},
        ):
            with self.subTest(page=bad):
                client = GeoLensClient("example.com", opener=Recorder([bad]))
                self.assertIsNone(client.sync_table_id("places"))

    def test_optional_reads_handle_transport_errors_only(self):
        def truncated(*args, **kwargs):
            raise IncompleteRead(b"{")

        def unexpected(*args, **kwargs):
            raise AssertionError("Unexpected call")

        client = GeoLensClient("example.com", opener=truncated)
        self.assertIsNone(client.sync_table_id("places"))
        self.assertIsNone(client.feature_versions("places", 5, None, "7"))
        client = GeoLensClient("example.com", opener=unexpected)
        with self.assertRaises(AssertionError):
            client.feature_versions("places", 5, None, "7")

    def test_guarded_writes_send_the_saved_version_without_refreshing(self):
        reply = {"id": 1, "table_id": "7", "feature_version": "next"}
        recorder = Recorder([reply, None])
        client = GeoLensClient("example.com", opener=recorder)
        changes = {"properties": {"name": "B"}}
        token = client.patch_feature("places", 1, changes, "7", "a+&?")
        self.assertEqual(token, "next")
        self.assertIsNone(client.delete_feature("places", 1, "7", token))
        patch, delete = recorder.requests
        self.assertEqual((patch.method, delete.method), ("PATCH", "DELETE"))
        self.assertEqual(json.loads(patch.data), changes)
        self.assertIsNone(delete.data)
        for request, expected in [(patch, "a+&?"), (delete, "next")]:
            self.assertEqual(
                parse_qs(urlparse(request.full_url).query),
                {"table_id": ["7"], "expected_feature_version": [expected]},
            )

    def test_patch_requires_a_matching_acknowledgement(self):
        reply = {"id": 1, "table_id": "7", "feature_version": "next"}
        for bad in (
            {},
            dict(reply, id=True),
            dict(reply, id=2),
            dict(reply, table_id="8"),
            dict(reply, feature_version=" "),
            dict(reply, feature_version="x" * 129),
        ):
            recorder = Recorder([bad])
            client = GeoLensClient("example.com", opener=recorder)
            self.assertIsNone(client.patch_feature("places", 1, {}, "7", "old"))
            self.assertEqual(len(recorder.requests), 1)

    def test_sync_create_never_adopts_a_version_from_a_later_rounded_geometry(self):
        receipt = {
            "type": "Feature",
            "id": 1,
            "table_id": "7",
            "properties": {},
            "geometry": {"type": "Point", "coordinates": [1.234568, 0]},
        }
        recorder = Recorder([receipt, dict(receipt, feature_version="later")])
        client = GeoLensClient("example.com", opener=recorder)
        feature = {"geometry": {"type": "Point", "coordinates": [1.23456789, 0]}}
        saved = client.create_feature_for_sync("places", feature)
        self.assertEqual(saved, (1, "7", None))
        self.assertEqual([r.method for r in recorder.requests], ["POST"])

    def test_snapshot_compares_raw_values_even_if_the_version_matches(self):
        loaded = {
            "type": "Feature",
            "id": 1,
            "properties": {"count": 1, "name": "A"},
            "geometry": {"type": "Point", "coordinates": [0, 0]},
        }
        fingerprint = feature_fingerprint(loaded)
        current = dict(loaded, table_id="7", feature_version="saved")
        current["properties"] = {"name": "A", "count": 1}
        recorder = Recorder([current])
        client = GeoLensClient("example.com", opener=recorder)
        args = ("places", 1, "7", "saved", fingerprint)
        self.assertTrue(client.matches_feature_snapshot(*args))
        (request,) = recorder.requests
        self.assertEqual(request.method, "GET")
        self.assertEqual(
            urlparse(request.full_url).path, "/api/datasets/places/features/1"
        )
        for read, code in (
            (dict(current, table_id="8"), "dataset_replaced"),
            (dict(current, feature_version="later"), "feature_changed"),
            (dict(current, properties={"name": "A", "count": True}), "feature_changed"),
            (dict(current, geometry=None), "feature_changed"),
        ):
            with self.subTest(read=read):
                recorder = Recorder([read])
                client = GeoLensClient("example.com", opener=recorder)
                with self.assertRaises(GeoLensError) as raised:
                    client.matches_feature_snapshot(*args)
                error = raised.exception
                self.assertEqual((error.status, error.code), (409, code))
                self.assertEqual(len(recorder.requests), 1)

    def test_snapshot_refuses_an_incomplete_reply_and_preserves_http_failures(self):
        feature = {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [0, 0]},
            "properties": {},
            "table_id": "7",
            "feature_version": "saved",
        }
        args = ("places", 1, "7", "saved", feature_fingerprint(feature))
        for bad in (
            feature,
            dict(feature, id=True),
            dict(feature, id=2),
            dict(feature, id=1, type="Point"),
            dict(feature, id=1, table_id=None),
            dict(feature, id=1, feature_version=""),
            dict(feature, id=1, properties=None),
            dict(feature, id=1, geometry={}),
        ):
            with self.subTest(read=bad):
                client = GeoLensClient("example.com", opener=Recorder([bad]))
                self.assertFalse(client.matches_feature_snapshot(*args))
        client = GeoLensClient("example.com", opener=Routes({}))
        with self.assertRaises(GeoLensError) as raised:
            client.matches_feature_snapshot(*args)
        self.assertEqual(raised.exception.status, 404)

    def test_no_read_after_an_incomplete_or_already_versioned_create(self):
        receipt = {"id": 1, "table_id": "7"}
        recorder = Recorder([receipt, dict(receipt, feature_version="saved")])
        client = GeoLensClient("example.com", opener=recorder)
        self.assertEqual(client.create_feature_for_sync("places", {}), (1, "7", None))
        saved = client.create_feature_for_sync("places", {})
        self.assertEqual(saved, (1, "7", "saved"))
        self.assertEqual([r.method for r in recorder.requests], ["POST", "POST"])

    def test_sync_create_keeps_the_receipt_when_the_version_cannot_be_used(self):
        for reply, expected in (
            ({"table_id": "7"}, (None, "7", None)),
            ({"id": True, "table_id": "7"}, (None, "7", None)),
            ({"gid": 1, "table_id": "7"}, (1, "7", None)),
            ({"id": 1}, (1, "", None)),
            ({"id": 1, "table_id": "7", "feature_version": " "}, (1, "7", None)),
        ):
            with self.subTest(reply=reply):
                recorder = Recorder([{"feature_version": "saved", **reply}])
                client = GeoLensClient("example.com", opener=recorder)
                self.assertEqual(client.create_feature_for_sync("places", {}), expected)
                self.assertEqual([r.method for r in recorder.requests], ["POST"])

    def test_a_boolean_is_not_a_created_feature_id(self):
        recorder = Recorder([{"id": True}, {"gid": False}])
        client = GeoLensClient("example.com", opener=recorder)
        for _ in range(2):
            self.assertEqual(client.create_feature("places", {}), (None, ""))

    def test_feature_writes_use_expected_methods(self):
        recorder = Recorder([{"id": 9}, {}, {}])
        client = GeoLensClient("https://example.com", opener=recorder)
        feature = {
            "geometry": {"type": "Point", "coordinates": [0, 0]},
            "properties": {"name": "A"},
        }
        self.assertEqual(client.create_feature("places", feature), (9, ""))
        client.update_feature("places", 9, feature)
        client.delete_feature("places", 9)
        self.assertEqual(
            [request.method for request in recorder.requests], ["POST", "PUT", "DELETE"]
        )


if __name__ == "__main__":
    unittest.main()
