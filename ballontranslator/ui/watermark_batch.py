"""Erase template watermarks on all pages, and take a finished batch back."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import os
import os.path as osp
from threading import Event

import cv2
import numpy as np
from qtpy.QtCore import QThread, Signal
from qtpy.QtGui import QCloseEvent

from ballontranslator.utils.config import pcfg
from ballontranslator.utils.io_utils import imread, imwrite
from ballontranslator.utils.logger import logger as LOGGER
from ballontranslator.utils.proj_imgtrans import ProjImgTrans
from ballontranslator.utils.watermark_templates import WatermarkTemplate, WatermarkLocator
from .custom_widget import ProgressMessageBox
from .drawingpanel import _fill_around_mark, _finish_restoration, _is_color_page

# Surroundings needed to judge the background around a mark.
AREA_MARGIN = 24
# Each worker holds a few full pages.
MAX_WORKERS = 4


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
    failed: list[str] = field(default_factory=list)
    stopped: bool = False


def erase_page(source: np.ndarray, image: np.ndarray, mask: np.ndarray, locator: WatermarkLocator,
               *, redo: bool, color_mode: str) -> tuple[bool, list[ErasedArea]]:
    """Erase every located mark in ``image`` and ``mask``, in place.

    With ``redo`` marks are located and erased on the untouched ``source``, so
    that pages erased earlier improve too. Returns whether a mark was found
    and the areas that changed.
    """
    base = source if redo else image
    grayscale = color_mode == 'grayscale' or (color_mode == 'auto' and not _is_color_page(source))
    areas = []
    found = locator.locate(base)
    for template, (x, y) in found:
        h, w = template.mask.shape
        x1, y1 = max(0, x - AREA_MARGIN), max(0, y - AREA_MARGIN)
        x2, y2 = min(base.shape[1], x + w + AREA_MARGIN), min(base.shape[0], y + h + AREA_MARGIN)
        crop = base[y1:y2, x1:x2].copy()
        result = template.restore(crop, (x - x1, y - y1))
        if result is None:
            continue
        restored, selected = result
        fill = _fill_around_mark(crop, selected > 0, restored)
        if fill is not None and fill[2]:
            erased, selected = fill[:2]
        else:
            erased, selected = _finish_restoration(restored, selected, grayscale, clean=True)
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
    return bool(found), areas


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
                    title: str, parent) -> EraseBatch:
    """Erase the marks on all pages. The current page is only computed, so that the canvas can apply it."""
    batch = EraseBatch(project.directory)
    locator = WatermarkLocator(templates)
    current = project.current_img
    arrays = (project.img_array, project.inpainted_array.copy(), project.mask_array.copy()) if current is not None else None
    missing: list[str] = []
    pages: dict[str, list[ErasedArea]] = {}

    def erase(name: str) -> None:
        source, image, mask = arrays if name == current else _load_page(project, name)
        found, areas = erase_page(source, image, mask, locator, redo=redo, color_mode=color_mode)
        if not found:
            missing.append(name)
        elif areas:
            if name != current:
                _save_page(project, name, image, mask)
            pages[name] = areas

    names = list(project.pages)
    thread = run_batch(names, erase, title, parent)
    order = {name: index for index, name in enumerate(names)}
    batch.pages = dict(sorted(pages.items(), key=lambda entry: order[entry[0]]))
    batch.missing = sorted(missing, key=order.get)
    batch.failed = sorted(thread.failed, key=order.get)
    batch.checked, batch.stopped = thread.done, thread.stopped
    return batch
