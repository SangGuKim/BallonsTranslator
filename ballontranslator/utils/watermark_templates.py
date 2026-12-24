from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
import tempfile
import json
import zipfile
from io import BytesIO

import cv2
import numpy as np

from .logger import logger as LOGGER

# These are small artwork marks, not full-page samples. Bound memory and matching work.
MAX_TEMPLATE_SIDE = 512
MIN_BACKGROUND_CONTRAST = 64
# Normalized chroma distances between aligned samples. Resampled pages shift a
# mark by a fraction of a pixel, so one mark yields several variants that only
# align exactly with each other (about 0-0.1) but still resemble the mark's
# other variants (about 0.2-0.3). Different marks stay far apart (> 0.7).
VARIANT_SCORE = 0.12
BORROW_SCORE = 0.30
KIND_SCORE = 0.45
# Normalized distance up to which a template counts as found on a page.
MATCH_SCORE = 0.20
# Group-level settings share management.json with the per-sample entries.
# Sample names are 64 hex digits, so this key cannot name a sample.
REMOVAL_MODES = ('auto', 'restore', 'inpaint')
GROUP_SETTINGS_KEY = '__groups__'
# Pixel levels a sample may stray toward the other backgrounds. JPEG noise on
# clean samples stays below about 8; artwork under a mark exceeds 40.
DEVIATION_LEVEL = 24
# Percent. Restoration skips pixels that transmit less than 8% of the artwork.
MIN_MANUAL_OPACITY = 5
MAX_MANUAL_OPACITY = 90

LUMA = np.array([.299, .587, .114], np.float32)


def _chroma(img: np.ndarray) -> np.ndarray:
    rgb = img[..., :3].astype(np.float32)
    return np.stack((rgb[..., 0] - rgb[..., 1], rgb[..., 2] - rgb[..., 1]), axis=-1)


@dataclass(frozen=True)
class WatermarkSample:
    name: str
    image: np.ndarray
    background: np.ndarray | None
    mask: np.ndarray
    opaque_outline: bool = False

    @property
    def colored(self) -> bool:
        """Grayscale samples are stored with exactly equal channels."""
        return bool(np.any(np.ptp(self.image, axis=2)))


@dataclass(frozen=True)
class WatermarkTemplate:
    name: str
    chroma: np.ndarray
    transmission: np.ndarray
    overlay: np.ndarray
    mask: np.ndarray
    label: str = ''
    confidence: np.ndarray | None = None
    # Names of the samples whose pixels were fitted into this template.
    sources: tuple[str, ...] = ()
    removal: str = 'auto'
    opaque_outline: bool = False
    cleanup_detail: np.ndarray | None = None

    @property
    def colored(self) -> bool:
        return bool(np.any(self.chroma))

    @property
    def opaque(self) -> bool:
        """Whether a good part of the mark hides the artwork completely, so that nothing can be restored there."""
        if self.opaque_outline:
            return True
        opaque = (self.transmission < .1) & self.mask
        count = np.count_nonzero(opaque)
        if count and count >= .15 * np.count_nonzero(self.mask):
            return True
        if count < 12:
            return False
        _, _, stats, _ = cv2.connectedComponentsWithStats(opaque.astype(np.uint8), connectivity=8)
        return bool(np.any(stats[1:, cv2.CC_STAT_AREA] >= 12))

    @property
    def uses_inpaint(self) -> bool:
        """Resolve the saved policy against the template's measured opacity."""
        return self.removal == 'inpaint' or (self.removal == 'auto' and self.opaque)

    def locate(self, chroma: np.ndarray, maximum_score: float, *,
               recheck: bool = False) -> tuple[float, tuple[int, int]] | None:
        """Find the mark by color. ``recheck`` retries the best places on colored backgrounds more carefully."""
        h, w = self.mask.shape
        if not self.colored:
            return None  # Only match_watermark_contours() can place gray marks.
        if h > chroma.shape[0] or w > chroma.shape[1]:
            return None
        scores = cv2.matchTemplate(chroma, self.chroma, cv2.TM_SQDIFF_NORMED)
        score, _, position, _ = cv2.minMaxLoc(scores)
        # Sample a local ring outside each candidate. Estimating the background
        # from the watermark itself can fit a plain colored region by mistake.
        height, width = chroma.shape[:2]
        rows = np.arange(height - h + 1)
        cols = np.arange(width - w + 1)
        margin = 3
        top, bottom = np.maximum(rows - margin, 0), np.minimum(rows + h + margin, height)
        left, right = np.maximum(cols - margin, 0), np.minimum(cols + w + margin, width)
        count = (bottom - top)[:, None] * (right - left)[None, :] - h * w
        transmission = np.ascontiguousarray(self.transmission, dtype=np.float32)
        alpha = 1 - transmission
        t_squared = float(np.sum(transmission ** 2))
        alpha_squared = float(np.sum(alpha ** 2))
        overlay = _chroma(self.overlay)
        ones = np.ones_like(transmission)
        residual = np.zeros(scores.shape, dtype=np.float64)
        signal = np.zeros_like(residual)
        backgrounds = []
        for channel in range(2):
            observed = np.ascontiguousarray(chroma[..., channel])
            premultiplied = np.ascontiguousarray(overlay[..., channel])
            integral = cv2.integral(observed, sdepth=cv2.CV_64F)
            outer = integral[bottom[:, None], right] - integral[top[:, None], right] - integral[bottom[:, None], left] + integral[top[:, None], left]
            inner = integral[h:, w:] - integral[:-h, w:] - integral[h:, :-w] + integral[:-h, :-w]
            background = np.divide(outer - inner, count, out=np.zeros_like(outer), where=count > 0)
            backgrounds.append(background)
            correlation = cv2.matchTemplate(observed, transmission, cv2.TM_CCORR).astype(np.float64) - float(np.sum(transmission * premultiplied))
            observed_squared = cv2.matchTemplate(observed ** 2, ones, cv2.TM_CCORR).astype(np.float64)
            cross = cv2.matchTemplate(observed, premultiplied, cv2.TM_CCORR).astype(np.float64)
            overlay_squared = float(np.sum(premultiplied ** 2))
            residual += observed_squared - 2 * cross + overlay_squared - 2 * background * correlation + t_squared * background ** 2
            signal += overlay_squared - 2 * background * float(np.sum(alpha * premultiplied)) + alpha_squared * background ** 2
        # A watermark cannot be distinguished from the background without a
        # measurable predicted color change. Keep the prior grayscale matcher
        # when the surrounding pixels are neutral or there is no margin.
        x, y = position
        if count[y, x] and any(abs(background[y, x]) > 8 for background in backgrounds):
            score = np.inf
        adjusted = np.full(scores.shape, np.inf, dtype=np.float64)
        valid = (count > 0) & (signal > 4 * np.count_nonzero(self.mask))
        adjusted[valid] = np.maximum(residual[valid], 0) / signal[valid]
        adjusted_score, _, adjusted_position, _ = cv2.minMaxLoc(adjusted)
        if adjusted_score < score:
            score, position = adjusted_score, adjusted_position
        if recheck and score > maximum_score:
            rechecked = self._recheck(chroma, adjusted)
            if rechecked is not None and rechecked[0] < score:
                score, position = rechecked
        if not np.isfinite(score) or score > maximum_score:
            return None
        return float(score), position

    def _recheck(self, chroma: np.ndarray, scores: np.ndarray) -> tuple[float, tuple[int, int]] | None:
        """Rescore the most promising places with the median color around them.

        ``locate()`` averages the ring around every position, which is fast,
        but a thin line crossing the ring shifts the average and hides the mark.
        """
        h, w = self.mask.shape
        overlay = _chroma(self.overlay)
        transmission = self.transmission[..., None]
        remaining = scores.copy()
        best = None
        for _ in range(5):
            score, _, (x, y), _ = cv2.minMaxLoc(remaining)
            if not np.isfinite(score):
                break
            remaining[max(0, y - 2):y + 3, max(0, x - 2):x + 3] = np.inf
            for top in range(max(0, y - 1), min(scores.shape[0], y + 2)):
                for left in range(max(0, x - 1), min(scores.shape[1], x + 2)):
                    outer = np.zeros(chroma.shape[:2], dtype=bool)
                    outer[max(0, top - 3):top + h + 3, max(0, left - 3):left + w + 3] = True
                    outer[top:top + h, left:left + w] = False
                    if not outer.any():
                        continue
                    background = np.median(chroma[outer], axis=0)
                    if np.max(np.abs(background)) <= 8:
                        continue
                    change = overlay - (1 - transmission) * background
                    signal = float(np.sum(change ** 2))
                    if signal <= 4 * np.count_nonzero(self.mask):
                        continue
                    residual = chroma[top:top + h, left:left + w] - background - change
                    candidate = float(np.sum(residual ** 2)) / signal
                    if best is None or candidate < best[0]:
                        best = candidate, (left, top)
        return best

    def locate_outline(self, chroma: np.ndarray) -> tuple[float, tuple[int, int]] | None:
        """Find the mark by its fine color detail, which soft colored artwork below it lacks."""
        h, w = self.mask.shape
        if not self.colored or h > chroma.shape[0] or w > chroma.shape[1]:
            return None

        def detail(values: np.ndarray) -> np.ndarray:
            return values - cv2.blur(values, (15, 15))

        padded = cv2.copyMakeBorder(_chroma(self.overlay) * self.mask[..., None], 8, 8, 8, 8, cv2.BORDER_CONSTANT)
        pattern = np.ascontiguousarray(detail(padded)[8:-8, 8:-8])
        target = detail(chroma)
        scores = np.nan_to_num(cv2.matchTemplate(target, pattern, cv2.TM_CCORR_NORMED), nan=0, posinf=0, neginf=0)
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        # Compression can hide much of the detail, but nothing else resembles it.
        others = scores.copy()
        others[max(0, y - h // 2):y + h // 2 + 1, max(0, x - w // 2):x + w // 2 + 1] = 0
        if score < .6 or score - float(others.max()) < .15:
            return None
        strength = float(np.sum(target[y:y + h, x:x + w] * pattern)) / max(float(np.sum(pattern ** 2)), 1e-6)
        return (1 - float(score), (x, y)) if .4 < strength < 2 else None

    def restore(self, image: np.ndarray, position: tuple[int, int]) -> tuple[np.ndarray, np.ndarray] | None:
        """Invert the compositing model where the aligned template is recoverable."""
        x, y = position
        h, w = self.mask.shape
        restored = image.copy()
        region = restored[y:y + h, x:x + w, :3]
        recoverable = self.mask & (self.transmission >= 0.08)
        if self.confidence is not None:
            recoverable &= self.confidence >= 0.5
        if image.shape[2] == 4:
            recoverable = recoverable & (image[y:y + h, x:x + w, 3] != 0)
        if not np.any(recoverable):
            return None
        values = (region[recoverable].astype(np.float32) - self.overlay[recoverable]) / self.transmission[recoverable, None]
        region[recoverable] = np.clip(np.rint(values), 0, 255).astype(np.uint8)
        mask = np.zeros(image.shape[:2], np.uint8)
        mask[y:y + h, x:x + w][recoverable] = 255
        return restored, mask


@dataclass(frozen=True)
class OpacityEstimate:
    """Opacity percentages. Without a range, ``value`` is only a lower bound."""
    value: float
    low: float | None = None
    high: float | None = None


def _template_directory(project_dir: str | None, *, create: bool = False) -> Path | None:
    if not project_dir:
        return None
    root = Path(project_dir).resolve()
    folder = root / 'assets' / 'watermark_templates'
    if not root.is_dir() or root not in folder.resolve().parents:
        return None
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder if folder.is_dir() else None


def collect_watermark_sample(project_dir: str | None, image: np.ndarray, background: np.ndarray | None, mask: np.ndarray) -> bool:
    """Preserve an immutable sample, reporting whether it was newly added."""
    return store_watermark_sample(project_dir, image, background, mask) is not None


def prepare_watermark_sample(image: np.ndarray, background: np.ndarray | None,
                             mask: np.ndarray, *, grayscale: bool = False,
                             opaque_outline: bool = False) -> WatermarkSample | None:
    """Validate and crop a watermark from actual page pixels.

    Grayscale marks look like ordinary text, so callers must request them
    explicitly, and only a flat background separates them from artwork.

    >>> prepare_watermark_sample(np.zeros((4, 4, 3), np.uint8), None, np.zeros((4, 4), np.uint8)) is None
    True
    """
    # Chroma is independent of the underlying grayscale background. It also
    # distinguishes a colored stamp from the ordinary black text being erased.
    if (background is not None and np.ptp(background) > 8) or not mask.any():
        return None
    colored = (np.ptp(image[..., :3], axis=2) > 4) & (mask > 0)
    if background is None if grayscale else np.count_nonzero(colored) < 8:
        return None
    x, y, w, h = cv2.boundingRect((mask > 0).astype(np.uint8))
    if min(w, h) < 3 or max(w, h) > MAX_TEMPLATE_SIDE:
        return None
    crop = image[y:y + h, x:x + w]
    if crop.shape[2] == 4 and np.any(crop[..., 3] != 255):
        return None
    rgb = np.ascontiguousarray(crop[..., :3])
    selected = np.ascontiguousarray(mask[y:y + h, x:x + w] > 0)
    bg = np.asarray(background if background is not None else [], dtype=np.uint8)
    if grayscale:
        rgb = np.repeat(np.rint(rgb.astype(np.float32) @ LUMA).astype(np.uint8)[..., None], 3, axis=2)
        bg = np.full(3, np.rint(bg.astype(np.float32) @ LUMA), np.uint8)
    key = sha256(np.array(rgb.shape, dtype=np.int32).tobytes() + rgb.tobytes() + bg.tobytes() + selected.tobytes()).hexdigest()
    if opaque_outline:
        key = sha256((key + ':opaque-outline').encode('ascii')).hexdigest()
    return WatermarkSample(key, rgb, bg if bg.size else None, selected, opaque_outline)


def store_watermark_sample(project_dir: str | None, image: np.ndarray, background: np.ndarray | None,
                           mask: np.ndarray) -> WatermarkSample | None:
    sample = prepare_watermark_sample(image, background, mask)
    return sample if sample is not None and save_watermark_sample(project_dir, sample) else None


def save_watermark_sample(project_dir: str | None, sample: WatermarkSample) -> bool:
    """Save a prepared sample under its content-derived name."""
    if len(sample.name) != 64 or any(char not in '0123456789abcdef' for char in sample.name):
        raise ValueError('Invalid watermark sample name')
    try:
        folder = _template_directory(project_dir, create=True)
        if folder is None:
            return False
        path = folder / (sample.name + '.npz')
        if path.exists():
            return False
        # Files are immutable; only expose a complete sample to a later load.
        with tempfile.NamedTemporaryFile(dir=folder, prefix='.sample-', suffix='.npz', delete=False) as stream:
            temporary = Path(stream.name)
            try:
                np.savez_compressed(stream, image=sample.image, mask=sample.mask,
                                    background=sample.background if sample.background is not None else np.empty(0, np.uint8),
                                    opaque_outline=np.bool_(sample.opaque_outline))
            except BaseException:
                stream.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            temporary.rename(path)
        except FileExistsError:
            temporary.unlink(missing_ok=True)
            return False
        return True
    except (OSError, ValueError) as error:
        LOGGER.warning('Could not collect watermark sample: %s', error)
        return False


def _decode_sample(name: str, data: bytes) -> WatermarkSample:
    if len(data) > 4 * 1024 * 1024:
        raise ValueError('oversized sample file')
    with zipfile.ZipFile(BytesIO(data)) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 4 * 1024 * 1024:
            raise ValueError('oversized sample arrays')
    with np.load(BytesIO(data), allow_pickle=False) as payload:
        image, bg, mask = payload['image'], payload['background'], payload['mask']
        outline = payload.get('opaque_outline', np.bool_(False))
        if np.shape(outline) != () or np.asarray(outline).dtype != np.bool_:
            LOGGER.warning('Ignoring invalid watermark sample outline evidence.')
            outline = False
    if (image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3
            or min(image.shape[:2]) < 3 or max(image.shape[:2]) > MAX_TEMPLATE_SIDE
            or bg.shape not in ((3,), (0,)) or bg.dtype != np.uint8 or mask.shape != image.shape[:2]
            or mask.dtype != np.bool_ or not mask.any() or (bg.size and np.ptp(bg) > 8)):
        raise ValueError('invalid sample data')
    return WatermarkSample(name, image, bg if bg.size else None, mask, bool(outline))


def load_watermark_samples(project_dir: str | None) -> list[WatermarkSample]:
    folder = _template_directory(project_dir)
    if folder is None:
        return []
    samples = []
    for path in sorted(folder.glob('*.npz')):
        try:
            if folder.resolve() not in path.resolve().parents or path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError('oversized or outside project template directory')
            samples.append(_decode_sample(path.stem, path.read_bytes()))
        except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile) as error:
            LOGGER.warning('Ignoring invalid watermark sample %s: %s', path.name, error)
    return samples


def _normalize_group_settings(data: object) -> dict[str, dict[str, bool | int | str]]:
    """Keep the valid settings of each named group.

    >>> _normalize_group_settings({'Rabbit': {'merge': True, 'opacity': 30}})
    {'Rabbit': {'merge': True, 'opacity': 30}}
    """
    if not isinstance(data, dict):
        LOGGER.warning('Ignoring invalid watermark group settings.')
        return {}
    normalized = {}
    for group, values in data.items():
        if not isinstance(group, str) or not group.strip() or not isinstance(values, dict):
            LOGGER.warning('Ignoring invalid watermark group setting.')
            continue
        settings: dict[str, bool | int | str] = {}
        merge = values.get('merge', False)
        if type(merge) is not bool:
            LOGGER.warning('Ignoring invalid watermark group merge setting.')
        elif merge:
            settings['merge'] = True
        opacity = values.get('opacity')
        if type(opacity) is int and MIN_MANUAL_OPACITY <= opacity <= MAX_MANUAL_OPACITY:
            settings['opacity'] = opacity
        elif opacity is not None:
            LOGGER.warning('Ignoring invalid watermark group opacity.')
        removal = values.get('removal', 'auto')
        if removal not in REMOVAL_MODES:
            LOGGER.warning('Ignoring invalid watermark group removal mode.')
        elif removal != 'auto':
            settings['removal'] = removal
        if settings:
            normalized[group.strip()] = settings
    return normalized


def watermark_group_names(management: dict[str, dict[str, object]]) -> list[str]:
    return sorted({str(values['group']) for name, values in management.items()
                   if name != GROUP_SETTINGS_KEY and values.get('group')})


def merged_watermark_groups(management: dict[str, dict[str, object]]) -> set[str]:
    return {group for group, settings in management.get(GROUP_SETTINGS_KEY, {}).items() if settings.get('merge')}


def watermark_group_opacity(management: dict[str, dict[str, object]], group: str) -> int | None:
    """Return the opacity percentage the user set for a named group, if any."""
    return management.get(GROUP_SETTINGS_KEY, {}).get(group, {}).get('opacity')


def watermark_group_removal(management: dict[str, dict[str, object]], group: str) -> str:
    return management.get(GROUP_SETTINGS_KEY, {}).get(group, {}).get('removal', 'auto')


def set_watermark_group_removal(management: dict[str, dict[str, object]], group: str, mode: str) -> None:
    """Stage a removal policy, omitting the default from saved group settings.

    >>> management = {}
    >>> set_watermark_group_removal(management, 'Mark', 'inpaint')
    >>> watermark_group_removal(management, 'Mark')
    'inpaint'
    """
    if mode not in REMOVAL_MODES:
        raise ValueError('Invalid watermark removal mode')
    _set_group_setting(management, group, 'removal', None if mode == 'auto' else mode)


def _set_group_setting(management: dict[str, dict[str, object]], group: str, key: str, value: bool | int | str | None) -> None:
    groups = management.setdefault(GROUP_SETTINGS_KEY, {})
    settings = groups.setdefault(group, {})
    if value is None:
        settings.pop(key, None)
    else:
        settings[key] = value
    if not settings:
        groups.pop(group)
    if not groups:
        management.pop(GROUP_SETTINGS_KEY)


def set_watermark_group_merged(management: dict[str, dict[str, object]], group: str, merged: bool) -> None:
    """Stage whether a named group fits all its variants as one template.

    >>> management = {}
    >>> set_watermark_group_merged(management, 'Rabbit', True)
    >>> merged_watermark_groups(management)
    {'Rabbit'}
    """
    _set_group_setting(management, group, 'merge', True if merged else None)


def set_watermark_group_opacity(management: dict[str, dict[str, object]], group: str, opacity: int | None) -> None:
    """Stage a manual opacity percentage, or ``None`` to fit it from the samples.

    >>> management = {}
    >>> set_watermark_group_opacity(management, 'Rabbit', 30)
    >>> watermark_group_opacity(management, 'Rabbit')
    30
    >>> set_watermark_group_opacity(management, 'Rabbit', None)
    >>> management
    {}
    """
    _set_group_setting(management, group, 'opacity', opacity)


def move_watermark_samples(management: dict[str, dict[str, object]], names: set[str], group: str) -> None:
    """Assign samples to ``group``, carrying over the settings of a group this empties into it."""
    previous = {str(management.get(name, {}).get('group', '')) for name in names} - {'', group}
    for name in names:
        management.setdefault(name, {'group': '', 'enabled': True})['group'] = group
    groups = management.get(GROUP_SETTINGS_KEY, {})
    emptied = previous - set(watermark_group_names(management))
    if group and group not in groups and len(emptied) == 1 and (settings := groups.get(next(iter(emptied)))):
        groups[group] = dict(settings)
    drop_empty_watermark_groups(management)


def drop_empty_watermark_groups(management: dict[str, dict[str, object]]) -> None:
    """Forget the settings of groups whose samples were all moved or deleted."""
    groups = management.get(GROUP_SETTINGS_KEY, {})
    for group in set(groups) - set(watermark_group_names(management)):
        groups.pop(group)
    if not groups:
        management.pop(GROUP_SETTINGS_KEY, None)


def _normalize_management(data: object) -> dict[str, dict[str, object]]:
    normalized = {}
    if not isinstance(data, dict):
        LOGGER.warning('Ignoring invalid watermark template management data.')
        return normalized
    for name, values in data.items():
        if name == GROUP_SETTINGS_KEY:
            if groups := _normalize_group_settings(values):
                normalized[name] = groups
            continue
        if not isinstance(name, str) or not isinstance(values, dict):
            LOGGER.warning('Ignoring invalid watermark sample management entry.')
            continue
        group = values.get('group', '')
        enabled = values.get('enabled', True)
        if not isinstance(group, str) or type(enabled) is not bool:
            LOGGER.warning('Ignoring invalid watermark management entry for %s.', name)
            continue
        if group.strip() or not enabled:
            normalized[name] = {'group': group.strip(), 'enabled': enabled}
    return normalized


def load_watermark_management(project_dir: str | None) -> dict[str, dict[str, object]]:
    folder = _template_directory(project_dir)
    if folder is None:
        return {}
    path = folder / 'management.json'
    if not path.is_file():
        return {}
    try:
        if folder.resolve() not in path.resolve().parents:
            raise ValueError('management file outside project')
        return _normalize_management(json.loads(path.read_text(encoding='utf-8')))
    except (OSError, ValueError) as error:
        LOGGER.warning('Could not load watermark management: %s', error)
        return {}


def save_watermark_management(project_dir: str | None, data: dict[str, dict[str, object]]) -> None:
    folder = _template_directory(project_dir, create=True)
    if folder is None:
        raise ValueError('No open project folder')
    destination = folder / 'management.json'
    if folder.resolve() not in destination.resolve().parents:
        raise ValueError('management file outside project')
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, prefix='.management-', suffix='.json', delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(_normalize_management(data), stream, ensure_ascii=False, indent=2)
    try:
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def delete_watermark_samples(project_dir: str | None, names: set[str]) -> None:
    """Remove only the validated immutable sample files selected by the user."""
    if not names:
        return
    folder = _template_directory(project_dir)
    if folder is None:
        raise ValueError('No project template folder')
    root = folder.resolve()
    paths = []
    for name in sorted(names):
        if Path(name).name != name or not name or name in ('.', '..'):
            raise ValueError('Invalid watermark sample name')
        path = folder / (name + '.npz')
        if path.resolve().parent != root or path.is_symlink() or not path.is_file():
            raise ValueError('Missing or invalid watermark sample: ' + name)
        paths.append(path)
    for path in paths:
        path.unlink()


def export_watermark_samples(project_dir: str | None, archive_path: str) -> int:
    """Export validated project-owned samples in a portable archive."""
    samples = load_watermark_samples(project_dir)
    if not samples:
        return 0
    destination = Path(archive_path)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.templates-', suffix='.zip', delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_STORED) as archive:
            management = load_watermark_management(project_dir)
            names = {sample.name for sample in samples}
            archive.writestr('management.json', json.dumps({name: value for name, value in management.items()
                                                            if name in names or name == GROUP_SETTINGS_KEY}, ensure_ascii=False))
            for sample in samples:
                buffer = BytesIO()
                np.savez_compressed(buffer, image=sample.image,
                                    background=sample.background if sample.background is not None else np.empty(0, np.uint8),
                                    mask=sample.mask, opaque_outline=np.bool_(sample.opaque_outline))
                archive.writestr(sample.name + '.npz', buffer.getvalue())
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return len(samples)


def import_watermark_samples(project_dir: str | None, archive_path: str) -> int:
    """Validate every archive member and store it under its content-derived name."""
    imported = 0
    imported_management = {}
    archive_names = set()
    with zipfile.ZipFile(archive_path) as archive:
        members = archive.infolist()
        if len(members) > 1000 or sum(entry.file_size for entry in members) > 256 * 1024 * 1024:
            raise ValueError('watermark archive exceeds size limits')
        for entry in members:
            try:
                if entry.filename == 'management.json':
                    if entry.file_size > 1024 * 1024:
                        raise ValueError('oversized management data')
                    imported_management = _normalize_management(json.loads(archive.read(entry)))
                    continue
                if entry.is_dir() or not entry.filename.endswith('.npz') or entry.file_size > 4 * 1024 * 1024:
                    raise ValueError('unexpected archive entry')
                sample = _decode_sample(Path(entry.filename).stem, archive.read(entry))
                prepared = prepare_watermark_sample(sample.image, sample.background, sample.mask,
                                                     grayscale=not sample.colored, opaque_outline=sample.opaque_outline)
                if prepared is not None:
                    imported += int(save_watermark_sample(project_dir, prepared))
                    archive_names.add(prepared.name)
            except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile) as error:
                LOGGER.warning('Ignoring invalid imported watermark sample %s: %s', entry.filename, error)
    if imported_management:
        management = load_watermark_management(project_dir)
        present = {sample.name for sample in load_watermark_samples(project_dir)}
        original = deepcopy(management)
        for name in archive_names & present:
            if name in imported_management and name not in management:
                management[name] = imported_management[name]
        # Import explicit policies without replacing settings already chosen here.
        for group in merged_watermark_groups(imported_management) - merged_watermark_groups(management):
            set_watermark_group_merged(management, group, True)
        for group in watermark_group_names(imported_management):
            mode = watermark_group_removal(imported_management, group)
            if mode != 'auto' and watermark_group_removal(management, group) == 'auto':
                set_watermark_group_removal(management, group, mode)
        if management != original:
            save_watermark_management(project_dir, management)
    return imported


def _align(first: WatermarkSample, second: WatermarkSample, maximum_score: float) -> tuple[float, np.ndarray, np.ndarray] | None:
    a, b = first.image, second.image
    h, w = a.shape[:2]
    bh, bw = b.shape[:2]
    # Boundary pixels can differ between two selections of the same mark, more
    # so on a large mark whose faint outline ends in artwork.
    limit = max(4, min(max(h, bh), max(w, bw)) // 10)
    if abs(h - bh) > limit or abs(w - bw) > limit:
        return None
    pad = limit + 2
    padded = np.empty((bh + 2 * pad, bw + 2 * pad, 3), np.uint8)
    padded[:] = second.background if second.background is not None else 0
    padded[pad:pad + bh, pad:pad + bw] = b
    if first.colored != second.colored:
        return None
    if first.colored:
        scores = cv2.matchTemplate(_chroma(padded), _chroma(a), cv2.TM_SQDIFF_NORMED)
    else:
        # Compare how far each pixel departs from its background. Scaling both
        # to unit energy lets a gray mark match across backgrounds.
        patterns = [np.abs(pixels[..., 0].astype(np.float32) - float(sample.background[0]))
                    for pixels, sample in ((padded, second), (a, first))]
        target, pattern = (values / max(float(np.linalg.norm(values)), 1e-6) for values in patterns)
        scores = cv2.matchTemplate(target, pattern, cv2.TM_SQDIFF_NORMED)
    score, _, (x, y), _ = cv2.minMaxLoc(scores)
    if not np.isfinite(score) or score > maximum_score:
        return None
    aligned = padded[y:y + h, x:x + w].astype(np.float32)
    aligned_mask = np.zeros(padded.shape[:2], bool)
    aligned_mask[pad:pad + bh, pad:pad + bw] = second.mask
    return float(score), aligned, aligned_mask[y:y + h, x:x + w]


def _small_cleanup_details(mask: np.ndarray, transmission: np.ndarray) -> np.ndarray | None:
    """Keep small strokes supported by the contrasting backgrounds outside the fitted mask.

    >>> mask = np.zeros((16, 16), bool)
    >>> mask[5:11, 3:7] = True
    >>> transmission = np.ones(mask.shape, np.float32)
    >>> transmission[7:9, 10] = .8
    >>> int(_small_cleanup_details(mask, transmission).sum())
    2
    """
    distance = cv2.distanceTransform((~mask).astype(np.uint8), cv2.DIST_C, 3)
    plausible = ~mask & (transmission <= .90)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(plausible.astype(np.uint8), connectivity=8)
    sizes = stats[:, cv2.CC_STAT_AREA]
    detail = plausible & (distance <= 4) & (sizes[labels] >= 2) & (sizes[labels] <= 12)
    return detail if detail.any() else None


def _fit_samples(reference: WatermarkSample, aligned: list[tuple[WatermarkSample, np.ndarray, np.ndarray]], name: str, label: str = '') -> WatermarkTemplate | None:
    backgrounds = np.asarray([sample.background for sample, _, _ in aligned], dtype=np.float32)
    if np.ptp(backgrounds.mean(axis=1)) < MIN_BACKGROUND_CONTRAST:
        return None
    centered = backgrounds - backgrounds.mean(axis=0)
    denominator = float(np.sum(centered ** 2))
    if denominator <= 0:
        return None
    # Fit I = T * background + overlay to all aligned observations. The
    # covariance sums are sufficient and avoid stacking every sample image.
    summed = np.zeros(reference.image.shape, np.float32)
    covariance = np.zeros(reference.mask.shape, np.float32)
    mask = np.zeros(reference.mask.shape, bool)
    for (_, pixels, sample_mask), delta in zip(aligned, centered):
        summed += pixels
        covariance += np.sum(pixels * delta, axis=2)
        mask |= sample_mask
    transmission = np.clip(covariance / denominator, 0, 1)
    overlay = summed / len(aligned) - transmission[..., None] * backgrounds.mean(axis=0)
    mask &= transmission < 0.97
    if not mask.any():
        return None
    return WatermarkTemplate(name, _chroma(reference.image), transmission, overlay, mask, label,
                             sources=tuple(sample.name for sample, _, _ in aligned),
                             cleanup_detail=_small_cleanup_details(mask, transmission))


def _deviating_samples(aligned: list[tuple[WatermarkSample, np.ndarray, np.ndarray]]) -> set[str]:
    """Name samples that the fit of all the other samples contradicts.

    Artwork under a mark lies between the flat backgrounds, so it pulls a dark
    sample brighter and a white one darker. Only deviation in that direction
    counts, which keeps a clean sample from being blamed for a contaminated
    one with the same background. A sample without another of comparable
    contrast cannot be checked.
    """
    count = len(aligned)
    if count < 3:
        return set()
    backgrounds = np.asarray([sample.background for sample, _, _ in aligned], dtype=np.float32)
    total_b = backgrounds.sum(axis=0)
    total_bb = float(np.sum(backgrounds ** 2))
    summed = np.zeros(aligned[0][1].shape, np.float32)
    cross = np.zeros(summed.shape[:2], np.float32)
    mask = np.zeros(summed.shape[:2], bool)
    for (_, pixels, sample_mask), background in zip(aligned, backgrounds):
        summed += pixels
        cross += np.sum(pixels * background, axis=2)
        mask |= sample_mask
    brightness = backgrounds.mean(axis=1)
    deviating = set()
    for index, ((sample, pixels, sample_mask), background) in enumerate(zip(aligned, backgrounds)):
        rest_brightness = np.delete(brightness, index)
        if np.ptp(rest_brightness) < MIN_BACKGROUND_CONTRAST:
            continue
        # Leave-one-out fit from the running sums, without refitting.
        rest_b = total_b - background
        rest_sum = summed - pixels
        denominator = total_bb - float(np.sum(background ** 2)) - float(np.sum(rest_b ** 2)) / (count - 1)
        covariance = (cross - np.sum(pixels * background, axis=2)
                      - np.sum(rest_sum * rest_b, axis=2) / (count - 1))
        transmission = np.clip(covariance / denominator, 0, 1)
        overlay = (rest_sum - transmission[..., None] * rest_b) / (count - 1)
        visible = mask & sample_mask & (transmission < 0.97)
        predicted = transmission[..., None] * background + overlay
        toward = np.sign(rest_brightness.mean() - brightness[index])
        pulled = np.clip((pixels - predicted).mean(axis=2) * toward, 0, None)[visible]
        if pulled.size and np.percentile(pulled, 95) > DEVIATION_LEVEL:
            deviating.add(sample.name)
    return deviating


def _variant_deviating(entries: list[WatermarkSample], members: list[WatermarkSample]) -> tuple[str, ...]:
    """Check a variant's flat-background samples against every sample of its mark.

    A variant often has one dark sample, which nothing inside it can
    contradict, so the check aligns the whole mark onto one of its samples.
    """
    reference = next((sample for sample in entries if sample.background is not None), None)
    if reference is None:
        return ()
    aligned = [(reference, reference.image.astype(np.float32), reference.mask)]
    for sample in members:
        if sample is not reference and sample.background is not None:
            result = _align(reference, sample, BORROW_SCORE)
            if result is not None:
                aligned.append((sample, result[1], result[2]))
    deviating = _deviating_samples(aligned)
    return tuple(sample.name for sample in entries if sample.name in deviating)


@dataclass(frozen=True)
class WatermarkVariant:
    """Enabled samples of one mark that align exactly, and their fitted template.

    ``group`` is the user's group name, or empty for a mark detected
    automatically. ``kind`` identifies the mark in either case.
    """
    group: str
    kind: str
    samples: tuple[WatermarkSample, ...]
    template: WatermarkTemplate | None
    # Flat-background samples that the mark's other samples contradict,
    # typically artwork recorded as a flat color. Reported, still fitted.
    deviating: tuple[str, ...] = ()


def _alignment_scores(samples: list[WatermarkSample]) -> dict[tuple[int, int], float]:
    scores = {}
    for i, first in enumerate(samples):
        for j in range(i + 1, len(samples)):
            result = _align(first, samples[j], KIND_SCORE)
            if result is not None:
                scores[i, j] = result[0]
    return scores


def _clusters(count: int, scores: dict[tuple[int, int], float], threshold: float) -> list[list[int]]:
    """Single-linkage clusters, so samples chained by close matches stay together.

    >>> _clusters(4, {(0, 1): .05, (1, 2): .08, (2, 3): .5}, .12)
    [[0, 1, 2], [3]]
    """
    parent = list(range(count))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for (first, second), score in scores.items():
        if score <= threshold:
            parent[max(root(first), root(second))] = min(root(first), root(second))
    clusters: dict[int, list[int]] = {}
    for index in range(count):
        clusters.setdefault(root(index), []).append(index)
    return list(clusters.values())


def suggest_watermark_group(sample: WatermarkSample, samples: list[WatermarkSample],
                            management: dict[str, dict[str, object]]) -> str:
    """Find a uniquely matching named group for a newly collected sample."""
    matches: dict[str, float] = {}
    for other in samples:
        settings = management.get(other.name, {})
        group = settings.get('group')
        if not group or not settings.get('enabled', True) or sample.name == other.name:
            continue
        alignment = _align(other, sample, KIND_SCORE)
        if alignment is not None:
            group = str(group)
            matches[group] = min(matches.get(group, 1.0), alignment[0])
    ordered = sorted(matches, key=matches.get)
    if ordered and (len(ordered) == 1 or matches[ordered[1]] - matches[ordered[0]] > 0.03):
        return ordered[0]
    return ''


def supersede_watermark_samples(management: dict[str, dict[str, object]], samples: list[WatermarkSample],
                                measured: tuple[WatermarkSample, ...], group: str) -> tuple[str, set[str]]:
    """Stage ``measured`` samples in place of the other samples of the same mark.

    The others are excluded, not deleted. Without a ``group``, the samples join
    the one those belong to. A manual opacity would override what was measured,
    so the group loses it. Returns the group and the excluded names.
    """
    names = {sample.name for sample in measured}
    replaced = {sample.name for sample in samples
                if sample.name not in names and management.get(sample.name, {}).get('enabled', True)
                and any(_align(entry, sample, KIND_SCORE) is not None for entry in measured)}
    if not group:
        groups = [str(management.get(name, {}).get('group', '')) for name in sorted(replaced)]
        group = max(sorted(set(groups) - {''}), key=groups.count, default='')
    for name in replaced:
        management.setdefault(name, {'group': '', 'enabled': True})['enabled'] = False
    for name in names:
        management[name] = {'group': group, 'enabled': True}
    if group:
        set_watermark_group_opacity(management, group, None)
    return group, replaced


def _fit_unknown_background(reference: WatermarkSample,
                            aligned: list[tuple[WatermarkSample, np.ndarray, np.ndarray]],
                            name: str, label: str) -> WatermarkTemplate | None:
    """Estimate transmission from repeated dark observations under a white reference."""
    used = [sample.name for sample, _, _ in aligned
            if sample.background is None or np.min(sample.background) >= 252]
    white = [pixels for sample, pixels, _ in aligned
             if sample.background is not None and np.min(sample.background) >= 252]
    unknown = [(pixels, mask) for sample, pixels, mask in aligned if sample.background is None]
    if not white or len(unknown) < 2:
        return None
    white_image = np.median(white, axis=0).astype(np.float32)
    # A near-white reference differs by at most three levels from pure white.
    dark = np.zeros(reference.mask.shape, np.float32)
    second = np.zeros_like(dark)
    light = np.ones_like(dark)
    count = np.zeros(reference.mask.shape, np.int32)
    upper = np.clip(white_image.min(axis=2) / 255, 0, 1)
    for pixels, valid in unknown:
        difference = white_image - pixels
        mean = difference.mean(axis=2)
        valid = valid & (np.ptp(difference, axis=2) <= 12) & (mean >= -8) & (mean <= upper * 255 + 8)
        observed = np.where(valid, np.clip(mean / 255, 0, upper), 0)
        second = np.maximum(second, np.minimum(dark, observed))
        dark = np.maximum(dark, observed)
        light = np.minimum(light, np.where(valid, observed, 1))
        count += valid
    transmission = np.minimum(dark, upper)
    overlay = white_image - transmission[..., None] * 255
    spread = upper - transmission
    bounded_confidence = np.clip(1 - spread / 0.25, 0, 1)
    # Broad variation and repeated dark observations are evidence of black
    # background even when the overlay itself has no near-zero RGB channel.
    statistical_confidence = np.clip((dark - light - .2) / .35, 0, 1) * np.clip((count - 2) / 4, 0, 1)
    repeated = (dark - second <= 0.08) & (count >= 2)
    confidence = np.where(repeated, np.maximum(bounded_confidence, statistical_confidence), 0).astype(np.float32)
    mask = reference.mask & (transmission < 0.97) & (transmission >= 0.08)
    if not np.any(mask & (confidence >= 0.5)):
        return None
    return WatermarkTemplate(name, _chroma(white_image), transmission, overlay, mask, label, confidence, tuple(used))


def _flat_reference(aligned: list[tuple[WatermarkSample, np.ndarray, np.ndarray]]
                    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[str, ...]] | None:
    """Combine the samples on the brightest flat background: pixels, background, mask, names."""
    known = [entry for entry in aligned if entry[0].background is not None]
    if not known:
        return None
    background = max((sample.background for sample, _, _ in known), key=lambda color: float(color.mean())).astype(np.float32)
    used = [entry for entry in known if np.max(np.abs(entry[0].background - background)) <= 3]
    pixels = np.median([entry[1] for entry in used], axis=0).astype(np.float32)
    mask = np.logical_or.reduce([entry[2] for entry in used])
    return pixels, background, mask, tuple(entry[0].name for entry in used)


def _unknown_background_opacity(aligned: list[tuple[WatermarkSample, np.ndarray, np.ndarray]]) -> OpacityEstimate | None:
    """Estimate one opacity from a white sample and marks over unknown artwork.

    No artwork is darker than black, so the darkest observations approach the
    ink's own share. They only tell the opacity if many pixels agree on it.
    """
    white = [entry for entry in aligned if entry[0].background is not None and np.min(entry[0].background) >= 252]
    unknown = [(pixels, valid) for sample, pixels, valid in aligned if sample.background is None]
    if not white or len(unknown) < 6:
        return None
    pixels = np.median([entry[1] for entry in white], axis=0)
    mask = np.logical_or.reduce([entry[2] for entry in white])
    contrast = 255 - pixels.min(axis=2)
    inked = mask & (contrast > 24)
    if np.count_nonzero(inked) < 32:
        return None
    # The border fades out. Only fully covered pixels show the mark's opacity.
    solid = inked & (contrast >= np.percentile(contrast[inked], 60))
    brightness = np.stack([np.where(valid[solid], image[solid].mean(axis=1), 255) for image, valid in unknown])
    # Skip the very darkest values: one misaligned sample, or among many
    # samples the noise that reaches below the ink's own share.
    rank = max(1, round(len(unknown) * .04))
    transmission = (pixels.mean(axis=2)[solid] - np.partition(brightness, rank, axis=0)[rank]) / 255
    middle, value, high = np.percentile(transmission, (65, 85, 95))
    if high - middle > .08 or not MIN_MANUAL_OPACITY <= 100 * (1 - value) <= MAX_MANUAL_OPACITY:
        return None
    return OpacityEstimate(*(float(100 * (1 - level)) for level in (value, high, middle)))


def _see_through(aligned: list[tuple[WatermarkSample, np.ndarray, np.ndarray]], contrast: np.ndarray,
                 mask: np.ndarray, background: np.ndarray, opacity: float) -> np.ndarray:
    """Return the masked areas that show no ink on the flat ``background``.

    The inside of an outlined letter looks like the background because nothing
    covers it. Ink of the background's own color looks the same there, so an
    area counts as ink only if it also stays bright on other backgrounds.
    """
    count, labels = cv2.connectedComponents((mask & (contrast < 6)).astype(np.uint8), connectivity=4)
    clear = np.zeros(mask.shape, dtype=bool)
    level = float(background.mean())
    others = []
    for sample, pixels, valid in aligned:
        if sample.background is None or level - float(sample.background.mean()) >= MIN_BACKGROUND_CONTRAST:
            others.append((None if sample.background is None else float(sample.background.mean()), pixels.mean(axis=2), valid))
    for index in range(1, count):
        area = labels == index
        known, unknown = [], []
        for flat, brightness, valid in others:
            if np.any(area & valid):
                value = float(np.median(brightness[area & valid]))
                if flat is not None:
                    known.append(value - flat > opacity * (level - flat) / 2)
                else:
                    unknown.append(value)
        if known:
            ink = np.mean(known) > .5
        else:
            # Ink never gets darker than its own share of the brightness.
            ink = len(unknown) >= 4 and min(unknown) >= opacity * level - 12 and min(unknown) < level - 32
        if not ink:
            clear |= area
    return clear


def _fit_manual_opacity(aligned: list[tuple[WatermarkSample, np.ndarray, np.ndarray]], opacity: float,
                        name: str, label: str) -> WatermarkTemplate | None:
    """Derive the overlay from one flat background and a known, uniform opacity."""
    reference = _flat_reference(aligned)
    if reference is None:
        return None
    pixels, background, mask, used = reference
    mask = mask & ~_see_through(aligned, np.abs(pixels - background).max(axis=2), mask, background, opacity / 100)
    # Resampled marks fade over about two border pixels. Scale the opacity
    # there by how much weaker the mark shows than right beside it, so the
    # border does not leave an outline on gray artwork.
    contrast = np.where(mask, np.abs(pixels - background).max(axis=2), 0).astype(np.float32)
    nearby = cv2.dilate(contrast, np.ones((7, 7), np.uint8))
    distance = cv2.distanceTransform(np.pad(mask, 1).astype(np.uint8), cv2.DIST_L2, 5)[1:-1, 1:-1]
    coverage = np.where(distance < 2.2, contrast / np.maximum(nearby, 1), 1)
    transmission = 1 - opacity / 100 * coverage
    # The ink itself must stay within 0-255. Skip a limit whose background is
    # so close to it that sample noise would dominate the quotient.
    for limit, room in ((pixels, background), (255 - pixels, 255 - background)):
        if room.min() >= MIN_BACKGROUND_CONTRAST:
            transmission = np.minimum(transmission, (limit / room).min(axis=2))
    transmission = np.clip(transmission, 0, 1).astype(np.float32)
    mask = mask & (transmission < 0.97)
    if not mask.any():
        return None
    overlay = pixels - transmission[..., None] * background
    return WatermarkTemplate(name, _chroma(pixels), transmission, overlay, mask, label, sources=used)


def _fit_group(name: str, label: str, samples: list[WatermarkSample],
               references: list[WatermarkSample], opacity: int | None = None) -> WatermarkTemplate | None:
    """Fit a template in the pixel grid of one of ``references`` from ``samples``."""
    best = None
    for reference in sorted(references, key=lambda entry: -float(entry.background.mean()) if entry.background is not None else 1):
        aligned = [(reference, reference.image.astype(np.float32), reference.mask)]
        for sample in samples:
            if sample is reference:
                continue
            result = _align(reference, sample, BORROW_SCORE)
            if result is not None:
                _, pixels, mask = result
                aligned.append((sample, pixels, mask))
        if opacity is not None:
            template = _fit_manual_opacity(aligned, opacity, name, label)
        else:
            known = [entry for entry in aligned if entry[0].background is not None]
            template = _fit_samples(reference, known, name, label) if len(known) >= 2 else None
            if template is None:
                estimate = _unknown_background_opacity(aligned)
                template = (_fit_manual_opacity(aligned, estimate.value, name, label) if estimate is not None
                            else _fit_unknown_background(reference, aligned, name, label))
        if template is not None:
            quality = (template.confidence is None, len(aligned), int(np.count_nonzero(template.mask)))
            if best is None or quality > best[0]:
                best = quality, template
            if len(aligned) == len(samples) and (template.confidence is None or reference.background is not None):
                break
    return best[1] if best is not None else None


def _fit_entries(name: str, label: str, entries: list[WatermarkSample], members: list[WatermarkSample],
                 opacity: int | None) -> WatermarkTemplate | None:
    """Fit one variant, borrowing from ``members`` only when its own samples are not enough."""
    template = _fit_group(name, label, entries, entries, opacity)
    if template is None and len(entries) < len(members):
        template = _fit_group(name, label, members, entries, opacity)
    return template


def refit_watermark_opacity(variants: list[WatermarkVariant], group: str, opacity: int, removal: str = 'auto') -> list[WatermarkVariant]:
    """Refit only a named group's templates for a new manual opacity.

    Opacity does not affect how samples are split, so this skips the pairwise
    alignment of a full analysis and can follow a slider.
    """
    members = [sample for variant in variants if variant.group == group for sample in variant.samples]
    return [replace(variant, template=_removal_template(_fit_entries(variant.kind, group, list(variant.samples), members, opacity), members, removal))
            if variant.group == group else variant for variant in variants]


def estimate_watermark_opacity(variants: list[WatermarkVariant]) -> OpacityEstimate | None:
    """Estimate one mark's opacity from its samples, ignoring any manual opacity.

    Contrasting backgrounds determine the opacity, and so do enough marks over
    unknown artwork beside a white sample. Otherwise a single flat background
    only bounds it from below: the bound is exact where the ink is zero in some
    channel, such as black ink on white.
    """
    members = [sample for variant in variants for sample in variant.samples]
    deviating = {name for variant in variants for name in variant.deviating}
    clean = [sample for sample in members if sample.name not in deviating]
    inside = []
    levels = [float(sample.background.mean()) for sample in clean if sample.background is not None]
    contrasting = bool(levels) and max(levels) - min(levels) >= MIN_BACKGROUND_CONTRAST
    for variant in variants if contrasting else ():
        entries = [sample for sample in variant.samples if sample.name not in deviating]
        template = _fit_entries(variant.kind, '', entries, clean if variant.group else entries, None) if entries else None
        if template is None or template.confidence is not None:
            continue
        # The border fades out, so only the interior shows the mark's opacity.
        interior = cv2.erode(np.pad(template.mask, 1).astype(np.uint8), np.ones((5, 5), np.uint8))[1:-1, 1:-1] > 0
        if interior.any():
            inside.append(100 * (1 - template.transmission[interior]))
    if inside:
        low, middle, high = np.percentile(np.concatenate(inside), (10, 50, 90))
        return OpacityEstimate(float(middle), float(low), float(high))
    flat = [sample for sample in clean if sample.background is not None and sample.background.min() >= MIN_BACKGROUND_CONTRAST]
    if not flat:
        return None
    reference = max(flat, key=lambda sample: float(sample.background.mean()))
    aligned = [(reference, reference.image.astype(np.float32), reference.mask)]
    for sample in clean:
        if sample is not reference and (result := _align(reference, sample, BORROW_SCORE)) is not None:
            aligned.append((sample, result[1], result[2]))
    if (estimate := _unknown_background_opacity(aligned)) is not None:
        return estimate
    brightest = max(float(sample.background.mean()) for sample in flat)
    bounds = [100 * float(np.percentile(1 - (sample.image / sample.background.astype(np.float32)).min(axis=2)[sample.mask], 98))
              for sample in flat if sample.background.mean() >= brightest - 3]
    return OpacityEstimate(float(np.median(bounds)))


def _removal_template(template: WatermarkTemplate | None, members: list[WatermarkSample],
                      removal: str) -> WatermarkTemplate | None:
    if template is None:
        return None
    return replace(template, removal=removal, opaque_outline=any(sample.opaque_outline for sample in members))


def analyze_watermark_samples(samples: list[WatermarkSample],
                              management: dict[str, dict[str, object]]) -> list[WatermarkVariant]:
    """Split enabled samples into marks and exactly aligned variants, fitting each variant.

    Named groups come first in name order, then detected marks by sample count.
    """
    named: dict[str, list[WatermarkSample]] = {}
    ungrouped = []
    for sample in samples:
        settings = management.get(sample.name, {})
        if not settings.get('enabled', True):
            continue
        group = str(settings.get('group', '') or '')
        (named.setdefault(group, []) if group else ungrouped).append(sample)
    kinds = [(group, group, members) for group, members in sorted(named.items())]
    detected = []
    for cluster in _clusters(len(ungrouped), _alignment_scores(ungrouped), KIND_SCORE):
        members = [ungrouped[index] for index in cluster]
        detected.append(('', 'auto-' + min(sample.name for sample in members)[:8], members))
    kinds += sorted(detected, key=lambda entry: (-len(entry[2]), entry[1]))
    merged = merged_watermark_groups(management)
    variants = []
    for group, kind, members in kinds:
        opacity = watermark_group_opacity(management, group) if group else None
        removal = watermark_group_removal(management, group)
        if group in merged:
            # One template per mark. Restoration is slightly less exact for a
            # variant that had a template of its own, but covers every variant.
            template = _fit_group('group-' + sha256(group.encode('utf-8')).hexdigest()[:16], group, members, members, opacity)
            variants.append(WatermarkVariant(group, kind, tuple(members), _removal_template(template, members, removal),
                                             _variant_deviating(members, members)))
            continue
        clusters = [[members[index] for index in cluster]
                    for cluster in _clusters(len(members), _alignment_scores(members), VARIANT_SCORE)]
        clusters.sort(key=lambda entries: (-len(entries), min(sample.name for sample in entries)))
        prefix = 'group-' + sha256(group.encode('utf-8')).hexdigest()[:16] if group else kind
        for index, entries in enumerate(clusters):
            suffix = f'-{index + 1}' if len(clusters) > 1 else ''
            label = group + (f' #{index + 1}' if suffix else '') if group else ''
            # Naming a group asserts that its variants show the same mark, so a
            # variant without enough contrast may borrow its siblings' samples.
            template = _fit_entries(prefix + suffix, label, entries, members if group else entries, opacity)
            variants.append(WatermarkVariant(group, kind, tuple(entries), _removal_template(template, members, removal),
                                             _variant_deviating(entries, members)))
    return variants


def build_watermark_templates(samples: list[WatermarkSample], management: dict[str, dict[str, object]]) -> list[WatermarkTemplate]:
    """Fit one template for every variant that has enough contrasting samples."""
    return [variant.template for variant in analyze_watermark_samples(samples, management)
            if variant.template is not None]


def load_watermark_templates(project_dir: str | None) -> tuple[int, list[WatermarkTemplate]]:
    samples = load_watermark_samples(project_dir)
    return len(samples), build_watermark_templates(samples, load_watermark_management(project_dir))


class WatermarkLocator:
    """Locate the marks of several templates on whole pages.

    Marks tend to repeat at the same places, so places that matched before are
    tried first; only templates without a match there search the whole page.
    Threads may share a locator.
    """

    def __init__(self, templates: list[WatermarkTemplate]) -> None:
        self.templates = [template for template in templates if template.colored]
        self.places: list[tuple[int, int]] = []
        self._inked = [self._colored_pixels(_chroma(template.overlay)[template.mask]) for template in self.templates]

    @staticmethod
    def _colored_pixels(chroma: np.ndarray) -> int:
        return int(np.count_nonzero(np.abs(chroma).max(axis=-1) > 12))

    def _at_known_places(self, chroma: np.ndarray, template: WatermarkTemplate) -> tuple[float, tuple[int, int]] | None:
        h, w = template.mask.shape
        best = None
        for x, y in tuple(self.places):
            left, top = max(0, x - 8), max(0, y - 8)
            result = template.locate(chroma[top:y + h + 8, left:x + w + 8], MATCH_SCORE)
            if result is not None and (best is None or result[0] < best[0]):
                best = result[0], (left + result[1][0], top + result[1][1])
        return best

    def locate(self, image: np.ndarray) -> list[tuple[WatermarkTemplate, tuple[int, int]]]:
        chroma = _chroma(image)
        found: list[tuple[WatermarkTemplate, tuple[int, int]]] = []

        def possible_templates() -> list[WatermarkTemplate]:
            # A page with less color than half of a mark cannot contain it.
            # This skips the slow search on gray pages without further marks.
            available = self._colored_pixels(chroma)
            return [template for template, inked in zip(self.templates, self._inked) if available >= inked / 2]

        possible = possible_templates()
        if not possible:
            return []

        def vacant(template: WatermarkTemplate, result: tuple[float, tuple[int, int]] | None) -> bool:
            if result is None:
                return False
            x, y = result[1]
            h, w = template.mask.shape
            return not any(x < left + other.mask.shape[1] // 2 and left < x + w // 2
                           and y < top + other.mask.shape[0] // 2 and top < y + h // 2
                           for other, (left, top) in found)

        def take(find: Callable[[WatermarkTemplate], tuple[float, tuple[int, int]] | None]) -> None:
            def search(template: WatermarkTemplate) -> tuple[float, tuple[int, int]] | None:
                result = find(template)
                return result if vacant(template, result) else None

            candidates = {index: search(template) for index, template in enumerate(possible)}
            while any(candidates.values()):
                index = min((key for key, value in candidates.items() if value), key=lambda key: candidates[key][0])
                template, (x, y) = possible[index], candidates[index][1]
                h, w = template.mask.shape
                found.append((template, (x, y)))
                if all(abs(x - left) > 4 or abs(y - top) > 4 for left, top in self.places) and len(self.places) < 32:
                    self.places.append((x, y))
                # Hide the mark, so that others can match. On colored artwork the
                # patch may still resemble a mark, which vacant() rejects.
                around = np.concatenate([chroma[max(0, y - 3):y, x:x + w].reshape(-1, 2), chroma[y + h:y + h + 3, x:x + w].reshape(-1, 2)])
                chroma[y:y + h, x:x + w] = np.median(around, axis=0) if len(around) else 0
                candidates = {key: search(possible[key]) for key, value in candidates.items() if value}

        take(lambda template: self._at_known_places(chroma, template))
        if found:
            possible = possible_templates()  # Found marks are hidden now.
        matched = {id(template) for template, _ in found}
        take(lambda template: None if id(template) in matched else template.locate(chroma, MATCH_SCORE))
        if not found:
            take(lambda template: template.locate(chroma, MATCH_SCORE, recheck=True))
        matched = {id(template) for template, _ in found}
        take(lambda template: None if id(template) in matched else template.locate_outline(chroma))
        return found


def locate_watermark(image: np.ndarray, templates: list[WatermarkTemplate], name: str | None = None) -> tuple[WatermarkTemplate, tuple[int, int]] | None:
    if not templates:
        return None
    chroma = _chroma(image)
    best = None
    # Look closer only if nothing matched, so an ordinary match never changes.
    for attempt in ('regular', 'recheck', 'outline'):
        for template in templates:
            if name is not None and template.name != name:
                continue
            if attempt == 'outline':
                result = template.locate_outline(chroma)
            else:
                result = template.locate(chroma, maximum_score=0.35 if name is not None else MATCH_SCORE,
                                         recheck=attempt == 'recheck')
            if result is not None and (best is None or result[0] < best[0]):
                best = (*result, template)
        if best is not None:
            break
    if best is None:
        return None
    _, position, template = best
    return template, position


def restore_watermark(image: np.ndarray, templates: list[WatermarkTemplate], name: str | None = None) -> tuple[str, np.ndarray, np.ndarray] | None:
    match = locate_watermark(image, templates, name)
    if match is None:
        return None
    template, position = match
    restored = template.restore(image, position)
    if restored is None:
        return None
    return template.name, *restored


def restore_watermark_sample(template: WatermarkTemplate, sample: WatermarkSample) -> np.ndarray | None:
    """Preview a template on a collected sample, whose crop has no surroundings to match against."""
    pad = 6
    color = [int(channel) for channel in sample.background] if sample.background is not None else [0, 0, 0]
    padded = cv2.copyMakeBorder(sample.image, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=color)
    if any(size > limit for size, limit in zip(template.mask.shape, padded.shape)):
        return None
    if template.colored != sample.colored:
        return None
    if template.colored:
        target, pattern = _chroma(padded), template.chroma
    else:
        level = float(sample.background[0])
        target = np.abs(padded[..., 0].astype(np.float32) - level)
        pattern = np.where(template.mask, np.abs(template.overlay[..., 0] - level * (1 - template.transmission)), 0).astype(np.float32)
    score, _, position, _ = cv2.minMaxLoc(cv2.matchTemplate(target, pattern, cv2.TM_SQDIFF_NORMED))
    if not np.isfinite(score) or score > BORROW_SCORE:
        return None
    result = template.restore(padded, position)
    return result[0][pad:-pad, pad:-pad] if result is not None else None
