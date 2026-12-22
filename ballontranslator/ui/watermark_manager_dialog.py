from __future__ import annotations

import copy

import numpy as np
from qtpy.QtCore import QSize, Qt, QSignalBlocker
from qtpy.QtGui import QIcon
from qtpy.QtWidgets import (
    QAbstractItemView, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from ballontranslator.utils.watermark_templates import (
    WatermarkSample, build_watermark_templates, load_watermark_management, load_watermark_samples,
)
from .framelesswindow import DialogCloseButton, OutsideClickFramelessMixin
from .misc import ndarray2pixmap


class WatermarkManagerDialog(OutsideClickFramelessMixin, QDialog):
    """Review immutable samples and stage group/exclusion settings for the project."""

    def __init__(self, project_dir: str, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setObjectName('WatermarkManagerDialog')
        self.setWindowTitle(self.tr('Watermark Templates'))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(660, 430)
        self.resize(810, 535)
        self.samples = load_watermark_samples(project_dir)
        self.sample_by_name = {sample.name: sample for sample in self.samples}
        self.management = copy.deepcopy(load_watermark_management(project_dir))
        self.deleted_names: set[str] = set()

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

        explanation = QLabel(self.tr('Select samples of the same mark and assign a group name. Uncheck unsuitable samples to exclude them without deleting the files.'), surface)
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        columns = QHBoxLayout()
        left = QVBoxLayout()
        self.sample_title = QLabel(surface)
        left.addWidget(self.sample_title)
        self.sample_list = QListWidget(surface)
        self.sample_list.setObjectName('WatermarkSamples')
        self.sample_list.setIconSize(QSize(58, 58))
        self.sample_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        left.addWidget(self.sample_list, 1)
        group_row = QHBoxLayout()
        self.group_name = QLineEdit(surface)
        self.group_name.setPlaceholderText(self.tr('Group name'))
        group_row.addWidget(self.group_name, 1)
        assign = QPushButton(self.tr('Group selected'), surface)
        assign.clicked.connect(self._assign_group)
        group_row.addWidget(assign)
        ungroup = QPushButton(self.tr('Ungroup'), surface)
        ungroup.clicked.connect(self._ungroup)
        group_row.addWidget(ungroup)
        left.addLayout(group_row)
        columns.addLayout(left, 3)

        right = QVBoxLayout()
        self.template_title = QLabel(surface)
        right.addWidget(self.template_title)
        self.template_list = QListWidget(surface)
        self.template_list.setObjectName('WatermarkTemplates')
        self.template_list.setIconSize(QSize(62, 62))
        right.addWidget(self.template_list, 1)
        self.status = QLabel(surface)
        self.status.setWordWrap(True)
        right.addWidget(self.status)
        columns.addLayout(right, 2)
        layout.addLayout(columns, 1)
        buttons = QHBoxLayout()
        self.delete_button = QPushButton(self.tr('Delete selected samples'), surface)
        self.delete_button.setEnabled(False)
        self.delete_button.clicked.connect(self._delete_selected)
        buttons.addWidget(self.delete_button)
        self.deleted_status = QLabel(surface)
        buttons.addWidget(self.deleted_status)
        buttons.addStretch()
        cancel = QPushButton(self.tr('Cancel'), surface)
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        save = QPushButton(self.tr('Save'), surface)
        save.clicked.connect(self.accept)
        buttons.addWidget(save)
        layout.addLayout(buttons)

        with QSignalBlocker(self.sample_list):
            for sample in self.samples:
                item = QListWidgetItem(QIcon(ndarray2pixmap(sample.image)), '')
                item.setData(Qt.ItemDataRole.UserRole, sample.name)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if self.management.get(sample.name, {}).get('enabled', True) else Qt.CheckState.Unchecked)
                self._update_item_label(item, sample)
                self.sample_list.addItem(item)
        self.sample_list.itemChanged.connect(self._sample_checked)
        self.sample_list.itemSelectionChanged.connect(self._selection_changed)
        self._refresh_templates()

    def _dismiss_transient_window(self) -> None:
        self.reject()

    def _update_item_label(self, item: QListWidgetItem, sample: WatermarkSample) -> None:
        group = self.management.get(sample.name, {}).get('group', '') or self.tr('Automatic group')
        h, w = sample.mask.shape
        bg = '#%02X%02X%02X' % tuple(int(channel) for channel in sample.background)
        item.setText(f'{group}  ·  {w} × {h}\n{bg}  ·  {sample.name[:8]}')

    def _selection_changed(self) -> None:
        items = self.sample_list.selectedItems()
        self.delete_button.setEnabled(bool(items))
        groups = {self.management.get(item.data(Qt.ItemDataRole.UserRole), {}).get('group', '') for item in items}
        if len(groups) == 1:
            self.group_name.setText(str(next(iter(groups))))

    def _sample_checked(self, item: QListWidgetItem) -> None:
        name = item.data(Qt.ItemDataRole.UserRole)
        values = self.management.setdefault(name, {'group': '', 'enabled': True})
        values['enabled'] = item.checkState() == Qt.CheckState.Checked
        self._refresh_templates()

    def _set_selected_group(self, name: str) -> None:
        selected = self.sample_list.selectedItems()
        if not selected:
            return
        with QSignalBlocker(self.sample_list):
            for item in selected:
                sample_name = item.data(Qt.ItemDataRole.UserRole)
                values = self.management.setdefault(sample_name, {'group': '', 'enabled': True})
                values['group'] = name
                self._update_item_label(item, self.sample_by_name[sample_name])
        self._refresh_templates()

    def _assign_group(self) -> None:
        name = self.group_name.text().strip()
        if name:
            self._set_selected_group(name)

    def _ungroup(self) -> None:
        self._set_selected_group('')
        self.group_name.clear()

    def _delete_selected(self) -> None:
        selected = self.sample_list.selectedItems()
        if not selected:
            return
        with QSignalBlocker(self.sample_list):
            for item in selected:
                name = item.data(Qt.ItemDataRole.UserRole)
                self.deleted_names.add(name)
                self.management.pop(name, None)
                self.sample_by_name.pop(name, None)
                self.sample_list.takeItem(self.sample_list.row(item))
        self.samples = [sample for sample in self.samples if sample.name not in self.deleted_names]
        self.deleted_status.setText(self.tr('%1 pending deletion').replace('%1', str(len(self.deleted_names))))
        self._selection_changed()
        self._refresh_templates()

    def accept(self) -> None:
        if self.deleted_names:
            answer = QMessageBox.question(
                self, self.tr('Delete samples'),
                self.tr('Permanently delete %1 selected sample files?').replace('%1', str(len(self.deleted_names))),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        super().accept()

    def _refresh_templates(self) -> None:
        templates = build_watermark_templates(self.samples, self.management)
        enabled = sum(self.management.get(sample.name, {}).get('enabled', True) for sample in self.samples)
        self.sample_title.setText(self.tr('Samples: %1 enabled / %2 total').replace('%1', str(enabled)).replace('%2', str(len(self.samples))))
        self.template_title.setText(self.tr('Restorable templates: %1').replace('%1', str(len(templates))))
        self.template_list.clear()
        for template in templates:
            h, w = template.mask.shape
            preview = np.clip(np.rint(template.overlay + template.transmission[..., None] * 255), 0, 255).astype(np.uint8)
            item = QListWidgetItem(QIcon(ndarray2pixmap(preview)), f'{template.label or template.name}\n{w} × {h}')
            self.template_list.addItem(item)
        self.status.setText(self.tr('Each group needs matching marks on contrasting backgrounds. Groups with insufficient samples will not appear here.'))
