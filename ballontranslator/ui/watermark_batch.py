"""Erase template watermarks on all pages, and take a finished batch back."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import os
import os.path as osp
from threading import Event, Lock

import cv2
import numpy as np
from qtpy.QtCore import QThread, Signal
from qtpy.QtGui import QCloseEvent

from ballontranslator.utils.config import pcfg
from ballontranslator.utils.imgproc_utils import inpaint_crop
from ballontranslator.utils.io_utils import imread, imwrite
from ballontranslator.utils.logger import logger as LOGGER
from ballontranslator.utils.proj_imgtrans import ProjImgTrans
from ballontranslator.utils.watermark_templates import WatermarkTemplate, WatermarkLocator
from .custom_widget import ProgressMessageBox
from .drawingpanel import _RECT_PADDING, _fill_around_mark, _finish_restoration, _is_color_page

# Surroundings needed to judge the background around a mark.
AREA_MARGIN = 24
# Each worker holds a few full pages.
MAX_WORKERS = 4
# Ignore the compression fringe when deciding whether the surrounding paper is flat.
FLAT_FRINGE = 3

# Called with an image crop, the mask to redraw, and inpainter options.
Inpaint = Callable[..., np.ndarray]


@dataclass(frozen=True)
class ErasedArea:
    """One replaced rectangle of a page, with the pixels and mask before and after."""
    rect: tuple[int, int, int, int]
    old_image: np.ndarray
    old_mask: np.ndarray
    image: np.ndarray
    mask: np.ndarray


@dataclass
class EraseBatch:
    directory: str
    pages: dict[str, list[ErasedArea]] = field(default_factory=dict)
    checked: int = 0
    missing: list[str] = field(default_factory=list)
    inpainted: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    stopped: bool = False


def _fill_flat_parts(image: np.ndarray, mark: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Paint the parts of ``mark`` surrounded by one color, and return the image and the parts left.

    An inpainting model draws smudges on plain paper, so it should only get
    what crosses artwork.

    >>> image = np.full((60, 120, 3), 255, np.uint8)
    >>> image[:, 90:94] = 0
    >>> mark = np.zeros((60, 120), bool)
    >>> mark[28:32, 20:100] = True
    >>> image[mark] = (200, 30, 30)
    >>> filled, left = _fill_flat_parts(image, mark)
    >>> bool((filled[28:32, 20:60] == 255).all()), bool(left[:, 20:60].any()), bool(left[28:32, 86:98].all())
    (True, False, True)
    """
    radius = 12
    size = (2 * radius + 1, 2 * radius + 1)
    kernel = np.ones(size, np.uint8)
    hidden = mark[..., None]
    rgb = image[..., :3].astype(np.float32)
    highest = cv2.dilate(np.where(hidden, -1, rgb).astype(np.float32), kernel)
    lowest = cv2.erode(np.where(hidden, 999, rgb).astype(np.float32), kernel)
    share = cv2.blur((~mark).astype(np.float32), size)
    mean = cv2.blur(np.where(hidden, 0, rgb).astype(np.float32), size) / np.maximum(share, 1e-6)[..., None]
    flat = (np.max(highest - lowest, axis=2) <= 20) & (share > .02)
    # Artwork can continue under the mark, out of sight. Keep a distance from
    # everything that is not flat, so that lines are not cut.
    left = mark & (cv2.dilate((mark & ~flat).astype(np.uint8), np.ones((13, 13), np.uint8)) > 0)
    filled = image.copy()
    painted = mark & ~left
    filled[..., :3][painted] = np.rint(mean[painted])
    return filled, left


def prepare_opaque_removal(crop: np.ndarray, template: WatermarkTemplate,
                           position: tuple[int, int], dilation: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Expand the placed mark, fill flat regions, and return the remaining inference mask."""
    x, y = position
    h, w = template.mask.shape
    mark = np.zeros(crop.shape[:2], np.uint8)
    mark[y:y + h, x:x + w] = template.mask

    size = 2 * FLAT_FRINGE + 1
    fringe = cv2.dilate(mark, np.ones((size, size), np.uint8)) > 0
    visible = crop[..., 3] != 0 if crop.shape[2] == 4 else True
    detail = np.zeros(crop.shape[:2], bool)
    if template.cleanup_detail is not None:
        # A one-pixel rim removes the halo of the omitted stroke without widening the main mask.
        detail[y:y + h, x:x + w] = cv2.dilate(template.cleanup_detail.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    detail &= visible
    fringe = (fringe | detail) & visible
    fill = _fill_around_mark(crop, fringe)
    if fill is not None and fill[2]:
        return fill[0], fill[1], np.zeros_like(fringe)
    erased, artwork = _fill_flat_parts(crop, fringe)
    filled = fringe & ~artwork
    left = (mark > 0) & artwork
    if dilation and left.any():
        size = 2 * dilation + 1
        left = (cv2.dilate(left.astype(np.uint8), np.ones((size, size), np.uint8)) > 0) & visible
    left |= detail & artwork
    return erased, (filled | left).astype(np.uint8) * 255, left


def _erase_opaque(crop: np.ndarray, template: WatermarkTemplate, position: tuple[int, int],
                  page: np.ndarray, origin: tuple[int, int], grayscale: bool,
                  inpaint: Inpaint | None, dilation: int) -> tuple[np.ndarray, np.ndarray, bool]:
    """Complete an opaque crop with the batch worker's drawing model."""
    erased, selected, left = prepare_opaque_removal(crop, template, position, dilation)
    if not left.any():
        return erased, selected, False
    if inpaint is None:
        raise ValueError('A drawing inpainter is required for this watermark')
    x, y = origin
    h, w = left.shape
    # The model needs more surroundings than the crop, with the filled parts in place.
    page = page.copy()
    page[y:y + h, x:x + w] = erased
    rect = [x, y, x + w, y + h]
    image, padded, bounds, alpha_region = inpaint_crop(page, left.astype(np.uint8) * 255, rect, _RECT_PADDING, alpha_bounds=rect)
    options = {} if alpha_region is None else {'alpha_region': alpha_region}
    drawn = inpaint(image, padded, **options)
    drawn = drawn[y - bounds[1]:y - bounds[1] + h, x - bounds[0]:x - bounds[0] + w, :3]
    if grayscale:
        drawn = cv2.cvtColor(cv2.cvtColor(drawn, cv2.COLOR_RGB2GRAY), cv2.COLOR_GRAY2RGB)
    erased[..., :3][left] = drawn[left]
    return erased, selected, True


def erase_page(source: np.ndarray, image: np.ndarray, mask: np.ndarray, locator: WatermarkLocator,
               *, redo: bool, color_mode: str, inpaint: Inpaint | None = None, dilation: int = 3) -> tuple[bool, bool, list[ErasedArea]]:
    """Erase every located mark in ``image`` and ``mask``, in place.

    With ``redo`` marks are located and erased on the untouched ``source``, so
    that pages erased earlier improve too. ``inpaint`` redraws what an opaque mark
    hides. Returns whether a mark was found, whether the model was used, and
    the areas that changed.
    """
    base = source if redo else image
    grayscale = color_mode == 'grayscale' or (color_mode == 'auto' and not _is_color_page(source))
    areas = []
    redrawn = False
    found = locator.locate(base)
    for template, (x, y) in found:
        h, w = template.mask.shape
        margin = max(AREA_MARGIN, dilation) if template.uses_inpaint else AREA_MARGIN
        x1, y1 = max(0, x - margin), max(0, y - margin)
        x2, y2 = min(base.shape[1], x + w + margin), min(base.shape[0], y + h + margin)
        crop = base[y1:y2, x1:x2].copy()
        if template.uses_inpaint:
            erased, selected, used = _erase_opaque(crop, template, (x - x1, y - y1), image,
                                                   (x1, y1), grayscale, inpaint, dilation)
            redrawn |= used
        else:
            result = template.restore(crop, (x - x1, y - y1))
            if result is None:
                continue
            restored, selected = result
            fill = _fill_around_mark(crop, selected > 0, restored) if template.removal == 'auto' else None
            if fill is not None and fill[2]:
                erased, selected = fill[:2]
            else:
                erased, selected = _finish_restoration(restored, selected, grayscale, clean=template.removal == 'auto')
        old_image, old_mask = image[y1:y2, x1:x2].copy(), mask[y1:y2, x1:x2].copy()
        if redo:
            # Also reset what an earlier removal painted around the mark, but
            # not masks that reach further, which belong to erased text.
            _, labels, stats, _ = cv2.connectedComponentsWithStats((old_mask > 0).astype(np.uint8), connectivity=8)
            touching = set(np.unique(labels[selected > 0])) - {0}
            inside = [label for label in touching
                      if stats[label, cv2.CC_STAT_LEFT] > 0 and stats[label, cv2.CC_STAT_TOP] > 0
                      and stats[label, cv2.CC_STAT_LEFT] + stats[label, cv2.CC_STAT_WIDTH] < x2 - x1
                      and stats[label, cv2.CC_STAT_TOP] + stats[label, cv2.CC_STAT_HEIGHT] < y2 - y1]
            earlier = np.isin(labels, inside)
            replaced = earlier | (selected > 0)
            new_image = np.where(replaced[..., None], erased, old_image)
            new_mask = np.where(earlier, 0, old_mask) | selected
        else:
            new_image, new_mask = erased, old_mask | selected
        if np.array_equal(new_image, old_image) and np.array_equal(new_mask, old_mask):
            continue
        image[y1:y2, x1:x2], mask[y1:y2, x1:x2] = new_image, new_mask
        areas.append(ErasedArea((x1, y1, x2, y2), old_image, old_mask, new_image.astype(np.uint8), new_mask.astype(np.uint8)))
    return bool(found), redrawn, areas


def _load_page(project: ProjImgTrans, name: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Read a page's source, edited image, and mask without making it the current page."""
    source = imread(osp.join(project.directory, name))
    image = project.load_inpainted_by_imgname(name)
    image = source.copy() if image is None else np.array(image)
    mask = project.load_mask_by_imgname(name)
    mask = np.zeros(source.shape[:2], np.uint8) if mask is None else np.array(mask)
    if image.shape != source.shape or mask.shape != source.shape[:2]:
        raise ValueError('image and mask do not match the page')
    return source, image, mask


def _save_page(project: ProjImgTrans, name: str, image: np.ndarray, mask: np.ndarray) -> None:
    project.save_inpainted(name, image)
    project.save_mask(name, mask)
    if not project.pages[name]:
        # Without text the result is the image itself. Other results are
        # rendered by the canvas when their page is saved.
        imwrite(project.get_result_path(name), image, ext=pcfg.imgsave_ext, quality=pcfg.imgsave_quality)


def revert_page(project: ProjImgTrans, name: str, areas: list[ErasedArea]) -> bool:
    """Restore a saved page, unless its erased areas were edited since."""
    _, image, mask = _load_page(project, name)
    for area in reversed(areas):
        x1, y1, x2, y2 = area.rect
        if not (np.array_equal(image[y1:y2, x1:x2], area.image) and np.array_equal(mask[y1:y2, x1:x2], area.mask)):
            return False
        image[y1:y2, x1:x2], mask[y1:y2, x1:x2] = area.old_image, area.old_mask
    _save_page(project, name, image, mask)
    return True


class WatermarkBatchThread(QThread):
    """Run one task per page on a few workers. The progress window keeps the project unchanged meanwhile."""
    progress_changed = Signal(int, str)

    def __init__(self, names: list[str], task: Callable[[str], None]) -> None:
        super().__init__()
        self.names = names
        self.task = task
        self.failed: list[str] = []
        self.done = 0
        self._stop = Event()

    def request_stop(self) -> None:
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set() and self.done < len(self.names)

    def _run_page(self, name: str) -> str | None:
        if self._stop.is_set():
            return None
        try:
            self.task(name)
        except Exception as error:
            LOGGER.warning('Could not process watermarks of %s: %s', name, error)
            self.failed.append(name)
        return name

    def run(self) -> None:
        with ThreadPoolExecutor(min(MAX_WORKERS, max(1, (os.cpu_count() or 2) // 2))) as executor:
            for future in as_completed([executor.submit(self._run_page, name) for name in self.names]):
                name = future.result()
                if name is not None:
                    self.done += 1
                    self.progress_changed.emit(100 * self.done // len(self.names), f'{self.done}/{len(self.names)}  {name}')


class _BatchProgressBox(ProgressMessageBox):
    # Closing early would let the project change under the workers. Ask them to
    # stop, and close when they have finished their pages.
    def reject(self) -> None:
        self.on_stop_clicked()

    def closeEvent(self, event: QCloseEvent) -> None:
        event.ignore()
        self.on_stop_clicked()


def run_batch(names: list[str], task: Callable[[str], None], title: str, parent) -> WatermarkBatchThread:
    """Run ``task`` for every page behind a modal progress window, and return the finished thread."""
    thread = WatermarkBatchThread(names, task)
    progress = _BatchProgressBox(title, True, parent)
    thread.progress_changed.connect(progress.updateTaskProgress)
    progress.stop_clicked.connect(thread.request_stop)
    thread.finished.connect(progress.accept)
    try:
        thread.start()
        progress.exec_()
        thread.wait()
    finally:
        progress.deleteLater()
        thread.deleteLater()
    return thread


def erase_all_pages(project: ProjImgTrans, templates: list[WatermarkTemplate], *, redo: bool, color_mode: str,
                    title: str, parent, inpaint: Inpaint | None = None, dilation: int = 3) -> EraseBatch:
    """Erase the marks on all pages. The current page is only computed, so that the canvas can apply it."""
    model_lock = Lock()

    def inpaint_one(image: np.ndarray, mask: np.ndarray, **options: object) -> np.ndarray:
        # The workers share one model.
        with model_lock:
            return inpaint(image, mask, **options)

    batch = EraseBatch(project.directory)
    locator = WatermarkLocator(templates)
    current = project.current_img
    arrays = (project.img_array, project.inpainted_array.copy(), project.mask_array.copy()) if current is not None else None
    missing: list[str] = []
    inpainted: list[str] = []
    pages: dict[str, list[ErasedArea]] = {}

    def erase(name: str) -> None:
        source, image, mask = arrays if name == current else _load_page(project, name)
        found, redrawn, areas = erase_page(source, image, mask, locator, redo=redo, color_mode=color_mode,
                                           inpaint=inpaint_one if inpaint is not None else None, dilation=dilation)
        if not found:
            missing.append(name)
        elif areas:
            if name != current:
                _save_page(project, name, image, mask)
            pages[name] = areas
            if redrawn:
                inpainted.append(name)

    names = list(project.pages)
    # Workers saving their first page would otherwise race to create these.
    for folder in (project.inpainted_dir(), project.mask_dir(), project.result_dir()):
        os.makedirs(folder, exist_ok=True)
    thread = run_batch(names, erase, title, parent)
    order = {name: index for index, name in enumerate(names)}
    batch.pages = dict(sorted(pages.items(), key=lambda entry: order[entry[0]]))
    batch.missing = sorted(missing, key=order.get)
    batch.inpainted = sorted(inpainted, key=order.get)
    batch.failed = sorted(thread.failed, key=order.get)
    batch.checked, batch.stopped = thread.done, thread.stopped
    return batch
