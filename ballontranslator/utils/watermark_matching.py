"""Locate watermark templates by the edges they predict.

``WatermarkTemplate.locate()`` compares the chroma of a whole region, which is
fast and exact for colored marks shown the way they were collected. This module
covers what it cannot: grayscale marks, thin strokes, and marks that were
rotated or resized. It is slower, so callers use it only after that comparison
failed.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

import cv2
import numpy as np

from .watermark_templates import LUMA, WatermarkTemplate, _chroma

# The share of a mark's predicted edges found in the image. Colored marks that
# are present reach 0.4-0.8, bare artwork stays below 0.2 and a different mark
# of similar colors below 0.35. Screentone imitates gray edges far better, so
# grayscale marks need more.
COLOR_STRENGTH = 0.40
GRAY_STRENGTH = 0.65
# A match this clear ends the search without trying the remaining templates.
CLEAR_STRENGTH = 0.70
MAX_ANGLE = 32
MIN_SCALE = 0.6
MAX_SCALE = 1.7
# Candidates are searched with the mark reduced to about this many pixels.
SEARCH_SIDE = 44


@dataclass(frozen=True)
class Placement:
    """Center in image pixels, clockwise degrees and natural-log axis scales."""
    x: float
    y: float
    degrees: float = 0
    log_x: float = 0
    log_y: float = 0

    def matrix(self, shape: tuple[int, int]) -> np.ndarray:
        height, width = shape
        cos, sin = np.cos(np.radians(self.degrees)), np.sin(np.radians(self.degrees))
        linear = np.array([[cos, -sin], [sin, cos]]) @ np.diag([np.exp(self.log_x), np.exp(self.log_y)])
        offset = np.array([self.x, self.y]) - linear @ np.array([(width - 1) / 2, (height - 1) / 2])
        return np.column_stack((linear, offset))


@dataclass(frozen=True)
class ContourMatch:
    template: WatermarkTemplate
    # The template resampled to the image's pixel grid, ready to restore.
    placed: WatermarkTemplate
    position: tuple[int, int]
    placement: Placement
    strength: float


def _bounds(matrix: np.ndarray, shape: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    height, width = shape
    corners = matrix[:, :2] @ np.array([[0, width - 1, 0, width - 1], [0, 0, height - 1, height - 1]]) + matrix[:, 2:]
    return np.floor(corners.min(axis=1)).astype(int) - 2, np.ceil(corners.max(axis=1)).astype(int) + 3


class _Mark:
    """A template's opacity and premultiplied ink, zero outside its mask."""

    def __init__(self, template: WatermarkTemplate) -> None:
        opacity = np.where(template.mask, 1 - template.transmission, 0)
        ink = np.where(template.mask[..., None], template.overlay, 0)
        self.layers = np.dstack((opacity, ink)).astype(np.float32)
        self.shape = template.mask.shape
        self.colored = template.colored

    def place(self, placement: Placement, size: tuple[int, int], *,
              pixels: np.ndarray | None = None) -> tuple[int, int, np.ndarray] | None:
        matrix = placement.matrix(self.shape)
        low, high = _bounds(matrix, self.shape)
        low, high = np.maximum(low, 0), np.minimum(high, (size[1], size[0]))
        if np.any(high - low < 8):
            return None
        matrix[:, 2] -= low
        layers = cv2.warpAffine(self.layers if pixels is None else pixels, matrix,
                                tuple(int(side) for side in high - low), flags=cv2.INTER_LINEAR)
        return int(low[0]), int(low[1]), layers


def _strength(image: np.ndarray, mark: _Mark, placement: Placement) -> tuple[float, float]:
    """Return how much of the mark's edges the image contains, and the evidence for it.

    Compositing gives ``I = T * B + O``, so every edge of the image is
    ``T * dB`` plus the edge the mark itself adds. Regressing the image edges on
    that added edge yields about one where the mark is, whatever the artwork
    below, and about zero elsewhere.
    """
    placed = mark.place(placement, image.shape[:2])
    if placed is None:
        return 0, -np.inf
    x, y, layers = placed
    pixels = image[y:y + layers.shape[0], x:x + layers.shape[1]]
    transmission = np.maximum(1 - layers[..., :1], .08)
    ink = layers[..., 1:]
    artwork = np.clip((pixels - ink) / transmission, 0, 255)
    explained = energy = variance = 0.
    for axis in (0, 1):
        first = (slice(None, -1), slice(None)) if axis == 0 else (slice(None), slice(None, -1))
        second = (slice(1, None), slice(None)) if axis == 0 else (slice(None), slice(1, None))
        observed = pixels[second] - pixels[first]
        added = ink[second] - ink[first] + (artwork[second] + artwork[first]) / 2 * (transmission[second] - transmission[first])
        # Brightness and chroma are judged separately so that grayscale
        # artwork cannot drown out the color of a mark.
        channels = [(observed @ LUMA, added @ LUMA)]
        if mark.colored:
            observed_chroma, added_chroma = _chroma(observed), _chroma(added)
            channels += [(observed_chroma[..., index], added_chroma[..., index]) for index in range(2)]
        for seen, expected in channels:
            residual = np.minimum(np.abs(seen - expected), np.abs(seen))
            weight = 1 / (9 + residual ** 2)
            squared = expected ** 2
            explained += float(np.sum(weight * expected * seen))
            energy += float(np.sum(weight * squared))
            variance += float(np.sum(weight ** 2 * squared * np.minimum(seen ** 2, (seen - expected) ** 2 + 9)))
    if energy < 1e-3:
        return 0, -np.inf
    return explained / energy, explained / max(variance, 1e-9) ** .5


def _gradients(gray: np.ndarray) -> np.ndarray:
    smooth = cv2.GaussianBlur(gray, (0, 0), .7)
    return np.dstack((np.diff(smooth, axis=1, append=smooth[:, -1:]), np.diff(smooth, axis=0, append=smooth[-1:])))


def _candidates(image: np.ndarray, mark: _Mark, transform: bool,
                stopped: Callable[[], bool]) -> list[Placement]:
    factor = min(1., SEARCH_SIDE / max(mark.shape))
    small = cv2.resize(image, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA) if factor < 1 else image
    if mark.colored:
        target = cv2.GaussianBlur(_chroma(small), (0, 0), .8)
    else:
        target = np.clip(_gradients(small @ LUMA), -25, 25)
    logs = np.linspace(np.log(MIN_SCALE), np.log(MAX_SCALE), 8) if transform else np.zeros(1)
    degrees = np.arange(-MAX_ANGLE, MAX_ANGLE + 1, 4) if transform else np.zeros(1)
    found: list[tuple[float, Placement]] = []
    for angle in degrees:
        if stopped():
            return []
        for log_x in logs:
            for log_y in logs:
                if abs(log_x - log_y) > .55:
                    continue
                matrix = Placement(0, 0, angle, log_x, log_y).matrix(mark.shape) * factor
                low, high = _bounds(matrix, mark.shape)
                width, height = (int(side) for side in high - low)
                if width > small.shape[1] or height > small.shape[0]:
                    continue
                matrix[:, 2] -= low
                layers = cv2.warpAffine(mark.layers, matrix, (width, height), flags=cv2.INTER_AREA)
                if mark.colored:
                    patterns = [cv2.GaussianBlur(_chroma(layers[..., 1:]), (0, 0), .8)]
                    mode, sign = cv2.TM_SQDIFF_NORMED, 1
                else:
                    # Gray ink darkens light artwork and lightens dark artwork.
                    patterns = [_gradients(layers[..., 1:] @ LUMA + level * (1 - layers[..., 0])) for level in (255, 70)]
                    mode, sign = cv2.TM_CCORR_NORMED, -1
                for pattern in patterns:
                    if np.abs(pattern).max() < 2:
                        continue
                    scores = sign * cv2.matchTemplate(target.astype(np.float32), pattern.astype(np.float32), mode)
                    for _ in range(1 if transform else 6):
                        score, _, (x, y), _ = cv2.minMaxLoc(scores)
                        center = (np.array((x, y)) - low) / factor
                        found.append((score, Placement(float(center[0]), float(center[1]), float(angle), float(log_x), float(log_y))))
                        scores[max(y - 2, 0):y + 3, max(x - 2, 0):x + 3] = np.inf
    distinct: list[Placement] = []
    for _, place in sorted(found, key=lambda entry: entry[0]):
        if all(abs(place.x - other.x) + abs(place.y - other.y) + .4 * abs(place.degrees - other.degrees)
               + 40 * (abs(place.log_x - other.log_x) + abs(place.log_y - other.log_y)) > 4 for other in distinct):
            distinct.append(place)
            if len(distinct) == 10:
                break
    return distinct


def _refine(image: np.ndarray, mark: _Mark, start: Placement, transform: bool) -> tuple[Placement, float, float]:
    """Climb to the locally strongest evidence, below pixel precision."""
    values = np.array([start.x, start.y, start.degrees, start.log_x, start.log_y])
    steps = np.array([1, 1, 3, .08, .08]) if transform else np.array([1., 1, 0, 0, 0])
    strength, evidence = _strength(image, mark, start)
    while steps[0] > .12:
        improved = False
        for index in np.flatnonzero(steps):
            for sign in (1, -1):
                trial = values.copy()
                trial[index] += sign * steps[index]
                result = _strength(image, mark, Placement(*trial))
                if result[1] > evidence:
                    values, (strength, evidence), improved = trial, result, True
                    break
        if not improved:
            steps = steps / 2
    return Placement(*values), strength, evidence


def _match(image: np.ndarray, template: WatermarkTemplate, transform: bool,
           stopped: Callable[[], bool], *, tune: bool = False) -> ContourMatch | None:
    mark = _Mark(template)
    best = None
    # Before refinement a few degrees or pixels of error can rank the right
    # candidate below several wrong ones, so none is dropped early.
    for start in _candidates(image, mark, transform, stopped):
        if stopped():
            return None
        result = _refine(image, mark, start, transform)
        if best is None or result[2] > best[2]:
            best = result
    if best is None or best[1] < (COLOR_STRENGTH if template.colored else GRAY_STRENGTH):
        return None
    placement, strength, _ = best
    if tune:
        # A slightly resized mark also passes by position alone, but leaves an
        # outline unless its size and angle are followed too.
        tuned = _refine(image, mark, placement, True)
        if tuned[1] > strength + .02:
            placement, strength, _ = tuned
    if (transform or tune) and not (abs(placement.degrees) <= MAX_ANGLE + 4 and all(
            np.log(MIN_SCALE) - .1 <= value <= np.log(MAX_SCALE) + .1 for value in (placement.log_x, placement.log_y))):
        return None
    x, y, layers = mark.place(placement, image.shape[:2])
    detail = None
    if template.cleanup_detail is not None:
        _, _, transformed = mark.place(placement, image.shape[:2], pixels=template.cleanup_detail.astype(np.uint8) * 255)
        detail = transformed >= 128
    placed = replace(template, chroma=_chroma(layers[..., 1:]), transmission=1 - layers[..., 0],
                     overlay=layers[..., 1:], mask=layers[..., 0] > .02, cleanup_detail=detail)
    return ContourMatch(template, placed, (x, y), placement, strength)


def match_watermark_contours(image: np.ndarray, templates: list[WatermarkTemplate], *, transform: bool = False,
                             stopped: Callable[[], bool] = lambda: False) -> ContourMatch | None:
    """Return the clearest match, or ``None`` when no template is convincing.

    Without ``transform`` only the position varies. Templates estimated from
    artwork are skipped, because their uncertain pixels predict false edges.

    >>> match_watermark_contours(np.zeros((40, 40, 3), np.uint8), []) is None
    True
    """
    pixels = image[..., :3].astype(np.float32)
    if image.shape[2] == 4 and np.any(image[..., 3] != 255):
        return None
    usable = [template for template in templates if template.confidence is None]
    best = None
    # Positions alone are much quicker to try. A match that stays unclear may be
    # a resized mark that only partly overlaps, so the full search still runs.
    for free in ((False, True) if transform else (False,)):
        for template in usable:
            if stopped():
                return None
            match = _match(pixels, template, free, stopped, tune=transform and not free)
            if match is not None and (best is None or match.strength > best.strength):
                best = match
                if best.strength >= CLEAR_STRENGTH:
                    return best
    return best
