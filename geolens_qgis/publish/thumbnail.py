"""The map thumbnail a publish sends: the canvas rendered at 600 by 400."""

from __future__ import annotations

import base64
from typing import Callable

from qgis.core import QgsMapRendererParallelJob, QgsMapSettings
from qgis.PyQt.QtCore import QBuffer, QByteArray, QIODevice, QSize
from qgis.PyQt.QtGui import QColor, QImage, QPainter

WIDTH, HEIGHT = 600, 400
# Base64 grows a file by a third, so this many PNG bytes fit the data URI.
MAX_PNG_BYTES = 73_000
MAX_DATA_URI = 100_000
JPEG_QUALITIES = (80, 60, 40)


def _encode(image: QImage, kind: str, quality: int = -1) -> bytes:
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, kind, quality)
    buffer.close()
    return bytes(data)


def data_uri(image: QImage) -> str | None:
    """`image` as a PNG data URI, or a JPEG one when the PNG is too large.

    None when no JPEG quality fits the server's 100,000 character limit.
    """
    png = _encode(image, "PNG")
    if len(png) <= MAX_PNG_BYTES:
        return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    # JPEG has no alpha: flatten onto white first.
    flat = QImage(image.size(), QImage.Format.Format_RGB32)
    flat.fill(QColor(255, 255, 255))
    painter = QPainter(flat)
    painter.drawImage(0, 0, image)
    painter.end()
    for quality in JPEG_QUALITIES:
        jpeg = _encode(flat, "JPEG", quality)
        uri = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        if len(uri) <= MAX_DATA_URI:
            return uri
    return None


def map_settings(canvas, layers) -> QgsMapSettings:
    """The canvas's view of `layers` (top first) at thumbnail size."""
    settings = QgsMapSettings(canvas.mapSettings())
    settings.setLayers(list(layers))
    settings.setOutputSize(QSize(WIDTH, HEIGHT))
    settings.setBackgroundColor(QColor(255, 255, 255))
    extent = canvas.extent()
    if extent.isNull() or extent.isEmpty():
        extent = settings.fullExtent()
        extent.scale(1.05)
    settings.setExtent(extent)
    return settings


def render(settings: QgsMapSettings, done: Callable[[str | None], None]):
    """Render `settings` without blocking, then call `done` with the data URI.

    Returns the job; keep a reference until `done` runs.
    """
    job = QgsMapRendererParallelJob(settings)

    def finished():
        image = job.renderedImage()
        done(data_uri(image) if not image.isNull() else None)

    job.finished.connect(finished)
    job.start()
    return job
