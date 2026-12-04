"""Render disposable OCR proofs through the existing text engine."""

import math

from qtpy import QT6
from qtpy.QtCore import QPointF, QRectF, Qt
from qtpy.QtGui import QBitmap, QFont, QFontDatabase, QPainter, QPixmap, QRegion
from qtpy.QtWidgets import QGraphicsScene

from ballontranslator.utils.fontformat import FontFormat, px2pt
from ballontranslator.utils.textblock import TextBlock
from .item import TextBlkItem


def source_serif_family(language: str) -> str:
    """Choose an installed serif face for the configured OCR source language.

    >>> isinstance(source_serif_family('日本語'), str)
    True
    """
    candidates = {
        '日本語': ('MS Mincho', 'ＭＳ 明朝', 'Yu Mincho', 'Noto Serif CJK JP'),
        '한국어': ('Batang', '바탕', 'Noto Serif CJK KR'),
        '简体中文': ('SimSun', '宋体', 'Noto Serif CJK SC'),
        '繁體中文': ('PMingLiU', '新細明體', 'Noto Serif CJK TC'),
    }.get(language, ('Times New Roman', 'Noto Serif', 'DejaVu Serif'))
    database = QFontDatabase if QT6 else QFontDatabase()
    available = {family.casefold(): family for family in database.families()}
    for family in candidates:
        installed = available.get(family.casefold())
        if installed is not None:
            return installed
    if not available:
        return candidates[0]
    font = QFont()
    font.setStyleHint(QFont.StyleHint.Serif)
    return font.defaultFamily() or 'Times New Roman'


def render_ocr_preview(
    item: TextBlkItem, text: str, family: str, font_size: float | None = None,
) -> tuple[QPixmap, QPointF]:
    """Rasterize a detached proof; never bind preview text to the live block.

    >>> from qtpy.QtWidgets import QApplication
    >>> app = QApplication.instance() or QApplication([])
    >>> item = TextBlkItem(TextBlock([0, 0, 100, 100]))
    >>> pixmap, position = render_ocr_preview(item, 'OCR', 'Times New Roman')
    >>> pixmap.isNull()
    False
    >>> item.deleteLater()

    The original source direction survives translation formatting in
    ``src_is_vertical``. The page's existing block order remains authoritative.
    """
    source = item.blk
    rect = list(item.absBoundingRect())
    vertical = source.src_is_vertical
    if vertical is None:
        vertical = source.vertical
    size = source.detected_font_size if font_size is None else font_size
    if not math.isfinite(size) or size <= 0:
        size = 24.0
    line_spacing, line_spacing_type = item.line_spacing_values()
    block = TextBlock(
        xyxy=list(source.xyxy), _bounding_rect=list(rect),
        translation=text, angle=item.rotation(),
        src_is_vertical=vertical,
        fontformat=FontFormat(
            font_family=family, font_size=size,
            vertical=bool(vertical), alignment=1 if vertical else 0,
            letter_spacing=item.letter_spacing_value(),
            line_spacing=line_spacing, line_spacing_type=line_spacing_type,
        ),
    )
    proof = TextBlkItem(block, item.idx)
    scene = QGraphicsScene()
    scene.addItem(proof)
    try:
        # Layout may grow for a long OCR result. Shrink only the disposable
        # proof, resetting its fixed box each time; never resize the live item.
        for _ in range(8 if font_size is None else 0):
            extent = proof.documentSize()
            ratio = min(
                rect[2] / max(1.0, extent.width()),
                rect[3] / max(1.0, extent.height()),
            )
            if ratio >= 0.99 or size <= 1.0:
                break
            size = max(1.0, size * min(0.9, ratio))
            proof.setFontSize(px2pt(size))
            proof.setRect(rect, update_blk_rect=False)
        bounds = proof.sceneBoundingRect()
        pixmap = QPixmap(max(1, math.ceil(bounds.width())),
                         max(1, math.ceil(bounds.height())))
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            scene.render(painter, QRectF(pixmap.rect()), bounds)
        finally:
            painter.end()
        position = bounds.topLeft()
        if vertical:
            # Keep columns top-aligned with each other. Move the whole proof
            # using rendered ink, excluding font bearings and empty line cells.
            ink = QRegion(QBitmap.fromImage(
                pixmap.toImage().createAlphaMask()
            )).boundingRect()
            if not ink.isEmpty():
                center = QPointF(rect[0] + rect[2] / 2, rect[1] + rect[3] / 2)
                position = center - QRectF(ink).center()
        return pixmap, position
    finally:
        proof.geometry_controller.release_render_resources()
        scene.removeItem(proof)
        proof.deleteLater()
