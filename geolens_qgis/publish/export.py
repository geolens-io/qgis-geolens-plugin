"""Export QGIS layers to the files GeoLens ingests.

``plan_export`` runs on the GUI thread and sorts layers into files to write,
layers that already live on the target server, and layers GeoLens can't take.
``ExportTask`` writes the files in the background.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse
from xml.parsers import expat

from qgis.PyQt.QtCore import QMetaType
from qgis.core import (
    Qgis,
    QgsFeatureRequest,
    QgsTask,
    QgsVectorFileWriter,
    QgsVectorLayerFeatureSource,
)

from .style.units import enum_name

VECTOR = "vector"
TABLE = "table"
RASTER = "raster"

# Raster providers that draw pre-rendered tiles, which are not source data.
_SERVICE_RASTER_PROVIDERS = {"wms", "wmts", "arcgismapserver"}
_GEOTIFF_SUFFIXES = {".tif", ".tiff"}
# What a PAM file (.aux.xml) may hold when it has only the statistics and
# histograms QGIS saves while it draws a raster: each element by its path, with
# the attributes it may carry.
_PAM_STATISTICS = {
    "PAMDataset": set(),
    "PAMDataset/PAMRasterBand": {"band"},
    "PAMDataset/PAMRasterBand/Metadata": set(),
    "PAMDataset/PAMRasterBand/Metadata/MDI": {"key"},
    "PAMDataset/PAMRasterBand/Histograms": set(),
    "PAMDataset/PAMRasterBand/Histograms/HistItem": set(),
    **{
        f"PAMDataset/PAMRasterBand/Histograms/HistItem/{name}": set()
        for name in (
            "HistMin",
            "HistMax",
            "BucketCount",
            "IncludeOutOfRange",
            "Approximate",
            "HistCounts",
        )
    },
}
# A histogram of 16 bit data can have hundreds of thousands of buckets.
_MAX_PAM_BYTES = 16 * 1024 * 1024
# Leaves room for the extension and a uniqueness counter in a 255 byte name.
_MAX_STEM_BYTES = 200
_UNSAFE_FILE_CHARS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')
# A GeoPackage table must not take the layer's name: a layer called
# gpkg_contents would collide with the file's own metadata tables.
_TABLE_NAME = "geolens_table"
_GEOPACKAGE_DATE = "2000-01-01T00:00:00.000Z"
_WINDOWS_DEVICE_NAMES = re.compile(r"(?i)(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])")


@dataclass(frozen=True)
class Issue:
    code: str
    severity: str
    layer_id: str
    layer_name: str
    message: str
    # The loss kind of a layer the map leaves out, and a detail for it.
    loss_kind: str = ""
    loss_detail: str = ""
    has_sidecars: bool = False
    is_raster: bool = False
    # For a file over the server's limit: its size and the limit, in bytes.
    size: int = 0
    limit: int = 0


@dataclass(frozen=True)
class Reference:
    """A layer loaded from the target server, published as a dataset link."""

    layer_id: str
    layer_name: str
    dataset_id: str
    editable: bool


@dataclass(frozen=True)
class PlannedLayer:
    layer: object
    kind: str
    selected_only: bool = False


@dataclass
class ExportPlan:
    to_export: list[PlannedLayer] = field(default_factory=list)
    references: list[Reference] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)


@dataclass(frozen=True)
class ExportedLayer:
    layer_id: str
    layer_name: str
    kind: str
    path: Path
    size: int
    sha256: str
    # False when the layer's own GeoTIFF is uploaded as it is.
    temporary: bool


@dataclass
class ExportResult:
    exported: list[ExportedLayer] = field(default_factory=list)
    references: list[Reference] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)


class ExportError(RuntimeError):
    pass


def _server_key(url: str) -> str:
    parsed = urlparse(url.strip())
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


def plan_export(
    layers: Iterable,
    server_url: str,
    selected_only: Iterable[str] = (),
) -> ExportPlan:
    """Sort `layers` into references, skips and files to export.

    `selected_only` holds the ids of vector layers to export with only their
    selected features.
    """
    plan = ExportPlan()
    selected_ids = set(selected_only)
    target = _server_key(server_url)
    for layer in layers:
        layer_id, name = layer.id(), layer.name()
        if layer.customProperty("geolens/temporary_copy") is True:
            plan.issues.append(
                Issue(
                    "A030",
                    "warning",
                    layer_id,
                    name,
                    "This temporary copy cannot be published.",
                    "unsupported_layer",
                    "temporary copy",
                )
            )
            continue
        dataset_id = layer.customProperty("geolens/dataset_id")
        loaded_from = layer.customProperty("geolens/server")
        # A selection-only request must export those features, not the dataset.
        if (
            dataset_id
            and loaded_from
            and layer_id not in selected_ids
            and _server_key(str(loaded_from)) == target
        ):
            plan.references.append(
                Reference(
                    layer_id,
                    name,
                    str(dataset_id),
                    layer.customProperty("geolens/editable") is True,
                )
            )
            plan.issues.append(
                Issue(
                    "A034",
                    "info",
                    layer_id,
                    name,
                    "Loaded from this GeoLens, so the map references its dataset "
                    "and nothing is uploaded.",
                )
            )
            continue
        planned = _classify(layer, layer_id in selected_ids, plan.issues)
        if planned:
            plan.to_export.append(planned)
    return plan


def _classify(layer, selected_only: bool, issues: list[Issue]) -> PlannedLayer | None:
    layer_id, name = layer.id(), layer.name()
    layer_type = layer.type()
    if not layer.isValid():
        issues.append(
            Issue(
                "A030",
                "warning",
                layer_id,
                name,
                "This layer's data source is unavailable, so it will be skipped.",
                "unsupported_layer",
                "its data source is unavailable",
            )
        )
        return None
    if layer_type == Qgis.LayerType.Vector:
        # The selection answers without reading the provider, which can be slow.
        if selected_only and layer.selectedFeatureCount() == 0:
            issues.append(
                _empty(
                    layer_id,
                    name,
                    "No features are selected, so the layer will be skipped.",
                )
            )
            return None
        if _has_no_features(layer):
            issues.append(_empty(layer_id, name, "Layer is empty and will be skipped."))
            return None
        kind = VECTOR if layer.isSpatial() else TABLE
        if kind == TABLE:
            issues.append(
                Issue(
                    "A032",
                    "info",
                    layer_id,
                    name,
                    "Table without geometry: published as a table, "
                    "not shown on the map.",
                )
            )
        return PlannedLayer(layer, kind, selected_only)
    if (
        layer_type == Qgis.LayerType.Raster
        and layer.providerType() not in _SERVICE_RASTER_PROVIDERS
    ):
        source = _geotiff_path(layer)
        if isinstance(source, Issue):
            issues.append(source)
            return None
        return PlannedLayer(layer, RASTER)
    external = layer_type == Qgis.LayerType.VectorTile or (
        layer_type == Qgis.LayerType.Raster
        and layer.providerType() in _SERVICE_RASTER_PROVIDERS
    )
    issues.append(
        Issue(
            "A030",
            "warning",
            layer_id,
            name,
            "This layer type can't be published and will be skipped.",
            "external_layer" if external else "unsupported_layer",
            (
                f"tiles or a service ({layer.providerType()}) GeoLens doesn't host"
                if external
                else f"a {enum_name(layer_type).lower()} layer"
            ),
        )
    )
    return None


def _unsupported_raster(layer, *, has_sidecars: bool = False) -> Issue:
    return Issue(
        "A030",
        "warning",
        layer.id(),
        layer.name(),
        (
            "This GeoTIFF has sidecar files."
            if has_sidecars
            else "This raster format can't be published yet, so it will be "
            "skipped. Convert it to a GeoTIFF to publish it."
        ),
        "unsupported_layer",
        "only GeoTIFF rasters are published",
        has_sidecars=has_sidecars,
    )


def _has_no_features(layer) -> bool:
    count = layer.featureCount()
    if count < 0:
        # Unknown and uncounted both mean the provider must be read to know.
        request = QgsFeatureRequest().setLimit(1).setNoAttributes()
        return next(layer.getFeatures(request), None) is None
    return count == 0


def _empty(layer_id: str, name: str, message: str) -> Issue:
    return Issue("A031", "warning", layer_id, name, message)


def safe_file_stem(name: str) -> str:
    stem = _UNSAFE_FILE_CHARS.sub("", name).strip().strip(".")
    # Windows treats these as devices whatever follows the first dot.
    if _WINDOWS_DEVICE_NAMES.fullmatch(stem.split(".", 1)[0].rstrip()):
        stem = f"_{stem}"
    stem = stem.encode("utf-8")[:_MAX_STEM_BYTES].decode("utf-8", errors="ignore")
    return stem.strip().strip(".") or "layer"


def _unique_path(folder: Path, stem: str, suffix: str) -> Path:
    path = folder / f"{stem}{suffix}"
    counter = 2
    while path.exists():
        path = folder / f"{stem}_{counter}{suffix}"
        counter += 1
    return path


def sha256_of(path: Path, is_canceled=lambda: False) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            if is_canceled():
                raise ExportError("Export canceled.")
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class _Job:
    """Everything the worker thread needs, copied on the GUI thread.

    QGIS layers belong to the GUI thread, so `ExportTask.run` works from
    feature sources, cloned raster providers and plain values instead.
    """

    layer_id: str
    name: str
    kind: str
    existing_geotiff: Path | None = None
    source: object = None
    fields: object = None
    wkb_type: object = None
    crs: object = None
    fids: list[int] | None = None


def joined_layers(layer) -> dict[str, object]:
    """The layers `layer` gets fields from through joins, by id. A joined
    layer's own joins count too, since their fields come along."""
    found: dict[str, object] = {}

    def visit(source, index):
        fields = source.fields()
        if fields.fieldOrigin(index) != Qgis.FieldOrigin.Join:
            return
        join, joined_index = source.joinBuffer().joinForFieldIndex(index, fields)
        joined = join.joinLayer() if join is not None else None
        if joined is not None:
            found[joined.id()] = joined
            visit(joined, joined_index)

    for index in range(layer.fields().count()):
        visit(layer, index)
    return found


def _snapshot(planned: PlannedLayer) -> _Job | Issue:
    """Copy what the worker needs, or report why a raster no longer qualifies."""
    layer = planned.layer
    job = _Job(layer.id(), layer.name(), planned.kind)
    if planned.kind == RASTER:
        source = _geotiff_path(layer)
        if isinstance(source, Issue):
            return source
        job.existing_geotiff = source
        return job
    job.source = QgsVectorLayerFeatureSource(layer)
    job.fields, job.wkb_type, job.crs = layer.fields(), layer.wkbType(), layer.crs()
    if planned.selected_only:
        job.fids = list(layer.selectedFeatureIds())
    return job


def _free_name(fields, name: str) -> str:
    taken = {field.name().lower() for field in fields}
    while name.lower() in taken:
        name = f"_{name}"
    return name


# What FlatGeobuf can't hold: it turns a date into a timestamp, drops a time of
# day, refuses JSON and joins the values of a list with commas.
_GEOPACKAGE_TYPES = (
    QMetaType.Type.QDate,
    QMetaType.Type.QTime,
    QMetaType.Type.QVariantMap,
    QMetaType.Type.QVariantList,
    QMetaType.Type.QStringList,
)


def _needs_geopackage(job: _Job) -> bool:
    return job.kind == TABLE or any(
        field.type() in _GEOPACKAGE_TYPES for field in job.fields
    )


def _write_vector(job: _Job, path: Path, transform_context, is_canceled) -> None:
    from osgeo import gdal

    geopackage = _needs_geopackage(job)
    # Missing from the Python bindings of an old GDAL.
    set_option = getattr(gdal, "SetThreadLocalConfigOption", lambda *_: None)
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG" if geopackage else "FlatGeobuf"
    options.fileEncoding = "UTF-8"
    if job.kind == VECTOR:
        # FlatGeobuf refuses features with no geometry while it builds an index.
        options.layerOptions = ["SPATIAL_INDEX=NO"]
    if geopackage:
        # The driver would adopt a source field called "fid" as its primary key,
        # and refuses one named as the geometry column.
        options.layerOptions = [
            *options.layerOptions,
            f"FID={_free_name(job.fields, '_geolens_fid')}",
            f"GEOMETRY_NAME={_free_name(job.fields, 'geom')}",
        ]
        # It also writes the time of the export, and GeoLens takes a file with
        # another checksum for changed data.
        set_option("OGR_CURRENT_DATE", _GEOPACKAGE_DATE)
    try:
        _write_features(job, path, transform_context, is_canceled, options)
    finally:
        if geopackage:
            set_option("OGR_CURRENT_DATE", None)


def _write_features(job, path, transform_context, is_canceled, options) -> None:
    options.layerName = path.stem if options.driverName == "FlatGeobuf" else _TABLE_NAME
    writer = QgsVectorFileWriter.create(
        str(path), job.fields, job.wkb_type, job.crs, transform_context, options
    )
    if writer.hasError() != QgsVectorFileWriter.WriterError.NoError:
        raise ExportError(f"Could not export {job.name}: {writer.errorMessage()}")
    request = QgsFeatureRequest()
    if job.fids is not None:
        request.setFilterFids(job.fids)
    written = 0
    for feature in job.source.getFeatures(request):
        if is_canceled():
            del writer
            raise ExportError("Export canceled.")
        if not writer.addFeature(feature):
            raise ExportError(f"Could not export {job.name}: {writer.errorMessage()}")
        written += 1
    flushed = writer.flushBuffer()
    error = writer.errorMessage()
    # Deleting the writer closes the file, and QGIS doesn't report how that went.
    del writer
    if not flushed:
        raise ExportError(f"Could not export {job.name}: {error}")
    is_vector_file = options.driverName == "GPKG" and job.kind == VECTOR
    emptied = not is_vector_file or _drop_empty_geometries(path)
    if not emptied or _feature_count(path) != written:
        raise ExportError(
            f"Could not export {job.name}: the file was not written fully."
        )


def _drop_empty_geometries(path: Path) -> bool:
    """Store no geometry where QGIS wrote an empty one for a feature without;
    False when the file couldn't be changed."""
    from osgeo import gdal, ogr

    # GDAL raises or only notes an error, as whoever used it last set it up.
    gdal.ErrorReset()
    try:
        dataset = ogr.Open(str(path), 1)
        if dataset is None:
            return False
        column = dataset.GetLayer(0).GetGeometryColumn()
        # Both names are the export's own: _TABLE_NAME, and "geom" after underscores.
        dataset.ExecuteSQL(
            f'UPDATE "{_TABLE_NAME}" SET "{column}" = NULL '  # nosec B608
            f'WHERE ST_IsEmpty("{column}")'
        )
    except RuntimeError:
        return False
    return gdal.GetLastErrorType() < gdal.CE_Failure


def _feature_count(path: Path) -> int | None:
    from osgeo import ogr

    try:
        dataset = ogr.Open(str(path))
        return dataset.GetLayer(0).GetFeatureCount() if dataset else None
    except RuntimeError:
        return None


def _holds_only_statistics(pam: Path) -> bool:
    """Whether a PAM file has nothing but statistics and histograms.

    Anything not listed in `_PAM_STATISTICS`, a document type declaration, and
    a file that is too large or can't be read all count as something else.
    """
    parents: list[str] = []

    def refuse(*_):
        raise ValueError("not a statistics file")

    def start(tag, attributes):
        parents.append(tag)
        allowed = _PAM_STATISTICS.get("/".join(parents))
        if allowed is None or not attributes.keys() <= allowed:
            refuse()
        if tag == "MDI" and not attributes.get("key", "").startswith("STATISTICS_"):
            refuse()

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda _tag: parents.pop()
    try:
        with pam.open("rb") as stream:
            data = stream.read(_MAX_PAM_BYTES + 1)
        if len(data) > _MAX_PAM_BYTES:
            return False
        parser.Parse(data, True)
    except (OSError, ValueError, LookupError, expat.ExpatError):
        return False
    return True


def _is_spare(extra: Path, geotiff: Path) -> bool:
    """Whether the upload loses nothing without `extra`: GeoLens builds its own
    overviews and computes its own statistics."""
    name = extra.name.lower()
    if name == f"{geotiff.name}.ovr".lower():
        return True
    return name.endswith(".aux.xml") and _holds_only_statistics(extra)


def _geotiff_path(layer) -> Path | Issue:
    """The layer's own GeoTIFF, when that file alone describes the raster.

    GDAL lists every file a dataset depends on, so a TIFF that also needs a
    world file, mask or other sidecar can't be uploaded bare. Neither can one
    whose layer CRS was overridden in QGIS, since the file would still carry
    the old projection.
    """
    from osgeo import gdal

    if layer.providerType() != "gdal":
        return _unsupported_raster(layer)
    path = Path(layer.source().split("|", 1)[0])
    if path.suffix.lower() not in _GEOTIFF_SUFFIXES or not path.is_file():
        return _unsupported_raster(layer)
    if layer.crs() != layer.dataProvider().crs():
        return _unsupported_raster(layer)
    dataset = gdal.Open(str(path))
    if dataset is None:
        return _unsupported_raster(layer)
    files = [Path(name) for name in dataset.GetFileList() or ()]
    dataset = None
    if path not in files:
        return _unsupported_raster(layer)
    if not all(_is_spare(extra, path) for extra in files if extra != path):
        return _unsupported_raster(layer, has_sidecars=True)
    return path


class ExportTask(QgsTask):
    """Writes the planned layers to `folder`.

    The constructor copies what the worker needs from the layers, so call it
    on the GUI thread; later edits to a layer don't change the export. The
    layers stay locked for the task's lifetime, so a QGIS user can't remove
    one mid-export. Read `result` once the task finishes; if `run` returned
    False, `error` says why.
    """

    def __init__(
        self,
        plan: ExportPlan,
        folder: str | Path | None,
        transform_context,
        max_file_size_bytes: int | None = None,
        description: str = "Export layers for GeoLens",
    ):
        super().__init__(description, QgsTask.Flag.CanCancel)
        self.folder = Path(folder or tempfile.mkdtemp(prefix="geolens_publish_"))
        self.transform_context = transform_context
        self.max_file_size_bytes = max_file_size_bytes
        self.result = ExportResult(
            references=list(plan.references), issues=list(plan.issues)
        )
        self.error = ""
        self._jobs = []
        # The source can change between planning and here.
        for planned in plan.to_export:
            snapshot = _snapshot(planned)
            if isinstance(snapshot, Issue):
                self.result.issues.append(snapshot)
            else:
                self._jobs.append(snapshot)
        self.setDependentLayers([planned.layer for planned in plan.to_export])

    def run(self) -> bool:
        total = max(1, len(self._jobs))
        try:
            for index, job in enumerate(self._jobs):
                if self.isCanceled():
                    return False
                self.result.exported.append(self._export(job))
                self.setProgress(100 * (index + 1) / total)
        except (ExportError, OSError) as error:
            self.error = str(error)
            return False
        return True

    def _export(self, job: _Job) -> ExportedLayer:
        path = job.existing_geotiff
        if path is None:
            suffix = ".gpkg" if _needs_geopackage(job) else ".fgb"
            path = _unique_path(self.folder, safe_file_stem(job.name), suffix)
        try:
            if job.existing_geotiff is None:
                _write_vector(job, path, self.transform_context, self.isCanceled)
            size = path.stat().st_size
            checksum = sha256_of(path, self.isCanceled)
        except (ExportError, OSError):
            # Never leave a truncated file where a finished one is expected.
            if job.existing_geotiff is None:
                path.unlink(missing_ok=True)
            raise
        if self.max_file_size_bytes is not None and size > self.max_file_size_bytes:
            self.result.issues.append(
                Issue(
                    "A010",
                    "error",
                    job.layer_id,
                    job.name,
                    "The exported file is larger than the server accepts.",
                    is_raster=job.kind == RASTER,
                    size=size,
                    limit=self.max_file_size_bytes,
                )
            )
        return ExportedLayer(
            job.layer_id,
            job.name,
            job.kind,
            path,
            size,
            checksum,
            job.existing_geotiff is None,
        )
