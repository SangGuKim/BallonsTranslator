from __future__ import annotations

import copy

import numpy as np
from qtpy.QtCore import QSize, Qt, QSignalBlocker, QStringListModel
from qtpy.QtGui import QIcon, QPixmap
from qtpy.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QCompleter, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListView,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QSlider, QVBoxLayout, QWidget,
)

from ballontranslator.utils.watermark_templates import (
    MAX_MANUAL_OPACITY, MIN_MANUAL_OPACITY,
    WatermarkSample, WatermarkTemplate, WatermarkVariant,
    analyze_watermark_samples, drop_empty_watermark_groups, load_watermark_management, load_watermark_samples,
    merged_watermark_groups, move_watermark_samples, refit_watermark_opacity, restore_watermark_sample,
    set_watermark_group_merged, set_watermark_group_opacity, estimate_watermark_opacity,
    watermark_group_names, watermark_group_opacity, watermark_group_removal, set_watermark_group_removal,
)
from .framelesswindow import DialogCloseButton, OutsideClickFramelessMixin
from .misc import ndarray2pixmap

# Group list rows store a variant index, this marker, or nothing for a header.
EXCLUDED_ROW = -1
EXCLUDED_KIND = '\0excluded'
PREVIEW_SIZE = 96


def background_kind(sample: WatermarkSample) -> int:
    """Classify a sample as white (0), dark (1), other flat (2) or unknown (3).

    >>> background_kind(WatermarkSample('', np.zeros((3, 3, 3), np.uint8), None, np.ones((3, 3), bool)))
    3
    """
    if sample.background is None:
        return 3
    if sample.background.min() >= 252:
        return 0
    return 1 if sample.background.mean() < 128 else 2


def _appearance(template: WatermarkTemplate) -> np.ndarray:
    """How the fitted mark looks composited over white."""
    image = np.clip(np.rint(template.overlay + template.transmission[..., None] * 255), 0, 255).astype(np.uint8)
    image[~template.mask] = 255
    return image


def _gray(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    gray = np.where(mask, np.rint(np.clip(values, 0, 1) * 255), 0).astype(np.uint8)
    return np.repeat(gray[..., None], 3, axis=2)


class WatermarkManagerDialog(OutsideClickFramelessMixin, QDialog):
    """Review samples by mark and variant, staging group/exclusion/deletion changes."""

    def __init__(self, project_dir: str, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setObjectName('WatermarkManagerDialog')
        self.setWindowTitle(self.tr('Watermark Templates'))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(820, 740)
        self.resize(980, 860)
        self.samples = load_watermark_samples(project_dir)
        self.sample_by_name = {sample.name: sample for sample in self.samples}
        self.management = copy.deepcopy(load_watermark_management(project_dir))
        self.deleted_names: set[str] = set()
        self.transfer_action = ''
        self.variants: list[WatermarkVariant] = []
        self.kind_titles: dict[str, str] = {}
        # The (kind, sample names) shown on the right, used to keep the view
        # on the same samples after changes regroup them.
        self._shown: tuple[str, frozenset[str]] = ('', frozenset())

        root = QVBoxLayout(self)
        root.setContentsMargins(5, 5, 5, 5)
        surface = QFrame(self)
        surface.setObjectName('WatermarkManagerSurface')
        root.addWidget(surface)
        layout = QVBoxLayout(surface)
        layout.setContentsMargins(22, 16, 22, 18)
        self.title_bar = QWidget(surface)
        self.title_bar.setObjectName('WatermarkManagerTitleBar')
        title_layout = QHBoxLayout(self.title_bar)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel(self.windowTitle(), self.title_bar)
        title.setObjectName('WatermarkManagerTitle')
        title_layout.addWidget(title)
        title_layout.addStretch()
        self.close_button = DialogCloseButton(self.title_bar)
        self.close_button.clicked.connect(self.reject)
        title_layout.addWidget(self.close_button)
        layout.addWidget(self.title_bar)

        explanation = QLabel(self.tr(
            'A group is one kind of watermark. Samples that overlap exactly form a variant, and each variant '
            'becomes a restoration template. Naming a group lets its variants share samples.'), surface)
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        self.summary = QLabel(surface)
        layout.addWidget(self.summary)

        columns = QHBoxLayout()
        columns.setSpacing(16)
        left = QVBoxLayout()
        left.addWidget(QLabel(self.tr('Groups and variants'), surface))
        self.group_list = QListWidget(surface)
        self.group_list.setObjectName('WatermarkGroups')
        self.group_list.setIconSize(QSize(44, 44))
        self.group_list.setWordWrap(True)
        left.addWidget(self.group_list, 1)
        columns.addLayout(left, 2)

        right = QVBoxLayout()
        self.detail_title = QLabel(surface)
        self.detail_title.setObjectName('WatermarkDetailTitle')
        right.addWidget(self.detail_title)
        self.merge_checker = QCheckBox(self.tr("Merge this group's variants into one template"), surface)
        self.merge_checker.setToolTip(self.tr(
            'Fits every sample of the group into one template. It restores every variant, '
            'slightly less exactly than a template of its own. An automatic group is given a name.'))
        self.merge_checker.toggled.connect(self._merge_toggled)
        right.addWidget(self.merge_checker)
        opacity_row = QHBoxLayout()
        self.opacity_checker = QCheckBox(self.tr('Set opacity manually'), surface)
        self.opacity_checker.setToolTip(self.tr(
            'Use when the samples are not enough to fit the opacity. One sample on a flat background, '
            'preferably white, is enough. Adjust until the restored preview leaves no trace of the mark.'))
        self.opacity_checker.toggled.connect(self._opacity_toggled)
        opacity_row.addWidget(self.opacity_checker)
        self.opacity_slider = QSlider(Qt.Orientation.Horizontal, surface)
        self.opacity_slider.setRange(MIN_MANUAL_OPACITY, MAX_MANUAL_OPACITY)
        self.opacity_slider.setPageStep(5)
        self.opacity_slider.valueChanged.connect(self._opacity_changed)
        opacity_row.addWidget(self.opacity_slider, 1)
        self.opacity_label = QLabel(surface)
        self.opacity_label.setMinimumWidth(self.opacity_label.fontMetrics().horizontalAdvance('100%'))
        opacity_row.addWidget(self.opacity_label)
        right.addLayout(opacity_row)
        self.opacity_estimate = QLabel(surface)
        right.addWidget(self.opacity_estimate)
        removal_row = QHBoxLayout()
        self.removal_label = QLabel(self.tr('Removal method'), surface)
        self.removal_selector = QComboBox(surface)
        self.removal_selector.addItem(self.tr('Automatic'), 'auto')
        self.removal_selector.addItem(self.tr('Inverse restoration'), 'restore')
        self.removal_selector.addItem(self.tr('Fill and inpaint'), 'inpaint')
        self.removal_selector.activated.connect(self._removal_changed)
        self.removal_label.setBuddy(self.removal_selector)
        removal_row.addWidget(self.removal_label)
        removal_row.addWidget(self.removal_selector, 1)
        right.addLayout(removal_row)
        previews = QHBoxLayout()
        self.previews: list[QLabel] = []
        captions = (self.tr('On white'), self.tr('Opacity'), self.tr('Confidence'), self.tr('Restored sample'))
        for caption in captions:
            column = QVBoxLayout()
            image = QLabel(surface)
            image.setObjectName('WatermarkPreview')
            image.setAlignment(Qt.AlignmentFlag.AlignCenter)
            image.setFixedSize(PREVIEW_SIZE + 8, PREVIEW_SIZE + 8)
            image.setWordWrap(True)
            column.addWidget(image, 0, Qt.AlignmentFlag.AlignHCenter)
            column.addWidget(QLabel(caption, surface), 0, Qt.AlignmentFlag.AlignHCenter)
            previews.addLayout(column)
            self.previews.append(image)
        previews.addStretch()
        right.addLayout(previews)
        self.detail_status = QLabel(surface)
        self.detail_status.setWordWrap(True)
        right.addWidget(self.detail_status)
        self.sample_title = QLabel(surface)
        right.addWidget(self.sample_title)
        self.sample_list = QListWidget(surface)
        self.sample_list.setObjectName('WatermarkSamples')
        self.sample_list.setViewMode(QListView.ViewMode.IconMode)
        self.sample_list.setMovement(QListView.Movement.Static)
        self.sample_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.sample_list.setIconSize(QSize(64, 64))
        self.sample_list.setGridSize(QSize(116, 116))
        self.sample_list.setWordWrap(True)
        self.sample_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        right.addWidget(self.sample_list, 1)
        group_row = QHBoxLayout()
        self.group_name = QLineEdit(surface)
        self.group_name.setPlaceholderText(self.tr('Group name'))
        self.group_names = QStringListModel(self)
        self.group_name.setCompleter(QCompleter(self.group_names, self.group_name))
        group_row.addWidget(self.group_name, 1)
        assign = QPushButton(self.tr('Move to group'), surface)
        assign.clicked.connect(self._assign_group)
        group_row.addWidget(assign)
        ungroup = QPushButton(self.tr('Ungroup'), surface)
        ungroup.clicked.connect(self._ungroup)
        group_row.addWidget(ungroup)
        self.delete_button = QPushButton(self.tr('Delete selected samples'), surface)
        self.delete_button.setEnabled(False)
        self.delete_button.clicked.connect(self._delete_selected)
        group_row.addWidget(self.delete_button)
        right.addLayout(group_row)
        columns.addLayout(right, 3)
        layout.addLayout(columns, 1)

        buttons = QHBoxLayout()
        self.deleted_status = QLabel(surface)
        buttons.addWidget(self.deleted_status)
        buttons.addStretch()
        import_button = QPushButton(self.tr('Save and Import'), surface)
        import_button.clicked.connect(self._import_requested)
        buttons.addWidget(import_button)
        export_button = QPushButton(self.tr('Save and Export'), surface)
        export_button.clicked.connect(self._export_requested)
        buttons.addWidget(export_button)
        cancel = QPushButton(self.tr('Cancel'), surface)
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        save = QPushButton(self.tr('Save'), surface)
        save.clicked.connect(self.accept)
        buttons.addWidget(save)
        layout.addLayout(buttons)

        self.group_list.currentRowChanged.connect(self._show_row)
        self.sample_list.itemChanged.connect(self._sample_checked)
        self.sample_list.itemSelectionChanged.connect(self._selection_changed)
        self._refresh()

    def _dismiss_transient_window(self) -> None:
        self.reject()

    def _enabled(self, sample: WatermarkSample) -> bool:
        return bool(self.management.get(sample.name, {}).get('enabled', True))

    def _excluded(self) -> list[WatermarkSample]:
        return [sample for sample in self.samples if not self._enabled(sample)]

    def _counts(self, samples: tuple[WatermarkSample, ...] | list[WatermarkSample]) -> list[int]:
        counts = [0, 0, 0, 0]
        for sample in samples:
            counts[background_kind(sample)] += 1
        return counts

    def _counts_text(self, samples: tuple[WatermarkSample, ...] | list[WatermarkSample]) -> str:
        text = self.tr('White %1 · Dark %2 · Other %3 · Unknown %4')
        for index, count in enumerate(self._counts(samples)):
            text = text.replace(f'%{index + 1}', str(count))
        return text

    def _refresh(self) -> None:
        """Recompute variants from the staged settings and rebuild both lists."""
        self.variants = analyze_watermark_samples(self.samples, self.management)
        kinds: dict[str, list[int]] = {}
        for index, variant in enumerate(self.variants):
            kinds.setdefault(variant.kind, []).append(index)
        automatic = 0
        self.kind_titles = {}
        for kind, indices in kinds.items():
            group = self.variants[indices[0]].group
            if not group:
                automatic += 1
            self.kind_titles[kind] = group or self.tr('Automatic group %1').replace('%1', str(automatic))
        excluded = self._excluded()
        with QSignalBlocker(self.group_list):
            self.group_list.clear()
            for kind, indices in kinds.items():
                variants = [self.variants[index] for index in indices]
                header = self.tr('%1 · %2 samples · %3/%4 restorable')
                header = (header.replace('%1', self.kind_titles[kind])
                          .replace('%2', str(sum(len(variant.samples) for variant in variants)))
                          .replace('%3', str(sum(variant.template is not None for variant in variants)))
                          .replace('%4', str(len(variants))))
                self._add_header(header)
                for number, index in enumerate(indices, 1):
                    variant = self.variants[index]
                    item = QListWidgetItem()
                    self._update_variant_item(item, variant, number)
                    item.setData(Qt.ItemDataRole.UserRole, index)
                    self.group_list.addItem(item)
            if excluded:
                self._add_header(self.tr('Excluded'))
                item = QListWidgetItem(self.tr('%1 excluded samples').replace('%1', str(len(excluded))))
                item.setData(Qt.ItemDataRole.UserRole, EXCLUDED_ROW)
                self.group_list.addItem(item)
            row = self._matching_row()
            self.group_list.setCurrentRow(row)
        self._show_row(row)
        enabled = len(self.samples) - len(excluded)
        restorable = sum(variant.template is not None for variant in self.variants)
        self.summary.setText(self.tr('Samples: %1 enabled / %2 total · Restorable templates: %3')
                             .replace('%1', str(enabled)).replace('%2', str(len(self.samples))).replace('%3', str(restorable)))
        self.group_names.setStringList(watermark_group_names(self.management))

    def _update_variant_item(self, item: QListWidgetItem, variant: WatermarkVariant, number: int) -> None:
        template = variant.template
        if template is None:
            state = self.tr('More samples needed')
        elif watermark_group_opacity(self.management, variant.group) is not None:
            state = self.tr('Restorable with manual opacity')
        elif template.confidence is None:
            state = self.tr('Restorable')
        else:
            state = self.tr('Restorable by estimation')
        if variant.group in merged_watermark_groups(self.management):
            text = self.tr('Merged · %1 samples').replace('%1', str(len(variant.samples)))
        else:
            text = self.tr('Variant %1 · %2 samples').replace('%1', str(number)).replace('%2', str(len(variant.samples)))
        item.setIcon(QIcon(ndarray2pixmap(_appearance(template) if template is not None else variant.samples[0].image)))
        item.setText(f'{text}\n{state}')

    def _add_header(self, text: str) -> None:
        item = QListWidgetItem(text)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        self.group_list.addItem(item)

    def _row_samples(self, row: int) -> tuple[str, list[WatermarkSample]] | None:
        item = self.group_list.item(row)
        data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if data is None:
            return None
        if data == EXCLUDED_ROW:
            return EXCLUDED_KIND, self._excluded()
        variant = self.variants[data]
        return variant.kind, list(variant.samples)

    def _matching_row(self) -> int:
        kind, names = self._shown
        best_row, best_score = -1, (-1, False)
        for row in range(self.group_list.count()):
            entry = self._row_samples(row)
            if entry is None:
                continue
            score = (len(names & {sample.name for sample in entry[1]}), entry[0] == kind)
            if score > best_score:
                best_row, best_score = row, score
        return best_row

    def _show_row(self, row: int) -> None:
        entry = self._row_samples(row)
        for preview in self.previews:
            preview.clear()
            preview.setToolTip('')
        group = ''
        deviating: tuple[str, ...] = ()
        if entry is None:
            self.detail_title.clear()
            self.detail_status.setText(self.tr('Collect a white reference and diverse background samples.'))
            samples, template = [], None
        else:
            kind, samples = entry
            self._shown = kind, frozenset(sample.name for sample in samples)
            if kind == EXCLUDED_KIND:
                template = None
                self.detail_title.setText(self.tr('Excluded samples'))
                self.detail_status.setText(self.tr('Unchecked samples are not used. Check a sample to use it again.'))
            else:
                variant = self.variants[self.group_list.item(row).data(Qt.ItemDataRole.UserRole)]
                template = variant.template
                group = variant.group
                deviating = variant.deviating
                siblings = [other for other in self.variants if other.kind == kind]
                title = self.kind_titles[kind]
                if len(siblings) > 1:
                    title += ' · ' + self.tr('Variant %1 of %2').replace('%1', str(siblings.index(variant) + 1)).replace('%2', str(len(siblings)))
                self.detail_title.setText(title)
                self.detail_status.setText(self._variant_status(variant, len(siblings)))
                self._show_template(template, watermark_group_opacity(self.management, group) is not None)
        with QSignalBlocker(self.merge_checker):
            self.merge_checker.setChecked(group in merged_watermark_groups(self.management))
        with QSignalBlocker(self.removal_selector):
            self.removal_selector.setCurrentIndex(self.removal_selector.findData(watermark_group_removal(self.management, group)))
        self._show_opacity(group)
        is_variant = entry is not None and entry[0] != EXCLUDED_KIND
        for widget in (self.merge_checker, self.opacity_checker, self.opacity_slider, self.opacity_label, self.opacity_estimate):
            widget.setVisible(is_variant)
        self.removal_label.setVisible(is_variant)
        self.removal_selector.setVisible(is_variant)
        used = set(template.sources) if template is not None else set()
        self.sample_title.setText(self.tr('Samples: %1').replace('%1', str(len(samples))))
        with QSignalBlocker(self.sample_list):
            self.sample_list.clear()
            # Flagged samples first, so they are seen without scrolling.
            for sample in sorted(samples, key=lambda entry: entry.name not in deviating):
                if sample.background is None:
                    background = self.tr('On artwork')
                else:
                    background = '#%02X%02X%02X' % tuple(int(channel) for channel in sample.background)
                text = background
                if sample.name in deviating:
                    text += '\n' + self.tr('Mismatch')
                elif template is not None:
                    text += '\n' + (self.tr('Used') if sample.name in used else self.tr('Not used'))
                item = QListWidgetItem(QIcon(ndarray2pixmap(sample.image)), text)
                item.setData(Qt.ItemDataRole.UserRole, sample.name)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if self._enabled(sample) else Qt.CheckState.Unchecked)
                h, w = sample.mask.shape
                tooltip = f'{sample.name[:8]}  ·  {w} × {h}'
                if sample.name in deviating:
                    tooltip += '\n' + self.tr('The other samples of this mark contradict its flat background. '
                                               'Artwork under the mark was probably recorded as that color.')
                item.setToolTip(tooltip)
                self.sample_list.addItem(item)
        self._selection_changed()

    def _show_template(self, template: WatermarkTemplate | None, manual: bool) -> None:
        if template is None:
            for preview in self.previews[:3]:
                preview.setText(self.tr('No template'))
            return
        alpha = 1 - template.transmission
        images = [_appearance(template), _gray(alpha, template.mask)]
        for preview, image in zip(self.previews, images):
            preview.setPixmap(self._scaled(image))
        if manual:
            self.previews[2].setText(self.tr('Set manually'))
        elif template.confidence is None:
            self.previews[2].setText(self.tr('All pixels (known backgrounds)'))
        else:
            self.previews[2].setPixmap(self._scaled(_gray(template.confidence, template.mask)))

    def _show_restored(self) -> None:
        """Try the shown template on the selected sample, or on one likely to reveal errors."""
        preview = self.previews[3]
        preview.setToolTip('')
        variant = self._current_variant()
        if variant is None:
            preview.clear()
            return
        if variant.template is None:
            preview.setText(self.tr('No template'))
            return
        selected = [self.sample_by_name[item.data(Qt.ItemDataRole.UserRole)] for item in self.sample_list.selectedItems()]
        # White hides every error, and black hides an excessive opacity because
        # the result clips to black. Artwork and mid tones reveal both.
        candidates = selected or sorted(
            variant.samples, key=lambda sample: (
                sample.name in variant.deviating,
                abs(float(sample.background.mean()) - 100) if sample.background is not None else 0))
        restored = restore_watermark_sample(variant.template, candidates[0])
        if restored is None:
            preview.setText(self.tr('Does not match'))
        else:
            preview.setPixmap(self._scaled(restored))
        preview.setToolTip(self.tr('Sample %1 restored with this template. Select a sample below to try another.')
                           .replace('%1', candidates[0].name[:8]))

    def _current_variant(self) -> WatermarkVariant | None:
        item = self.group_list.currentItem()
        data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return self.variants[data] if data is not None and data != EXCLUDED_ROW else None

    def _show_opacity(self, group: str) -> None:
        """Show the measured opacity beside the manual one, so the real value can be guessed from it."""
        variant = self._current_variant()
        estimate = None
        if variant is not None:
            estimate = estimate_watermark_opacity([other for other in self.variants if other.kind == variant.kind])
        opacity = watermark_group_opacity(self.management, group)
        manual = opacity is not None
        if opacity is None:
            opacity = round(estimate.value) if estimate is not None else 50
        with QSignalBlocker(self.opacity_checker), QSignalBlocker(self.opacity_slider):
            self.opacity_checker.setChecked(manual)
            self.opacity_slider.setEnabled(manual)
            self.opacity_slider.setValue(opacity)
        self.opacity_label.setText(f'{self.opacity_slider.value()}%')
        if estimate is None:
            text = self.tr('Estimated from samples: unavailable')
            tooltip = self.tr('Collect the mark on a flat background, preferably white.')
        elif estimate.low is None:
            text = self.tr('Estimated from samples: about %1% or more').replace('%1', f'{estimate.value:.1f}')
            tooltip = self.tr('One background color only gives a lower bound. It is close to the real opacity '
                              'if the mark contains black or a vivid color.')
        else:
            text = (self.tr('Estimated from samples: %1% (most pixels %2–%3%)').replace('%1', f'{estimate.value:.1f}')
                    .replace('%2', f'{estimate.low:.1f}').replace('%3', f'{estimate.high:.1f}'))
            tooltip = self.tr('A narrow range means that the whole mark shares one opacity, which is often a round '
                              'number near the estimate. A wide range means that a single value does not fit it.')
        self.opacity_estimate.setText(text)
        self.opacity_estimate.setToolTip(tooltip)

    @staticmethod
    def _scaled(image: np.ndarray) -> QPixmap:
        # Nearest-neighbor scaling keeps individual template pixels visible.
        return ndarray2pixmap(image).scaled(QSize(PREVIEW_SIZE, PREVIEW_SIZE), Qt.AspectRatioMode.KeepAspectRatio,
                                            Qt.TransformationMode.FastTransformation)

    def _variant_status(self, variant: WatermarkVariant, siblings: int) -> str:
        lines = [self._counts_text(variant.samples)]
        template = variant.template
        members = {sample.name for sample in variant.samples}
        if variant.deviating:
            lines.append(self.tr('%1 samples marked Mismatch do not match their recorded flat background. '
                                 'Uncheck them if restoration leaves stains.').replace('%1', str(len(variant.deviating))))
        manual = watermark_group_opacity(self.management, variant.group) is not None
        if template is not None:
            if manual:
                lines.append(self.tr('Restorable with the opacity set manually. Too low leaves the mark visible, too high '
                                     'darkens its area. Judge it on artwork, because black backgrounds hide values '
                                     'that are too high.'))
            elif template.confidence is None:
                lines.append(self.tr('Restorable: fitted from samples on known flat backgrounds.'))
            else:
                reliable = float(np.mean(template.confidence[template.mask] >= .5)) if template.mask.any() else 0
                lines.append(self.tr('Restorable by estimation: %1% of the mark pixels are reliable and will be restored.')
                             .replace('%1', str(round(reliable * 100))))
            used = set(template.sources)
            lines.append(self.tr('Uses %1 of %2 samples shown below.')
                         .replace('%1', str(len(used & members))).replace('%2', str(len(members))))
            if used - members:
                lines.append(self.tr('Also uses %1 samples from other variants of this group.').replace('%1', str(len(used - members))))
            return '\n'.join(lines)
        white, dark, other, unknown = self._counts(variant.samples)
        if manual:
            lines.append(self.tr('Not restorable yet. A manual opacity needs a sample on a flat background, preferably white.'))
        elif not white:
            lines.append(self.tr('Not restorable yet. Collect this mark on a white background.'))
        elif not dark and unknown < 2:
            lines.append(self.tr('Not restorable yet. Collect it on a black or other dark flat background, '
                                 'or over %1 more artwork backgrounds.').replace('%1', str(2 - unknown)))
        else:
            lines.append(self.tr('Not restorable yet. The samples have too few dark pixels under the mark. '
                                 'Collect it on a black background or over dark artwork.'))
        if not manual and white:
            lines.append(self.tr('Or set the opacity manually above, which needs only the white sample.'))
        if not variant.group and siblings > 1:
            lines.append(self.tr('Assign a group name so this variant can use samples from the other variants.'))
        return '\n'.join(lines)

    def _named_group(self, variant: WatermarkVariant) -> str:
        """Return the variant's group, naming an automatic one so settings can refer to it."""
        if variant.group:
            return variant.group
        used = set(watermark_group_names(self.management))
        number = 1
        while (name := self.tr('Watermark %1').replace('%1', str(number))) in used:
            number += 1
        members = {sample.name for other in self.variants if other.kind == variant.kind for sample in other.samples}
        move_watermark_samples(self.management, members, name)
        return name

    def _merge_toggled(self, merged: bool) -> None:
        variant = self._current_variant()
        if variant is None:
            return
        group = self._named_group(variant)
        set_watermark_group_merged(self.management, group, merged)
        self._shown = group, frozenset(sample.name for sample in variant.samples)
        self._refresh()

    def _removal_changed(self) -> None:
        variant = self._current_variant()
        if variant is None:
            return
        mode = self.removal_selector.currentData()
        if mode == watermark_group_removal(self.management, variant.group):
            return
        group = self._named_group(variant)
        set_watermark_group_removal(self.management, group, mode)
        self._shown = group, frozenset(sample.name for sample in variant.samples)
        self._refresh()

    def _opacity_toggled(self, manual: bool) -> None:
        variant = self._current_variant()
        if variant is None:
            return
        group = self._named_group(variant)
        set_watermark_group_opacity(self.management, group, self.opacity_slider.value() if manual else None)
        self._shown = group, frozenset(sample.name for sample in variant.samples)
        self._refresh()

    def _opacity_changed(self, opacity: int) -> None:
        """Follow the slider by refitting only this group, keeping both lists in place."""
        self.opacity_label.setText(f'{opacity}%')
        variant = self._current_variant()
        if variant is None:
            return
        set_watermark_group_opacity(self.management, variant.group, opacity)
        self.variants = refit_watermark_opacity(self.variants, variant.group, opacity,
                                               watermark_group_removal(self.management, variant.group))
        number = 0
        for row in range(self.group_list.count()):
            item = self.group_list.item(row)
            data = item.data(Qt.ItemDataRole.UserRole)
            if data is not None and data != EXCLUDED_ROW and self.variants[data].group == variant.group:
                number += 1
                self._update_variant_item(item, self.variants[data], number)
        self._show_template(self._current_variant().template, True)
        self._show_restored()

    def _selection_changed(self) -> None:
        items = self.sample_list.selectedItems()
        self.delete_button.setEnabled(bool(items))
        groups = {self.management.get(item.data(Qt.ItemDataRole.UserRole), {}).get('group', '') for item in items}
        if len(groups) == 1:
            self.group_name.setText(str(next(iter(groups))))
        self._show_restored()

    def _sample_checked(self, item: QListWidgetItem) -> None:
        name = item.data(Qt.ItemDataRole.UserRole)
        values = self.management.setdefault(name, {'group': '', 'enabled': True})
        values['enabled'] = item.checkState() == Qt.CheckState.Checked
        self._refresh()

    def _set_selected_group(self, name: str) -> None:
        selected = {item.data(Qt.ItemDataRole.UserRole) for item in self.sample_list.selectedItems()}
        if not selected:
            return
        move_watermark_samples(self.management, selected, name)
        # Follow the moved samples into their new group.
        self._shown = name, frozenset(selected)
        self._refresh()

    def _assign_group(self) -> None:
        name = self.group_name.text().strip()
        if name:
            self._set_selected_group(name)

    def _ungroup(self) -> None:
        self._set_selected_group('')
        self.group_name.clear()

    def _delete_selected(self) -> None:
        selected = {item.data(Qt.ItemDataRole.UserRole) for item in self.sample_list.selectedItems()}
        if not selected:
            return
        self.deleted_names |= selected
        for name in selected:
            self.management.pop(name, None)
            self.sample_by_name.pop(name, None)
        self.samples = [sample for sample in self.samples if sample.name not in self.deleted_names]
        self.deleted_status.setText(self.tr('%1 pending deletion').replace('%1', str(len(self.deleted_names))))
        self._refresh()

    def _import_requested(self) -> None:
        self.transfer_action = 'import'
        self.accept()

    def _export_requested(self) -> None:
        self.transfer_action = 'export'
        self.accept()

    def accept(self) -> None:
        drop_empty_watermark_groups(self.management)
        if self.deleted_names:
            answer = QMessageBox.question(
                self, self.tr('Delete samples'),
                self.tr('Permanently delete %1 selected sample files?').replace('%1', str(len(self.deleted_names))),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self.transfer_action = ''
                return
        super().accept()
