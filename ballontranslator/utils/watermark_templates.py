from __future__ import annotations

from dataclasses import dataclass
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


def _chroma(img: np.ndarray) -> np.ndarray:
    rgb = img[..., :3].astype(np.float32)
    return np.stack((rgb[..., 0] - rgb[..., 1], rgb[..., 2] - rgb[..., 1]), axis=-1)


@dataclass(frozen=True)
class WatermarkSample:
    name: str
    image: np.ndarray
    background: np.ndarray
    mask: np.ndarray


@dataclass(frozen=True)
class WatermarkTemplate:
    name: str
    chroma: np.ndarray
    transmission: np.ndarray
    overlay: np.ndarray
    mask: np.ndarray
    label: str = ''

    def locate(self, chroma: np.ndarray, maximum_score: float) -> tuple[float, tuple[int, int]] | None:
        h, w = self.mask.shape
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
        if not np.isfinite(score) or score > maximum_score:
            return None
        return float(score), position

    def restore(self, image: np.ndarray, position: tuple[int, int]) -> tuple[np.ndarray, np.ndarray] | None:
        """Invert the compositing model where the aligned template is recoverable."""
        x, y = position
        h, w = self.mask.shape
        restored = image.copy()
        region = restored[y:y + h, x:x + w, :3]
        recoverable = self.mask & (self.transmission >= 0.08)
        if image.shape[2] == 4:
            recoverable = recoverable & (image[y:y + h, x:x + w, 3] != 0)
        if not np.any(recoverable):
            return None
        values = (region[recoverable].astype(np.float32) - self.overlay[recoverable]) / self.transmission[recoverable, None]
        region[recoverable] = np.clip(np.rint(values), 0, 255).astype(np.uint8)
        mask = np.zeros(image.shape[:2], np.uint8)
        mask[y:y + h, x:x + w][recoverable] = 255
        return restored, mask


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


def collect_watermark_sample(project_dir: str | None, image: np.ndarray, background: np.ndarray, mask: np.ndarray) -> bool:
    """Preserve original composited pixels before the flat fill commits.

    >>> collect_watermark_sample(None, np.zeros((4, 4, 3), np.uint8), np.zeros(3, np.uint8), np.zeros((4, 4), np.uint8))
    False
    """
    # Chroma is independent of the underlying grayscale background. It also
    # distinguishes a colored stamp from the ordinary black text being erased.
    if np.ptp(background) > 8 or not mask.any():
        return False
    colored = (np.ptp(image[..., :3], axis=2) > 4) & (mask > 0)
    if np.count_nonzero(colored) < 8:
        return False
    x, y, w, h = cv2.boundingRect((mask > 0).astype(np.uint8))
    if min(w, h) < 3 or max(w, h) > MAX_TEMPLATE_SIDE:
        return False
    crop = image[y:y + h, x:x + w]
    if crop.shape[2] == 4 and np.any(crop[..., 3] != 255):
        return False
    rgb = np.ascontiguousarray(crop[..., :3])
    selected = np.ascontiguousarray(mask[y:y + h, x:x + w] > 0)
    bg = np.asarray(background, dtype=np.uint8)
    key = sha256(np.array(rgb.shape, dtype=np.int32).tobytes() + rgb.tobytes() + bg.tobytes() + selected.tobytes()).hexdigest()
    try:
        folder = _template_directory(project_dir, create=True)
        if folder is None:
            return False
        path = folder / (key + '.npz')
        if path.exists():
            return False
        # Files are immutable; only expose a complete sample to a later load.
        with tempfile.NamedTemporaryFile(dir=folder, prefix='.sample-', suffix='.npz', delete=False) as stream:
            temporary = Path(stream.name)
            try:
                np.savez_compressed(stream, image=rgb, background=bg, mask=selected)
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
    if (image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3
            or min(image.shape[:2]) < 3 or max(image.shape[:2]) > MAX_TEMPLATE_SIDE
            or bg.shape != (3,) or bg.dtype != np.uint8 or mask.shape != image.shape[:2]
            or mask.dtype != np.bool_ or not mask.any() or np.ptp(bg) > 8):
        raise ValueError('invalid sample data')
    return WatermarkSample(name, image, bg, mask)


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


def _normalize_management(data: object) -> dict[str, dict[str, object]]:
    normalized = {}
    if not isinstance(data, dict):
        LOGGER.warning('Ignoring invalid watermark template management data.')
        return normalized
    for name, values in data.items():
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
            archive.writestr('management.json', json.dumps({name: value for name, value in management.items() if name in names}, ensure_ascii=False))
            for sample in samples:
                buffer = BytesIO()
                np.savez_compressed(buffer, image=sample.image, background=sample.background, mask=sample.mask)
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
                imported += int(collect_watermark_sample(project_dir, sample.image, sample.background, sample.mask))
                archive_names.add(sample.name)
            except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile) as error:
                LOGGER.warning('Ignoring invalid imported watermark sample %s: %s', entry.filename, error)
    if imported_management:
        management = load_watermark_management(project_dir)
        present = {sample.name for sample in load_watermark_samples(project_dir)}
        original = management.copy()
        for name in archive_names & present:
            if name in imported_management and name not in management:
                management[name] = imported_management[name]
        if management != original:
            save_watermark_management(project_dir, management)
    return imported


def _align(first: WatermarkSample, second: WatermarkSample, maximum_score: float) -> tuple[float, np.ndarray, np.ndarray] | None:
    a, b = first.image, second.image
    h, w = a.shape[:2]
    bh, bw = b.shape[:2]
    # A few boundary pixels can differ between the two flat-background masks.
    if abs(h - bh) > 4 or abs(w - bw) > 4:
        return None
    pad = 6
    padded = np.empty((bh + 2 * pad, bw + 2 * pad, 3), np.uint8)
    padded[:] = second.background
    padded[pad:pad + bh, pad:pad + bw] = b
    ac = _chroma(a)
    scores = cv2.matchTemplate(_chroma(padded), ac, cv2.TM_SQDIFF_NORMED)
    score, _, (x, y), _ = cv2.minMaxLoc(scores)
    if not np.isfinite(score) or score > maximum_score:
        return None
    aligned = padded[y:y + h, x:x + w].astype(np.float32)
    aligned_mask = np.zeros(padded.shape[:2], bool)
    aligned_mask[pad:pad + bh, pad:pad + bw] = second.mask
    return float(score), aligned, aligned_mask[y:y + h, x:x + w]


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
    return WatermarkTemplate(name, _chroma(reference.image), transmission, overlay, mask, label)


def _combine(first: WatermarkSample, second: WatermarkSample) -> tuple[float, WatermarkTemplate] | None:
    if abs(float(first.background.mean()) - float(second.background.mean())) < MIN_BACKGROUND_CONTRAST:
        return None
    alignment = _align(first, second, 0.12)
    if alignment is None:
        return None
    score, pixels, mask = alignment
    template = _fit_samples(first, [(first, first.image.astype(np.float32), first.mask), (second, pixels, mask)], first.name[:8] + '-' + second.name[:8])
    return (score, template) if template is not None else None


def _fit_group(group: str, samples: list[WatermarkSample]) -> WatermarkTemplate | None:
    best = None
    for reference in samples:
        aligned = [(reference, reference.image.astype(np.float32), reference.mask)]
        for sample in samples:
            if sample is reference:
                continue
            result = _align(reference, sample, 0.30)
            if result is not None:
                _, pixels, mask = result
                aligned.append((sample, pixels, mask))
        template = _fit_samples(reference, aligned, 'group-' + sha256(group.encode('utf-8')).hexdigest()[:16], group)
        if template is not None and (best is None or len(aligned) > best[0]):
            best = len(aligned), template
    return best[1] if best is not None else None


def build_watermark_templates(samples: list[WatermarkSample], management: dict[str, dict[str, object]]) -> list[WatermarkTemplate]:
    """Fit explicitly grouped marks and automatically pair ungrouped samples."""
    groups: dict[str, list[WatermarkSample]] = {}
    ungrouped = []
    for sample in samples:
        settings = management.get(sample.name, {})
        if not settings.get('enabled', True):
            continue
        group = settings.get('group', '')
        if group:
            groups.setdefault(str(group), []).append(sample)
        else:
            ungrouped.append(sample)
    grouped = [template for group, entries in sorted(groups.items()) if (template := _fit_group(group, entries)) is not None]
    samples = ungrouped
    pairs: list[tuple[float, WatermarkTemplate]] = []
    for i, first in enumerate(samples):
        best = None
        for second in samples[i + 1:]:
            result = _combine(first, second)
            if result is not None and (best is None or result[0] < best[0]):
                best = result
        if best is None:
            continue
        score, template = best
        for index, (prior_score, prior) in enumerate(pairs):
            if prior.chroma.shape != template.chroma.shape:
                continue
            similarity = cv2.matchTemplate(prior.chroma, template.chroma, cv2.TM_SQDIFF_NORMED)[0, 0]
            if similarity <= 0.04:
                if score < prior_score:
                    pairs[index] = best
                break
        else:
            pairs.append(best)
    return grouped + [template for _, template in pairs]


def load_watermark_templates(project_dir: str | None) -> tuple[int, list[WatermarkTemplate]]:
    samples = load_watermark_samples(project_dir)
    return len(samples), build_watermark_templates(samples, load_watermark_management(project_dir))


def restore_watermark(image: np.ndarray, templates: list[WatermarkTemplate], name: str | None = None) -> tuple[str, np.ndarray, np.ndarray] | None:
    if not templates:
        return None
    chroma = _chroma(image)
    best = None
    for template in templates:
        if name is not None and template.name != name:
            continue
        result = template.locate(chroma, maximum_score=0.35 if name is not None else 0.20)
        if result is not None and (best is None or result[0] < best[0]):
            best = (*result, template)
    if best is None:
        return None
    _, position, template = best
    restored = template.restore(image, position)
    if restored is None:
        return None
    return template.name, *restored
