from qtpy.QtCore import Signal, Qt, QPointF, QSize, QLineF, QRectF, QPoint
from qtpy.QtGui import QPen, QColor, QCursor, QPainter, QPixmap, QBrush, QFontMetrics, QImage
try:
    from qtpy.QtWidgets import QUndoCommand
except:
    from qtpy.QtGui import QUndoCommand

from copy import deepcopy
from typing import Union, Tuple, List, Callable
from uuid import uuid4
from weakref import WeakMethod
from itertools import count
import numpy as np
from ballontranslator.utils.logger import logger
from ballontranslator.utils.watermark_templates import (
    GROUP_SETTINGS_KEY, WatermarkSample, save_watermark_sample, delete_watermark_samples, load_watermark_samples,
    load_watermark_management, save_watermark_management,
)

from .image_edit import ImageEditMode, PixmapItem, DrawingLayer, StrokeImgItem
from .canvas import Canvas, TextBlkItem
from .text_engine.editing.widgets import TransPairWidget

# Page edits and collected samples live on separate stacks, and undo picks the
# newer command. Windows clocks tick every 15 ms, so timestamps could tie.
_command_order = count()


class StrokeItemUndoCommand(QUndoCommand):
    def __init__(
        self, target_layer: DrawingLayer, rect: tuple[int, int, int, int],
        qimg: QImage, erasing: bool = False,
    ) -> None:
        super().__init__()
        self.qimg = qimg
        self.x = rect[0]
        self.y = rect[1]
        self.target_layer = target_layer
        self.key = uuid4().hex
        if erasing:
            self.compose_mode = QPainter.CompositionMode.CompositionMode_DestinationOut
        else:
            self.compose_mode = QPainter.CompositionMode.CompositionMode_SourceOver
        
    def undo(self) -> None:
        if self.qimg is not None:
            self.target_layer.removeQImage(self.key)

    def redo(self) -> None:
        if self.qimg is not None:
            self.target_layer.addQImage(self.x, self.y, self.qimg, self.compose_mode, self.key)


class InpaintUndoCommand(QUndoCommand):
    def __init__(self, canvas: Canvas, inpainted: np.ndarray, mask: np.ndarray, inpaint_rect: List[int], merge_existing_mask=False):
        super().__init__()
        self.order = next(_command_order)
        self.canvas = canvas
        img_array = self.canvas.imgtrans_proj.inpainted_array
        mask_array = self.canvas.imgtrans_proj.mask_array
        img_view = img_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
        mask_view = mask_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
        self.undo_img = np.copy(img_view)
        self.undo_mask = np.copy(mask_view)
        self.redo_img = inpainted
        if merge_existing_mask:
            self.redo_mask = np.bitwise_or(mask, mask_view)
        else:
            self.redo_mask = mask
        self.inpaint_rect = inpaint_rect

    def redo(self) -> None:
        inpaint_rect = self.inpaint_rect
        img_array = self.canvas.imgtrans_proj.inpainted_array
        mask_array = self.canvas.imgtrans_proj.mask_array
        img_view = img_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
        mask_view = mask_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
        img_view[:] = self.redo_img
        mask_view[:] = self.redo_mask
        self.canvas.updateLayers()

    def undo(self) -> None:
        inpaint_rect = self.inpaint_rect
        img_array = self.canvas.imgtrans_proj.inpainted_array
        mask_array = self.canvas.imgtrans_proj.mask_array
        img_view = img_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
        mask_view = mask_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
        img_view[:] = self.undo_img
        mask_view[:] = self.undo_mask
        self.canvas.updateLayers()


class WatermarkSampleUndoCommand(QUndoCommand):
    """Undo a newly stored sample and its optional page edit together."""

    def __init__(self, project_dir: str, sample: WatermarkSample, changed: Callable[[], None],
                 image_command: InpaintUndoCommand | None = None, *, owns_sample: bool = True) -> None:
        super().__init__()
        self.owns_sample = owns_sample
        self.project_dir = project_dir
        self.order = next(_command_order)
        self.sample = sample
        self.changed = WeakMethod(changed)
        self.image_command = image_command
        self.first_redo = True
        self.removed = False
        self.sample_deleted = False
        self.settings = None

    @property
    def sample_names(self) -> set[str]:
        return {self.sample.name}

    def undo(self) -> None:
        if self.owns_sample and not self.sample_deleted:
            self._remove_sample()
        if self.image_command is not None:
            self.image_command.undo()
        self._notify_changed()

    def _notify_changed(self) -> None:
        callback = self.changed()
        if callback is not None:
            callback()

    def _remove_sample(self) -> None:
        try:
            management = load_watermark_management(self.project_dir)
            delete_watermark_samples(self.project_dir, {self.sample.name})
            self.removed = True
            self.settings = management.pop(self.sample.name, None)
            if self.settings is not None:
                save_watermark_management(self.project_dir, management)
        except (OSError, ValueError) as error:
            logger.warning('Could not undo watermark sample: %s', error)

    def redo(self) -> None:
        if self.first_redo:
            self.first_redo = False
        elif self.owns_sample and self.removed and not self.sample_deleted:
            if not save_watermark_sample(self.project_dir, self.sample):
                self.sample_deleted = True
            elif self.settings is not None:
                try:
                    management = load_watermark_management(self.project_dir)
                    management[self.sample.name] = self.settings
                    save_watermark_management(self.project_dir, management)
                except (OSError, ValueError) as error:
                    logger.warning('Could not restore sample group: %s', error)
            self.removed = False
        if self.image_command is not None:
            self.image_command.redo()
        self._notify_changed()


class WatermarkScanUndoCommand(WatermarkSampleUndoCommand):
    """Undo the samples measured on all pages together with the exclusions they caused."""

    def __init__(self, project_dir: str, samples: list[WatermarkSample], before: dict[str, dict[str, object]],
                 after: dict[str, dict[str, object]], changed: Callable[[], None]) -> None:
        super().__init__(project_dir, samples[0], changed)
        self.samples = samples
        self.before = before
        self.after = after

    @property
    def sample_names(self) -> set[str]:
        return {sample.name for sample in self.samples}

    def undo(self) -> None:
        if not self.sample_deleted:
            try:
                present = {sample.name for sample in load_watermark_samples(self.project_dir)}
                delete_watermark_samples(self.project_dir, self.sample_names & present)
                self._apply_settings(self.after, self.before)
            except (OSError, ValueError) as error:
                logger.warning('Could not undo the watermark scan: %s', error)
        self._notify_changed()

    def redo(self) -> None:
        if self.first_redo:
            self.first_redo = False
        elif not self.sample_deleted:
            try:
                for sample in self.samples:
                    save_watermark_sample(self.project_dir, sample)
                self._apply_settings(self.before, self.after)
            except (OSError, ValueError) as error:
                logger.warning('Could not restore the watermark scan: %s', error)
        self._notify_changed()

    def _apply_settings(self, old: dict[str, dict[str, object]], new: dict[str, dict[str, object]]) -> None:
        """Change only what the scan changed, keeping later edits of other samples and groups."""
        management = load_watermark_management(self.project_dir)

        def apply(target: dict, previous: dict, wanted: dict) -> None:
            for key in previous.keys() | wanted.keys():
                if key != GROUP_SETTINGS_KEY and previous.get(key) != wanted.get(key):
                    if key in wanted:
                        target[key] = deepcopy(wanted[key])
                    else:
                        target.pop(key, None)

        apply(management, old, new)
        groups = management.setdefault(GROUP_SETTINGS_KEY, {})
        apply(groups, old.get(GROUP_SETTINGS_KEY, {}), new.get(GROUP_SETTINGS_KEY, {}))
        if not groups:
            management.pop(GROUP_SETTINGS_KEY)
        save_watermark_management(self.project_dir, management)


class RunBlkTransCommand(QUndoCommand):
    def __init__(self, canvas: Canvas, blkitems: List[TextBlkItem], transpairw_list: List[TransPairWidget], mode: int) -> None:
        super().__init__()

        self.op_counter = -1
        self.blkitems = blkitems
        self.transpairw_list = transpairw_list

        if mode < 3:
            for blkitem, transpairw in zip(self.blkitems, self.transpairw_list):
                if mode != 0:
                    trs = blkitem.blk.translation
                    transpairw.e_trans.setPlainTextAndKeepUndoStack(trs)
                    blkitem.setPlainTextAndKeepUndoStack(trs)
                blkitem.blk.rich_text = ''
                if mode >= 0:
                    transpairw.e_source.setPlainTextAndKeepUndoStack(blkitem.blk.get_text())

        self.canvas = canvas
        self.mode = mode
        if mode > 1:
            self.undo_img_list = []
            self.undo_mask_list = []
            self.redo_img_list = []
            self.redo_mask_list = []
            self.inpaint_rect_lst = []
            img_array = self.canvas.imgtrans_proj.inpainted_array
            mask_array = self.canvas.imgtrans_proj.mask_array
            self.num_inpainted = 0
            for item in self.blkitems:
                inpainted_dict = item.blk.region_inpaint_dict
                item.blk.region_inpaint_dict = None
                if inpainted_dict is None:
                    self.undo_img_list.append(None)
                    self.undo_mask_list.append(None)
                    self.redo_mask_list.append(None)
                    self.redo_img_list.append(None)
                    self.inpaint_rect_lst.append(None)
                else:
                    inpaint_rect = inpainted_dict['inpaint_rect']
                    img_view = img_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
                    mask_view = mask_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
                    self.undo_img_list.append(np.copy(img_view))
                    self.undo_mask_list.append(np.copy(mask_view))
                    self.redo_img_list.append(inpainted_dict['inpainted'])
                    self.redo_mask_list.append(inpainted_dict['mask'])
                    self.inpaint_rect_lst.append(inpaint_rect)
                    self.num_inpainted += 1

    def redo(self) -> None:

        if self.mode > 1 and self.num_inpainted > 0:
            # This text-history command owns the pixels. A separate drawing
            # command can be deleted independently and cannot track replay.
            self.canvas.draw_undo_stack.resetClean()
            img_array = self.canvas.imgtrans_proj.inpainted_array
            mask_array = self.canvas.imgtrans_proj.mask_array
            for inpaint_rect, redo_img, redo_mask in zip(self.inpaint_rect_lst, self.redo_img_list, self.redo_mask_list):
                if inpaint_rect is None:
                    continue
                img_view = img_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
                mask_view = mask_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
                img_view[:] = redo_img
                mask_view[:] = redo_mask
            self.canvas.updateLayers()

        if self.op_counter < 0:
            self.op_counter += 1
            return

        if self.mode < 3:
            for blkitem, transpairw in zip(self.blkitems, self.transpairw_list):
                if self.mode != 0:
                    transpairw.e_trans.redo()
                    blkitem.redo()
                if self.mode >= 0:
                    transpairw.e_source.redo()

    def undo(self) -> None:

        if self.mode > 1 and self.num_inpainted > 0:
            self.canvas.draw_undo_stack.resetClean()
            img_array = self.canvas.imgtrans_proj.inpainted_array
            mask_array = self.canvas.imgtrans_proj.mask_array
            for inpaint_rect, undo_img, undo_mask in zip(self.inpaint_rect_lst, self.undo_img_list, self.undo_mask_list):
                if inpaint_rect is None:
                    continue
                img_view = img_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
                mask_view = mask_array[inpaint_rect[1]: inpaint_rect[3], inpaint_rect[0]: inpaint_rect[2]]
                img_view[:] = undo_img
                mask_view[:] = undo_mask
            self.canvas.updateLayers()

        if self.mode < 3:
            for blkitem, transpairw in zip(self.blkitems, self.transpairw_list):
                if self.mode != 0:
                    transpairw.e_trans.undo()
                    blkitem.undo()
                if self.mode >= 0:
                    transpairw.e_source.undo()
