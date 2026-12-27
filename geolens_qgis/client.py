"""Small, dependency-free client for the GeoLens HTTP API."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen

NOT_GEOLENS = "The answer from this address isn't GeoLens's. Check the server URL."


class GeoLensError(RuntimeError):
    """A failed GeoLens request; `status` and `code` are set for an HTTP error."""

    def __init__(self, message: str, status: int | None = None, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


def _plugin_version() -> str:
    """Version from metadata.txt, the same single source package_plugin.py reads."""
    try:
        metadata = Path(__file__).with_name("metadata.txt").read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    for line in metadata.splitlines():
        if line.startswith("version="):
            return line.split("=", 1)[1].strip() or "unknown"
    return "unknown"


# Without it, the plain urllib opener announces itself as "Python-urllib/x.y",
# which common WAF/bot-mitigation rules block outright with 403 before the
# request reaches GeoLens. QGIS networking replaces it with QGIS's own agent.
USER_AGENT = f"qgis-geolens-plugin/{_plugin_version()}"


# A signed scope is "<table>:p<N>", with a leading "<tenant>:" on multi-tenant
# servers. Only the table belongs in the tile path; N rides along as `pv`.
_PUBLICATION_SUFFIX_RE = re.compile(r":p(\d+)$")


def parse_tile_scope(scope: str) -> tuple[str, str | None]:
    """Split a signed tile scope into its table name and publication version."""
    match = _PUBLICATION_SUFFIX_RE.search(scope)
    version = match[1] if match else None
    bare = scope[: match.start()] if match else scope
    return bare.rsplit(":", 1)[-1], version


def refresh_delay_seconds(expires_in: Any) -> int:
    """Seconds to wait before re-minting a tile token that lasts `expires_in`.

    Tokens live anywhere from about a minute to 16 minutes, so the delay is
    derived from each token rather than fixed.
    """
    try:
        lifetime = int(expires_in)
    except (TypeError, ValueError):
        lifetime = 60
    return max(10, lifetime - 30)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _server_key(url: str) -> tuple[str, str, int | None, str] | None:
    try:
        parsed = urlparse(url.strip())
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if not parsed.hostname or scheme not in _DEFAULT_PORTS:
        return None
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    return scheme, parsed.hostname.lower(), port, parsed.path.rstrip("/")


def same_server(first: str, second: str) -> bool:
    """Whether two GeoLens server URLs name the same server.

    Scheme and host case, a default port and a trailing slash don't matter.
    A URL without an HTTP(S) scheme and host never matches.
    """
    key = _server_key(first)
    return key is not None and key == _server_key(second)


def same_origin(first: str, second: str) -> bool:
    """Whether two URLs share a scheme, host and port, whatever their paths.

    A URL without a scheme is read as HTTPS, as the Server field reads it.
    A URL without an HTTP(S) scheme and host never matches.
    """
    key = _server_key(with_default_scheme(first))
    other = _server_key(with_default_scheme(second))
    return key is not None and other is not None and key[:3] == other[:3]


def server_identity(url: str) -> str:
    """The server `url` names, as one string that is equal for equal servers.

    Raises ValueError when `url` isn't an HTTP(S) server URL.
    """
    key = _server_key(with_default_scheme(url))
    if key is None:
        raise ValueError("GeoLens URL must be an HTTP(S) server URL")
    scheme, host, port, path = key
    # A bare IPv6 host would read as host:port, and so equal another server's.
    host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host}{f':{port}' if port else ''}{path}"


def with_default_scheme(url: str) -> str:
    """`url` stripped, with `https://` in front when it names no HTTP(S) scheme."""
    raw = url.strip()
    if raw and not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    return raw


@dataclass(frozen=True)
class Dataset:
    id: str
    title: str
    description: str
    record_type: str | None
    geometry_type: str | None
    feature_count: int | None
    band_count: int | None
    bbox: tuple[float, float, float, float] | None
    keywords: tuple[str, ...] = ()
    license: str | None = None
    language: str | None = None
    source_organization: str | None = None
    updated: str | None = None
    has_quicklook: bool = False
    quicklook_version: str | None = None

    @property
    def is_raster(self) -> bool:
        return "raster" in (self.record_type or "").lower() or bool(self.band_count)


class GeoLensClient:
    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        opener: Callable = urlopen,
    ):
        raw = with_default_scheme(base_url)
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("GeoLens URL must be an HTTP(S) server URL")
        self.base_url = raw.rstrip("/")
        self.api_key = api_key.strip()
        self._opener = opener

    @property
    def headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key} if self.api_key else {}

    def _request(
        self,
        path_or_url: str,
        method: str = "GET",
        body: Any = None,
        raw: bool = False,
        timeout: float = 30,
        data: Any = None,
        content_type: str = "",
    ) -> Any:
        url = (
            path_or_url
            if path_or_url.startswith(("http://", "https://"))
            else self.base_url + path_or_url
        )
        headers = dict(self.headers)
        headers["User-Agent"] = USER_AGENT
        if data is not None:
            headers["Content-Type"] = content_type
            if hasattr(data, "fileno"):
                headers["Content-Length"] = str(os.fstat(data.fileno()).st_size)
        elif body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener(request, timeout=timeout) as response:
                payload = response.read()
                if raw:
                    return payload
                try:
                    return json.loads(payload.decode("utf-8")) if payload else None
                except ValueError as error:
                    raise GeoLensError(NOT_GEOLENS, code="not_geolens") from error
        except HTTPError as error:
            detail = ""
            try:
                payload = json.loads(error.read().decode("utf-8"))
                detail = payload.get("detail") or payload.get("title") or ""
            except (ValueError, AttributeError, OSError):
                detail = ""
            code = ""
            if isinstance(detail, dict):
                code = str(detail.get("code") or "")
                detail = detail.get("message") or ""
            suffix = f": {detail}" if detail else ""
            raise GeoLensError(
                f"GeoLens request failed (HTTP {error.code}){suffix}", error.code, code
            ) from error
        except OSError as error:
            raise GeoLensError(f"Could not reach GeoLens: {error}") from error

    def search(
        self, query: str = "", limit: int = 50, sort_by: str = ""
    ) -> list[Dataset]:
        params = {"limit": max(1, int(limit))}
        if query.strip():
            params["q"] = query.strip()
        if sort_by:
            params["sort_by"] = sort_by
        body = self._request("/api/search/datasets/?" + urlencode(params))
        features = body.get("features") if isinstance(body, dict) else None
        if not isinstance(features, list):
            raise GeoLensError("GeoLens search returned no features")
        return [dataset for feature in features if (dataset := parse_dataset(feature))]

    def capabilities(self, strict: bool = False) -> dict[str, Any]:
        """What the server supports, with the feature flags as a fallback.

        `document` is the full `/capabilities` response, or empty on servers
        that predate it; `publish_contract` is None there. With `strict`, a
        refused or failed request raises instead of falling back.
        """
        try:
            body = self._request("/api/capabilities")
        except (GeoLensError, ValueError) as error:
            if strict and not (isinstance(error, GeoLensError) and error.status == 404):
                raise
            body = None
        if isinstance(body, dict):
            flags = body.get("flags")
            editing = isinstance(flags, dict) and flags.get("enable_dataset_editing")
            return {
                "dataset_editing": editing is True,
                "publish_contract": body.get("publish_contract"),
                "document": body,
            }
        try:
            flags = self._request("/api/settings/feature-flags/")
        except (GeoLensError, ValueError):
            flags = None
        editing = isinstance(flags, dict) and flags.get("enable_dataset_editing")
        return {
            "dataset_editing": editing is True,
            "publish_contract": None,
            "document": {},
        }

    def apply_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        """Send a publish manifest; with `dry_run` set, the server writes nothing."""
        body = self._request(
            "/api/ingest/manifest/apply", "POST", manifest, timeout=120
        )
        if not isinstance(body, dict):
            raise GeoLensError("GeoLens manifest response was malformed")
        return body

    def upload(self, path: Path, timeout: float = 600) -> str:
        """Stage a file on GeoLens and return its upload job id.

        The multipart body is written to a temporary file and sent from disk,
        so a large layer is never held in memory.
        """
        path = Path(path)
        boundary = uuid.uuid4().hex
        name = path.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        handle, temporary = tempfile.mkstemp(prefix="geolens_upload_")
        os.close(handle)
        try:
            # Opened by name, so the QGIS transport can open the same file.
            with open(temporary, "w+b") as stream:
                stream.write(head)
                with path.open("rb") as source:
                    shutil.copyfileobj(source, stream, 1024 * 1024)
                stream.write(tail)
                stream.flush()
                stream.seek(0)
                body = self._request(
                    "/api/ingest/upload",
                    "POST",
                    data=stream,
                    content_type=f"multipart/form-data; boundary={boundary}",
                    timeout=timeout,
                )
        finally:
            Path(temporary).unlink(missing_ok=True)
        job_id = body.get("job_id") if isinstance(body, dict) else None
        if not isinstance(job_id, str) or not job_id:
            raise GeoLensError("GeoLens upload response was malformed")
        return job_id

    def cancel_job(self, job_id: str) -> None:
        self._request(f"/api/jobs/{quote(job_id, safe='')}/cancel", "POST")

    def job_error(self, job_id: str) -> str:
        """Why a job failed, in the server's words, or "" when it gives none.

        The batch of statuses holds a code at most; only the job itself has
        the text."""
        body = self._request(f"/api/jobs/{quote(job_id, safe='')}")
        text = body.get("error_message") if isinstance(body, dict) else None
        # A reason GeoLens withholds is one bare word, such as internal_error.
        return text.strip() if isinstance(text, str) and " " in text.strip() else ""

    def job_statuses(self, job_ids: Iterable[str]) -> list[dict[str, Any]]:
        """The status entries of `job_ids`, asked 100 at a time."""
        ids = list(dict.fromkeys(job_ids))
        found: list[dict[str, Any]] = []
        for start in range(0, len(ids), 100):
            try:
                body = self._request(
                    "/api/jobs/status/", "POST", {"job_ids": ids[start : start + 100]}
                )
            except ValueError as error:
                # Unreadable JSON is one failed poll, as a malformed body is.
                raise GeoLensError(
                    "GeoLens job status response was malformed"
                ) from error
            batch = set(ids[start : start + 100])
            jobs = body.get("jobs") if isinstance(body, dict) else None
            if not isinstance(jobs, list):
                raise GeoLensError("GeoLens job status response was malformed")
            usable = [
                job
                for job in jobs
                if isinstance(job, dict)
                and job.get("id") in batch
                and isinstance(job.get("status"), str)
            ]
            # A batch may leave some jobs out, but one that says nothing
            # about any of them is a failed poll.
            if not usable:
                raise GeoLensError("GeoLens job status response was malformed")
            found.extend(usable)
        return found

    def collections(self) -> list[dict[str, Any]]:
        """The collections the caller can see, as `{id, name}`, sorted by name."""
        body = self._request("/api/catalog/collections/?limit=200")
        rows = body.get("collections") if isinstance(body, dict) else None
        found = [
            {"id": row["id"], "name": row["name"]}
            for row in rows or ()
            if isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and isinstance(row.get("name"), str)
        ]
        return sorted(found, key=lambda row: row["name"].casefold())

    def map_detail(self, map_id: str) -> dict[str, Any]:
        body = self._request(f"/api/maps/{quote(map_id, safe='')}")
        if not isinstance(body, dict):
            raise GeoLensError("GeoLens map response was malformed")
        return body

    def dataset_detail(self, dataset_id: str) -> dict[str, Any]:
        body = self._request(f"/api/datasets/{quote(dataset_id, safe='')}")
        if not isinstance(body, dict):
            raise GeoLensError("GeoLens dataset response was malformed")
        return body

    def tile_source(self, dataset_id: str) -> dict[str, Any]:
        body = self._request(f"/api/tiles/token/{quote(dataset_id, safe='')}/")
        if not isinstance(body, dict):
            raise GeoLensError("GeoLens tile response was malformed")
        if body.get("kind") == "raster":
            tile_url = body.get("tile_url")
            if not tile_url:
                raise GeoLensError("GeoLens raster response contained no tile URL")
            return {**body, "url": self.base_url + tile_url}
        required = ("sig", "exp", "scope")
        if not all(body.get(key) is not None for key in required):
            raise GeoLensError("GeoLens vector tile response was malformed")
        table_name, publication_version = parse_tile_scope(str(body["scope"]))
        table = "data." + table_name
        params = {"sig": body["sig"], "exp": body["exp"], "scope": body["scope"]}
        if publication_version is not None:
            params["pv"] = publication_version
        return {
            **body,
            "url": f"{self.base_url}/api/tiles/{table}/{{z}}/{{x}}/{{y}}.pbf?"
            + urlencode(params),
            "source_layer": table,
        }

    def features(
        self, dataset_id: str, limit: int = 10_000, bbox: Iterable[float] | None = None
    ) -> dict[str, Any]:
        requested = max(1, int(limit))
        params: dict[str, Any] = {"limit": min(requested, 10_000)}
        if bbox is not None:
            values = list(bbox)
            if len(values) != 4:
                raise ValueError("bbox must contain four coordinates")
            params["bbox"] = ",".join(str(value) for value in values)
        path = (
            f"/api/collections/{quote(dataset_id, safe='')}/items?{urlencode(params)}"
        )
        output: list[dict[str, Any]] = []
        first: dict[str, Any] = {}
        seen: set[str] = set()
        url = self.base_url + path
        while url and url not in seen and len(output) < requested:
            seen.add(url)
            page = self._request(url)
            if not isinstance(page, dict) or not isinstance(page.get("features"), list):
                raise GeoLensError("GeoLens items response contained no features")
            if not first:
                first = page
            output.extend(page["features"][: requested - len(output)])
            next_link = next(
                (
                    link.get("href")
                    for link in page.get("links", [])
                    if isinstance(link, dict) and link.get("rel") == "next"
                ),
                None,
            )
            if next_link:
                resolved = urlparse(urljoin(url, next_link))
                base = urlparse(self.base_url)
                url = urlunparse(
                    (base.scheme, base.netloc, resolved.path, "", resolved.query, "")
                )
            else:
                url = ""
        return {**first, "type": "FeatureCollection", "features": output}

    def create_feature(
        self, dataset_id: str, feature: dict[str, Any]
    ) -> tuple[int | None, str]:
        """Create `feature`; return its gid and the table it went into.

        The gid is None when the server returns no integer id, and the table
        id is empty when the server reports none.
        """
        body = self._request(
            f"/api/datasets/{quote(dataset_id, safe='')}/features/", "POST", feature
        )
        body = body if isinstance(body, dict) else {}
        value = body.get("id", body.get("gid"))
        table_id = body.get("table_id")
        return (
            value if isinstance(value, int) and not isinstance(value, bool) else None,
            table_id if isinstance(table_id, str) else "",
        )

    def update_feature(
        self, dataset_id: str, gid: int, feature: dict[str, Any]
    ) -> None:
        self._request(
            f"/api/datasets/{quote(dataset_id, safe='')}/features/{gid}", "PUT", feature
        )

    def feature_table_id(self, dataset_id: str, gid: int) -> str:
        """The id of the table that feature `gid` is read from now.

        Empty on servers that don't report one.
        """
        body = self._request(_feature_path(dataset_id, gid))
        value = body.get("table_id") if isinstance(body, dict) else None
        return value if isinstance(value, str) else ""

    def patch_feature(
        self, dataset_id: str, gid: int, changes: dict[str, Any], table_id: str = ""
    ) -> None:
        """Write only the `geometry` and `properties` in `changes`.

        Fields left out keep their server values. With `table_id`, the server
        refuses the write with 409 `dataset_replaced` if the dataset's table
        was replaced since that id was read.
        """
        self._request(_feature_path(dataset_id, gid, table_id), "PATCH", changes)

    def delete_feature(self, dataset_id: str, gid: int, table_id: str = "") -> None:
        self._request(_feature_path(dataset_id, gid, table_id), "DELETE")

    def quicklook(self, dataset_id: str, version: str | None = None) -> bytes:
        """The dataset's 256 pixel preview image; `version` only keys caches."""
        params = {"size": 256}
        if version:
            params["v"] = version
        path = f"/api/datasets/{quote(dataset_id, safe='')}/quicklook?"
        return self._request(path + urlencode(params), raw=True, timeout=5)

    def metadata_url(self, dataset_id: str) -> str:
        return f"{self.base_url}/datasets/{quote(dataset_id, safe='')}"


def _feature_path(dataset_id: str, gid: int, table_id: str = "") -> str:
    path = f"/api/datasets/{quote(dataset_id, safe='')}/features/{gid}"
    return f"{path}?{urlencode({'table_id': table_id})}" if table_id else path


def parse_dataset(feature: Any) -> Dataset | None:
    if not isinstance(feature, dict) or not isinstance(feature.get("id"), str):
        return None
    props = (
        feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
    )
    return Dataset(
        id=feature["id"],
        title=props.get("title") or feature["id"],
        description=props.get("description") or "",
        record_type=props.get("record_type"),
        geometry_type=props.get("geometry_type"),
        feature_count=props.get("feature_count"),
        band_count=props.get("band_count"),
        bbox=_geometry_bbox(feature.get("geometry")),
        keywords=tuple(
            word
            for word in (props.get("keywords") or ())
            if isinstance(word, str) and word.strip()
        ),
        license=props.get("license"),
        language=props.get("language"),
        source_organization=props.get("source_organization"),
        updated=props.get("updated") if isinstance(props.get("updated"), str) else None,
        has_quicklook=props.get("has_quicklook") is True,
        quicklook_version=(
            props.get("quicklook_version")
            if isinstance(props.get("quicklook_version"), str)
            else None
        ),
    )


def _geometry_bbox(geometry: Any) -> tuple[float, float, float, float] | None:
    values: list[tuple[float, float]] = []

    def walk(node: Any) -> None:
        if (
            isinstance(node, list)
            and len(node) >= 2
            and all(isinstance(v, (int, float)) for v in node[:2])
        ):
            values.append((float(node[0]), float(node[1])))
        elif isinstance(node, list):
            for child in node:
                walk(child)

    if isinstance(geometry, dict):
        walk(geometry.get("coordinates"))
    if not values:
        return None
    xs, ys = zip(*values)
    return min(xs), min(ys), max(xs), max(ys)
