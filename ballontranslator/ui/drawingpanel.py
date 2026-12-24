from __future__ import annotations

from qtpy.QtCore import Signal, Qt, QPointF, QSize, QSizeF, QLineF, QRectF, QSignalBlocker, QTimer
from qtpy.QtWidgets import QAbstractSpinBox, QDoubleSpinBox, QGridLayout, QPushButton, QComboBox, QPlainTextEdit, QToolButton, QSizePolicy, QBoxLayout, QCheckBox, QHBoxLayout, QGraphicsView, QSpinBox, QStackedWidget, QVBoxLayout, QLabel, QGraphicsPixmapItem, QGraphicsEllipseItem, QFileDialog, QMessageBox
from qtpy.QtGui import QIcon, QPen, QColor, QCursor, QPainter, QPixmap, QBrush, QFontMetrics, QImage, QPolygonF

from collections.abc import Iterator
from copy import deepcopy
import os.path as osp
from typing import TYPE_CHECKING, Union, Tuple, List
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from math import exp, log
from threading import Event
from zipfile import BadZipFile
import numpy as np
import cv2

from ballontranslator.utils.imgproc_utils import (
    QwenPadding,
    enlarge_window,
    inpaint_crop,
    qwen_inpaint_window,
    magic_wand_mask,
    magic_wand_preview_overlay,
    MagicWandFillMode,
)
from ballontranslator.utils.textblock_mask import canny_flood, connected_canny_flood, region_mask
from ballontranslator.utils.watermark_templates import (
    WatermarkTemplate, prepare_watermark_sample, save_watermark_sample,
    load_watermark_templates, locate_watermark,
    load_watermark_management, load_watermark_samples, suggest_watermark_group,
    analyze_watermark_samples, watermark_group_names, supersede_watermark_samples,
    export_watermark_samples, import_watermark_samples, save_watermark_management, delete_watermark_samples,
)
from ballontranslator.utils.watermark_matching import ContourMatch, match_watermark_contours
from ballontranslator.utils.watermark_scan import WatermarkScan, scan_fixed_watermark
from ballontranslator.utils.io_utils import imread
from ballontranslator.utils.logger import logger
from .cursor import magic_wand_cursor
from .funcmaps import get_maskseg_method
from .module_manager import ModuleManager
from .module_tool_button import ModuleSelectionMenu, ModuleSelectionToolButton
from .llm_modality import LLM_MODALITY_IMAGE
from .image_edit import ImageEditMode, PenShape, PixmapItem, StrokeImgItem, shape_fill_image
from .custom_widget import Widget, SeparatorWidget, PaintQSlider, ColorPickerLabel, configure_slider_value_editor
from .canvas import Canvas, QUndoStack
from .misc import ndarray2pixmap, themed_icon_path
from ballontranslator.utils.config import DrawPanelConfig, pcfg
from ballontranslator.modules.inpaint import is_promptable_inpainter
from ballontranslator.utils.llm_profiles import LLMProfile, LLM_INPAINT_KEY, profile_by_id
from ballontranslator.utils.shared import CONFIG_COMBOBOX_SHORT, CONFIG_COMBOBOX_HEIGHT
from ballontranslator.utils.logger import logger as LOGGER
from .drawing_commands import InpaintUndoCommand, StrokeItemUndoCommand, WatermarkSampleUndoCommand, WatermarkScanUndoCommand
from .text_engine.shape_control import CONTROL_ITEM_DATA_KEY

if TYPE_CHECKING:
    from .watermark_batch import EraseBatch

INPAINT_BRUSH_COLOR = QColor(127, 0, 127, 127)
MAX_PEN_SIZE = 1000
MIN_PEN_SIZE = 1
TOOLNAME_POINT_SIZE = 13
MAGICWAND_TOLERANCE_MAX = 255
MAGICWAND_RANGE_LIMIT = 50
_RECT_PADDING = QwenPadding(minimum=0)
COLOR_PAGE_SHARE = .05
COLOR_MARK_SHARE = .2
# Translucent marks stay well below this difference from a flat background.
TEXT_CONTRAST = 190
ERASE_WATERMARK_METHOD = 7


def _magic_wand_preview(
    img: np.ndarray, seed: tuple[int, int, int, int, int],
) -> tuple[np.ndarray, int, int] | None:
    """Calculate an overlay from an image snapshot without accessing Qt objects.

    >>> _magic_wand_preview(np.zeros((1, 1, 3), np.uint8), (0, 0, 0, 0, 0))[1:]
    (0, 0)
    """
    x, y, tolerance, radius, fill_mode = seed
    return magic_wand_preview_overlay(
        magic_wand_mask(img, (x, y), tolerance, radius, fill_mode)
    )


def _rectangle_background(rgb: np.ndarray, visible: np.ndarray) -> np.ndarray | None:
    """Estimate the dominant boundary color using the flat-fill method."""
    edge = np.zeros(rgb.shape[:2], dtype=bool)
    edge[[0, -1], :] = True
    edge[:, [0, -1]] = True
    pixels = rgb[edge & visible]
    if not len(pixels):
        pixels = rgb[visible]
    return _dominant_color(pixels) if len(pixels) else None


def _dominant_color(pixels: np.ndarray) -> np.ndarray:
    _, groups, counts = np.unique(pixels // 16, axis=0, return_inverse=True, return_counts=True)
    return np.rint(np.median(pixels[groups.reshape(-1) == int(np.argmax(counts))], axis=0)).astype(np.uint8)


def _flat_background_mark(rgb: np.ndarray, visible: np.ndarray,
                          background: np.ndarray) -> tuple[np.ndarray, bool]:
    """Return the mark mask over ``background`` and whether that color is flat around it.

    A sample is fitted as if every masked pixel lay on ``background``. Artwork
    crossing the rectangle, such as a gray band in a corner of a black panel
    or screentone joined to the mark, breaks that and skews the template.

    >>> rgb = np.zeros((24, 24, 3), np.uint8)
    >>> rgb[8:16, 8:16] = (200, 90, 90)
    >>> visible = np.ones((24, 24), bool)
    >>> _flat_background_mark(rgb, visible, np.zeros(3, np.uint8))[1]
    True
    >>> rgb[:6, 18:] = 128
    >>> _flat_background_mark(rgb, visible, np.zeros(3, np.uint8))[1]
    False
    """
    distance = np.max(np.abs(rgb.astype(np.int16) - background.astype(np.int16)), axis=2)
    colored_mark = visible & (np.ptp(rgb, axis=2) > 4) & (distance > 8)
    # Ignore the composited mark and its compression/antialias fringe when
    # judging the surrounding pixels.
    fringe = cv2.dilate(_filled_component_mask(colored_mark), np.ones((5, 5), np.uint8)) > 0
    width = max(1, min(4, min(rgb.shape[:2]) // 12))
    border = np.zeros(visible.shape, dtype=bool)
    border[:width, :] = border[-width:, :] = True
    border[:, :width] = border[:, -width:] = True
    surrounding = border & visible & ~fringe
    outside = visible & ~fringe
    differing = _filled_component_mask(visible & (distance > 8))
    _, labels = cv2.connectedComponents(differing)
    mark = (labels != 0) & np.isin(labels, np.unique(labels[colored_mark]))
    # Achromatic pixels the mark absorbed beyond its own fringe are artwork.
    absorbed = np.count_nonzero(mark & ~fringe)
    flat = bool(np.count_nonzero(surrounding) >= max(6, np.count_nonzero(border & visible) * .15)
                and np.mean(distance[surrounding] <= 12) >= .97
                and np.mean(distance[outside] <= 16) >= .9
                and absorbed <= max(4, np.count_nonzero(mark) * .01))
    return mark, flat


def _flat_grayscale_mark(rgb: np.ndarray, visible: np.ndarray,
                         background: np.ndarray) -> tuple[np.ndarray, bool]:
    """Return the grayscale mark over ``background`` and whether that color surrounds it.

    Nothing distinguishes such a mark from artwork except the flat background,
    so everything that departs from it is taken as the mark. Enclosed areas
    stay out: they are usually the inside of a letter.

    >>> rgb = np.full((24, 24, 3), 255, np.uint8)
    >>> rgb[8:16, 8:16] = 200
    >>> mark, flat = _flat_grayscale_mark(rgb, np.ones((24, 24), bool), np.full(3, 255, np.uint8))
    >>> int(mark.sum()), flat
    (64, True)
    """
    distance = np.max(np.abs(rgb.astype(np.int16) - background.astype(np.int16)), axis=2)
    count, labels, stats, _ = cv2.connectedComponentsWithStats((visible & (distance > 4)).astype(np.uint8))
    # Compression leaves faint specks around the mark.
    kept = [index for index in range(1, count)
            if stats[index, cv2.CC_STAT_AREA] >= 6 and distance[labels == index].max() > 12]
    width = max(1, min(4, min(rgb.shape[:2]) // 12))
    border = np.ones(visible.shape, dtype=bool)
    border[width:-width, width:-width] = False
    flat = bool(np.any(border & visible) and np.mean(distance[border & visible] <= 12) >= .97)
    return np.isin(labels, kept), flat


def _judge_sample_color(rgb: np.ndarray, visible: np.ndarray,
                        background: np.ndarray | None) -> tuple[bool, bool]:
    """Return whether a mark is grayscale, and whether it is probably ordinary text.

    ``background`` is the neutral color around the mark, if there is one.

    >>> rgb = np.full((40, 40, 3), 255, np.uint8)
    >>> rgb[12:28, 12:28] = 200
    >>> visible = np.ones((40, 40), bool)
    >>> _judge_sample_color(rgb, visible, rgb[0, 0])
    (True, False)
    >>> rgb[12:28, 12:28] = 0
    >>> _judge_sample_color(rgb, visible, rgb[0, 0])
    (True, True)
    >>> rgb[12:28, 12:28] = (255, 200, 210)
    >>> _judge_sample_color(rgb, visible, rgb[0, 0])
    (False, False)
    """
    colored = visible & (np.ptp(rgb, axis=2) > 4)
    colorless = bool(np.count_nonzero(colored) < 8)
    if background is None:
        return colorless, False
    mark, flat = _flat_grayscale_mark(rgb, visible, background)
    if not flat or not mark.any():
        return colorless, False
    contrast = np.max(np.abs(rgb[mark].astype(np.int16) - background.astype(np.int16)), axis=1)
    if np.percentile(contrast, 95) > TEXT_CONTRAST:
        # Text beside a colored mark must not hide that mark.
        return colorless, colorless
    return bool(np.mean(colored[mark]) < COLOR_MARK_SHARE), False


def _is_color_page(page: np.ndarray) -> bool:
    """Whether enough of a page is colored to keep restored areas in color.

    Watermarks and compression tint well under 1% of a grayscale page. Color
    pages can be mostly white, so the limit stays far below half.

    >>> page = np.full((100, 100, 3), 255, np.uint8)
    >>> page[:10, :10] = (230, 120, 120)
    >>> _is_color_page(page)
    False
    >>> page[:40, :40] = (230, 120, 120)
    >>> _is_color_page(page)
    True
    """
    sampled = page[::2, ::2, :3]
    return bool(np.mean(np.ptp(sampled, axis=2) > 10) >= COLOR_PAGE_SHARE)


def _fill_around_mark(image: np.ndarray, mark: np.ndarray,
                      restored: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray, bool] | None:
    """Return ``image`` with ``mark`` painted over, the painted mask, and whether that is safe.

    It is safe if one color surrounds the mark and, when a template can reveal
    what lies below, continues under it. Filling is then cleaner than restoring.

    >>> image = np.full((40, 40, 3), 255, np.uint8)
    >>> mark = np.zeros((40, 40), bool)
    >>> mark[14:26, 14:26] = True
    >>> image[mark] = (250, 180, 200)
    >>> filled, _, safe = _fill_around_mark(image, mark)
    >>> bool((filled == 255).all()), safe
    (True, True)
    >>> image[:, 28:] = 90
    >>> _fill_around_mark(image, mark)[2]
    False
    """
    rgb = image[..., :3]
    visible = image[..., 3] != 0 if image.shape[2] == 4 else np.ones(rgb.shape[:2], dtype=bool)

    def grown(radius: int) -> np.ndarray:
        size = 2 * radius + 1
        return cv2.dilate(mark.astype(np.uint8), np.ones((size, size), np.uint8)) > 0

    ring = grown(7) & ~grown(3) & visible
    if np.count_nonzero(ring) < 12:
        return None
    color = _dominant_color(rgb[ring])
    distance = np.max(np.abs(rgb.astype(np.int16) - color.astype(np.int16)), axis=2)
    # Compression stays below 20 here, so stronger specks are faint artwork.
    flat = np.mean(distance[ring] <= 12) >= .97 and np.mean(distance[ring] > 20) <= .003
    if flat:
        # A gentle gradient passes pixel by pixel but leaves a visible patch.
        rows, columns = np.nonzero(ring)
        levels = rgb[ring].mean(axis=1)
        low, right = rows > np.median(rows), columns > np.median(columns)
        sides = [np.median(levels[side]) for side in (low, ~low, right, ~right) if side.any()]
        flat = np.ptp(sides) <= 4
    if flat and restored is not None:
        below = np.max(np.abs(restored[..., :3][mark].astype(np.int16) - color.astype(np.int16)), axis=1)
        flat = np.percentile(below, 95) <= 24 and np.mean(below > 40) <= .01
    # Include the compression fringe, but not lettering that touches it. Only a
    # verified flat area can be painted far enough to remove all of it.
    painted = visible & (mark | (grown(5 if flat else 2) & (distance <= 24)))
    filled = image.copy()
    filled[..., :3][painted] = color
    return filled, painted.astype(np.uint8) * 255, bool(flat)


def _clean_restored_background(restored: np.ndarray, mark: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return ``restored`` without the noise left on a plain background, and the pixels painted.

    Inverting a compressed mark leaves faint specks. If one color dominates
    around ``mark``, pixels close to it become that color. Pixels touching a
    line, and faint tones that darken a whole neighborhood, are artwork.

    >>> image = np.full((40, 40, 3), 255, np.uint8)
    >>> image[:, 20] = 0
    >>> image[18, 15] = image[22, 26] = 246
    >>> mark = np.zeros((40, 40), bool)
    >>> mark[14:26, 14:28] = True
    >>> cleaned, painted = _clean_restored_background(image, mark)
    >>> int(cleaned[18, 15, 0]), int(cleaned[18, 20, 0]), bool(painted[:, 19:22].any())
    (255, 0, False)
    """
    rgb = restored[..., :3]
    visible = restored[..., 3] != 0 if restored.shape[2] == 4 else np.ones(rgb.shape[:2], dtype=bool)

    def grown(region: np.ndarray, radius: int) -> np.ndarray:
        size = 2 * radius + 1
        return cv2.dilate(region.astype(np.uint8), np.ones((size, size), np.uint8)) > 0

    ring = grown(mark, 7) & ~grown(mark, 3) & visible
    if np.count_nonzero(ring) < 12:
        return restored, np.zeros_like(mark)
    color = _dominant_color(rgb[ring])
    difference = rgb.astype(np.float32) - color
    distance = np.max(np.abs(difference), axis=2)
    if np.mean(distance[ring] <= 12) < .6:
        return restored, np.zeros_like(mark)
    close = distance <= 16
    weight = cv2.blur(close.astype(np.float32), (5, 5))
    tone = np.abs(cv2.blur(difference.mean(axis=2) * close, (5, 5))) / np.maximum(weight, 1e-3)
    painted = grown(mark, 5) & visible & close & ~grown(~close, 1) & (tone <= 5)
    cleaned = restored.copy()
    cleaned[..., :3][painted] = color
    return cleaned, painted


def _finish_restoration(restored: np.ndarray, mask: np.ndarray, grayscale: bool,
                        *, clean: bool) -> tuple[np.ndarray, np.ndarray]:
    """Return restored pixels ready for the page, and the mask of everything replaced."""
    restored = restored.copy()
    if grayscale:
        selected = mask > 0
        gray = cv2.cvtColor(restored[..., :3], cv2.COLOR_RGB2GRAY)
        restored[..., :3][selected] = gray[selected, None]
    if clean:
        # After graying, which already removes the colored part of the noise.
        restored, painted = _clean_restored_background(restored, mask > 0)
        mask = np.where(painted, 255, mask).astype(np.uint8)
    return restored, mask


def _fill_unmatched_mark(image: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """Paint over a colored mark that no template matched, if it lies on a flat neutral color.

    >>> image = np.full((40, 40, 3), 255, np.uint8)
    >>> image[14:26, 14:26] = 0
    >>> _fill_unmatched_mark(image) is None
    True
    >>> image[14:26, 14:26] = (250, 180, 200)
    >>> bool((_fill_unmatched_mark(image)[0] == 255).all())
    True
    >>> image[14:26, 30:] = (120, 190, 230)  # A colored drawing continues outside.
    >>> _fill_unmatched_mark(image) is None
    True
    """
    rgb = image[..., :3]
    visible = image[..., 3] != 0 if image.shape[2] == 4 else np.ones(rgb.shape[:2], dtype=bool)
    background = _rectangle_background(rgb, visible)
    if background is None or np.ptp(background) > 8:
        return None
    mark, flat = _flat_background_mark(rgb, visible, background)
    if not flat or np.count_nonzero(mark) < 8:
        return None
    # A mark lies whole inside the rectangle. Color that runs out of it is
    # artwork, unlike the faint compression noise a tight rectangle cuts.
    vivid = mark & (np.ptp(rgb, axis=2) > 16)
    if sum(np.count_nonzero(edge) for edge in (vivid[0], vivid[-1], vivid[:, 0], vivid[:, -1])) >= 6:
        return None
    contrast = np.max(np.abs(rgb[mark].astype(np.int16) - background.astype(np.int16)), axis=1)
    if np.percentile(contrast, 95) > TEXT_CONTRAST:
        return None
    result = _fill_around_mark(image, mark)
    return result[:2] if result is not None and result[2] else None


def _filled_component_mask(foreground: np.ndarray) -> np.ndarray:
    mask = foreground.astype(np.uint8) * 255
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    filled = np.zeros_like(mask)
    cv2.drawContours(filled, contours, -1, 255, cv2.FILLED)
    return filled


@dataclass
class _TemplateSearch:
    """A background search for the staged rectangle it was started from."""
    request: dict
    future: Future[ContourMatch | None]
    stop: Event
    run_when_found: bool = False


@dataclass
class _PageScan:
    """A background scan of all pages for a mark at a fixed position."""
    directory: str
    group: str
    total: int
    future: Future[WatermarkScan | None]
    stop: Event
    checked: list[int]


def _read_pages(paths: list[str]) -> Iterator[np.ndarray | None]:
    for path in paths:
        try:
            yield imread(path)
        except Exception as error:
            LOGGER.warning('Skipping unreadable page %s: %s', path, error)
            yield None


class _BrushThicknessSlider(PaintQSlider):
    """Keep exact pixel values while spacing brush sizes logarithmically."""

    def _value_to_position_ratio(self) -> float:
        minimum = self.minimum()
        maximum = self.maximum()
        if minimum < 1 or maximum <= minimum:
            return super()._value_to_position_ratio()
        return log(self.value() / minimum) / log(maximum / minimum)

    def _position_ratio_to_value(self, ratio: float) -> int:
        minimum = self.minimum()
        maximum = self.maximum()
        if minimum < 1 or maximum <= minimum:
            return super()._position_ratio_to_value(ratio)
        ratio = min(max(ratio, 0.0), 1.0)
        return round(minimum * (maximum / minimum) ** ratio)


def _create_thickness_control(
    parent: Widget,
) -> tuple[_BrushThicknessSlider, QSpinBox, QHBoxLayout]:
    slider = _BrushThicknessSlider(parent=parent)
    slider.setRange(MIN_PEN_SIZE, MAX_PEN_SIZE)
    slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    slider.show_hover_value = False
    spinbox = QSpinBox(parent)
    configure_slider_value_editor(spinbox, ' px')
    spinbox.setRange(slider.minimum(), slider.maximum())
    spinbox.setValue(slider.value())
    layout = QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    layout.addWidget(slider, 1)
    layout.addWidget(spinbox)
    return slider, spinbox, layout


class DrawToolCheckBox(QCheckBox):
    checked = Signal()
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.stateChanged.connect(self.on_state_changed)

    def mousePressEvent(self, event) -> None:
        if self.isChecked():
            return
        return super().mousePressEvent(event)

    def on_state_changed(self, state: int) -> None:
        if self.isChecked():
            self.checked.emit()

class ToolNameLabel(QLabel):
    def __init__(self, fix_width=None, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        font = self.font()
        font.setPointSizeF(TOOLNAME_POINT_SIZE)
        fmt = QFontMetrics(font)
        
        if fix_width is not None:
            self.setFixedWidth(fix_width)
            text_width = fmt.width(self.text())
            if text_width > fix_width * 0.95:
                font_size = TOOLNAME_POINT_SIZE * fix_width * 0.95 / text_width
                font.setPointSizeF(font_size)
        self.setFont(font)


def _labeled_paint_slider(
    parent: Widget,
    label: str,
    minimum: int,
    maximum: int,
    value: int,
) -> tuple[Widget, PaintQSlider]:
    row = Widget(parent)
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(10)
    layout.addWidget(ToolNameLabel(100, label))
    slider = PaintQSlider(parent=row)
    slider.setRange(minimum, maximum)
    slider.setValue(value)
    layout.addWidget(slider)
    return row, slider


class QwenPaddingPanel(Widget):
    """One set of context controls shared by the inpaint tools and page pipeline."""

    def __init__(self, parent: Widget) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        label = self.tr('Area ratio')
        row, self.ratio_slider = _labeled_paint_slider(
            self, label, 10, round(QwenPadding.MAX_RATIO * 10), round(pcfg.drawpanel.qwen_padding.ratio * 10),
        )
        self.ratio_slider.show_hover_value = False
        self.ratio_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.ratio_slider.setAccessibleName(label)
        self.ratio = QDoubleSpinBox(row)
        configure_slider_value_editor(self.ratio, '×')
        self.ratio.setDecimals(1)
        self.ratio.setRange(1, QwenPadding.MAX_RATIO)
        self.ratio.setSingleStep(0.1)
        self.ratio.setAccessibleName(label)
        row.layout().addWidget(self.ratio)
        layout.addWidget(row)

        limits = QHBoxLayout()
        limits.addWidget(ToolNameLabel(100, self.tr('Padding')))
        limits.addStretch()
        self.minimum = QSpinBox(self)
        self.maximum = QSpinBox(self)
        for editor, name in ((self.minimum, self.tr('Minimum padding')), (self.maximum, self.tr('Maximum padding'))):
            configure_slider_value_editor(editor, ' px')
            editor.setAccessibleName(name)
            editor.setToolTip(name)
        limits.addWidget(self.minimum)
        limits.addWidget(QLabel('–', self))
        limits.addWidget(self.maximum)
        layout.addLayout(limits)
        self.setToolTip(self.tr(
            'Target crop area relative to the edit area for all Qwen inpainting, including batch runs.\n'
            'Each margin is capped at half the edit width or height, then limited to the padding range and clipped at image edges.'
        ))
        self.set_padding(pcfg.drawpanel.qwen_padding)
        self.ratio_slider.valueChanged.connect(self._slider_changed)
        self.ratio.valueChanged.connect(self._update_padding)
        self.minimum.valueChanged.connect(self._update_padding)
        self.maximum.valueChanged.connect(self._update_padding)

    def set_padding(self, padding: QwenPadding) -> None:
        with QSignalBlocker(self.ratio), QSignalBlocker(self.minimum), QSignalBlocker(self.maximum):
            self.ratio.setValue(padding.ratio)
            self.ratio_slider.setValue(round(padding.ratio * 10))
            self.minimum.setRange(0, padding.maximum)
            self.maximum.setRange(padding.minimum, QwenPadding.MAX_PIXELS)
            self.minimum.setValue(padding.minimum)
            self.maximum.setValue(padding.maximum)

    def _slider_changed(self, value: int) -> None:
        self.ratio.setValue(value / 10)

    def _update_padding(self) -> None:
        padding = QwenPadding(self.ratio.value(), self.minimum.value(), self.maximum.value())
        pcfg.drawpanel.qwen_padding = padding
        editor = self.sender()
        if editor is self.minimum:
            self.maximum.setMinimum(padding.minimum)
        elif editor is self.maximum:
            self.minimum.setMaximum(padding.maximum)
        else:
            self.ratio_slider.setValue(round(padding.ratio * 10))


class DrawingInpainterMenu(ModuleSelectionMenu):
    """Use shared menu rendering with draw-panel-owned selection values.

    >>> DrawingInpainterMenu.__name__
    'DrawingInpainterMenu'
    """

    def selectedProfileId(self) -> str:
        return pcfg.drawpanel.inpaint_llm_id

    def _profileSettingValue(self, profile: LLMProfile, key: str) -> str:
        if key == 'image_model' and profile.id == self.selectedProfileId():
            return pcfg.drawpanel.inpaint_llm_model or profile.image_model
        return super()._profileSettingValue(profile, key)

    def selectLLMProfile(self, profile_id: str, *, model: str | None = None) -> None:
        profile = profile_by_id(pcfg.module.llm_profiles, profile_id)
        if profile is None or not profile.support_image:
            return
        if model is not None:
            pcfg.drawpanel.inpaint_llm_model = model
        elif profile_id != self.selectedProfileId():
            pcfg.drawpanel.inpaint_llm_model = profile.image_model
        pcfg.drawpanel.inpaint_llm_id = profile_id
        pcfg.drawpanel.inpainter = LLM_INPAINT_KEY
        with QSignalBlocker(self.selector):
            self.selector.setCurrentText(LLM_INPAINT_KEY)
        self.llm_profile_changed.emit(profile_id)

    def selectLLMProfileSetting(self, profile_id: str, key: str, value: str) -> None:
        if key == 'image_model':
            self.selectLLMProfile(profile_id, model=value)


class InpainterSelectorRow(Widget):
    """Shared draw-tool selection and optional per-request prompt override.

    >>> InpainterSelectorRow.__name__
    'InpainterSelectorRow'
    """

    selection_changed = Signal()
    prompt_changed = Signal()
    config_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        row = QHBoxLayout()
        row.addWidget(ToolNameLabel(100, self.tr('Inpainter')))
        self.selector = QComboBox(self)
        self.selector.hide()
        self.selector.currentTextChanged.connect(self._onSelectionChanged)
        self.tool_button = ModuleSelectionToolButton(self)
        self.tool_button.setObjectName('DrawingInpainterSelector')
        self.tool_button.setFixedHeight(CONFIG_COMBOBOX_HEIGHT)
        self.tool_button.setMinimumWidth(CONFIG_COMBOBOX_SHORT)
        self.tool_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.tool_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = DrawingInpainterMenu(self.selector, self.tr('Inpainter'), LLM_MODALITY_IMAGE, self.tool_button)
        self.menu.llm_profile_changed.connect(self._onSelectionChanged)
        self.tool_button.setMenu(self.menu)
        row.addWidget(self.tool_button, 1)
        self.config_button = QPushButton(self)
        self.config_button.setObjectName('DrawingInpainterConfigButton')
        self.config_button.setFixedSize(24, 24)
        self.config_button.setIcon(
            QIcon(themed_icon_path('leftbar_config_activate.svg'))
        )
        self.config_button.setToolTip(self.tr('Config'))
        self.config_button.setAccessibleName(self.tr('Config'))
        self.config_button.clicked.connect(self.config_requested)
        row.addWidget(self.config_button)

        self.prompt_panel = Widget(self)
        self.prompt_panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        prompt_layout = QVBoxLayout(self.prompt_panel)
        prompt_layout.setContentsMargins(0, 0, 0, 0)
        prompt_label = QLabel(self.tr('Prompt override'), self.prompt_panel)
        prompt_layout.addWidget(prompt_label)
        self.prompt_edit = QPlainTextEdit(self.prompt_panel)
        self.prompt_edit.setFixedHeight(90)
        self.prompt_edit.textChanged.connect(self._onPromptChanged)
        prompt_layout.addWidget(self.prompt_edit)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(row)
        self.syncFromConfig()

    def setOptions(self, options: list[str]) -> None:
        with QSignalBlocker(self.selector):
            self.selector.clear()
            self.selector.addItems(options)
            self.selector.setCurrentText(pcfg.drawpanel.inpainter)
        self.syncFromConfig()

    def syncFromConfig(self) -> None:
        if self.selector.currentText() != pcfg.drawpanel.inpainter:
            with QSignalBlocker(self.selector):
                self.selector.setCurrentText(pcfg.drawpanel.inpainter)
        text = self.menu.selectedText()
        self.tool_button.setText(text)
        self.tool_button.setToolTip(text)
        promptable = is_promptable_inpainter(pcfg.drawpanel.inpainter)
        self.prompt_panel.setVisible(promptable)
        if promptable:
            hint = (self.tr('Leave blank to use the selected profile’s inpainting prompt.')
                    if self.menu.isCurrentLLM() else self.tr('Leave blank to use the inpainter’s default prompt.'))
            if self.prompt_edit.placeholderText() != hint:
                self.prompt_edit.setPlaceholderText(hint)
        prompt = pcfg.drawpanel.inpaint_prompt_override
        if self.prompt_edit.toPlainText() != prompt:
            with QSignalBlocker(self.prompt_edit):
                self.prompt_edit.setPlainText(prompt)

    def _onSelectionChanged(self) -> None:
        pcfg.drawpanel.inpainter = self.selector.currentText()
        self.selection_changed.emit()

    def _onPromptChanged(self) -> None:
        pcfg.drawpanel.inpaint_prompt_override = self.prompt_edit.toPlainText()
        self.prompt_changed.emit()


class InpaintPanel(Widget):

    shapeChanged = Signal(int)

    thicknessChanged = Signal(int)
    toleranceChanged = Signal(int)
    rangeChanged = Signal(int)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        (
            self.thicknessSlider,
            self.thicknessSpinBox,
            thickness_control_layout,
        ) = _create_thickness_control(self)
        self.thicknessSlider.valueChanged.connect(self.on_thickness_changed)
        self.thicknessSpinBox.valueChanged.connect(self.on_thickness_changed)

        self.thickness_row = Widget(self)
        thickness_layout = QHBoxLayout(self.thickness_row)
        thickness_layout.setContentsMargins(0, 0, 0, 0)
        thickness_layout.setSpacing(10)
        thickness_label = ToolNameLabel(100, self.tr('Thickness'))
        thickness_layout.addWidget(thickness_label)
        thickness_layout.addLayout(thickness_control_layout, 1)

        shape_label = ToolNameLabel(100, self.tr('Tool Type'))
        self.shapeCombobox = QComboBox(self)
        for name, shape in (
            (self.tr('Circle Brush'), PenShape.Circle),
            (self.tr('Rectangle Brush'), PenShape.Rectangle),
            (self.tr('Magic Wand'), PenShape.MagicWand),
            (self.tr('Polygon'), PenShape.Polygon),
        ):
            self.shapeCombobox.addItem(name, shape)
        self.shapeCombobox.currentIndexChanged.connect(self.on_shape_changed)
        self.shapeCombobox.setToolTip(self.tr(
            'Polygon: click vertices, then press Enter or click near the start to close. Ctrl-click ignores snapping. Right-click vertices to restore the original image. Esc or the opposite button cancels.'
        ))
        shape_layout = QHBoxLayout()
        shape_layout.addWidget(shape_label)
        shape_layout.addWidget(self.shapeCombobox)

        self.fill_mode_row = Widget(self)
        fill_mode_layout = QHBoxLayout(self.fill_mode_row)
        fill_mode_layout.setContentsMargins(0, 0, 0, 0)
        fill_mode_layout.setSpacing(10)
        fill_mode_layout.addWidget(ToolNameLabel(100, self.tr('Selection Mode')))
        self.fillModeCombobox = QComboBox(self.fill_mode_row)
        self.fillModeCombobox.addItems([
            self.tr('Selection'),
            self.tr('Selection Interior'),
            self.tr('Selection + Interior'),
        ])
        self.fillModeChanged = self.fillModeCombobox.currentIndexChanged
        fill_mode_layout.addWidget(self.fillModeCombobox)

        self.tolerance_row, self.toleranceSlider = _labeled_paint_slider(
            self,
            self.tr('Tolerance'),
            0,
            MAGICWAND_TOLERANCE_MAX,
            32,
        )
        self.toleranceSlider.valueChanged.connect(self.toleranceChanged)
        self.range_row, self.rangeSlider = _labeled_paint_slider(
            self,
            self.tr('Range'),
            -MAGICWAND_RANGE_LIMIT,
            MAGICWAND_RANGE_LIMIT,
            0,
        )
        self.rangeSlider.valueChanged.connect(self.rangeChanged)

        self.inpainter_selector = InpainterSelectorRow(self)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self.inpainter_selector)
        layout.addWidget(self.inpainter_selector.prompt_panel)
        layout.addWidget(self.thickness_row)
        layout.addLayout(shape_layout)
        layout.addWidget(self.fill_mode_row)
        layout.addWidget(self.tolerance_row)
        layout.addWidget(self.range_row)
        layout.setSpacing(14)
        self.sync_shape_controls()

    def on_thickness_changed(self, value: int) -> None:
        sender = self.sender()
        if sender is self.thicknessSlider:
            with QSignalBlocker(self.thicknessSpinBox):
                self.thicknessSpinBox.setValue(value)
            if self.thicknessSlider.hasFocus():
                self.thicknessChanged.emit(value)
        elif sender is self.thicknessSpinBox:
            self.thicknessSlider.setValue(value)
            self.thicknessChanged.emit(value)

    @property
    def shape(self) -> int:
        return self.shapeCombobox.currentData()

    def on_shape_changed(self) -> None:
        self.shapeChanged.emit(self.shape)

    @property
    def fill_mode(self) -> int:
        return self.fillModeCombobox.currentIndex()

    def set_fill_mode(self, mode: int) -> None:
        self.fillModeCombobox.setCurrentIndex(mode)

    def is_magic_wand(self) -> bool:
        return self.shape == PenShape.MagicWand

    def sync_shape_controls(self) -> None:
        wand = self.is_magic_wand()
        self.thickness_row.setVisible(self.shape in (PenShape.Circle, PenShape.Rectangle))
        self.tolerance_row.setVisible(wand)
        self.range_row.setVisible(wand)
        self.fill_mode_row.setVisible(wand)


class PenConfigPanel(Widget):
    thicknessChanged = Signal(int)
    colorChanged = Signal(list)
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        (
            self.thicknessSlider,
            self.thicknessSpinBox,
            thickness_control_layout,
        ) = _create_thickness_control(self)
        self.thicknessSlider.valueChanged.connect(self.on_thickness_changed)
        self.thicknessSpinBox.valueChanged.connect(self.on_thickness_changed)
        self.alphaSlider = PaintQSlider()
        self.alphaSlider.setRange(0, 255)
        self.alphaSlider.setValue(255)
        self.alphaSlider.valueChanged.connect(self.on_alpha_changed)

        self.colorPicker = ColorPickerLabel()
        self.colorPicker.colorChanged.connect(self.on_color_changed)
        
        color_label = ToolNameLabel(None, self.tr('Color'))
        alpha_label = ToolNameLabel(None, self.tr('Alpha'))
        color_layout = QHBoxLayout()
        color_layout.addWidget(color_label)
        color_layout.addWidget(self.colorPicker)
        color_layout.addWidget(alpha_label)
        color_layout.addWidget(self.alphaSlider)
        
        thickness_layout = QHBoxLayout()
        thickness_label = ToolNameLabel(100, self.tr('Thickness'))
        thickness_layout.addWidget(thickness_label)
        thickness_layout.addLayout(thickness_control_layout, 1)
        thickness_layout.setSpacing(10)

        shape_label = ToolNameLabel(100, self.tr('Shape'))
        self.shapeCombobox = QComboBox(self)
        self.shapeCombobox.addItems([
            self.tr('Circle'),
            self.tr('Rectangle'),
            # self.tr('Triangle')
        ])
        self.shapeChanged = self.shapeCombobox.currentIndexChanged
        shape_layout = QHBoxLayout()
        shape_layout.addWidget(shape_label)
        shape_layout.addWidget(self.shapeCombobox)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addLayout(color_layout)
        layout.addLayout(thickness_layout)
        layout.addLayout(shape_layout)
        layout.setSpacing(20)

    def on_thickness_changed(self, value: int) -> None:
        sender = self.sender()
        if sender is self.thicknessSlider:
            with QSignalBlocker(self.thicknessSpinBox):
                self.thicknessSpinBox.setValue(value)
            if self.thicknessSlider.hasFocus():
                self.thicknessChanged.emit(value)
        elif sender is self.thicknessSpinBox:
            self.thicknessSlider.setValue(value)
            self.thicknessChanged.emit(value)

    def on_alpha_changed(self):
        color = self.colorPicker.rgba()
        color = [color[0], color[1], color[2], self.alphaSlider.value()]
        self.colorPicker.setPickerColor(color)
        self.colorChanged.emit(color)

    def on_color_changed(self):
        color = self.colorPicker.rgba()
        color = [color[0], color[1], color[2], self.alphaSlider.value()]
        self.colorChanged.emit(color)

    @property
    def shape(self):
        return self.shapeCombobox.currentIndex()


class ShapeFillPanel(Widget):
    def __init__(self, parent: Widget | None = None) -> None:
        super().__init__(parent)
        self.shapeCombobox = QComboBox(self)
        self.shapeCombobox.addItem(self.tr('Rectangle'), 'rectangle')
        self.shapeCombobox.addItem(self.tr('Ellipse'), 'ellipse')
        self.shapeCombobox.currentIndexChanged.connect(self.on_shape_changed)
        self.colorPicker = ColorPickerLabel(self)
        self.colorPicker.setPickerColor(QColor(pcfg.drawpanel.shape_fill_color))
        self.colorPicker.setToolTip(self.tr('Fill Color'))
        self.colorPicker.colorChanged.connect(self.on_color_changed)

        layout = QGridLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addWidget(ToolNameLabel(100, self.tr('Shape')), 0, 0)
        layout.addWidget(self.shapeCombobox, 0, 1)
        layout.addWidget(ToolNameLabel(100, self.tr('Color')), 1, 0)
        layout.addWidget(self.colorPicker, 1, 1, Qt.AlignmentFlag.AlignLeft)
        self.alphaSlider = PaintQSlider()
        self.alphaSlider.setRange(0, 255)
        self.alphaSlider.setValue(pcfg.drawpanel.shape_fill_alpha)
        self.alphaSlider.valueChanged.connect(self.on_alpha_changed)
        layout.addWidget(ToolNameLabel(100, self.tr('Alpha')), 2, 0)
        layout.addWidget(self.alphaSlider, 2, 1)

        self.borderChecker = QCheckBox(self.tr('Border'), self)
        self.borderChecker.setToolTip(self.tr('Draw shape with border'))
        self.borderChecker.setChecked(pcfg.drawpanel.shape_border_enabled)
        self.borderChecker.toggled.connect(self.on_border_enabled_changed)
        layout.addWidget(self.borderChecker, 3, 0, 1, 2)
        (
            self.borderWidthSlider,
            self.borderWidthSpinBox,
            border_width_layout,
        ) = _create_thickness_control(self)
        self.borderWidthSlider.setValue(pcfg.drawpanel.shape_border_width)
        self.borderWidthSpinBox.setValue(pcfg.drawpanel.shape_border_width)
        self.borderWidthSlider.valueChanged.connect(self.on_border_width_changed)
        self.borderWidthSpinBox.valueChanged.connect(self.on_border_width_changed)
        self.borderWidthLabel = ToolNameLabel(100, self.tr('Border Width'))
        layout.addWidget(self.borderWidthLabel, 4, 0)
        layout.addLayout(border_width_layout, 4, 1)
        self.borderColorPicker = ColorPickerLabel(self)
        self.borderColorPicker.setPickerColor(QColor(pcfg.drawpanel.shape_border_color))
        self.borderColorPicker.setToolTip(self.tr('Border Color'))
        self.borderColorPicker.colorChanged.connect(self.on_border_color_changed)
        self.borderColorLabel = ToolNameLabel(100, self.tr('Border Color'))
        layout.addWidget(self.borderColorLabel, 5, 0)
        layout.addWidget(self.borderColorPicker, 5, 1, Qt.AlignmentFlag.AlignLeft)
        layout.setVerticalSpacing(14)
        self.sync_border_controls()

    def sync_border_controls(self) -> None:
        enabled = self.borderChecker.isChecked()
        for widget in (
            self.borderWidthLabel, self.borderWidthSlider, self.borderWidthSpinBox,
            self.borderColorLabel, self.borderColorPicker,
        ):
            widget.setEnabled(enabled)

    def on_border_enabled_changed(self, checked: bool) -> None:
        pcfg.drawpanel.shape_border_enabled = checked
        self.sync_border_controls()

    def on_border_width_changed(self, value: int) -> None:
        # Mirror the pen thickness pair: either editor updates the other.
        if self.sender() is self.borderWidthSlider:
            with QSignalBlocker(self.borderWidthSpinBox):
                self.borderWidthSpinBox.setValue(value)
        else:
            with QSignalBlocker(self.borderWidthSlider):
                self.borderWidthSlider.setValue(value)
        pcfg.drawpanel.shape_border_width = value

    def on_border_color_changed(self, valid: bool) -> None:
        if valid:
            pcfg.drawpanel.shape_border_color = self.borderColorPicker.color.name()

    def set_border_width(self, value: int) -> None:
        with QSignalBlocker(self.borderWidthSlider), QSignalBlocker(self.borderWidthSpinBox):
            self.borderWidthSlider.setValue(value)
            self.borderWidthSpinBox.setValue(value)

    def on_alpha_changed(self, value: int) -> None:
        pcfg.drawpanel.shape_fill_alpha = value

    def on_shape_changed(self) -> None:
        pcfg.drawpanel.shape_fill_shape = self.shapeCombobox.currentData()

    def on_color_changed(self, valid: bool) -> None:
        if valid:
            pcfg.drawpanel.shape_fill_color = self.colorPicker.color.name()


class RectPanel(Widget):
    dilate_ksize_changed = Signal()
    mask_changed = Signal()
    delete_btn_clicked = Signal()
    inpaint_btn_clicked = Signal()
    template_manage_requested = Signal()
    erase_retry_requested = Signal()
    erase_all_requested = Signal()
    erase_all_undo_requested = Signal()
    sample_undo_requested = Signal()
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        self.dilate_label = ToolNameLabel(100, self.tr('Dilate'))
        self.dilate_slider = PaintQSlider()
        self.dilate_slider.setRange(0, 100)
        self.dilate_slider.show_hover_value = False
        self.dilate_slider.valueChanged.connect(self.dilate_ksize_changed)
        self.dilateSpinBox = QSpinBox(self)
        self.dilateSpinBox.setProperty('paintSliderValueEditor', True)
        self.dilateSpinBox.setRange(0, 100)
        self.dilateSpinBox.setValue(self.dilate_slider.value())
        self.dilateSpinBox.setSuffix(' px')
        self.dilateSpinBox.setAlignment(Qt.AlignmentFlag.AlignCenter)
        button_symbols = getattr(
            QAbstractSpinBox, 'ButtonSymbols', QAbstractSpinBox
        )
        self.dilateSpinBox.setButtonSymbols(button_symbols.NoButtons)
        self.dilateSpinBox.setKeyboardTracking(False)
        self.dilateSpinBox.setFixedSize(60, 22)
        self.dilate_slider.valueChanged.connect(self.dilateSpinBox.setValue)
        self.dilateSpinBox.valueChanged.connect(self.dilate_slider.setValue)
        self.methodComboBox = QComboBox()
        self.methodComboBox.setFixedHeight(CONFIG_COMBOBOX_HEIGHT)
        self.methodComboBox.setFixedWidth(CONFIG_COMBOBOX_SHORT)
        self.methodComboBox.addItems([
            self.tr('method 1'), 
            self.tr('method 2'),
            self.tr('Use Existing Mask'),
            self.tr('Fill with Background Color'),
            self.tr('Color Component Mask'),
            self.tr('Watermark'),
        ])
        self.methodComboBox.activated.connect(self.on_inpaint_seg_method_changed)
        self.watermark_action = QComboBox(self)
        self.watermark_action.addItem(self.tr('Automatic removal'), ERASE_WATERMARK_METHOD)
        self.watermark_action.addItem(self.tr('Restore from Template'), 5)
        self.watermark_action.addItem(self.tr('Collect Template Sample'), 6)
        self.watermark_action.activated.connect(self.on_inpaint_seg_method_changed)
        self.watermark_action.currentIndexChanged.connect(self._sync_template_controls)
        self.templateComboBox = QComboBox(self)
        self.templateComboBox.setIconSize(QSize(28, 28))
        self.templateComboBox.addItem(self.tr('Automatic template'), None)
        self.templateComboBox.currentIndexChanged.connect(self.mask_changed)
        self.template_status = QLabel(self)
        self.template_status.setWordWrap(True)
        self.template_color_mode = QComboBox(self)
        self.template_color_mode.addItem(self.tr('Restored color: Automatic'), 'auto')
        self.template_color_mode.addItem(self.tr('Restored color: Color'), 'color')
        self.template_color_mode.addItem(self.tr('Restored color: Grayscale'), 'grayscale')
        self.template_color_mode.setToolTip(self.tr(
            'Automatic keeps color if at least 5% of the page is colored, and otherwise removes '
            'leftover tints by turning the restored area gray.'))
        self.template_color_mode.setCurrentIndex(self.template_color_mode.findData(pcfg.drawpanel.rectool_template_grayscale))
        self.template_color_mode.currentIndexChanged.connect(self._on_template_color_mode_changed)
        self.template_transform_checker = QCheckBox(self.tr('Also find rotated or resized marks'))
        self.template_transform_checker.setToolTip(self.tr(
            'When no template matches as collected, search again with rotation up to 32 degrees and size '
            'from 60% to 170%. This also finds thin marks and takes a few seconds.'))
        self.template_transform_checker.setChecked(pcfg.drawpanel.rectool_template_transform)
        self.template_transform_checker.toggled.connect(self._on_template_transform_changed)
        self.erase_retry_btn = QPushButton(self.tr('Retry with the Other Method'))
        self.erase_retry_btn.setToolTip(self.tr(
            'Undo the last watermark removal and repeat it, switching between background fill and template restoration.'))
        self.erase_retry_btn.setEnabled(False)
        self.erase_retry_btn.clicked.connect(self.erase_retry_requested)
        self.erase_all_btn = QPushButton(self.tr('Erase on All Pages'))
        self.erase_all_btn.setToolTip(self.tr(
            'Search all pages for the watermarks of all colored templates and erase those that match. '
            'No rectangle is needed.'))
        self.erase_all_btn.clicked.connect(self.erase_all_requested)
        self.erase_all_undo_btn = QPushButton(self.tr('Undo Erasing on All Pages'))
        self.erase_all_undo_btn.setToolTip(self.tr(
            'Restore the pages as they were before the last run. Available until another project is opened '
            'or the program is closed.'))
        self.erase_all_undo_btn.setEnabled(False)
        self.erase_all_undo_btn.clicked.connect(self.erase_all_undo_requested)
        self.template_manage_btn = QPushButton(self.tr('Manage Templates'))
        self.template_manage_btn.clicked.connect(self.template_manage_requested)
        self.sample_options = Widget(self)
        sample_layout = QVBoxLayout(self.sample_options)
        sample_layout.setContentsMargins(0, 0, 0, 0)
        self.sample_source = QComboBox(self)
        self.sample_source.addItems([self.tr('Original image'), self.tr('Current inpainted image')])
        self.sample_source.setCurrentIndex(0 if pcfg.drawpanel.rectool_sample_original else 1)
        self.sample_source.currentIndexChanged.connect(self._sample_options_changed)
        self.sample_background = QComboBox(self)
        self.sample_background.addItems([self.tr('Automatic background'), self.tr('Known flat background'), self.tr('Unknown background')])
        self.sample_background.currentIndexChanged.connect(self.mask_changed)
        self.sample_group = QComboBox(self)
        self.sample_group.setEditable(True)
        self.sample_group.addItem(self.tr('Automatic group'), '')
        self.sample_group.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.sample_all_pages = QCheckBox(self.tr('Collect from all pages at this position'))
        self.sample_all_pages.setToolTip(self.tr(
            'For a colored watermark at the same place on many pages. Draw a rectangle around it on one page. '
            'The original images of all pages are searched there, pages without it are skipped, and only the '
            'measured result is saved. Earlier samples of the same watermark are excluded, not deleted.'))
        self.sample_fill = QCheckBox(self.tr('Fill after collecting'))
        self.sample_fill.setToolTip(self.tr('Fill with background after collecting'))
        self.sample_fill.setChecked(pcfg.drawpanel.rectool_sample_fill)
        self.sample_fill.toggled.connect(self._sample_options_changed)
        self.sample_color_mode = QComboBox(self)
        self.sample_color_mode.addItem(self.tr('Watermark color: Automatic'), 'auto')
        self.sample_color_mode.addItem(self.tr('Watermark color: Color'), 'color')
        self.sample_color_mode.addItem(self.tr('Watermark color: Grayscale'), 'grayscale')
        self.sample_color_mode.setToolTip(self.tr(
            'Automatic treats a mark as grayscale if less than 20% of it is colored, and skips dark text. '
            'For a grayscale mark, draw the rectangle around the mark alone on a flat background, '
            'preferably white, then set its opacity in Manage Templates.'))
        self.sample_color_mode.setCurrentIndex(self.sample_color_mode.findData(pcfg.drawpanel.rectool_sample_grayscale))
        self.sample_color_mode.currentIndexChanged.connect(self._sample_options_changed)
        self.sample_preview = QLabel(self)
        self.sample_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sample_preview.setToolTip(self.tr('Sample image (left), sample mask (right)'))
        self.sample_undo = QPushButton(self.tr('Undo Sample Collection'))
        self.sample_undo.clicked.connect(self.sample_undo_requested)
        self.sample_undo.setEnabled(False)
        for control in (self.sample_source, self.sample_background, self.sample_color_mode, self.sample_fill):
            self.sample_all_pages.toggled.connect(control.setDisabled)
        for control in (self.sample_all_pages, self.sample_source, self.sample_background, self.sample_group, self.sample_color_mode,
                        self.sample_fill, self.sample_preview, self.sample_undo):
            sample_layout.addWidget(control)
        self.sample_options.hide()
        self.templateComboBox.hide()
        self.template_status.hide()
        self.methodComboBox.currentIndexChanged.connect(self._sync_template_controls)
        self.use_mask_checker = QCheckBox(self.tr('Use mask'))
        self.use_mask_checker.setToolTip(self.tr(
            'When unchecked, LLM inpainters receive no mask and the entire rectangle is replaced. '
            'Local inpainters treat the entire rectangle as masked.'
        ))
        self.use_mask_checker.setChecked(pcfg.drawpanel.rectool_use_mask)
        self.use_mask_checker.toggled.connect(self.on_use_mask_changed)
        self.autoChecker = QCheckBox(self.tr("Auto"))
        self.autoChecker.setToolTip(self.tr("run inpainting automatically."))
        self.autoChecker.stateChanged.connect(self.on_auto_changed)
        self.inpaint_btn = QPushButton(self.tr("Inpaint"))
        self.inpaint_btn.setToolTip(self.tr("Space"))
        self.inpaint_btn.clicked.connect(self.inpaint_btn_clicked)
        self.delete_btn = QPushButton(self.tr("Delete"))
        self.delete_btn.setToolTip(self.tr('Ctrl+D'))
        self.delete_btn.clicked.connect(self.delete_btn_clicked)
        self.btnlayout = QHBoxLayout()
        self.btnlayout.addWidget(self.inpaint_btn)
        self.btnlayout.addWidget(self.delete_btn)

        self.inpainter_selector = InpainterSelectorRow(self)

        dilate_control_layout = QHBoxLayout()
        dilate_control_layout.setContentsMargins(0, 0, 0, 0)
        dilate_control_layout.setSpacing(8)
        dilate_control_layout.addWidget(self.dilate_slider, 1)
        dilate_control_layout.addWidget(self.dilateSpinBox)

        glayout = QGridLayout()
        glayout.addWidget(self.dilate_label, 0, 0)
        glayout.addLayout(dilate_control_layout, 0, 1)
        glayout.addWidget(self.autoChecker, 1, 0)
        glayout.addWidget(self.methodComboBox, 1, 1)
        glayout.addWidget(self.use_mask_checker, 2, 0, 1, 2)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self.inpainter_selector)
        layout.addLayout(glayout)
        layout.addWidget(self.watermark_action)
        layout.addWidget(self.templateComboBox)
        layout.addWidget(self.sample_options)
        layout.addWidget(self.template_status)
        layout.addWidget(self.erase_retry_btn)
        layout.addWidget(self.erase_all_btn)
        layout.addWidget(self.erase_all_undo_btn)
        layout.addWidget(self.template_transform_checker)
        layout.addWidget(self.template_color_mode)
        layout.addWidget(self.template_manage_btn)
        layout.addWidget(self.inpainter_selector.prompt_panel)
        layout.addLayout(self.btnlayout)
        layout.setSpacing(14)
        self.on_use_mask_changed()

    def method(self) -> int:
        """Return the stable saved method, independent of its visible combo index."""
        index = self.methodComboBox.currentIndex()
        return self.watermark_action.currentData() if index == 5 else index

    def set_method(self, method: int) -> None:
        with QSignalBlocker(self.methodComboBox), QSignalBlocker(self.watermark_action):
            if method >= 5:
                self.watermark_action.setCurrentIndex(self.watermark_action.findData(method))
                self.methodComboBox.setCurrentIndex(5)
            else:
                self.methodComboBox.setCurrentIndex(method)
        self._sync_template_controls()

    def _sync_template_controls(self) -> None:
        use_mask = self.use_mask_checker.isChecked()
        method = self.method()
        watermark = use_mask and method >= 5
        erasing = watermark and method == ERASE_WATERMARK_METHOD
        restoring = watermark and method in (5, ERASE_WATERMARK_METHOD)
        collecting = watermark and method == 6
        self.watermark_action.setVisible(watermark)
        for button in (self.erase_retry_btn, self.erase_all_btn, self.erase_all_undo_btn):
            button.setVisible(erasing)
        self.templateComboBox.setVisible(restoring)
        self.template_transform_checker.setVisible(restoring)
        self.template_color_mode.setVisible(restoring)
        self.sample_options.setVisible(collecting)
        self.autoChecker.setVisible(not collecting)
        self.inpaint_btn.setVisible(not collecting and not self.autoChecker.isChecked())
        self.delete_btn.setVisible(not collecting and not self.autoChecker.isChecked())
        self.template_manage_btn.setVisible(watermark)
        self.template_status.setVisible(watermark)
        for control in (self.dilate_label, self.dilate_slider, self.dilateSpinBox):
            control.setEnabled(use_mask)

    def _sample_options_changed(self, value: int | bool) -> None:
        pcfg.drawpanel.rectool_sample_original = self.sample_source.currentIndex() == 0
        pcfg.drawpanel.rectool_sample_fill = self.sample_fill.isChecked()
        pcfg.drawpanel.rectool_sample_grayscale = self.sample_color_mode.currentData()
        self.mask_changed.emit()

    def _on_template_transform_changed(self, enabled: bool) -> None:
        pcfg.drawpanel.rectool_template_transform = enabled
        self.mask_changed.emit()

    def _on_template_color_mode_changed(self) -> None:
        pcfg.drawpanel.rectool_template_grayscale = self.template_color_mode.currentData()

    def on_inpaint_seg_method_changed(self) -> None:
        method = self.method()
        if pcfg.drawpanel.rectool_method != method:
            self.template_status.clear()
        pcfg.drawpanel.rectool_method = method
        self.mask_changed.emit()

    def on_use_mask_changed(self) -> None:
        use_mask = self.use_mask_checker.isChecked()
        pcfg.drawpanel.rectool_use_mask = use_mask
        hint = '' if use_mask else self.tr('Enable Use mask to change the mask method and dilation.')
        for control in (self.dilate_label, self.dilate_slider, self.methodComboBox):
            control.setEnabled(use_mask)
            control.setToolTip(hint)
        self._sync_template_controls()
        self.mask_changed.emit()

    def on_auto_changed(self):
        pcfg.drawpanel.rectool_auto = self.autoChecker.isChecked()
        self._sync_template_controls()

    def auto(self) -> bool:
        return self.autoChecker.isChecked() and (not self.use_mask_checker.isChecked() or self.method() != 6)

    def post_process_mask(self, mask: np.ndarray) -> np.ndarray:
        if mask is None:
            return None
        ksize = self.dilate_slider.value()
        if ksize == 0:
            return mask
        element = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * ksize + 1, 2 * ksize + 1),(ksize, ksize))
        return cv2.dilate(mask, element)


class DrawingPanel(Widget):

    scale_tool_pos: QPointF = None
    inpainter_config_requested = Signal()

    def __init__(self, canvas: Canvas, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setObjectName('DrawingPanel')
        self.module_manager: ModuleManager = None
        self.canvas = canvas
        self.inpaint_stroke: StrokeImgItem = None
        self.rect_inpaint_dict: dict = None
        self._watermark_project_dir: str | None = None
        self._sample_group_project_dir: str | None = None
        self._sample_history_project: str | None = None
        self.sample_undo_stack = QUndoStack(self)
        self._watermark_templates = None
        self.inpaint_mask_array: np.ndarray = None
        self.extracted_imask_array: np.ndarray = None

        border_pen = QPen(INPAINT_BRUSH_COLOR, 3, Qt.PenStyle.DashLine)
        self.inpaint_mask_item: PixmapItem = PixmapItem(border_pen)
        self.inpaint_mask_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.scale_circle = QGraphicsEllipseItem()
        self.magic_wand_preview_item = QGraphicsPixmapItem()
        self.magic_wand_preview_item.setData(CONTROL_ITEM_DATA_KEY, True)
        self.magic_wand_preview_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.magic_wand_preview_item.setAcceptHoverEvents(False)
        self.magic_wand_preview_item.setZValue(20)
        self.magic_wand_preview_item.hide()
        self._magic_wand_hover_pos: QPointF | None = None
        self._magic_wand_hover_seed = None
        self._magic_wand_generation = 0
        self._magic_wand_future: Future[tuple[np.ndarray, int, int] | None] | None = None
        self._magic_wand_future_seed = None
        self._magic_wand_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix='magic-wand-preview',
        )
        # The worker owns only NumPy data; destruction never waits on it or
        # leaves a callback holding a deleted QWidget wrapper.
        self.destroyed.connect(
            lambda _obj=None, executor=self._magic_wand_executor:
                executor.shutdown(wait=False, cancel_futures=True)
        )
        self._template_search: _TemplateSearch | None = None
        # Undo order and request of the last applied watermark removal.
        self._last_erase: tuple[int, dict] | None = None
        self._erase_batch: EraseBatch | None = None
        # Templates and options of a batch that waits for the inpainting model.
        self._pending_erase: tuple[str, list[WatermarkTemplate], bool, int] | None = None
        self._template_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='watermark-template-search')
        self.destroyed.connect(
            lambda _obj=None, executor=self._template_executor:
                executor.shutdown(wait=False, cancel_futures=True)
        )
        self._page_scan: _PageScan | None = None
        self._page_scan_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='watermark-page-scan')
        # Reading all pages takes seconds, so closing must also stop a running scan.
        self._page_scan_closing = Event()
        self.destroyed.connect(
            lambda _obj=None, executor=self._page_scan_executor, closing=self._page_scan_closing:
                (closing.set(), executor.shutdown(wait=False, cancel_futures=True))
        )
        self._page_scan_timer = QTimer(self)
        self._page_scan_timer.setInterval(100)
        self._page_scan_timer.timeout.connect(self._poll_page_scan)
        self._template_search_timer = QTimer(self)
        self._template_search_timer.setInterval(40)
        self._template_search_timer.timeout.connect(self._poll_template_search)
        self._magic_wand_hover_timer = QTimer(self)
        self._magic_wand_hover_timer.setSingleShot(True)
        self._magic_wand_hover_timer.setInterval(40)
        self._magic_wand_hover_timer.timeout.connect(self._apply_magic_wand_hover_preview)
        
        canvas.finish_painting.connect(self.on_finish_painting)
        canvas.finish_erasing.connect(self.on_finish_erasing)
        canvas.ctrl_relesed.connect(self.on_canvasctrl_released)
        canvas.begin_scale_tool.connect(self.on_begin_scale_tool)
        canvas.scale_tool.connect(self.on_scale_tool)
        canvas.end_scale_tool.connect(self.on_end_scale_tool)
        canvas.scalefactor_changed.connect(self.on_canvas_scalefactor_changed)
        canvas.end_create_rect.connect(self.on_end_create_rect)
        canvas.end_create_shape_fill.connect(self.fill_shape)
        canvas.inpaint_polygon_finished.connect(self.on_inpaint_polygon_finished)
        canvas.magic_wand_clicked.connect(self.on_magic_wand_clicked)
        canvas.magic_wand_hover.connect(self.on_magic_wand_hover)
        canvas.magic_wand_hover_left.connect(self.clear_magic_wand_preview)
        canvas.image_layers_updated.connect(self._refresh_magic_wand_preview)

        self.currentTool: DrawToolCheckBox = None
        self.handTool = DrawToolCheckBox()
        self.handTool.setObjectName("DrawHandTool")
        self.handTool.checked.connect(self.on_use_handtool)
        self.handTool.stateChanged.connect(self.on_handchecker_changed)
        self.inpaintTool = DrawToolCheckBox()
        self.inpaintTool.setObjectName("DrawInpaintTool")
        self.inpaintTool.checked.connect(self.on_use_inpainttool)
        self.inpaintTool.stateChanged.connect(self.on_brushchecker_changed)
        self.inpaintConfigPanel = InpaintPanel()
        self.inpaintConfigPanel.thicknessChanged.connect(self.setInpaintToolWidth)
        self.inpaintConfigPanel.shapeChanged.connect(self.setInpaintShape)
        self.inpaintConfigPanel.toleranceChanged.connect(self.on_magicwand_tolerance_changed)
        self.inpaintConfigPanel.rangeChanged.connect(self.on_magicwand_range_changed)
        self.inpaintConfigPanel.fillModeChanged.connect(self.on_magicwand_fill_mode_changed)

        self.rectTool = DrawToolCheckBox()
        self.rectTool.setObjectName("DrawRectTool")
        self.rectTool.checked.connect(self.on_use_recttool)
        self.rectTool.stateChanged.connect(self.on_rectchecker_changed)
        self.rectPanel = RectPanel()
        self.rectPanel.inpaint_btn_clicked.connect(self.on_rect_inpaintbtn_clicked)
        self.rectPanel.delete_btn_clicked.connect(self.on_rect_deletebtn_clicked)
        self.rectPanel.dilate_ksize_changed.connect(self.on_rectool_ksize_changed)
        self.rectPanel.mask_changed.connect(self._update_rect_mask)
        self.rectPanel.template_manage_requested.connect(self._manage_watermark_templates)
        self.rectPanel.erase_retry_requested.connect(self._retry_erase)
        canvas.draw_undo_stack.indexChanged.connect(self._refresh_erase_retry)
        self.rectPanel.sample_undo_requested.connect(self._undo_watermark_sample)
        brush_selector, rect_selector = self._inpainter_selector_rows()
        brush_selector.prompt_changed.connect(rect_selector.syncFromConfig)
        rect_selector.prompt_changed.connect(brush_selector.syncFromConfig)
        for selector_row in (brush_selector, rect_selector):
            selector_row.selection_changed.connect(self.refreshInpainterSelection)
            selector_row.config_requested.connect(
                self.inpainter_config_requested
            )

        self.penTool = DrawToolCheckBox()
        self.penTool.setObjectName("DrawPenTool")
        self.penTool.checked.connect(self.on_use_pentool)
        self.penTool.stateChanged.connect(self.on_brushchecker_changed)
        self.penConfigPanel = PenConfigPanel()
        self.penConfigPanel.thicknessChanged.connect(self.setPenToolWidth)
        self.penConfigPanel.colorChanged.connect(self.setPenToolColor)
        self.penConfigPanel.shapeChanged.connect(self.setPenShape)
        brush_tip = self.tr('Shift-click to draw a straight line. Ctrl+Shift-click constrains it horizontally or vertically.')
        self.penConfigPanel.setToolTip(brush_tip)
        self.inpaintConfigPanel.thickness_row.setToolTip(
            brush_tip + '\n' + self.tr('Hold Ctrl to accumulate brush strokes; release Ctrl to inpaint.')
        )

        self.shapeTool = DrawToolCheckBox()
        self.shapeTool.setObjectName('DrawShapeTool')
        self.shapeTool.setToolTip(self.tr('Shape Fill: left-drag to fill, right-drag to erase'))
        self.shapeTool.setAccessibleName(self.tr('Shape Fill'))
        self.shapeTool.checked.connect(self.on_use_shapetool)
        self.shapeTool.stateChanged.connect(self.on_shapechecker_changed)
        self.shapePanel = ShapeFillPanel()

        toolboxlayout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        toolboxlayout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        toolboxlayout.addWidget(self.handTool)
        toolboxlayout.addWidget(self.inpaintTool)
        toolboxlayout.addWidget(self.penTool)
        toolboxlayout.addWidget(self.rectTool)
        toolboxlayout.addWidget(self.shapeTool)

        self.canvas.painting_pen = self.pentool_pen = \
            QPen(Qt.GlobalColor.black, 1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        self.canvas.erasing_pen = self.erasing_pen = QPen(Qt.GlobalColor.black, 1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        self.inpaint_pen = QPen(INPAINT_BRUSH_COLOR, 1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        
        # self.setPenToolWidth(10)
        # self.setPenToolColor([0, 0, 0, 127])

        self.toolConfigStackwidget = QStackedWidget()
        self.toolConfigStackwidget.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Minimum)
        self.toolConfigStackwidget.addWidget(self.inpaintConfigPanel)
        self.toolConfigStackwidget.addWidget(self.penConfigPanel)
        self.toolConfigStackwidget.addWidget(self.rectPanel)
        self.toolConfigStackwidget.addWidget(self.shapePanel)
        self.qwen_padding = QwenPaddingPanel(self)
        self.toolConfigStackwidget.currentChanged.connect(self._sync_padding_visibility)
        self._sync_padding_visibility()

        self.maskTransperancySlider = PaintQSlider()
        self.maskTransperancySlider.valueChanged.connect(self.canvas.setMaskTransparencyBySlider)
        masklayout = QHBoxLayout()
        masklayout.addWidget(ToolNameLabel(130, self.tr('Mask Opacity')))
        masklayout.addWidget(self.maskTransperancySlider)

        layout = QVBoxLayout(self)
        layout.addLayout(toolboxlayout)
        layout.addWidget(SeparatorWidget())
        layout.addWidget(self.toolConfigStackwidget)
        layout.addWidget(SeparatorWidget())
        layout.addLayout(masklayout)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)

    def _inpainter_selector_rows(self) -> tuple[InpainterSelectorRow, InpainterSelectorRow]:
        return (
            self.inpaintConfigPanel.inpainter_selector,
            self.rectPanel.inpainter_selector,
        )

    def setInpainterOptions(self, options: list[str]) -> None:
        for selector_row in self._inpainter_selector_rows():
            selector_row.setOptions(options)
        self._sync_padding_visibility()

    def refreshInpainterSelection(self) -> None:
        for selector_row in self._inpainter_selector_rows():
            selector_row.syncFromConfig()
        self._sync_padding_visibility()

    def _sync_padding_visibility(self) -> None:
        panel = self.toolConfigStackwidget.currentWidget()
        visible = (
            pcfg.drawpanel.inpainter == 'qwen-image-2-1-turbo'
            and not self.handTool.isChecked()
            and panel in (self.inpaintConfigPanel, self.rectPanel)
        )
        # Keep the shared editors just before the active prompt. The stack itself
        # reserves space for the tallest tool, even when that tool is hidden.
        if visible and self.qwen_padding.parentWidget() is not panel:
            layout = panel.layout()
            layout.insertWidget(layout.indexOf(panel.inpainter_selector.prompt_panel), self.qwen_padding)
        self.qwen_padding.setVisible(visible)

    def setCurrentToolByName(self, tool_name: str):
        try:
            set_method = f'on_use_{tool_name}tool'
            set_method = getattr(self, set_method)
            set_method()
            if self.currentTool is not None:
                self.currentTool.setChecked(True)
        except:
            LOGGER.error(f'{set_method} not found in drawing panel')

    def shortcutSetCurrentToolByName(self, tool_name: str, key=None):
        if key is not None and self.canvas.handle_transform_modal_shortcut(key):
            return
        if self.isVisible():
            self.setCurrentToolByName(tool_name)

    def setShortcutTip(self, tool_name: str, shortcut: str):
        try:
            tool = f'{tool_name}Tool'
            tool: QStackedWidget = getattr(self, tool)
            tool.setToolTip(f'{shortcut}')
        except:
            LOGGER.error(f'{tool} not found in drawing panel')

    def initDLModule(self, module_manager: ModuleManager):
        self.module_manager = module_manager
        module_manager.canvas_inpaint_finished.connect(self.on_inpaint_finished)
        module_manager.canvas_inpaint_failed.connect(self.on_inpaint_failed)

    def setInpaintToolWidth(self, width):
        self.inpaint_pen.setWidthF(width)
        pcfg.drawpanel.inpainter_width = width
        if self.isVisible():
            self.setInpaintCursor()

    def setInpaintShape(self, shape: int) -> None:
        if self.currentTool is self.inpaintTool:
            if self.canvas.painting_shape != shape:
                self.canvas.reset_brush_line()
                self.canvas.cancel_inpaint_polygon()
                if shape in (PenShape.MagicWand, PenShape.Polygon) or self.canvas.painting_shape == PenShape.Polygon:
                    # Retained brush masks and point selections have different owners.
                    self.clearInpaintItems()
            self.canvas.painting_shape = shape
        pcfg.drawpanel.inpainter_shape = shape
        self.inpaintConfigPanel.sync_shape_controls()
        if self.isVisible():
            self.setInpaintCursor()
        self._sync_magic_wand_hover_tracking()
        self._refresh_magic_wand_preview()

    def on_magicwand_tolerance_changed(self, value: int) -> None:
        pcfg.drawpanel.magicwand_tolerance = int(value)
        self._refresh_magic_wand_preview()

    def on_magicwand_range_changed(self, value: int) -> None:
        pcfg.drawpanel.magicwand_range = int(value)
        self._refresh_magic_wand_preview()

    def on_magicwand_fill_mode_changed(self, mode: int) -> None:
        pcfg.drawpanel.magicwand_fill_mode = int(mode)
        self._refresh_magic_wand_preview()

    def on_magic_wand_clicked(self, scene_pos: QPointF, erasing: bool) -> None:
        """Select similar colors at the click and inpaint or restore that region.

        Example:
            >>> DrawingPanel.on_magic_wand_clicked.__annotations__['erasing']
            'bool'
        """
        if (
            not self.isVisible()
            or self.canvas.image_edit_mode != ImageEditMode.InpaintTool
            or self.currentTool is not self.inpaintTool
            or not self.inpaintConfigPanel.is_magic_wand()
        ):
            return
        self.clear_magic_wand_preview(clear_pos=False)
        proj = self.canvas.imgtrans_proj
        if not proj.img_valid:
            return
        pos = self.canvas.inpaintLayer.mapFromScene(scene_pos)
        x, y = int(round(pos.x())), int(round(pos.y()))
        img = proj.inpainted_array
        mask = magic_wand_mask(
            img,
            (x, y),
            self.inpaintConfigPanel.toleranceSlider.value(),
            self.inpaintConfigPanel.rangeSlider.value(),
            self.inpaintConfigPanel.fill_mode,
        )
        if mask is None or mask.size == 0 or int(mask.max()) == 0:
            return
        x1, y1, width, height = cv2.boundingRect(mask)
        x2, y2 = x1 + width, y1 + height
        crop_mask = mask[y1:y2, x1:x2]
        self._apply_inpaint_selection(crop_mask, [x1, y1, x2, y2], erasing)

    def on_inpaint_polygon_finished(self, polygon: QPolygonF, erasing: bool = False) -> None:
        """Fill a page-clipped polygon through the existing inpaint scheduler.

        >>> callable(DrawingPanel.on_inpaint_polygon_finished)
        True
        """
        if (
            not self.isVisible()
            or self.currentTool is not self.inpaintTool
            or self.canvas.image_edit_mode != ImageEditMode.InpaintTool
            or self.inpaintConfigPanel.shape != PenShape.Polygon
            or not self.canvas.imgtrans_proj.img_valid
        ):
            return
        img = self.canvas.imgtrans_proj.inpainted_array
        height, width = img.shape[:2]
        bounds = polygon.boundingRect().toAlignedRect().intersected(
            QRectF(0, 0, width, height).toRect()
        )
        if bounds.isEmpty() or len(polygon) < 3:
            return
        x, y, width, height = bounds.getRect()
        mask = np.zeros((height, width), np.uint8)
        points = np.rint([(point.x() - x, point.y() - y) for point in polygon]).astype(np.int32)
        if cv2.contourArea(points) == 0:
            return
        cv2.fillPoly(mask, [points], 255)
        if not mask.any():
            return
        self._apply_inpaint_selection(mask, [x, y, x + width, y + height], erasing)

    def _apply_inpaint_selection(
        self, crop_mask: np.ndarray, inpaint_rect: list[int], erasing: bool,
    ) -> None:
        """Share restoration, context padding and submission for region tools."""
        proj = self.canvas.imgtrans_proj
        img = proj.inpainted_array
        x1, y1, x2, y2 = inpaint_rect
        if erasing:
            origin = proj.img_array[y1:y2, x1:x2]
            inpainted = img[y1:y2, x1:x2]
            existing = proj.mask_array[y1:y2, x1:x2]
            if existing.sum() == 0:
                return
            restore_mask = cv2.bitwise_and(crop_mask, existing)
            if restore_mask.max() == 0:
                return
            blend = (restore_mask > 0)[..., None]
            erased_img = np.where(blend, origin, inpainted)
            remaining_mask = cv2.bitwise_and(existing, cv2.bitwise_not(crop_mask))
            self.canvas.push_undo_command(
                InpaintUndoCommand(self.canvas, erased_img, remaining_mask, inpaint_rect)
            )
            return

        self.runInpaint(self._masked_draw_request(inpaint_rect, crop_mask))

    def _sync_magic_wand_hover_tracking(self) -> None:
        enabled = (
            self.isVisible()
            and self.canvas.image_edit_mode == ImageEditMode.InpaintTool
            and self.currentTool is self.inpaintTool
            and self.inpaintConfigPanel.is_magic_wand()
        )
        self.canvas.set_magic_wand_hover_tracking(enabled)
        if not enabled:
            self.clear_magic_wand_preview()

    def on_magic_wand_hover(self, scene_pos: QPointF) -> None:
        if not self.inpaintConfigPanel.is_magic_wand() or self.currentTool is not self.inpaintTool:
            self.clear_magic_wand_preview()
            return
        self._magic_wand_hover_pos = QPointF(scene_pos)
        # Wait for the pointer to settle instead of copying/repainting a full
        # page repeatedly during mouse movement.
        self._magic_wand_hover_timer.start()

    def _refresh_magic_wand_preview(self) -> None:
        self.clear_magic_wand_preview(clear_pos=False)
        if self.canvas._magic_wand_hover_enabled and self._magic_wand_hover_pos is not None:
            self._magic_wand_hover_timer.start()

    def _apply_magic_wand_hover_preview(self) -> None:
        scene_pos = self._magic_wand_hover_pos
        if (
            scene_pos is None
            or not self.canvas._magic_wand_hover_enabled
        ):
            self.clear_magic_wand_preview()
            return
        proj = self.canvas.imgtrans_proj
        if proj is None or not proj.img_valid:
            self.clear_magic_wand_preview()
            return
        pos = self.canvas.inpaintLayer.mapFromScene(scene_pos)
        x, y = int(round(pos.x())), int(round(pos.y()))
        tolerance = self.inpaintConfigPanel.toleranceSlider.value()
        radius = self.inpaintConfigPanel.rangeSlider.value()
        fill_mode = self.inpaintConfigPanel.fill_mode
        seed = (x, y, tolerance, radius, fill_mode, self._magic_wand_generation)
        if seed == self._magic_wand_hover_seed:
            return
        self.magic_wand_preview_item.hide()
        if self._magic_wand_future is not None:
            if not self._magic_wand_future.done():
                self._magic_wand_hover_timer.start()
                return
            future = self._magic_wand_future
            self._magic_wand_future = None
            if self._magic_wand_future_seed == seed:
                self._magic_wand_hover_seed = seed
                try:
                    overlay = future.result()
                except Exception:
                    LOGGER.exception('Failed to calculate magic wand preview.')
                    return
                if overlay is not None:
                    rgba, x1, y1 = overlay
                    self.magic_wand_preview_item.setPixmap(ndarray2pixmap(rgba))
                    self.magic_wand_preview_item.setPos(x1, y1)
                    self.magic_wand_preview_item.setParentItem(self.canvas.baseLayer)
                    self.magic_wand_preview_item.show()
                return
        if proj.inpainted_array is None:
            return
        # Keep one job in flight and sample the latest pointer position when
        # it finishes. Copy before dispatch so edits cannot race the worker.
        self._magic_wand_future_seed = seed
        self._magic_wand_future = self._magic_wand_executor.submit(
            _magic_wand_preview, proj.inpainted_array.copy(), seed[:5],
        )
        self._magic_wand_hover_timer.start()

    def clear_magic_wand_preview(self, clear_pos: bool = True) -> None:
        self._magic_wand_hover_timer.stop()
        self._magic_wand_generation += 1
        self._magic_wand_hover_seed = None
        if clear_pos:
            self._magic_wand_hover_pos = None
        if self.magic_wand_preview_item.scene() is not None:
            self.magic_wand_preview_item.hide()
            self.magic_wand_preview_item.setPixmap(QPixmap())
            if self.magic_wand_preview_item.parentItem() is not None:
                self.magic_wand_preview_item.setParentItem(None)

    def setPenToolWidth(self, width):
        self.pentool_pen.setWidthF(width)
        self.erasing_pen.setWidthF(width)
        pcfg.drawpanel.pentool_width = self.pentool_pen.widthF()
        if self.isVisible():
            self.setPenCursor()

    def setPenToolColor(self, color: Union[QColor, Tuple, List]):
        if not isinstance(color, QColor):
            color = QColor(*color)
        self.pentool_pen.setColor(color)
        pcfg.drawpanel.pentool_color = [color.red(), color.green(), color.blue(), color.alpha()]
        if self.isVisible():
            self.setPenCursor()
        self.penConfigPanel.colorPicker.setPickerColor(color)
        self.penConfigPanel.alphaSlider.setValue(color.alpha())

    def setPenShape(self, shape: int) -> None:
        if self.currentTool is self.penTool and self.canvas.painting_shape != shape:
            self.canvas.reset_brush_line()
        self.setPenCursor()
        self.canvas.painting_shape = shape
        pcfg.drawpanel.pentool_shape = shape

    def on_use_handtool(self) -> None:
        if self.currentTool is not None and self.currentTool != self.handTool:
            self.currentTool.setChecked(False)
        self.currentTool = self.handTool
        pcfg.drawpanel.current_tool = ImageEditMode.HandTool
        self.canvas.clear_canvas_cursor()
        self.canvas.gv.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.canvas.image_edit_mode = ImageEditMode.HandTool
        self._sync_magic_wand_hover_tracking()

    def on_use_inpainttool(self) -> None:
        if self.currentTool is not None and self.currentTool != self.inpaintTool:
            self.currentTool.setChecked(False)
        self.currentTool = self.inpaintTool
        pcfg.drawpanel.current_tool = ImageEditMode.InpaintTool
        self.canvas.image_edit_mode = ImageEditMode.InpaintTool
        self.canvas.painting_pen = self.inpaint_pen
        self.canvas.erasing_pen = self.inpaint_pen
        self.canvas.painting_shape = self.inpaintConfigPanel.shape
        self.toolConfigStackwidget.setCurrentWidget(self.inpaintConfigPanel)
        if self.isVisible():
            self.canvas.gv.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.setInpaintCursor()
        self._sync_magic_wand_hover_tracking()

    def on_use_pentool(self) -> None:
        if self.currentTool is not None and self.currentTool != self.penTool:
            self.currentTool.setChecked(False)
        self.currentTool = self.penTool
        pcfg.drawpanel.current_tool = ImageEditMode.PenTool
        self.canvas.painting_pen = self.pentool_pen
        self.canvas.painting_shape = self.penConfigPanel.shape
        self.canvas.erasing_pen = self.erasing_pen
        self.canvas.image_edit_mode = ImageEditMode.PenTool
        self.toolConfigStackwidget.setCurrentWidget(self.penConfigPanel)
        if self.isVisible():
            self.canvas.gv.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.setPenCursor()
        self._sync_magic_wand_hover_tracking()

    def on_use_recttool(self) -> None:
        if self.currentTool is not None and self.currentTool != self.rectTool:
            self.currentTool.setChecked(False)
        self.currentTool = self.rectTool
        pcfg.drawpanel.current_tool = ImageEditMode.RectTool
        self.toolConfigStackwidget.setCurrentWidget(self.rectPanel)
        self.canvas.gv.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.canvas.image_edit_mode = ImageEditMode.RectTool
        self.setCrossCursor()
        self._sync_magic_wand_hover_tracking()

    def on_use_shapetool(self) -> None:
        if self.currentTool is not None and self.currentTool != self.shapeTool:
            self.canvas.clear_states()
            self.currentTool.setChecked(False)
        self.currentTool = self.shapeTool
        pcfg.drawpanel.current_tool = ImageEditMode.ShapeFillTool
        self.toolConfigStackwidget.setCurrentWidget(self.shapePanel)
        self.canvas.gv.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.canvas.image_edit_mode = ImageEditMode.ShapeFillTool
        self.setCrossCursor()
        self.clearInpaintItems()

    def on_shapechecker_changed(self) -> None:
        if not self.shapeTool.isChecked():
            self.canvas.cancel_shape_fill()

    def on_brushchecker_changed(self) -> None:
        if not self.sender().isChecked():
            # A tool change ends its brush gesture, not the physical Ctrl hold.
            self.canvas.reset_brush_line()
            self.canvas.cancel_inpaint_polygon()
            self.clearInpaintItems()

    def set_config(self, config: DrawPanelConfig) -> None:
        self.refreshInpainterSelection()
        self.setPenToolWidth(config.pentool_width)
        self.setPenToolColor(config.pentool_color)
        self.penConfigPanel.thicknessSlider.setValue(int(config.pentool_width))
        self.penConfigPanel.shapeCombobox.setCurrentIndex(config.pentool_shape)
        
        self.setInpaintToolWidth(config.inpainter_width)
        self.inpaintConfigPanel.thicknessSlider.setValue(int(config.inpainter_width))
        self.qwen_padding.set_padding(config.qwen_padding)
        with QSignalBlocker(self.inpaintConfigPanel.shapeCombobox):
            self.inpaintConfigPanel.shapeCombobox.setCurrentIndex(
                self.inpaintConfigPanel.shapeCombobox.findData(config.inpainter_shape)
            )
        self.setInpaintShape(config.inpainter_shape)
        self.inpaintConfigPanel.toleranceSlider.setValue(config.magicwand_tolerance)
        self.inpaintConfigPanel.rangeSlider.setValue(config.magicwand_range)
        self.inpaintConfigPanel.set_fill_mode(config.magicwand_fill_mode)
        
        self.rectPanel.dilate_slider.setValue(config.recttool_dilate_ksize)
        self.rectPanel.autoChecker.setChecked(config.rectool_auto)
        self.rectPanel.set_method(config.rectool_method)
        self.rectPanel.template_color_mode.setCurrentIndex(
            self.rectPanel.template_color_mode.findData(config.rectool_template_grayscale)
        )
        self.rectPanel.template_transform_checker.setChecked(config.rectool_template_transform)
        self.rectPanel.sample_color_mode.setCurrentIndex(
            self.rectPanel.sample_color_mode.findData(config.rectool_sample_grayscale)
        )
        self.rectPanel.sample_source.setCurrentIndex(0 if config.rectool_sample_original else 1)
        self.rectPanel.sample_fill.setChecked(config.rectool_sample_fill)
        self.rectPanel.use_mask_checker.setChecked(config.rectool_use_mask)
        self.shapePanel.shapeCombobox.setCurrentIndex(
            self.shapePanel.shapeCombobox.findData(config.shape_fill_shape)
        )
        self.shapePanel.colorPicker.setPickerColor(QColor(config.shape_fill_color))
        self.shapePanel.alphaSlider.setValue(config.shape_fill_alpha)
        self.shapePanel.borderChecker.setChecked(config.shape_border_enabled)
        self.shapePanel.set_border_width(config.shape_border_width)
        self.shapePanel.borderColorPicker.setPickerColor(QColor(config.shape_border_color))
        if config.current_tool == ImageEditMode.HandTool:
            self.handTool.setChecked(True)
        elif config.current_tool == ImageEditMode.InpaintTool:
            self.inpaintTool.setChecked(True)
        elif config.current_tool == ImageEditMode.PenTool:
            self.penTool.setChecked(True)
        elif config.current_tool == ImageEditMode.RectTool:
            self.rectTool.setChecked(True)
        elif config.current_tool == ImageEditMode.ShapeFillTool:
            self.shapeTool.setChecked(True)

    def get_pen_cursor(self, pen_color: QColor = None, pen_size = None, draw_shape=True, shape=PenShape.Circle) -> QCursor:
        cross_size = 31
        cross_len = cross_size // 4
        thickness = 3
        if pen_color is None:
            pen_color = self.pentool_pen.color()
        if pen_size is None:
            pen_size = self.pentool_pen.width()
        pen_size *= self.canvas.scale_factor
        map_size = max(cross_size+7, pen_size) if draw_shape else cross_size+7
        cursor_center = map_size // 2
        pen_radius = pen_size // 2
        pen_color.setAlpha(127)
        pen = QPen(pen_color, thickness, Qt.PenStyle.DotLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        pen.setDashPattern([3, 6])
        if pen_size < 20:
            pen.setStyle(Qt.PenStyle.SolidLine)

        cur_pixmap = QPixmap(QSizeF(map_size, map_size).toSize())
        cur_pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(cur_pixmap)
        painter.setPen(pen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if draw_shape:
            shape_rect = QRectF(cursor_center-pen_radius + thickness, 
                                cursor_center-pen_radius + thickness, 
                                pen_size - 2*thickness, 
                                pen_size - 2*thickness)
            if shape == PenShape.Circle:
                painter.drawEllipse(shape_rect)
            elif shape == PenShape.Rectangle:
                painter.drawRect(shape_rect)
            elif shape == PenShape.MagicWand:
                pass
            else:
                raise NotImplementedError
            # elif shape == PenShape.Triangle:
                # painter.drawPolygon
        cross_left = (map_size  - 1 - cross_size) // 2 
        cross_right = map_size - cross_left

        pen = QPen(Qt.GlobalColor.white, 5, Qt.PenStyle.SolidLine)
        painter.setPen(pen)
        cross_hline0 = QLineF(cross_left, cursor_center, cross_left+cross_len, cursor_center)
        cross_hline1 = QLineF(cross_right-cross_len, cursor_center, cross_right, cursor_center)
        cross_vline0 = QLineF(cursor_center, cross_left, cursor_center, cross_left+cross_len)
        cross_vline1 = QLineF(cursor_center, cross_right-cross_len, cursor_center, cross_right)
        painter.drawLines([cross_hline0, cross_hline1, cross_vline0, cross_vline1])
        pen.setWidth(3)
        pen.setColor(Qt.GlobalColor.black)
        painter.setPen(pen)
        painter.drawLines([cross_hline0, cross_hline1, cross_vline0, cross_vline1])
        painter.end()
        return QCursor(cur_pixmap)

    def on_incre_pensize(self):
        self.scalePen(1.1)

    def on_decre_pensize(self):
        self.scalePen(0.9)
        pass

    def scalePen(self, scale_factor):
        if self.currentTool == self.penTool:
            val = self.pentool_pen.widthF()
            new_val = round(int(val * scale_factor))
            if scale_factor > 1:
                new_val = max(val+1, new_val)
            else:
                new_val = min(val-1, new_val)
            self.penConfigPanel.thicknessSlider.setValue(int(new_val))
            self.setPenToolWidth(self.penConfigPanel.thicknessSlider.value())

        elif self.currentTool == self.inpaintTool:
            if self.inpaintConfigPanel.is_magic_wand():
                return
            val = self.inpaint_pen.widthF()
            new_val = round(int(val * scale_factor))
            if scale_factor > 1:
                new_val = max(val+1, new_val)
            else:
                new_val = min(val-1, new_val)
            self.inpaintConfigPanel.thicknessSlider.setValue(int(new_val))
            self.setInpaintToolWidth(self.inpaintConfigPanel.thicknessSlider.value())

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.currentTool is not None:
            self.currentTool.setChecked(False)
            self.currentTool.setChecked(True)
        self._sync_magic_wand_hover_tracking()

    def on_finish_painting(self, stroke_item: StrokeImgItem):
        stroke_item.finishPainting()
        if not self.canvas.imgtrans_proj.img_valid:
            self.canvas.removeItem(stroke_item)
            return
        if self.currentTool == self.penTool:
            rect, _, qimg = stroke_item.clip()
            if rect is not None:
                self.canvas.push_undo_command(StrokeItemUndoCommand(self.canvas.drawingLayer, rect, qimg))
            self.canvas.removeItem(stroke_item)
        elif self.currentTool == self.inpaintTool:
            self.inpaint_stroke = stroke_item
            if self.canvas.gv.ctrl_pressed:
                return
            else:
                self.runInpaint()

    def on_finish_erasing(self, stroke_item: StrokeImgItem):
        stroke_item.finishPainting()
        # inpainted-erasing logic is essentially the same as inpainting
        if self.currentTool == self.inpaintTool:
            rect, mask, _ = stroke_item.clip(mask_only=True)
            if mask is None:
                self.canvas.removeItem(stroke_item)
                return
            mask = 255 - mask
            mask_h, mask_w = mask.shape[:2]
            mask_x, mask_y = rect[0], rect[1]
            inpaint_rect = [mask_x, mask_y, mask_w + mask_x, mask_h + mask_y]
            origin = self.canvas.imgtrans_proj.img_array
            origin = origin[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
            inpainted = self.canvas.imgtrans_proj.inpainted_array
            inpainted = inpainted[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
            inpaint_mask = self.canvas.imgtrans_proj.mask_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
            # no inpainted need to be erased
            if inpaint_mask.sum() == 0:
                self.canvas.removeItem(stroke_item)
                return
            mask = cv2.bitwise_and(mask, inpaint_mask)
            inpaint_mask = np.zeros_like(inpainted)
            inpaint_mask[mask > 0] = 1
            erased_img = inpaint_mask * inpainted + (1 - inpaint_mask) * origin
            self.canvas.push_undo_command(InpaintUndoCommand(self.canvas, erased_img, mask, inpaint_rect))
            self.canvas.removeItem(stroke_item)

        elif self.currentTool == self.penTool:
            rect, _, qimg = stroke_item.clip()
            if self.canvas.erase_img_key is not None:
                self.canvas.drawingLayer.removeQImage(self.canvas.erase_img_key)
                self.canvas.erase_img_key = None
                self.canvas.stroke_img_item = None
            if rect is not None:
                self.canvas.push_undo_command(StrokeItemUndoCommand(self.canvas.drawingLayer, rect, qimg, True))
        

    def _masked_draw_request(self, edit_rect: list[int], mask: np.ndarray) -> dict:
        """Include surrounding pixels for inference while keeping rectangle edits inside the selection."""
        page = self.canvas.imgtrans_proj.inpainted_array
        draw = pcfg.drawpanel
        padding = None
        alpha_bounds = None
        if draw.inpainter == 'qwen-image-2-1-turbo':
            padding = draw.qwen_padding
            if page.shape[2:] == (4,):
                # Preserve each tool's original alpha neighborhood as RGB padding changes.
                h, w = page.shape[:2]
                alpha_bounds = (qwen_inpaint_window(edit_rect, w, h, _RECT_PADDING)
                                if self.currentTool is self.rectTool else enlarge_window(edit_rect, w, h))
        elif self.currentTool is self.rectTool:
            # Clip each side independently so even corner selections get RGB context.
            # Keep transparent neighbors outside the original alpha sampling bounds.
            padding = _RECT_PADDING
            alpha_bounds = edit_rect
        image, padded, bounds, alpha_region = inpaint_crop(page, mask, edit_rect, padding, alpha_bounds=alpha_bounds)
        request = {'img': image, 'mask': padded, 'inpaint_rect': bounds}
        if padding is not None:
            request['edit_rect'] = edit_rect
        if alpha_region is not None:
            request['alpha_region'] = alpha_region
        return request

    def runInpaint(self, inpaint_dict: dict | None = None) -> None:
        if self.currentTool is self.inpaintTool and (
            not self.isVisible()
            or self.canvas.image_edit_mode != ImageEditMode.InpaintTool
        ):
            return

        if inpaint_dict is None:
            if self.inpaint_stroke is None:
                return
            elif self.inpaint_stroke.parentItem() is None:
                logger.warning("inpainting goes wrong")
                self.clearInpaintItems()
                return
                
            rect, mask, _ = self.inpaint_stroke.clip(mask_only=True)
            if mask is None:
                self.clearInpaintItems()
                return
            x, y = rect[:2]
            height, width = mask.shape[:2]
            inpaint_dict = self._masked_draw_request([x, y, x + width, y + height], mask)

        self.canvas.image_edit_mode = ImageEditMode.NONE
        self._sync_magic_wand_hover_tracking()
        self.canvas.set_canvas_cursor(Qt.CursorShape.WaitCursor)
        self.module_manager.canvas_inpaint(inpaint_dict)

    def on_inpaint_finished(self, inpaint_dict: dict) -> None:
        inpainted = inpaint_dict['inpainted']
        inpaint_rect = inpaint_dict['inpaint_rect']
        mask_array = self.canvas.imgtrans_proj.mask_array
        mask = cv2.bitwise_or(inpaint_dict['mask'], mask_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]])
        self.canvas.push_undo_command(InpaintUndoCommand(self.canvas, inpainted, mask, inpaint_rect))
        self._finish_inpaint()

    def on_inpaint_failed(self) -> None:
        self._finish_inpaint()

    def _finish_inpaint(self) -> None:
        self.clearInpaintItems()
        # Completion may arrive after the user hid the drawing panel or
        # switched tools. Only restore the tool that is still active.
        if self.isVisible() and self.canvas.drawMode():
            if self.currentTool is self.inpaintTool:
                self.canvas.image_edit_mode = ImageEditMode.InpaintTool
                self.setInpaintCursor()
            elif self.currentTool is self.rectTool:
                self.canvas.image_edit_mode = ImageEditMode.RectTool
                self.setCrossCursor()
        self._sync_magic_wand_hover_tracking()

    def on_canvasctrl_released(self) -> None:
        if self.isVisible() and self.currentTool == self.inpaintTool:
            # Releasing Ctrl during a held segment must wait for mouse release.
            if self.canvas.stroke_img_item is not None and self.canvas.stroke_img_item.is_painting:
                return
            self.runInpaint()

    def on_begin_scale_tool(self, pos: QPointF):
        if self.currentTool == self.inpaintTool and self.inpaintConfigPanel.shape in (PenShape.MagicWand, PenShape.Polygon):
            return
        if self.currentTool == self.penTool:
            circle_pen = QPen(self.pentool_pen)
        elif self.currentTool == self.inpaintTool:
            circle_pen = QPen(self.inpaint_pen)
        else:
            return
        pen_radius = circle_pen.widthF() / 2 * self.canvas.scale_factor
        
        r, g, b, a = circle_pen.color().getRgb()

        circle_pen.setWidth(3)
        circle_pen.setStyle(Qt.PenStyle.DashLine)
        circle_pen.setDashPattern([3, 6])
        self.scale_circle.setPen(circle_pen)
        self.scale_circle.setBrush(QBrush(QColor(r, g, b, 127)))
        self.scale_circle.setPos(pos - QPointF(pen_radius, pen_radius))
        pen_size = 2 * pen_radius
        self.scale_circle.setRect(0, 0, pen_size, pen_size)
        self.scale_tool_pos = pos - QPointF(pen_size, pen_size)
        self.scale_circle.setCursor(self.get_pen_cursor(draw_shape=False))
        self.canvas.addItem(self.scale_circle)
        
    def setCrossCursor(self) -> None:
        if not self.isVisible() or self.currentTool not in (self.rectTool, self.shapeTool):
            return
        self.canvas.set_canvas_cursor(self.get_pen_cursor(draw_shape=False))

    def on_scale_tool(self, pos: QPointF):
        if self.scale_tool_pos is None:
            return
        radius = pos.x() - self.scale_tool_pos.x()
        radius = max(min(radius, MAX_PEN_SIZE * self.canvas.scale_factor), MIN_PEN_SIZE * self.canvas.scale_factor)
        self.scale_circle.setRect(0, 0, radius, radius)

    def on_end_scale_tool(self):
        if self.scale_tool_pos is None:
            return
        circle_size = int(self.scale_circle.rect().width() / self.canvas.scale_factor)
        self.scale_tool_pos = None
        self.canvas.removeItem(self.scale_circle)

        if self.currentTool == self.penTool:
            self.setPenToolWidth(circle_size)
            self.penConfigPanel.thicknessSlider.setValue(circle_size)
            self.setPenCursor()
        elif self.currentTool == self.inpaintTool:
            self.setInpaintToolWidth(circle_size)
            self.inpaintConfigPanel.thicknessSlider.setValue(circle_size)
            self.setInpaintCursor()

    def on_canvas_scalefactor_changed(self):
        if not self.isVisible():
            return
        if self.currentTool == self.penTool:
            self.setPenCursor()
        elif self.currentTool == self.inpaintTool:
            self.setInpaintCursor()

    def setPenCursor(self) -> None:
        if not self.isVisible() or self.currentTool != self.penTool:
            return
        self.canvas.set_canvas_cursor(
            self.get_pen_cursor(shape=self.penConfigPanel.shape)
        )

    def setInpaintCursor(self) -> None:
        if not self.isVisible() or self.currentTool != self.inpaintTool:
            return
        if self.canvas.image_edit_mode == ImageEditMode.NONE:
            self.canvas.set_canvas_cursor(Qt.CursorShape.WaitCursor)
            return
        if self.inpaintConfigPanel.is_magic_wand():
            self.canvas.set_canvas_cursor(magic_wand_cursor())
            return
        if self.inpaintConfigPanel.shape == PenShape.Polygon:
            self.canvas.set_canvas_cursor(Qt.CursorShape.CrossCursor)
            return
        self.canvas.set_canvas_cursor(
            self.get_pen_cursor(
                INPAINT_BRUSH_COLOR,
                self.inpaint_pen.width(),
                shape=self.inpaintConfigPanel.shape,
            )
        )

    def on_handchecker_changed(self) -> None:
        self.toolConfigStackwidget.setVisible(not self.handTool.isChecked())
        self._sync_padding_visibility()

    def on_end_create_rect(self, rect: QRectF, mode: int) -> None:
        if self.currentTool == self.rectTool:
            collecting = self._is_collecting_sample()
            if not collecting:
                self.canvas.image_edit_mode = ImageEditMode.NONE
            img = self.canvas.imgtrans_proj.inpainted_array
            im_h, im_w = img.shape[:2]

            xyxy = [rect.x(), rect.y(), rect.x() + rect.width(), rect.y() + rect.height()]
            xyxy = np.array(xyxy)
            xyxy[[0, 2]] = np.clip(xyxy[[0, 2]], 0, im_w)
            xyxy[[1, 3]] = np.clip(xyxy[[1, 3]], 0, im_h)
            x1, y1 = np.floor(xyxy[:2]).astype(np.int64)
            x2, y2 = np.ceil(xyxy[2:]).astype(np.int64)
            if y2 - y1 < 2 or x2 - x1 < 2:
                self.canvas.image_edit_mode = ImageEditMode.RectTool
                return
            if mode == 0:
                auto = self.rectPanel.auto()
                im = img[y1:y2, x1:x2]
                # Manual previews need a snapshot and masked flat fills write to
                # their crop. An immediate full edit is frozen by canvas_inpaint.
                if not auto or self.rectPanel.use_mask_checker.isChecked():
                    im = im.copy()
                self.rect_inpaint_dict = {'img': im, 'inpaint_rect': [x1, y1, x2, y2]}
                self._update_rect_mask()
                if collecting and self.rectPanel.sample_all_pages.isChecked():
                    self._finish_inpaint()
                    self.canvas.image_edit_mode = ImageEditMode.RectTool
                    self._start_page_scan((int(x1), int(y1), int(x2), int(y2)))
                    return
                if collecting:
                    # Collection happens on mouse release. Keep the last crop
                    # visible in the panel but discard the canvas edit state.
                    preview = self.rectPanel.sample_preview.pixmap()
                    preview = QPixmap(preview) if preview is not None else QPixmap()
                    try:
                        self._collect_rect_sample(self.rect_inpaint_dict)
                    finally:
                        self._finish_inpaint()
                        self.rectPanel.sample_preview.setPixmap(preview)
                    return
                self.inpaint_mask_item.setParentItem(self.canvas.baseLayer)
                self.inpaint_mask_item.setPos(x1, y1)
                if auto:
                    self.inpaintRect(self.rect_inpaint_dict, immediate=True)
                    return
            else:   # erasing
                mask = np.zeros((y2 - y1, x2 - x1), dtype=np.uint8)
                erased = self.canvas.imgtrans_proj.img_array[y1: y2, x1: x2]
                self.canvas.push_undo_command(InpaintUndoCommand(self.canvas, erased, mask, [x1, y1, x2, y2]))
                self.canvas.image_edit_mode = ImageEditMode.RectTool
            self.setCrossCursor()

    def fill_shape(self, rect: QRectF, erasing: bool = False) -> None:
        """Commit one filled or erased shape to the existing drawing history.

        >>> DrawingPanel.fill_shape.__annotations__['rect']
        'QRectF'
        """
        if not self.canvas.imgtrans_proj.img_valid:
            return
        rect = rect.normalized()
        bounds = rect.intersected(self.canvas.baseLayer.rect()).toAlignedRect()
        if rect.isEmpty() or bounds.isEmpty():
            return
        config = pcfg.drawpanel
        color = QColor(config.shape_fill_color)
        # Match the pen eraser: fill opacity does not weaken erasing.
        color.setAlpha(255 if erasing else config.shape_fill_alpha)
        # Erasing clears the whole shape, so the border only applies to fills.
        border = not erasing and config.shape_border_enabled
        if color.alpha() == 0 and not border:
            return
        image = shape_fill_image(
            rect, bounds, config.shape_fill_shape, color,
            config.shape_border_width if border else 0, QColor(config.shape_border_color),
        )
        command = StrokeItemUndoCommand(
            self.canvas.drawingLayer, bounds.getRect(), image, erasing,
        )
        command.setText(self.tr('Shape Erase') if erasing else self.tr('Shape Fill'))
        self.canvas.push_undo_command(command)

    def _manage_watermark_templates(self) -> None:
        from .watermark_manager_dialog import WatermarkManagerDialog

        project_dir = self.canvas.imgtrans_proj.directory
        if not project_dir:
            return
        dialog = WatermarkManagerDialog(project_dir, self.window())
        try:
            if dialog.exec_() == dialog.DialogCode.Accepted:
                self._watermark_templates = None
                delete_watermark_samples(project_dir, dialog.deleted_names)
                for stack in (self.canvas.draw_undo_stack, self.sample_undo_stack):
                    for index in range(stack.count()):
                        command = stack.command(index)
                        if isinstance(command, WatermarkSampleUndoCommand) and command.sample_names & dialog.deleted_names:
                            command.sample_deleted = True
                            if stack is self.sample_undo_stack:
                                command.setObsolete(True)
                self._refresh_sample_undo_button()
                save_watermark_management(project_dir, dialog.management)
                self._update_rect_mask()
                if self._is_collecting_sample():
                    self._update_sample_groups()
                if dialog.transfer_action == 'import':
                    self._import_watermark_templates()
                elif dialog.transfer_action == 'export':
                    self._export_watermark_templates()
        except (OSError, ValueError) as error:
            LOGGER.warning('Watermark management save failed: %s', error)
            self.rectPanel.template_status.setText(self.tr('Template management save failed.'))
        finally:
            dialog.deleteLater()

    def _import_watermark_templates(self) -> None:
        project_dir = self.canvas.imgtrans_proj.directory
        if not project_dir:
            return
        path, _ = QFileDialog.getOpenFileName(self, self.tr('Import Templates'), project_dir, self.tr('Template archives (*.zip)'))
        if not path:
            return
        try:
            count = import_watermark_samples(project_dir, path)
            self._watermark_templates = None
            self._update_rect_mask()
            self.rectPanel.template_status.setText(self.tr('Imported samples: %1').replace('%1', str(count)))
        except (OSError, ValueError, BadZipFile) as error:
            LOGGER.warning('Watermark import failed: %s', error)
            self.rectPanel.template_status.setText(self.tr('Template import failed.'))

    def _export_watermark_templates(self) -> None:
        project_dir = self.canvas.imgtrans_proj.directory
        if not project_dir:
            return
        path, _ = QFileDialog.getSaveFileName(self, self.tr('Export Templates'), project_dir, self.tr('Template archives (*.zip)'))
        if not path:
            return
        try:
            count = export_watermark_samples(project_dir, path)
            self.rectPanel.template_status.setText(self.tr('Exported samples: %1').replace('%1', str(count)))
        except (OSError, ValueError) as error:
            LOGGER.warning('Watermark export failed: %s', error)
            self.rectPanel.template_status.setText(self.tr('Template export failed.'))

    def _watermark_changed(self) -> None:
        self._watermark_templates = None

    def _sync_sample_history_project(self) -> None:
        directory = self.canvas.imgtrans_proj.directory
        if directory != self._sample_history_project:
            self.sample_undo_stack.clear()
            self._sample_history_project = directory

    def _collection_history_stack(self, redo: bool = False, *, include_image_edits: bool = False) -> QUndoStack | None:
        self._sync_sample_history_project()
        candidates = []
        for stack in (self.sample_undo_stack, self.canvas.draw_undo_stack):
            while stack.canRedo() if redo else stack.canUndo():
                command = stack.command(stack.index() if redo else stack.index() - 1)
                if stack is self.sample_undo_stack and command.isObsolete():
                    (stack.redo if redo else stack.undo)()
                    continue
                if (isinstance(command, WatermarkSampleUndoCommand)
                        or (include_image_edits and stack is self.canvas.draw_undo_stack and isinstance(command, InpaintUndoCommand))):
                    candidates.append((command.order, stack))
                break
        if not candidates:
            return None
        return (min if redo else max)(candidates, key=lambda candidate: candidate[0])[1]

    def _refresh_sample_undo_button(self) -> None:
        self.rectPanel.sample_undo.setEnabled(self._collection_history_stack() is not None)

    def _is_collecting_sample(self) -> bool:
        return (self.canvas.drawMode() and self.currentTool is self.rectTool
                and self.rectPanel.method() == 6
                and self.rectPanel.use_mask_checker.isChecked())

    def cancel_sample_selection(self) -> bool:
        if not self._is_collecting_sample():
            return False
        if self._page_scan is not None:
            self._cancel_page_scan()
            self.rectPanel.template_status.setText(self.tr('Page search canceled.'))
            return True
        canceled_drag = self.canvas.cancel_rectangle_creation()
        if not canceled_drag and self.rect_inpaint_dict is None:
            return False
        self._finish_inpaint()
        self.canvas.image_edit_mode = ImageEditMode.RectTool
        self.setCrossCursor()
        self.rectPanel.template_status.setText(self.tr('Sample selection canceled.'))
        return True

    def handle_collection_history(self, redo: bool = False) -> bool:
        if not self._is_collecting_sample():
            return False
        if not redo and self.cancel_sample_selection():
            return True
        return self._apply_collection_history(redo, include_image_edits=True)

    def _apply_collection_history(self, redo: bool = False, *, include_image_edits: bool = False) -> bool:
        stack = self._collection_history_stack(redo, include_image_edits=include_image_edits)
        if stack is None:
            self._refresh_sample_undo_button()
            return False
        command = stack.command(stack.index() if redo else stack.index() - 1)
        collection = isinstance(command, WatermarkSampleUndoCommand)
        if stack is self.canvas.draw_undo_stack:
            (self.canvas.redo if redo else self.canvas.undo)()
        else:
            (stack.redo if redo else stack.undo)()
        self._finish_inpaint()
        self._refresh_sample_undo_button()
        self._update_sample_groups()
        if collection:
            self.rectPanel.template_status.setText(self.tr('Sample collection restored.') if redo else self.tr('Sample collection undone.'))
        self.canvas.gv.setFocus()
        return True

    def _undo_watermark_sample(self) -> None:
        self._apply_collection_history()

    def _update_sample_groups(self) -> None:
        selector = self.rectPanel.sample_group
        directory = self.canvas.imgtrans_proj.directory
        previous = selector.currentText() if directory == self._sample_group_project_dir else ''
        self._sample_group_project_dir = directory
        groups = watermark_group_names(load_watermark_management(directory))
        with QSignalBlocker(selector):
            selector.clear()
            selector.addItem(self.tr('Automatic group'), '')
            selector.addItems(groups)
            if previous and previous != self.tr('Automatic group'):
                selector.setEditText(previous)

    def _update_sample_preview(self, request: dict) -> None:
        x1, y1, x2, y2 = request['inpaint_rect']
        panel = self.rectPanel
        project = self.canvas.imgtrans_proj
        source = project.img_array if panel.sample_source.currentIndex() == 0 else project.inpainted_array
        if source is None or source.shape[:2] != project.inpainted_array.shape[:2]:
            request.update(template_restore=False, use_mask=True, sample_image=None)
            self.inpaint_mask_array = np.zeros(request['img'].shape[:2], np.uint8)
            panel.sample_preview.clear()
            panel.template_status.setText(self.tr('Selected image source is unavailable.'))
            self._update_rect_mask_preview()
            return
        img = source[y1:y2, x1:x2].copy()
        rgb = img[..., :3]
        visible = img[..., 3] != 0 if img.shape[2] == 4 else np.ones(rgb.shape[:2], dtype=bool)
        background = _rectangle_background(rgb, visible)
        foreground = visible & (np.ptp(rgb, axis=2) > 4)
        neutral = background is not None and np.ptp(background) <= 8
        color_mode = panel.sample_color_mode.currentData()
        grayscale, like_text = color_mode == 'grayscale', False
        if color_mode == 'auto':
            grayscale, like_text = _judge_sample_color(rgb, visible, background if neutral else None)
        known = False
        not_flat = False
        if neutral and not like_text:
            find_mark = _flat_grayscale_mark if grayscale else _flat_background_mark
            mark, flat = find_mark(rgb, visible, background)
            mode = panel.sample_background.currentIndex()
            known = mode == 1 or (mode == 0 and flat)
            not_flat = mode == 0 and not flat
            if known:
                foreground = mark
        mask = foreground.astype(np.uint8) * 255 if grayscale else _filled_component_mask(foreground)
        self.inpaint_mask_array = mask
        request.update(sample_image=img, sample_background=background if known else None, sample_grayscale=grayscale,
                       template_restore=False, use_mask=True)
        preview = np.concatenate((rgb, np.repeat(mask[..., None], 3, axis=2)), axis=1)
        panel.sample_preview.setPixmap(ndarray2pixmap(preview).scaled(
            QSize(220, 100), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        if known:
            status = self.tr('Known background: %1').replace('%1', '#%02X%02X%02X' % tuple(int(value) for value in background))
            if grayscale:
                status += ' · ' + self.tr('Grayscale watermark')
        elif like_text:
            status = self.tr('This looks like ordinary text. Select the grayscale watermark color to collect it anyway.')
        elif grayscale:
            status = self.tr('A grayscale watermark needs a flat background around it.')
        elif not_flat:
            status = self.tr('Unknown background: the color around the mark is not uniform.')
        else:
            status = self.tr('Unknown background')
        panel.template_status.setText(status)
        self._update_rect_mask_preview()

    def _collect_rect_sample(self, request: dict) -> None:
        panel = self.rectPanel
        self._sync_sample_history_project()
        directory = self.canvas.imgtrans_proj.directory
        if request.get('sample_image') is None:
            return
        sample = prepare_watermark_sample(request['sample_image'], request['sample_background'], self.inpaint_mask_array,
                                          grayscale=request['sample_grayscale'])
        if sample is None:
            reason = panel.template_status.text() if request['sample_grayscale'] and request['sample_background'] is None else ''
            panel.template_status.setText('\n'.join(filter(None, (self.tr('Sample cannot be collected.'), reason))))
            return
        samples = load_watermark_samples(directory)
        duplicate = any(entry.name == sample.name for entry in samples)
        if not duplicate and not save_watermark_sample(directory, sample):
            panel.template_status.setText(self.tr('Sample could not be saved.'))
            return
        image_command = None
        if panel.sample_fill.isChecked() and sample.background is not None:
            x1, y1, x2, y2 = request['inpaint_rect']
            filled = self.canvas.imgtrans_proj.inpainted_array[y1:y2, x1:x2].copy()
            filled[..., :3][request['mask'] > 0] = sample.background
            image_command = InpaintUndoCommand(self.canvas, filled, request['mask'],
                                               request['inpaint_rect'], merge_existing_mask=True)
        fill_status = ''
        if panel.sample_fill.isChecked():
            fill_status = (self.tr('Filled with background color.') if image_command is not None
                           else self.tr('Filling requires a known flat background.'))
        if duplicate:
            if image_command is not None:
                self.canvas.push_undo_command(WatermarkSampleUndoCommand(
                    directory, sample, self._watermark_changed, image_command, owns_sample=False))
                self._refresh_sample_undo_button()
            panel.template_status.setText('\n'.join(filter(None, (self.tr('Identical sample already collected.'), fill_status))))
            return
        group = panel.sample_group.currentText().strip()
        management = load_watermark_management(directory)
        if not group or group == self.tr('Automatic group'):
            group = suggest_watermark_group(sample, samples, management)
        if group:
            management[sample.name] = {'group': group, 'enabled': True}
            try:
                save_watermark_management(directory, management)
            except (OSError, ValueError) as error:
                LOGGER.warning('Could not assign sample group: %s', error)
        command = WatermarkSampleUndoCommand(directory, sample, self._watermark_changed, image_command)
        if image_command is None:
            self.sample_undo_stack.push(command)
        else:
            self.canvas.push_undo_command(command)
        self._refresh_sample_undo_button()
        self._update_sample_groups()
        samples.append(sample)
        variants = analyze_watermark_samples(samples, management)
        variant = next((entry for entry in variants if any(item.name == sample.name for item in entry.samples)), None)
        kind = [entry for entry in variants if variant is not None and entry.kind == variant.kind]
        entries = [item for entry in kind for item in entry.samples]
        white = sum(entry.background is not None and entry.background.min() >= 252 for entry in entries)
        dark = sum(entry.background is not None and entry.background.mean() < 128 for entry in entries)
        unknown = sum(entry.background is None for entry in entries)
        background_status = (self.tr('Known background: %1').replace('%1', '#%02X%02X%02X' % tuple(int(value) for value in sample.background))
                             if sample.background is not None else self.tr('Unknown background'))
        if not sample.colored:
            background_status += ' · ' + self.tr('Grayscale watermark')
        summary = self.tr('%1: White %2, dark %3, unknown %4. Restorable templates: %5.')
        summary = (summary.replace('%1', group or self.tr('Automatic group')).replace('%2', str(white))
                   .replace('%3', str(dark)).replace('%4', str(unknown))
                   .replace('%5', str(sum(entry.template is not None for entry in kind))))
        variant_status = ''
        if variant is not None:
            variant_status = (self.tr('This sample variant is restorable.') if variant.template is not None
                              else self.tr('This sample variant needs more samples. See Manage Templates.'))
            if sample.name in variant.deviating:
                variant_status += '\n' + self.tr('This sample does not match its flat background. See Manage Templates.')
        panel.template_status.setText('\n'.join(filter(None, (self.tr('Watermark sample collected.'), background_status,
                                                               fill_status, summary, variant_status))))
        self.canvas.gv.setFocus()

    def _start_page_scan(self, rect: tuple[int, int, int, int]) -> None:
        """Measure the mark inside ``rect`` from the original images of all pages."""
        self._cancel_page_scan()
        project = self.canvas.imgtrans_proj
        if not project.directory or project.img_array is None:
            return
        x1, y1, x2, y2 = rect
        selected = project.img_array[y1:y2, x1:x2, :3].copy()
        paths = [osp.join(project.directory, name) for name in project.pages]
        group = self.rectPanel.sample_group.currentText().strip()
        stop, closing, checked = Event(), self._page_scan_closing, [0]
        future = self._page_scan_executor.submit(
            scan_fixed_watermark, _read_pages(paths), selected, rect,
            stopped=lambda: stop.is_set() or closing.is_set(), progress=checked.append)
        self._page_scan = _PageScan(project.directory, '' if group == self.tr('Automatic group') else group,
                                    len(paths), future, stop, checked)
        self._page_scan_timer.start()
        self._poll_page_scan()

    def _cancel_page_scan(self) -> None:
        self._page_scan_timer.stop()
        if self._page_scan is not None:
            self._page_scan.stop.set()
            self._page_scan.future.cancel()
            self._page_scan = None

    def _poll_page_scan(self) -> None:
        scan = self._page_scan
        if scan is None:
            return
        if scan.directory != self.canvas.imgtrans_proj.directory:
            self._cancel_page_scan()
            return
        status = self.rectPanel.template_status
        if not scan.future.done():
            status.setText(self.tr('Searching pages: %1 of %2. Press Escape to cancel.')
                           .replace('%1', str(scan.checked[-1])).replace('%2', str(scan.total)))
            return
        self._page_scan = None
        self._page_scan_timer.stop()
        try:
            result = scan.future.result()
        except Exception:
            LOGGER.exception('Failed to search the pages for a watermark.')
            result = None
        if result is None:
            status.setText(self.tr('The pages could not be searched.'))
        elif result.problem:
            messages = {
                'color': self.tr('No colored watermark was found in the rectangle.'),
                'size': self.tr('The watermark is too large for a template.'),
                'pages': self.tr('Too few pages show the watermark at this position: %1 of %2.'),
                'contrast': self.tr('The pages with the watermark are not varied enough. Both bright and dark artwork is needed.'),
            }
            status.setText(messages[result.problem].replace('%1', str(result.found)).replace('%2', str(result.checked)))
        else:
            self._store_page_scan(scan, result)

    def _store_page_scan(self, scan: _PageScan, result: WatermarkScan) -> None:
        status = self.rectPanel.template_status
        self._sync_sample_history_project()
        samples = load_watermark_samples(scan.directory)
        before = load_watermark_management(scan.directory)
        after = deepcopy(before)
        _, replaced = supersede_watermark_samples(after, samples, result.samples, scan.group)
        present = {sample.name for sample in samples}
        added = [sample for sample in result.samples if sample.name not in present]
        if not added:
            status.setText(self.tr('Identical sample already collected.'))
            return
        saved = [sample for sample in added if save_watermark_sample(scan.directory, sample)]
        try:
            if len(saved) < len(added):
                raise OSError('incomplete watermark samples')
            save_watermark_management(scan.directory, after)
        except (OSError, ValueError) as error:
            LOGGER.warning('Could not save the measured watermark: %s', error)
            # One sample alone, or both beside the earlier ones, would mislead the fit.
            delete_watermark_samples(scan.directory, {sample.name for sample in saved})
            status.setText(self.tr('Sample could not be saved.'))
            return
        self.sample_undo_stack.push(WatermarkScanUndoCommand(
            scan.directory, added, before, after, self._watermark_changed))
        self._refresh_sample_undo_button()
        self._update_sample_groups()
        lines = [self.tr('Template created. The watermark was found on %1 of %2 pages checked.')
                 .replace('%1', str(result.found)).replace('%2', str(result.checked))]
        if replaced:
            lines.append(self.tr('Earlier samples excluded: %1').replace('%1', str(len(replaced))))
        status.setText('\n'.join(lines))

    def _update_rect_mask(self) -> None:
        if self._is_collecting_sample():
            self.canvas.image_edit_mode = ImageEditMode.RectTool
            self._refresh_sample_undo_button()
            if self.canvas.imgtrans_proj.directory != self._sample_group_project_dir:
                self._update_sample_groups()
        elif self._page_scan is not None:
            self._cancel_page_scan()
        if self.rect_inpaint_dict is None:
            return
        self._cancel_template_search()
        request = self.rect_inpaint_dict
        x1, y1, x2, y2 = request['inpaint_rect']
        use_mask = self.rectPanel.use_mask_checker.isChecked()
        method_index = self.rectPanel.method()
        if use_mask and method_index == 6:
            self._update_sample_preview(request)
            return
        fill_color = None
        color_mask = use_mask and method_index == 4
        erase = use_mask and method_index == ERASE_WATERMARK_METHOD
        template_restore = erase or (use_mask and method_index == 5)
        request['template_restored'] = None
        request['erase_results'] = None
        request.pop('watermark_inpaint', None)
        request.pop('watermark_fill', None)
        request.pop('watermark_placement', None)
        if template_restore:
            project_dir = self.canvas.imgtrans_proj.directory
            selector = self.rectPanel.templateComboBox
            if self._watermark_templates is None or project_dir != self._watermark_project_dir:
                previous = selector.currentData() if project_dir == self._watermark_project_dir else None
                self._watermark_project_dir = project_dir
                self._watermark_templates = load_watermark_templates(project_dir)
                _, templates = self._watermark_templates
                with QSignalBlocker(selector):
                    selector.clear()
                    selector.addItem(self.tr('Automatic template'), None)
                    for template in templates:
                        h, w = template.mask.shape
                        preview = np.clip(np.rint(template.overlay + template.transmission[..., None] * 255), 0, 255).astype(np.uint8)
                        icon = QIcon(ndarray2pixmap(preview))
                        selector.addItem(icon, f'{template.label or template.name} ({w} × {h})', template.name)
                    selector.setCurrentIndex(max(0, selector.findData(previous)))
            sample_count, templates = self._watermark_templates
            match = locate_watermark(request['img'], templates, selector.currentData())
            self.inpaint_mask_array = np.zeros(request['img'].shape[:2], np.uint8)
            matched = match is not None and self._stage_watermark_match(
                request, *match, self.tr('Matched template: %1').replace('%1', match[0].label or match[0].name), erase)
            if match is None and erase and (filled := _fill_unmatched_mark(request['img'])) is not None:
                request['erase_results'] = {'fill': filled}
                request['erase_match'] = ''
                self._show_erase_result(request, 'fill')
            elif not matched and not templates:
                self.rectPanel.template_status.setText(self.tr('Collected samples: %1. Collect white reference and diverse background samples.').replace('%1', str(sample_count)))
            elif not matched and self._start_template_search(request, templates, selector.currentData()):
                self.rectPanel.template_status.setText(self.tr('Searching further for a template...'))
            elif not matched:
                self._show_no_template(erase)
            request.update(use_mask=True, need_inpaint=False, bground_rgb=[0, 0, 0],
                           ballon_mask=self.inpaint_mask_array, fill_color=None, color_mask=False,
                           template_restore=True)
            self._update_rect_mask_preview()
            self._refresh_erase_retry()
            return
        request['template_restore'] = False
        if use_mask and method_index == 3:
            img = request['img']
            rgb = img[..., :3]
            visible = img[..., 3] != 0 if img.shape[2] == 4 else np.ones(rgb.shape[:2], dtype=bool)
            fill_color = _rectangle_background(rgb, visible)
            foreground = np.zeros(rgb.shape[:2], dtype=bool)
            if fill_color is None:
                fill_color = np.zeros(3, dtype=np.uint8)
            else:
                distance = np.max(np.abs(rgb.astype(np.int16) - fill_color.astype(np.int16)), axis=2)
                foreground = visible & (distance > 8)
        elif color_mask:
            img = request['img']
            rgb = img[..., :3]
            foreground = np.ptp(rgb, axis=2) > 4
            if img.shape[2] == 4:
                foreground &= img[..., 3] != 0
        if fill_color is not None or color_mask:
            self.inpaint_mask_array = _filled_component_mask(foreground)
            balloon_mask = self.inpaint_mask_array
            info = {'need_inpaint': color_mask,
                    'bground_rgb': [0, 0, 0] if color_mask else fill_color.tolist()}
        else:
            method = get_maskseg_method() if use_mask else region_mask
            self.inpaint_mask_array, balloon_mask, info = method(
                request['img'], mask=self.canvas.imgtrans_proj.mask_array[y1:y2, x1:x2],
            )
        request.update(use_mask=use_mask, need_inpaint=info['need_inpaint'],
                       bground_rgb=info['bground_rgb'], ballon_mask=balloon_mask,
                       fill_color=fill_color, color_mask=color_mask)
        self._update_rect_mask_preview()

    def _show_no_template(self, erase: bool) -> None:
        status = self.tr('No matching template. Adjust the rectangle or select another template.')
        if erase:
            status += '\n' + self.tr('There is no colored mark on a flat background to fill either.')
        self.rectPanel.template_status.setText(status)

    def _stage_watermark_match(self, request: dict, template: WatermarkTemplate, position: tuple[int, int],
                               status: str, erase: bool) -> bool:
        """Stage a placed template while its full footprint is still available."""
        if template.uses_inpaint and (erase or template.removal == 'inpaint'):
            from .watermark_batch import prepare_opaque_removal

            filled, selected, left = prepare_opaque_removal(
                request['img'], template, position, self.rectPanel.dilate_slider.value())
            if not selected.any():
                return False
            request['template_restored'] = filled
            request['watermark_fill'] = True
            request['watermark_placement'] = template, position, status, erase
            request['watermark_inpaint'] = left if left.any() else None
            self.inpaint_mask_array = selected
            self.rectPanel.template_status.setText(status)
            return True
        result = template.restore(request['img'], position)
        if result is None:
            return False
        self._stage_restoration(request, *result, status, erase and template.removal == 'auto')
        return True

    def _stage_restoration(self, request: dict, restored: np.ndarray, mask: np.ndarray, match: str, erase: bool) -> None:
        """Stage a matched template, or background fill if erasing and the area is flat."""
        if not erase:
            request['template_restored'], self.inpaint_mask_array = restored, mask
            self.rectPanel.template_status.setText(match)
            return
        results = {'restore': (restored, mask)}
        choice = 'restore'
        fill = _fill_around_mark(request['img'], mask > 0, restored)
        if fill is not None:
            results['fill'] = fill[:2]
            if fill[2]:
                choice = 'fill'
        request.update(erase_results=results, erase_match=match)
        self._show_erase_result(request, choice)

    def _show_erase_result(self, request: dict, choice: str) -> None:
        request['erase_choice'] = choice
        request['template_restored'], self.inpaint_mask_array = request['erase_results'][choice]
        request['ballon_mask'] = self.inpaint_mask_array
        method = self.tr('Method: background fill') if choice == 'fill' else self.tr('Method: template restoration')
        self.rectPanel.template_status.setText('\n'.join(filter(None, (method, request['erase_match']))))

    def _erase_to_retry(self) -> dict | None:
        """The staged or last applied removal, if it is still current and has another result."""
        request = self.rect_inpaint_dict
        if request is None and self._last_erase is not None:
            order, last = self._last_erase
            stack = self.canvas.draw_undo_stack
            command = stack.command(stack.index() - 1) if stack.index() > 0 else None
            if isinstance(command, InpaintUndoCommand) and command.order == order:
                request = last
        return request if request is not None and len(request.get('erase_results') or ()) > 1 else None

    def _refresh_erase_retry(self) -> None:
        self.rectPanel.erase_retry_btn.setEnabled(self._erase_to_retry() is not None)

    def _retry_erase(self) -> None:
        request = self._erase_to_retry()
        if request is None:
            return
        applied = request is not self.rect_inpaint_dict
        if applied:
            self.canvas.undo()
            self.rect_inpaint_dict = request
        self._show_erase_result(request, 'restore' if request['erase_choice'] == 'fill' else 'fill')
        self._update_rect_mask_preview()
        if applied:
            self.inpaintRect(request)

    def erase_all_pages(self) -> None:
        """Erase template marks on every page. The caller has saved the current page and finished writing."""
        project = self.canvas.imgtrans_proj
        status = self.rectPanel.template_status
        if not project.directory or not project.img_valid:
            return
        _, templates = load_watermark_templates(project.directory)
        if not any(template.colored for template in templates):
            status.setText(self.tr('No colored template is available. Collect samples first.'))
            return
        opaque = any(template.colored and template.uses_inpaint for template in templates)
        if opaque and is_promptable_inpainter(pcfg.drawpanel.inpainter):
            # Prompted models are slow or paid, and may redraw more than asked.
            status.setText(self.tr('A watermark hides the artwork completely. Select an inpainter without a prompt, '
                                   'such as lama_large_512px, for the Inpaint tool first.'))
            return
        question = QMessageBox(self.window())
        question.setIcon(QMessageBox.Icon.Question)
        question.setWindowTitle(self.tr('Erase on All Pages'))
        question.setText(self.tr('Search all %1 pages and erase the watermarks that match a template?')
                         .replace('%1', str(project.num_pages)))
        notes = [self.tr('Pages without a matching watermark are not changed.')]
        if opaque:
            notes.append(self.tr('Opaque watermarks are filled on plain backgrounds and inpainted with %1 elsewhere.')
                         .replace('%1', pcfg.drawpanel.inpainter))
        question.setInformativeText('\n'.join(notes))
        redo = QCheckBox(self.tr('Erase again from the original image where a watermark was already erased'), question)
        question.setCheckBox(redo)
        question.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        question.setDefaultButton(QMessageBox.StandardButton.Yes)
        try:
            if question.exec_() != QMessageBox.StandardButton.Yes:
                return
            again = redo.isChecked()
        finally:
            question.deleteLater()
        self._pending_erase = project.directory, templates, again, self.rectPanel.dilate_slider.value()
        if not opaque:
            self._run_pending_erase()
        elif not self.module_manager.prepare_draw_inpainter(self._run_pending_erase, self._cancel_pending_erase):
            self._pending_erase = None
            status.setText(self.tr('Another task is running. Try again when it has finished.'))

    def _cancel_pending_erase(self) -> None:
        self._pending_erase = None
        self.rectPanel.template_status.setText(self.tr('The inpainting model could not be prepared. No page was changed.'))

    def _run_pending_erase(self) -> None:
        from .watermark_batch import erase_all_pages

        pending, self._pending_erase = self._pending_erase, None
        project = self.canvas.imgtrans_proj
        status = self.rectPanel.template_status
        if pending is None or pending[0] != project.directory:
            return
        _, templates, again, dilation = pending
        opaque = any(template.colored and template.uses_inpaint for template in templates)
        self._finish_inpaint()
        self.canvas.image_edit_mode = ImageEditMode.RectTool
        batch = erase_all_pages(project, templates, redo=again, color_mode=self.rectPanel.template_color_mode.currentData(),
                                title=self.tr('Erasing watermarks: '), parent=self.window(),
                                inpaint=self.module_manager.inpainter.inpaint if opaque else None, dilation=dilation)
        for area in batch.pages.get(project.current_img, ()):
            self.canvas.push_undo_command(InpaintUndoCommand(self.canvas, area.image, area.mask, list(area.rect)))
        if batch.pages:
            self._erase_batch = batch
        self._refresh_erase_all_undo()
        lines = [self.tr('Watermarks erased on %1 of %2 pages checked.')
                 .replace('%1', str(len(batch.pages))).replace('%2', str(batch.checked))]
        if batch.stopped:
            lines.append(self.tr('Stopped before all pages were checked.'))
        for text, names in ((self.tr('Inpainted, please check: %1'), batch.inpainted),
                            (self.tr('No watermark found: %1'), batch.missing), (self.tr('Failed: %1'), batch.failed)):
            if names:
                lines.append(text.replace('%1', self._short_page_list(names)))
        if any(project.pages[name] for name in batch.pages if name != project.current_img):
            lines.append(self.tr('Result images of pages with text update when those pages are saved.'))
        status.setText('\n'.join(lines))

    @staticmethod
    def _short_page_list(names: list[str]) -> str:
        """
        >>> DrawingPanel._short_page_list([f'{index}.png' for index in range(10)])
        '0, 1, 2, 3, 4, 5, 6, 7 … (10)'
        """
        text = ', '.join(osp.splitext(name)[0] for name in names[:8])
        return f'{text} … ({len(names)})' if len(names) > 8 else text

    def _refresh_erase_all_undo(self) -> None:
        if self._erase_batch is not None and self._erase_batch.directory != self.canvas.imgtrans_proj.directory:
            self._erase_batch = None
        self.rectPanel.erase_all_undo_btn.setEnabled(self._erase_batch is not None)

    def undo_erase_all_pages(self) -> None:
        """Take back the last batch. The caller has saved the current page and finished writing."""
        from .watermark_batch import revert_page, run_batch

        self._refresh_erase_all_undo()
        batch, project = self._erase_batch, self.canvas.imgtrans_proj
        if batch is None:
            return
        self._finish_inpaint()
        self.canvas.image_edit_mode = ImageEditMode.RectTool
        edited: list[str] = []
        reverted: list[str] = []

        def revert(name: str) -> None:
            (reverted if revert_page(project, name, batch.pages[name]) else edited).append(name)

        names = [name for name in batch.pages if name != project.current_img and name in project.pages]
        failed: list[str] = []
        if names:
            failed = run_batch(names, revert, self.tr('Restoring pages: '), self.window()).failed
        current = batch.pages.get(project.current_img)
        if current:
            image, mask = project.inpainted_array.copy(), project.mask_array.copy()
            unchanged = True
            for area in reversed(current):
                x1, y1, x2, y2 = area.rect
                unchanged &= np.array_equal(image[y1:y2, x1:x2], area.image) and np.array_equal(mask[y1:y2, x1:x2], area.mask)
                image[y1:y2, x1:x2], mask[y1:y2, x1:x2] = area.old_image, area.old_mask
            if unchanged:
                for area in reversed(current):
                    self.canvas.push_undo_command(InpaintUndoCommand(self.canvas, area.old_image, area.old_mask, list(area.rect)))
            (reverted if unchanged else edited).append(project.current_img)
        # Stopping midway leaves the rest available for another try.
        batch.pages = {name: areas for name, areas in batch.pages.items() if name not in reverted and name not in edited}
        if not batch.pages:
            self._erase_batch = None
        self._refresh_erase_all_undo()
        lines = [self.tr('Pages restored: %1').replace('%1', str(len(reverted)))]
        for text, pages in ((self.tr('Kept because they were edited afterwards: %1'), edited), (self.tr('Failed: %1'), failed)):
            if pages:
                lines.append(text.replace('%1', self._short_page_list(sorted(pages))))
        self.rectPanel.template_status.setText('\n'.join(lines))

    def _start_template_search(self, request: dict, templates: list[WatermarkTemplate], name: str | None) -> bool:
        """Look further for a template that did not match as collected, off the GUI thread."""
        transform = self.rectPanel.template_transform_checker.isChecked()
        # Grayscale marks can only be found by their edges, option or not.
        candidates = [template for template in templates
                      if (name is None or template.name == name) and template.confidence is None
                      and (transform or not template.colored)]
        if not candidates:
            return False
        stop = Event()
        future = self._template_executor.submit(
            match_watermark_contours, request['img'].copy(), candidates, transform=transform, stopped=stop.is_set)
        self._template_search = _TemplateSearch(request, future, stop)
        self._template_search_timer.start()
        return True

    def _cancel_template_search(self) -> None:
        self._template_search_timer.stop()
        if self._template_search is not None:
            self._template_search.stop.set()
            self._template_search.future.cancel()
            self._template_search = None

    def _poll_template_search(self) -> None:
        search = self._template_search
        if search is None or not search.future.done():
            return
        self._template_search = None
        self._template_search_timer.stop()
        request = search.request
        if request is not self.rect_inpaint_dict:
            return
        try:
            match = search.future.result()
        except Exception:
            LOGGER.exception('Failed to search for a watermark template.')
            match = None
        erase = self.rectPanel.method() == ERASE_WATERMARK_METHOD
        if match is not None:
            status = self.tr('Matched template: %1').replace('%1', match.template.label or match.template.name)
            place = match.placement
            if any((place.degrees, place.log_x, place.log_y)):
                status += '\n' + (self.tr('Rotation %1°, width %2%, height %3%').replace('%1', f'{place.degrees:.1f}')
                                  .replace('%2', str(round(100 * exp(place.log_x)))).replace('%3', str(round(100 * exp(place.log_y)))))
            if self._stage_watermark_match(request, match.placed, match.position, status, erase):
                request['ballon_mask'] = self.inpaint_mask_array
                self._update_rect_mask_preview()
                self._refresh_erase_retry()
        if request.get('template_restored') is None:
            self._show_no_template(erase)
        if search.run_when_found:
            # Not immediate: the page may have changed during the search.
            self.inpaintRect(request)

    def inpaintRect(self, inpaint_dict: dict, *, immediate: bool = False) -> None:
        template_restore = inpaint_dict.get('template_restore', False)
        if template_restore and inpaint_dict.get('template_restored') is None:
            if self._template_search is not None and self._template_search.request is inpaint_dict:
                self._template_search.run_when_found = True
                return
            # The status already says no template matched. Release the
            # rectangle so the canvas is not left waiting for a result.
            self._finish_inpaint()
            return
        # Consume the selection before dispatch. Space can repeat while the
        # preview is still visible, including during module preparation.
        self.rect_inpaint_dict = None
        self.inpaint_mask_array = None
        img = inpaint_dict['img']
        mask = inpaint_dict['mask']
        inpainter = pcfg.drawpanel.inpainter
        # A masked rectangle is a hard crop, including for the alpha sampler.
        # Transparent pixels outside it must not erase an opaque selection.
        full_local_rect = not inpaint_dict['use_mask'] and inpainter != LLM_INPAINT_KEY
        flat_fill = (inpaint_dict['use_mask'] and not inpaint_dict['need_inpaint']
                     and pcfg.module.check_need_inpaint and not is_promptable_inpainter(inpainter))
        fill_color = inpaint_dict.get('fill_color')
        if inpaint_dict.get('color_mask') and not mask.any():
            self._finish_inpaint()
            return
        if not immediate and (full_local_rect or flat_fill or fill_color is not None or template_restore):
            page = self.canvas.imgtrans_proj.inpainted_array
            x1, y1, x2, y2 = inpaint_dict['inpaint_rect']
            if not np.array_equal(img, page[y1:y2, x1:x2]):
                LOGGER.info('Draw inpaint result discarded: source image changed, rectangle=%s',
                            inpaint_dict['inpaint_rect'])
                self._finish_inpaint()
                return
        if template_restore:
            restored = inpaint_dict['template_restored']
            erasing = inpaint_dict.get('erase_results') is not None
            color_mode = self.rectPanel.template_color_mode.currentData()
            if erasing and inpaint_dict['erase_choice'] == 'fill':
                color_mode = 'color'  # The page's own background color is already right.
            if color_mode == 'auto':
                # Judge the untouched source, which earlier edits cannot change.
                project = self.canvas.imgtrans_proj
                page = project.img_array if project.img_array is not None else project.inpainted_array
                color_mode = 'color' if _is_color_page(page) else 'grayscale'
            if (left := inpaint_dict.get('watermark_inpaint')) is not None:
                rect = inpaint_dict['inpaint_rect']
                draw = self._masked_draw_request(rect, left.astype(np.uint8) * 255)
                draw['edit_rect'] = rect
                draw['watermark_finish'] = restored, mask, color_mode == 'grayscale'
                self.runInpaint(draw)
                return
            if inpaint_dict.get('watermark_fill'):
                color_mode = 'color'
            restored, mask = _finish_restoration(restored, mask, color_mode == 'grayscale',
                                                 clean=erasing and inpaint_dict['erase_choice'] == 'restore')
            command = InpaintUndoCommand(
                self.canvas, restored, mask, inpaint_dict['inpaint_rect'],
                merge_existing_mask=True,
            )
            self.canvas.push_undo_command(command)
            self._last_erase = (command.order, inpaint_dict) if erasing else None
            self._finish_inpaint()
            self._refresh_erase_retry()
        elif fill_color is not None:
            selected = mask > 0
            if np.any(selected):
                filled = img.copy()
                filled[..., :3][selected] = fill_color
                command = InpaintUndoCommand(self.canvas, filled, mask, inpaint_dict['inpaint_rect'], merge_existing_mask=True)
                self.canvas.push_undo_command(command)
            self._finish_inpaint()
        elif full_local_rect:
            # The staged mask covers the rectangle. Forwarding use_mask=False
            # would make the worker mask the surrounding context as well.
            self.runInpaint(inpaint_dict=self._masked_draw_request(inpaint_dict['inpaint_rect'], mask))
        elif flat_fill:
            bground_rgb = inpaint_dict['bground_rgb']
            ballon_mask = inpaint_dict['ballon_mask']
            bg_pixel_value = [bground_rgb[ii] for ii in range(3)]
            balloon_areas = np.where(ballon_mask > 0)
            if len(img.shape) == 3 and img.shape[2] == 4:
                avg_alpha = np.mean(img[balloon_areas][..., 3])
                avg_alpha = 0 if avg_alpha < 127 else avg_alpha
                bg_pixel_value.append(avg_alpha)
            bg_pixel_value = np.array(np.round(bg_pixel_value), dtype=np.uint8)
            img[balloon_areas] = bg_pixel_value
            self.canvas.push_undo_command(InpaintUndoCommand(self.canvas, img, mask, inpaint_dict['inpaint_rect'], merge_existing_mask=True))
            LOGGER.info('Draw inpaint completed: background fill, rectangle=%s, use_mask=True',
                        inpaint_dict['inpaint_rect'])
            self._finish_inpaint()
        else:
            self.runInpaint(inpaint_dict=inpaint_dict)

    def on_rect_inpaintbtn_clicked(self) -> None:
        if not self._is_collecting_sample() and self.rect_inpaint_dict is not None:
            self.inpaintRect(self.rect_inpaint_dict)

    def on_rect_deletebtn_clicked(self) -> None:
        if not self.cancel_sample_selection():
            self._finish_inpaint()
            self._refresh_erase_retry()

    def on_rectool_ksize_changed(self) -> None:
        pcfg.drawpanel.recttool_dilate_ksize = self.rectPanel.dilate_slider.value()
        request = self.rect_inpaint_dict
        if request is not None and (placement := request.get('watermark_placement')) is not None:
            self._stage_watermark_match(request, *placement)
            request['ballon_mask'] = self.inpaint_mask_array
        self._update_rect_mask_preview()

    def _update_rect_mask_preview(self) -> None:
        if self.rect_inpaint_dict is None or self.inpaint_mask_array is None:
            return
        mask = self.inpaint_mask_array
        if self.rect_inpaint_dict['use_mask']:
            # A restored template is already exact; dilation would overwrite
            # artwork around the mark.
            if not self.rect_inpaint_dict.get('template_restore'):
                mask = self.rectPanel.post_process_mask(mask)
            user_preview_mask = np.zeros((*mask.shape, 4), dtype=np.uint8)
            user_preview_mask[:, :, [0, 2, 3]] = mask[:, :, np.newaxis] // 2
            preview = ndarray2pixmap(user_preview_mask)
        else:
            # A full rectangle needs only a solid overlay, even on large pages.
            preview = QPixmap(mask.shape[1], mask.shape[0])
            preview.fill(INPAINT_BRUSH_COLOR)
        self.rect_inpaint_dict['mask'] = mask
        self.inpaint_mask_item.setPixmap(preview)

    def on_rectchecker_changed(self):
        if not self.rectTool.isChecked():
            self.clearInpaintItems()

    def hideEvent(self, e) -> None:
        self.canvas.cancel_inpaint_polygon()
        self.canvas.reset_brush_line()
        self.canvas.cancel_shape_fill()
        self.canvas.set_magic_wand_hover_tracking(False)
        self.clear_magic_wand_preview()
        self.clearInpaintItems()
        return super().hideEvent(e)

    def clearInpaintItems(self) -> None:
        if hasattr(self, '_template_search_timer'):
            self._cancel_template_search()
        self.rect_inpaint_dict = None
        self.inpaint_mask_array = None
        if hasattr(self, 'rectPanel'):
            self.rectPanel.sample_preview.clear()
        if self.inpaint_mask_item is not None:
            if self.inpaint_mask_item.scene() == self.canvas:
                self.canvas.removeItem(self.inpaint_mask_item)
            
        if self.inpaint_stroke is not None:
            if self.inpaint_stroke.scene() == self.canvas:
                self.canvas.removeItem(self.inpaint_stroke)
            self.inpaint_stroke = None
        self._sync_magic_wand_hover_tracking()

    def handle_page_changed(self) -> None:
        self._refresh_erase_all_undo()
        self._refresh_sample_undo_button()
        self.clear_magic_wand_preview()
        self._finish_inpaint()
