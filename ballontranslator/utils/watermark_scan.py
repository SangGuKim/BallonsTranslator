"""Fit a watermark that sits at one place on many pages from the pages themselves."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

import cv2
import numpy as np

from .watermark_templates import (
    MAX_TEMPLATE_SIDE, MIN_BACKGROUND_CONTRAST, WatermarkSample, _chroma, _fit_manual_opacity, _unknown_background_opacity,
    prepare_watermark_sample,
)

# Exported pages may shift a mark by a few pixels.
SEARCH_MARGIN = 8
# Normalized chroma correlation with the selected mark. The same mark over other
# artwork stays above 0.9; places without it stay below 0.4.
MIN_CORRELATION = .7
MIN_PAGES = 12
# Bounds memory on very long projects. More pages no longer improve the fit.
MAX_PAGES = 300
# Levels a page may differ from pure white or black and still count as flat.
FLAT_LEVEL = 8


@dataclass(frozen=True)
class WatermarkScan:
    """Result of a scan. ``samples`` is empty if ``problem`` names what was missing.

    ``problem`` is ``'color'`` (no colored mark was selected), ``'pages'`` (too
    few pages carry it), ``'contrast'`` (the pages are not varied enough) or
    ``'size'`` (the mark is larger than a template may be).
    """
    samples: tuple[WatermarkSample, ...] = ()
    found: int = 0
    checked: int = 0
    problem: str = ''


def _find_mark(page: np.ndarray, reference: np.ndarray, rect: tuple[int, int, int, int]) -> np.ndarray | None:
    """Return the page pixels under the mark, or ``None`` if the page lacks it near ``rect``."""
    x1, y1, x2, y2 = rect
    if page.ndim != 3 or page.shape[0] < y2 or page.shape[1] < x2:
        return None
    if page.shape[2] == 4 and np.any(page[y1:y2, x1:x2, 3] != 255):
        return None
    left, top = max(0, x1 - SEARCH_MARGIN), max(0, y1 - SEARCH_MARGIN)
    area = page[top:y2 + SEARCH_MARGIN, left:x2 + SEARCH_MARGIN, :3]
    scores = cv2.matchTemplate(_chroma(area), reference, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(np.nan_to_num(scores, nan=-1, posinf=-1, neginf=-1))
    if score < MIN_CORRELATION:
        return None
    pixels = area[y:y + y2 - y1, x:x + x2 - x1]
    # The correlation ignores strength, and a colorless area has no reliable one.
    strength = float(np.sum(_chroma(pixels) * reference)) / float(np.sum(reference ** 2))
    return pixels.copy() if .5 < strength < 2 else None


def _flat_samples(white: np.ndarray, black: np.ndarray, mask: np.ndarray, *, opaque_outline: bool = False) -> tuple[WatermarkSample, ...]:
    samples = []
    for pixels, level in ((white, 255), (black, 0)):
        image = np.clip(np.rint(pixels), 0, 255).astype(np.uint8)
        sample = prepare_watermark_sample(image, np.full(3, level, np.uint8), mask.astype(np.uint8) * 255,
                                          opaque_outline=opaque_outline and level == 0)
        if sample is None:
            return ()
        samples.append(sample)
    return tuple(samples)


def _mark_mask(white: np.ndarray, black: np.ndarray) -> np.ndarray:
    """Select the pixels that the mark changes on either background."""
    changed = np.maximum(255 - white.min(axis=2), black.max(axis=2)) > 10
    # Isolated pixels are compression noise.
    count, labels, stats, _ = cv2.connectedComponentsWithStats(changed.astype(np.uint8), connectivity=8)
    large = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= 6) + 1
    return np.isin(labels, large)


def _reduce(found: list[np.ndarray], reduce: Callable[[np.ndarray], np.ndarray]) -> np.ndarray:
    """Combine the pages a few rows at a time, since all of them as floats would take gigabytes."""
    rows = range(0, found[0].shape[0], 32)
    return np.concatenate([reduce(np.stack([pixels[row:row + 32] for pixels in found]).astype(np.float32)) for row in rows], axis=1)


def _measured_bright_outline(pages: list[np.ndarray], mask: np.ndarray) -> bool:
    """Find bright neutral strokes that repeat in the same pixels over darker artwork.

    The interpolated surround is evidence for local contrast, not a restoration.
    Require repeat observations so a page's own bright line cannot trigger the policy.
    >>> mask = np.zeros((24, 40), bool)
    >>> mask[8:16, 8:32] = True
    >>> page = np.full((24, 40, 3), 40, np.uint8)
    >>> page[9:12, 10:30] = 235
    >>> _measured_bright_outline([page, page, page], mask)
    True
    """
    support = np.zeros(mask.shape, np.uint16)
    hole = mask.astype(np.uint8)
    for page in pages:
        gray = np.rint(page.mean(axis=2)).astype(np.uint8)
        background = cv2.inpaint(gray, hole, 4, cv2.INPAINT_NS)
        contrast = gray.astype(np.int16) - background
        support += mask & (background < 155) & (gray > 150) & (contrast > 48) & (np.ptp(page, axis=2) < 30)
    repeated = support >= 3
    return bool(np.count_nonzero(repeated) >= max(16, np.count_nonzero(mask) * .015))


def scan_fixed_watermark(pages: Iterable[np.ndarray | None], selected: np.ndarray, rect: tuple[int, int, int, int],
                         stopped: Callable[[], bool] = lambda: False,
                         progress: Callable[[int], None] = lambda checked: None) -> WatermarkScan | None:
    """Look at ``rect`` on every page and reduce the mark to one white and one black sample.

    ``selected`` holds the mark's pixels on the page where ``rect`` was drawn.
    Pages without the mark at that place are skipped. A pure white and a pure
    black page determine the mark exactly and end the scan; otherwise the
    pages are combined. Returns ``None`` if ``stopped``.

    >>> mark = np.zeros((40, 60, 1), np.float32)
    >>> mark[10:30, 15:45] = .5
    >>> stamp = lambda level: np.rint(level * (1 - mark) + mark * (200, 40, 80)).astype(np.uint8)
    >>> pages = [stamp(255), np.full((40, 60, 3), 90, np.uint8), stamp(128), stamp(0), stamp(30)]
    >>> scan = scan_fixed_watermark(pages, stamp(128), (0, 0, 60, 40))
    >>> scan.found, scan.checked, [sample.background[0].item() for sample in scan.samples]
    (3, 4, [255, 0])
    >>> scan.samples[1].image[5, 5].tolist()
    [100, 20, 40]
    """
    reference = _chroma(selected)
    reference -= np.median(reference, axis=(0, 1))
    inked = np.abs(reference).max(axis=2) > 8
    if np.count_nonzero(inked) < 24:
        return WatermarkScan(problem='color')
    x, y, w, h = cv2.boundingRect(inked.astype(np.uint8))
    if max(w, h) > MAX_TEMPLATE_SIDE:
        return WatermarkScan(problem='size')
    # Keep only the mark and a little of its surroundings from every page.
    left, top = max(0, x - 8), max(0, y - 8)
    right, bottom = min(reference.shape[1], x + w + 8), min(reference.shape[0], y + h + 8)
    reference, inked = np.ascontiguousarray(reference[top:bottom, left:right]), inked[top:bottom, left:right]
    rect = rect[0] + left, rect[1] + top, rect[0] + right, rect[1] + bottom
    # The page around and inside the mark shows its background.
    bare = cv2.dilate(inked.astype(np.uint8), np.ones((7, 7), np.uint8)) == 0
    if np.count_nonzero(bare) < 24:
        return WatermarkScan(problem='color')
    found: list[np.ndarray] = []
    white = black = None
    checked = 0
    for page in pages:
        if stopped():
            return None
        checked += 1
        progress(checked)
        pixels = _find_mark(page, reference, rect) if page is not None else None
        if pixels is None:
            continue
        found.append(pixels)
        levels = pixels[bare]
        if white is None and np.mean(levels.min(axis=1) >= 255 - FLAT_LEVEL) >= .998:
            white = pixels.astype(np.float32)
        elif black is None and np.mean(levels.max(axis=1) <= FLAT_LEVEL) >= .998:
            black = pixels.astype(np.float32)
        if white is not None and black is not None:
            samples = _flat_samples(white, black, _mark_mask(white, black))
            return WatermarkScan(samples, len(found), checked, '' if samples else 'size')
        if len(found) == MAX_PAGES:
            break
    if len(found) < MIN_PAGES:
        return WatermarkScan(found=len(found), checked=checked, problem='pages')

    # Order statistics near the ends, but past a few damaged pages.
    ends = [max(1, round(len(found) * .03)), -1 - max(1, round(len(found) * .1))]
    dark, light = _reduce(found, lambda pages: np.sort(pages.mean(axis=3), axis=0)[ends])
    black_level, white_level = float(np.median(dark[bare])), float(np.median(light[bare]))
    if white_level - black_level < 2 * MIN_BACKGROUND_CONTRAST:
        return WatermarkScan(found=len(found), checked=checked, problem='contrast')
    # Over gray artwork the difference between the channels is the ink's alone.
    tint = _reduce(found, lambda pages: np.median(pages - pages.mean(axis=3, keepdims=True), axis=0)[None])[0]
    if stopped():
        return None
    transmission = np.clip((light - dark) / (white_level - black_level), 0, 1)
    share = dark - transmission * black_level
    if black is None:
        black = np.clip(share[..., None] + tint, 0, 255)
    if white is None:
        white = np.clip((share + transmission * 255)[..., None] + tint, 0, 255)
    mask = _mark_mask(white, black) & cv2.dilate((np.abs(tint).max(axis=2) > 3).astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
    if not mask.any():
        return WatermarkScan(found=len(found), checked=checked, problem='color')
    # Few pages are black under any given pixel, so the darkest ones are noisy.
    # If the whole mark agrees on one opacity, the white image is more exact.
    everything = np.ones(mask.shape, dtype=bool)
    reference_sample = WatermarkSample('', white, np.full(3, 255, np.uint8), mask)
    aligned = [(reference_sample, white, mask)]
    aligned += [(WatermarkSample('', pixels, None, everything), pixels, everything) for pixels in found]
    estimate = _unknown_background_opacity(aligned)
    if estimate is not None:
        # The white image alone tells the mark's shape. A pixel that no page
        # shows in black would otherwise look like ink.
        shape = _mark_mask(white, np.zeros_like(white)).astype(np.uint8)
        shape = mask & (cv2.dilate(shape, np.ones((3, 3), np.uint8)) > 0)
        fitted = _fit_manual_opacity([(reference_sample, white, shape)], estimate.value, '', '')
        if fitted is not None:
            black = np.where(fitted.mask[..., None], fitted.overlay, 0)
            mask = fitted.mask
    samples = _flat_samples(white, black, mask, opaque_outline=_measured_bright_outline(found, mask))
    return WatermarkScan(samples, len(found), checked, '' if samples else 'size')
