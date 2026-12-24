import copy
import gc
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from qtpy.QtCore import QCoreApplication, QEvent, QPoint, QRectF, Qt
from qtpy.QtGui import QHelpEvent
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QToolTip

from ballontranslator.modules import codex
from ballontranslator.ui.canvas import Canvas
from ballontranslator.ui.drawingpanel import DrawingPanel
from ballontranslator.ui.drawing_commands import InpaintUndoCommand
from ballontranslator.ui.llm_modality import LLM_MODALITY_IMAGE
from ballontranslator.ui.mainwindow import MainWindow
from ballontranslator.ui.module_manager import ModuleManager
from ballontranslator.ui.module_tool_button import ModuleSelectionWidget
from ballontranslator.utils.config import DrawPanelConfig, pcfg
from ballontranslator.utils.imgproc_utils import QwenPadding
from ballontranslator.utils.llm_profiles import default_codex_profile, default_profile
from ballontranslator.utils.proj_imgtrans import ProjImgTrans


class DrawingInpainterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.saved_module = copy.deepcopy(pcfg.module.__dict__)
        self.draw_patch = patch.object(pcfg, 'drawpanel', DrawPanelConfig(inpainter='opencv-tela'))
        self.draw_patch.start()
        self.api = default_profile('OpenAI')
        self.api.image_model = 'run-image'
        self.api.image_model_options = ['run-image', 'draw-image', 'another-image']
        pcfg.module.llm_profiles = [self.api, default_codex_profile()]
        pcfg.module.inpainter = 'lama_large_512px'
        pcfg.module.inpaint_llm_id = 'openai'
        self.canvas = Canvas()
        self.panel = DrawingPanel(self.canvas)
        self.panel.setInpainterOptions(['opencv-tela', 'lama_large_512px', 'LLMInpaint'])
        self.brush, self.rect = self.panel._inpainter_selector_rows()
        self.run = ModuleSelectionWidget('Inpaint', 'drawingtools_inpaint.svg', LLM_MODALITY_IMAGE, parent=self.panel)
        self.run.selector.addItems(['opencv-tela', 'lama_large_512px', 'LLMInpaint'])
        self.run.setSelectedValue(pcfg.module.inpainter)
        self.manager = ModuleManager(ProjImgTrans(), self.panel)
        self.canvas.imgtrans_proj = self.manager.imgtrans_proj
        self.run.selector.currentTextChanged.connect(self.manager.selectInpainter)

    def tearDown(self) -> None:
        self.panel.deleteLater()
        self.canvas.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        gc.collect()
        pcfg.module.__dict__.update(self.saved_module)
        self.draw_patch.stop()

    @staticmethod
    def choose(menu, value: str | tuple[str, str, str]) -> None:
        menu.rebuildMenu()
        actions = list(menu.actions())
        for action in menu.actions():
            if action.menu() is not None:
                actions.extend(action.menu().actions())
        next(action for action in actions if action.data() == value).trigger()

    def test_draw_tools_share_native_and_llm_choices_without_changing_run(self) -> None:
        with patch.object(codex.account, '_load', side_effect=AssertionError('Credential IO')), \
                patch.object(self.manager, '_prepare_modules_then', side_effect=AssertionError('Module loading')):
            self.choose(self.brush.menu, 'lama_large_512px')
            self.assertEqual(self.rect.selector.currentText(), 'lama_large_512px')
            self.choose(self.rect.menu, ('openai', 'image_model', 'draw-image'))
            for row in (self.brush, self.rect):
                self.assertEqual(row.selector.currentText(), 'LLMInpaint')
                self.assertEqual(row.tool_button.text(), 'draw-image')
                self.assertFalse(row.prompt_panel.isHidden())
            self.assertEqual(pcfg.drawpanel.inpaint_llm_id, 'openai')
            self.assertEqual(pcfg.drawpanel.inpaint_llm_model, 'draw-image')
            self.assertEqual(pcfg.module.inpainter, 'lama_large_512px')
            self.assertEqual(pcfg.module.inpaint_llm_id, 'openai')
            self.assertEqual(self.api.image_model, 'run-image')
            codex_model = pcfg.module.llm_profiles[1].image_model
            self.choose(self.brush.menu, ('codex', 'image_model', codex_model))
            self.assertEqual(self.rect.menu.selectedProfileId(), 'codex')
            self.assertEqual(pcfg.module.inpaint_llm_id, 'openai')

    def test_run_model_and_module_changes_preserve_draw_choices_and_checkmark(self) -> None:
        self.choose(self.brush.menu, ('openai', 'image_model', 'draw-image'))
        self.choose(self.run.menu, ('openai', 'image_model', 'another-image'))
        self.panel.refreshInpainterSelection()
        self.assertEqual(self.api.image_model, 'another-image')
        self.assertEqual(pcfg.module.inpainter, 'LLMInpaint')
        self.assertEqual(self.brush.tool_button.text(), 'draw-image')
        self.brush.menu.rebuildMenu()
        profile_menu = next(action.menu() for action in self.brush.menu.actions() if action.menu() is not None)
        choices = {action.data(): action.text() for action in profile_menu.actions() if isinstance(action.data(), tuple)}
        self.assertIn('\u2713', choices[('openai', 'image_model', 'draw-image')])
        self.assertNotIn('\u2713', choices[('openai', 'image_model', 'another-image')])
        self.choose(self.run.menu, 'opencv-tela')
        window = SimpleNamespace(bottomBar=SimpleNamespace(inpaint_selector=self.run), drawingPanel=self.panel,
                                 configPanel=SimpleNamespace(llm_profiles_panel=SimpleNamespace(refreshSelectionBorders=Mock())))
        MainWindow.on_module_selection_changed(window, 'inpainter', 'opencv-tela')
        self.assertEqual(pcfg.module.inpainter, 'opencv-tela')
        self.assertEqual(pcfg.drawpanel.inpainter, 'LLMInpaint')
        self.assertEqual(self.rect.tool_button.text(), 'draw-image')

    def test_gpt_image_combinations_keep_drawing_and_run_choices_independent(self) -> None:
        self.api.image_model_options = ['gpt-image-2']
        self.api.vision_model_options = ['gpt-draw', 'gpt-run', 'other-vision-model']
        self.choose(self.brush.menu, ('openai', 'image_model', 'gpt-draw → gpt-image-2'))
        self.choose(self.run.menu, ('openai', 'image_model', 'gpt-run → gpt-image-2'))
        self.panel.refreshInpainterSelection()
        self.assertEqual(pcfg.drawpanel.inpaint_llm_model, 'gpt-draw → gpt-image-2')
        self.assertEqual(self.api.image_model, 'gpt-run → gpt-image-2')
        self.assertEqual(self.api.image_model_options, ['gpt-image-2'])
        self.assertIn('gpt-draw', self.rect.tool_button.text())

    def test_prompt_editors_share_raw_text_preserve_undo_and_hide_for_native(self) -> None:
        self.assertTrue(self.brush.prompt_panel.isHidden())
        self.choose(self.brush.menu, ('openai', 'image_model', 'draw-image'))
        original_prompt = self.api.image_prompt
        prompt = '  Repair the background.\nKeep the frame.  '
        self.brush.prompt_edit.insertPlainText(prompt)
        self.assertEqual(pcfg.drawpanel.inpaint_prompt_override, prompt)
        self.assertEqual(self.rect.prompt_edit.toPlainText(), prompt)
        self.assertTrue(self.brush.prompt_edit.document().isUndoAvailable())
        self.panel.refreshInpainterSelection()
        self.brush.prompt_edit.undo()
        self.assertEqual(pcfg.drawpanel.inpaint_prompt_override, '')
        self.assertEqual(self.rect.prompt_edit.toPlainText(), '')
        self.rect.prompt_edit.insertPlainText('  \n ')
        self.assertEqual(self.brush.prompt_edit.toPlainText(), '  \n ')
        self.choose(self.rect.menu, 'opencv-tela')
        self.assertTrue(self.brush.prompt_panel.isHidden())
        self.assertTrue(self.rect.prompt_panel.isHidden())
        self.assertEqual(pcfg.drawpanel.inpaint_prompt_override, '  \n ')
        self.assertEqual(self.api.image_prompt, original_prompt)

    def test_qwen_context_controls_follow_the_active_inpaint_tool(self) -> None:
        key = 'qwen-image-2-1-turbo'
        self.panel.setInpainterOptions(['opencv-tela', key])
        self.panel.show()
        self.panel.inpaintTool.click()
        controls = self.panel.qwen_padding
        self.assertTrue(controls.isHidden())
        self.choose(self.brush.menu, key)
        self.assertTrue(controls.isVisible())
        self.assertEqual(controls.ratio.value(), 2.5)
        controls.ratio_slider.setValue(32)
        self.assertEqual(controls.ratio.value(), 3.2)
        controls.minimum.setValue(32)
        controls.maximum.setValue(768)
        self.assertEqual(pcfg.drawpanel.qwen_padding, QwenPadding(3.2, 32, 768))
        self.panel.handTool.click()
        self.assertTrue(controls.isHidden())
        self.panel.rectTool.click()
        self.app.processEvents()
        self.assertTrue(controls.isVisible())
        mask_y = self.panel.rectPanel.use_mask_checker.mapTo(self.panel, QPoint()).y()
        prompt_y = self.rect.prompt_edit.mapTo(self.panel, QPoint()).y()
        for editor in (controls.ratio, controls.minimum, controls.maximum):
            editor_y = editor.mapTo(self.panel, QPoint()).y()
            self.assertLess(mask_y, editor_y)
            self.assertLess(editor_y, prompt_y)
        controls.ratio.setValue(2.1)
        self.assertEqual(controls.ratio_slider.value(), 21)
        controls.maximum.setValue(0)
        self.assertEqual(pcfg.drawpanel.qwen_padding, QwenPadding(2.1, 32, 32))
        self.panel.penTool.click()
        self.assertTrue(controls.isHidden())
        self.panel.rectTool.click()
        self.choose(self.rect.menu, 'opencv-tela')
        self.assertTrue(controls.isHidden())

    def test_qwen_rectangle_shares_the_brush_prompt_without_an_image_profile(self) -> None:
        pcfg.module.llm_profiles = []
        key = 'qwen-image-2-1-turbo'
        self.panel.setInpainterOptions(['opencv-tela', key])
        self.choose(self.rect.menu, key)
        self.assertFalse(self.rect.prompt_panel.isHidden())
        self.rect.prompt_edit.insertPlainText('Draw a flower.')
        self.assertEqual(self.brush.prompt_edit.toPlainText(), 'Draw a flower.')
        self.assertEqual(pcfg.module.inpainter, 'lama_large_512px')

    def test_settings_open_the_draw_module_without_changing_run_selection(self) -> None:
        self.choose(self.brush.menu, ('openai', 'image_model', 'draw-image'))
        window = SimpleNamespace(show_module_param_dialog=Mock())
        MainWindow.to_drawing_inpaint_config(window)
        window.show_module_param_dialog.assert_called_once_with('inpainter', 'LLMInpaint')
        self.assertEqual(pcfg.module.inpainter, 'lama_large_512px')

    def test_rectangle_mask_toggle_updates_staged_request_independently_of_run(self) -> None:
        project = self.canvas.imgtrans_proj
        project.inpainted_array = np.full((8, 8, 3), 80, np.uint8)
        project.mask_array = np.zeros((8, 8), np.uint8)
        project.mask_array[3, 3] = 255
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        self.assertTrue(controls.use_mask_checker.isChecked())
        controls.dilate_slider.setValue(0)
        controls.methodComboBox.setCurrentIndex(2)
        controls.methodComboBox.activated.emit(2)
        pcfg.module.inpainter = 'LLMInpaint'
        self.panel.on_end_create_rect(QRectF(1, 1, 5, 5), 0)
        request = self.panel.rect_inpaint_dict
        expected = project.mask_array[1:6, 1:6].copy()
        np.testing.assert_array_equal(request['mask'], expected)
        self.assertTrue(request['use_mask'])
        controls.use_mask_checker.click()
        self.assertFalse(pcfg.drawpanel.rectool_use_mask)
        self.assertFalse(request['use_mask'])
        self.assertFalse(controls.methodComboBox.isEnabled())
        np.testing.assert_array_equal(request['mask'], np.full((5, 5), 255, np.uint8))
        controls.use_mask_checker.click()
        np.testing.assert_array_equal(request['mask'], expected)
        self.assertTrue(controls.methodComboBox.isEnabled())
        self.choose(self.rect.menu, ('openai', 'image_model', 'draw-image'))
        pcfg.module.inpainter = 'opencv-tela'
        self.panel.on_end_create_rect(QRectF(1, 1, 5, 5), 0)
        np.testing.assert_array_equal(self.panel.rect_inpaint_dict['mask'], expected)

    def test_disabled_rectangle_method_explains_how_to_enable_it(self) -> None:
        pcfg.drawpanel.rectool_use_mask = False
        pcfg.drawpanel.rectool_method = 1
        pcfg.drawpanel.recttool_dilate_ksize = 0
        self.panel.set_config(pcfg.drawpanel)
        self.panel.show()
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        combo = controls.methodComboBox
        QTest.mouseClick(combo, Qt.MouseButton.LeftButton)
        self.assertFalse(combo.view().isVisible())
        self.assertEqual(combo.currentIndex(), 1)
        self.assertFalse(controls.dilate_slider.isEnabled())
        position = combo.rect().center()
        self.app.sendEvent(combo, QHelpEvent(QEvent.Type.ToolTip, position, combo.mapToGlobal(position)))
        try:
            self.assertEqual(QToolTip.text(), controls.tr('Enable Use mask to change the mask method and dilation.'))
        finally:
            QToolTip.hideText()
        controls.use_mask_checker.click()
        self.assertTrue(combo.isEnabled())
        self.assertTrue(controls.dilate_slider.isEnabled())
        self.assertEqual(combo.toolTip(), '')
        QTest.mouseClick(combo, Qt.MouseButton.LeftButton)
        self.assertTrue(combo.view().isVisible())
        QTest.keyClick(combo.view(), Qt.Key.Key_Down)
        QTest.keyClick(combo.view(), Qt.Key.Key_Return)
        self.assertEqual(combo.currentIndex(), 2)
        self.assertEqual(pcfg.drawpanel.rectool_method, 2)

    def test_watermark_actions_share_one_method_and_keep_saved_ids(self) -> None:
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        combo = controls.methodComboBox
        combo.setCurrentIndex(combo.findText(controls.tr('Watermark')))
        combo.activated.emit(combo.currentIndex())
        self.assertEqual(pcfg.drawpanel.rectool_method, 7)
        self.assertFalse(controls.erase_all_btn.isHidden())
        for method, collecting in ((5, False), (6, True), (7, False)):
            with self.subTest(method=method):
                action = controls.watermark_action
                action.setCurrentIndex(action.findData(method))
                action.activated.emit(action.currentIndex())
                self.assertEqual(pcfg.drawpanel.rectool_method, method)
                self.assertEqual(controls.sample_options.isHidden(), not collecting)
                self.assertFalse(controls.template_manage_btn.isHidden())
                self.assertEqual(controls.erase_all_btn.isHidden(), method != 7)
                self.panel.set_config(DrawPanelConfig(rectool_method=method))
                self.assertEqual(controls.method(), method)
                self.assertEqual(combo.currentText(), controls.tr('Watermark'))
        self.panel.rectTool.click()
        combo.setCurrentIndex(3)
        combo.activated.emit(3)
        self.assertEqual(pcfg.drawpanel.rectool_method, 3)
        self.assertTrue(controls.watermark_action.isHidden())
        self.assertTrue(controls.template_manage_btn.isHidden())
        project = self.canvas.imgtrans_proj
        background = np.full((16, 16, 3), 255, np.uint8)
        image = background.copy()
        image[4:12, 5:11] = (230, 140, 120)
        with tempfile.TemporaryDirectory() as directory, patch.object(self.canvas, 'updateLayers'):
            project.directory = directory
            project.img_array = image.copy()
            project.inpainted_array = image.copy()
            project.mask_array = np.zeros((16, 16), np.uint8)
            controls.dilate_slider.setValue(0)
            self.panel.on_end_create_rect(QRectF(0, 0, 16, 16), 0)
            self.panel.on_rect_inpaintbtn_clicked()
            np.testing.assert_array_equal(project.inpainted_array, background)
            from ballontranslator.utils.watermark_templates import load_watermark_samples
            self.assertFalse(load_watermark_samples(directory))

    def test_flat_background_rectangle_fills_contours_and_reaches_page_edge(self) -> None:
        project = self.canvas.imgtrans_proj
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        controls.dilate_slider.setValue(0)
        for background in (255, 0, 6, 238):
            with self.subTest(background=background):
                image = np.full((8, 8, 3), background, np.uint8)
                image[4:8, 4:8] = 255 - background
                image[5:7, 5:7] = background  # Closed interior must be masked too.
                project.inpainted_array = image.copy()
                project.mask_array = np.zeros((8, 8), np.uint8)
                project.mask_array[0, 0] = 255
                original_mask = project.mask_array.copy()
                controls.methodComboBox.setCurrentIndex(3)
                controls.methodComboBox.activated.emit(3)
                self.panel.on_end_create_rect(QRectF(2, 2, 10, 10), 0)
                request = self.panel.rect_inpaint_dict
                self.assertEqual(request['inpaint_rect'], [2, 2, 8, 8])
                expected_mask = original_mask.copy()
                expected_mask[4:8, 4:8] = 255
                with patch.object(self.canvas, 'updateLayers'), patch.object(self.panel, 'runInpaint') as worker:
                    self.panel.inpaintRect(request)
                    worker.assert_not_called()
                    np.testing.assert_array_equal(project.inpainted_array, np.full_like(image, background))
                    np.testing.assert_array_equal(project.mask_array, expected_mask)
                    self.canvas.draw_undo_stack.undo()
                    np.testing.assert_array_equal(project.inpainted_array, image)
                    np.testing.assert_array_equal(project.mask_array, original_mask)
                    self.canvas.draw_undo_stack.redo()
                    np.testing.assert_array_equal(project.mask_array, expected_mask)

    def test_color_component_rectangle_masks_colored_artwork_over_grayscale(self) -> None:
        project = self.canvas.imgtrans_proj
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        controls.dilate_slider.setValue(0)
        image = np.tile(np.arange(8, dtype=np.uint8)[None, :, None] * 30, (8, 1, 3))
        image[2:6, 2:6] = (50, 65, 80)
        image[3:5, 3:5] = 90
        project.inpainted_array = image.copy()
        project.mask_array = np.zeros((8, 8), np.uint8)
        controls.methodComboBox.setCurrentIndex(4)
        controls.methodComboBox.activated.emit(4)
        self.panel.on_end_create_rect(QRectF(0, 0, 8, 8), 0)
        request = self.panel.rect_inpaint_dict
        expected = np.zeros((8, 8), np.uint8)
        expected[2:6, 2:6] = 255
        np.testing.assert_array_equal(request['mask'], expected)
        # Dispatch consumes the selection, so adjust the staged mask first.
        controls.dilate_slider.setValue(1)
        self.assertGreater(np.count_nonzero(request['mask']), np.count_nonzero(expected))
        with patch.object(self.panel, 'runInpaint') as run:
            self.panel.inpaintRect(request)
            run.assert_called_once_with(inpaint_dict=request)
        np.testing.assert_array_equal(project.inpainted_array, image)

    def test_sample_collection_with_fill_and_restoration_of_translucent_template(self) -> None:
        from ballontranslator.ui.image_edit import ImageEditMode
        project = self.canvas.imgtrans_proj
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        controls.dilate_slider.setValue(0)
        alpha = np.zeros((14, 14, 1), np.float32)
        alpha[4:10, 5:10] = 0.4
        alpha[5:8, 3:5] = 0.6
        ink = np.array([220, 75, 30], np.float32)

        def compose(background: np.ndarray) -> np.ndarray:
            return np.rint(background * (1 - alpha) + ink * alpha).astype(np.uint8)

        with tempfile.TemporaryDirectory() as directory, patch.object(self.canvas, 'updateLayers'):
            project.directory = directory
            controls.set_method(6)
            controls.on_inpaint_seg_method_changed()
            controls.sample_source.setCurrentIndex(1)
            controls.sample_fill.setChecked(True)
            for background in (0, 255):
                project.img_array = compose(np.full((14, 14, 3), background, np.uint8))
                project.inpainted_array = project.img_array.copy()
                project.mask_array = np.zeros((14, 14), np.uint8)
                self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
                np.testing.assert_array_equal(project.inpainted_array, np.full((14, 14, 3), background, np.uint8))
            from pathlib import Path
            self.assertEqual(len(list((Path(directory) / 'assets' / 'watermark_templates').glob('*.npz'))), 2)
            background = np.repeat(np.indices((14, 14)).sum(axis=0)[..., None] * 8, 3, axis=2).astype(np.uint8)
            composite = compose(background)
            project.inpainted_array = composite.copy()
            project.mask_array = np.zeros((14, 14), np.uint8)
            controls.set_method(5)
            controls.on_inpaint_seg_method_changed()
            self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
            request = self.panel.rect_inpaint_dict
            self.assertIsNotNone(request['template_restored'])
            self.assertGreater(controls.templateComboBox.count(), 1)
            controls.templateComboBox.setCurrentIndex(1)
            self.assertIsNotNone(request['template_restored'])
            with patch.object(self.panel, 'runInpaint') as run:
                self.panel.on_rect_inpaintbtn_clicked()
                run.assert_not_called()
            np.testing.assert_allclose(project.inpainted_array.astype(np.int16), background, atol=2)
            self.canvas.draw_undo_stack.undo()
            np.testing.assert_array_equal(project.inpainted_array, composite)
            self.canvas.draw_undo_stack.redo()
            np.testing.assert_allclose(project.inpainted_array.astype(np.int16), background, atol=2)
            # A saturated background shifts the watermark's observed chroma.
            yellow = np.full((14, 14, 3), (120, 113, 6), np.uint8)
            yellow[7:, :, :] += 26  # Texture with constant chroma and varying luminance.
            composite = compose(yellow)
            project.inpainted_array = composite.copy()
            project.mask_array = np.zeros((14, 14), np.uint8)
            controls.templateComboBox.setCurrentIndex(0)
            self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
            self.assertIsNotNone(self.panel.rect_inpaint_dict['template_restored'])
            self.panel.on_rect_inpaintbtn_clicked()
            np.testing.assert_allclose(project.inpainted_array.astype(np.int16), yellow, atol=2)
            project.inpainted_array = yellow.copy()
            self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
            request = self.panel.rect_inpaint_dict
            self.assertIsNone(request['template_restored'])
            self.assertFalse(request['mask'].any())
            self.panel.on_rect_inpaintbtn_clicked()
            np.testing.assert_array_equal(project.inpainted_array, yellow)
            # A failed match releases the rectangle instead of leaving the canvas busy.
            self.assertIsNone(self.panel.rect_inpaint_dict)
            controls.autoChecker.setChecked(True)
            self.canvas.image_edit_mode = ImageEditMode.RectTool
            with patch.object(self.panel, 'isVisible', return_value=True), \
                    patch.object(self.canvas, 'drawMode', return_value=True):
                self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
            self.assertIsNone(self.panel.rect_inpaint_dict)
            self.assertEqual(self.canvas.image_edit_mode, ImageEditMode.RectTool)
            controls.autoChecker.setChecked(False)
            select_color = lambda mode: controls.template_color_mode.setCurrentIndex(controls.template_color_mode.findData(mode))
            self.assertEqual(controls.template_color_mode.currentData(), 'auto')
            # On a mostly gray page, automatic removes the tint like grayscale;
            # an all-yellow page counts as color.
            project.img_array = np.full((100, 100, 3), 200, np.uint8)
            project.img_array[:14, :14] = composite
            tinted = []
            for mode in ('color', 'grayscale', 'auto'):
                select_color(mode)
                self.assertEqual(pcfg.drawpanel.rectool_template_grayscale, mode)
                project.inpainted_array = composite.copy()
                self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
                self.panel.on_rect_inpaintbtn_clicked()
                tinted.append(bool(np.ptp(project.inpainted_array[5:9, 5:9], axis=2).any()))
            self.assertEqual(tinted, [True, False, False])
            project.img_array = composite.copy()
            project.inpainted_array = composite.copy()
            self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
            self.panel.on_rect_inpaintbtn_clicked()
            np.testing.assert_allclose(project.inpainted_array.astype(np.int16), yellow, atol=2)
            select_color('grayscale')
            project.inpainted_array = composite.copy()
            self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
            restored_mask = self.panel.rect_inpaint_dict['mask'] > 0
            self.panel.on_rect_inpaintbtn_clicked()
            np.testing.assert_array_equal(project.inpainted_array[~restored_mask], composite[~restored_mask])
            self.assertTrue(np.all(np.ptp(project.inpainted_array[restored_mask], axis=1) == 0))
            archive = str(Path(directory) / 'templates.zip')
            with patch('ballontranslator.ui.drawingpanel.QFileDialog.getSaveFileName', return_value=(archive, '')):
                self.panel._export_watermark_templates()
            with tempfile.TemporaryDirectory() as other:
                project.directory = other
                self.panel.clearInpaintItems()
                with patch('ballontranslator.ui.drawingpanel.QFileDialog.getOpenFileName', return_value=(archive, '')):
                    self.panel._import_watermark_templates()
                    self.panel._import_watermark_templates()  # Content-derived names prevent duplicates.
                self.assertEqual(len(list((Path(other) / 'assets' / 'watermark_templates').glob('*.npz'))), 2)
                select_color('color')
                project.inpainted_array = composite.copy()
                project.mask_array = np.zeros((14, 14), np.uint8)
                self.panel.on_end_create_rect(QRectF(0, 0, 14, 14), 0)
                self.assertIsNotNone(self.panel.rect_inpaint_dict['template_restored'])
                self.panel.on_rect_inpaintbtn_clicked()
                np.testing.assert_allclose(project.inpainted_array.astype(np.int16), yellow, atol=2)

    def test_sample_rectangle_collects_on_release_and_cancels_unfinished_drag(self) -> None:
        from qtpy.QtCore import QPointF
        from qtpy.QtGui import QKeySequence, QShortcut
        from qtpy.QtWidgets import QWidget, QHBoxLayout
        from ballontranslator.ui.image_edit import ImageEditMode
        from ballontranslator.utils.watermark_templates import load_watermark_samples

        class SampleWindow(QWidget):
            shortcutEscape = MainWindow.shortcutEscape

        project = self.canvas.imgtrans_proj
        original = np.full((100, 100, 3), 255, np.uint8)
        original[15:30, 15:30] = (230, 140, 120)
        original[60:75, 60:75] = (210, 150, 120)
        window = SampleWindow()
        window.canvas = self.canvas
        window.drawingPanel = self.panel
        layout = QHBoxLayout(window)
        layout.addWidget(self.canvas.gv)
        layout.addWidget(self.panel)
        escape = QShortcut(QKeySequence('Escape'), window)
        escape.activated.connect(window.shortcutEscape)
        with tempfile.TemporaryDirectory() as directory:
            project.directory = directory
            project.img_array = original
            project.inpainted_array = original.copy()
            project.mask_array = np.zeros((100, 100), np.uint8)
            window.resize(850, 600)
            window.show()
            self.canvas.updateCanvas()
            self.canvas.setPaintMode(True)
            self.panel.rectTool.click()
            controls = self.panel.rectPanel
            controls.set_method(6)
            controls.on_inpaint_seg_method_changed()
            self.app.processEvents()
            view = self.canvas.gv
            viewport = view.viewport()

            def drag(start: tuple[int, int], end: tuple[int, int], button=Qt.MouseButton.LeftButton) -> None:
                QTest.mousePress(viewport, button, pos=view.mapFromScene(QPointF(*start)))
                QTest.mouseMove(viewport, view.mapFromScene(QPointF(*end)))
                QTest.mouseRelease(viewport, button, pos=view.mapFromScene(QPointF(*end)))
                self.app.processEvents()

            try:
                self.assertFalse(controls.inpaint_btn.isVisible())
                drag((10, 10), (40, 40))
                self.assertEqual(len(load_watermark_samples(directory)), 1)
                self.assertIsNone(self.panel.rect_inpaint_dict)
                self.assertIsNone(self.panel.inpaint_mask_item.scene())
                self.assertEqual(self.canvas.image_edit_mode, ImageEditMode.RectTool)
                drag((10, 10), (40, 40))
                self.assertEqual(len(load_watermark_samples(directory)), 1)
                drag((50, 50), (90, 90))
                self.assertEqual(len(load_watermark_samples(directory)), 2)
                controls.sample_undo.click()
                self.assertEqual(len(load_watermark_samples(directory)), 1)
                QTest.mouseClick(viewport, Qt.MouseButton.RightButton, pos=view.mapFromScene(QPointF(70, 70)))
                self.assertEqual(len(load_watermark_samples(directory)), 1)
                QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=view.mapFromScene(QPointF(50, 50)))
                QTest.mouseMove(viewport, view.mapFromScene(QPointF(90, 90)))
                QTest.keyClick(view, Qt.Key.Key_Escape)
                QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=view.mapFromScene(QPointF(90, 90)))
                self.app.processEvents()
                self.assertEqual(len(load_watermark_samples(directory)), 1)
                self.assertIsNone(self.panel.rect_inpaint_dict)
                drag((40, 10), (55, 30))  # No watermark: no sample or locked selection.
                self.assertEqual(len(load_watermark_samples(directory)), 1)
                self.assertIsNone(self.panel.rect_inpaint_dict)
                drag((50, 50), (90, 90))
                self.assertEqual(len(load_watermark_samples(directory)), 2)
                self.assertIsNone(self.panel.rect_inpaint_dict)
                np.testing.assert_array_equal(project.inpainted_array, original)
                self.assertFalse(project.mask_array.any())

                # Recollecting an already stored mark can still fill the page;
                # the page edit must not take ownership of the existing sample.
                controls.sample_fill.setChecked(True)
                self.assertTrue(controls.sample_fill.isEnabled())
                drag((10, 10), (40, 40))
                self.assertEqual(len(load_watermark_samples(directory)), 2)
                self.assertTrue(np.all(project.inpainted_array[15:30, 15:30] == 255))
                self.assertTrue(project.mask_array[15:30, 15:30].all())
                filled = project.inpainted_array.copy()
                history = SimpleNamespace(drawingPanel=self.panel, canvas=self.canvas,
                                          st_manager=SimpleNamespace(formatpanel=Mock()))
                drag((10, 10), (40, 40), Qt.MouseButton.RightButton)
                np.testing.assert_array_equal(project.inpainted_array, original)
                self.assertFalse(project.mask_array.any())
                self.assertEqual(len(load_watermark_samples(directory)), 2)
                # Commands pushed within one clock tick must still be ordered.
                orders = [stack.command(index).order for stack in (self.panel.sample_undo_stack, self.canvas.draw_undo_stack)
                          for index in range(stack.count())]
                self.assertEqual(len(set(orders)), len(orders))
                MainWindow.on_undo(history)
                np.testing.assert_array_equal(project.inpainted_array, filled)
                self.assertTrue(project.mask_array.any())
                MainWindow.on_undo(history)
                np.testing.assert_array_equal(project.inpainted_array, original)
                self.assertFalse(project.mask_array.any())
                self.assertEqual(len(load_watermark_samples(directory)), 2)
            finally:
                self.panel.setParent(None)
                view.setParent(None)
                window.close()
                window.deleteLater()

    def test_sample_background_uses_border_uniformity(self) -> None:
        from ballontranslator.utils.watermark_templates import load_watermark_samples

        project = self.canvas.imgtrans_proj
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        with tempfile.TemporaryDirectory() as directory:
            project.directory = directory
            controls.set_method(6)
            controls.on_inpaint_seg_method_changed()
            controls.dilate_slider.setValue(0)
            for level in (0, 255):
                # A nearly flat background surrounds a colored mark and a neutral
                # antialias fringe. Sparse edge compression artifacts are harmless.
                image = np.full((40, 40, 3), level, np.uint8)
                image[8:32, 8:32] = 32 if level == 0 else 230
                image[10:30, 10:30] = (95, 32, 27) if level == 0 else (245, 215, 210)
                image[0, 8:14] = 20 if level == 0 else 235
                project.img_array = image
                project.inpainted_array = image.copy()
                project.mask_array = np.zeros((40, 40), np.uint8)
                self.panel.on_end_create_rect(QRectF(0, 0, 40, 40), 0)
                self.assertTrue(any(np.array_equal(sample.background, np.full(3, level, np.uint8))
                                    for sample in load_watermark_samples(directory)))
            textured = np.repeat(np.where(np.indices((40, 40)).sum(axis=0) % 2 == 0, 0, 255)[..., None], 3, axis=2).astype(np.uint8)
            textured[10:30, 10:30] = (245, 215, 210)
            project.img_array = textured
            project.inpainted_array = textured.copy()
            controls.sample_fill.setChecked(True)
            self.panel.on_end_create_rect(QRectF(0, 0, 40, 40), 0)
            self.assertTrue(any(sample.background is None for sample in load_watermark_samples(directory)))
            self.assertTrue(controls.sample_fill.isEnabled())
            np.testing.assert_array_equal(project.inpainted_array, textured)
            self.assertFalse(project.mask_array.any())

    def test_collect_sample_from_original_and_undo_redo(self) -> None:
        from ballontranslator.utils.watermark_templates import load_watermark_samples, load_watermark_management

        project = self.canvas.imgtrans_proj
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        original = np.full((16, 16, 3), 255, np.uint8)
        original[4:12, 5:11] = (230, 140, 120)
        blank = np.full_like(original, 255)
        with tempfile.TemporaryDirectory() as directory, patch.object(self.canvas, 'updateLayers'):
            project.directory = directory
            project.img_array = original
            project.inpainted_array = blank.copy()
            project.mask_array = np.zeros((16, 16), np.uint8)
            controls.set_method(6)
            controls.on_inpaint_seg_method_changed()
            controls.dilate_slider.setValue(0)
            controls.autoChecker.setChecked(True)
            controls.sample_group.setEditText('Rabbit')
            self.panel.on_end_create_rect(QRectF(0, 0, 16, 16), 0)
            samples = load_watermark_samples(directory)
            self.assertEqual(len(samples), 1)
            self.assertEqual(load_watermark_management(directory)[samples[0].name]['group'], 'Rabbit')
            np.testing.assert_array_equal(project.inpainted_array, blank)
            self.assertFalse(project.mask_array.any())
            self.assertFalse(self.canvas.draw_change_unsaved())
            controls.sample_undo.click()
            self.assertFalse(load_watermark_samples(directory))
            window = SimpleNamespace(drawingPanel=self.panel, canvas=self.canvas,
                                     st_manager=SimpleNamespace(formatpanel=Mock()))
            MainWindow.on_redo(window)
            self.assertEqual(len(load_watermark_samples(directory)), 1)
            self.assertEqual(load_watermark_management(directory)[samples[0].name]['group'], 'Rabbit')
            # Page navigation clears the image history, while sample history survives.
            second = original.copy()
            second[4:12, 5:11] = (215, 130, 100)
            self.canvas.clear_undostack(update_saved_step=True)
            project.img_array = second
            project.inpainted_array = blank.copy()
            self.panel.handle_page_changed()
            self.panel.on_end_create_rect(QRectF(0, 0, 16, 16), 0)
            self.assertEqual(len(load_watermark_samples(directory)), 2)
            MainWindow.on_undo(window)
            self.assertEqual(len(load_watermark_samples(directory)), 1)
            self.assertTrue(controls.sample_undo.isEnabled())
            controls.sample_undo.click()
            self.assertFalse(load_watermark_samples(directory))
            self.assertFalse(controls.sample_undo.isEnabled())
            MainWindow.on_redo(window)
            MainWindow.on_redo(window)
            self.assertEqual(len(load_watermark_samples(directory)), 2)
            np.testing.assert_array_equal(project.inpainted_array, blank)
            with tempfile.TemporaryDirectory() as other_directory:
                project.directory = other_directory
                self.panel.handle_page_changed()
                self.assertFalse(controls.sample_undo.isEnabled())
                self.assertEqual(len(load_watermark_samples(directory)), 2)

    def test_collection_ctrl_z_through_titlebar_action(self) -> None:
        from qtpy.QtWidgets import QMainWindow, QVBoxLayout, QWidget
        from ballontranslator.ui.mainwindowbars import TitleBar
        from ballontranslator.utils.watermark_templates import load_watermark_samples

        class HistoryWindow(QMainWindow):
            on_undo = MainWindow.on_undo
            on_redo = MainWindow.on_redo

        project = self.canvas.imgtrans_proj
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        composite = np.full((16, 16, 3), 255, np.uint8)
        composite[4:12, 5:11] = (230, 140, 120)
        with tempfile.TemporaryDirectory() as directory:
            project.directory = directory
            project.img_array = composite.copy()
            project.inpainted_array = composite.copy()
            project.mask_array = np.zeros((16, 16), np.uint8)
            controls.set_method(6)
            controls.on_inpaint_seg_method_changed()
            self.panel.on_end_create_rect(QRectF(0, 0, 16, 16), 0)
            window = HistoryWindow()
            window.drawingPanel = self.panel
            window.canvas = self.canvas
            window.st_manager = SimpleNamespace(formatpanel=Mock())
            body = QWidget(window)
            layout = QVBoxLayout(body)
            titlebar = TitleBar(window)
            titlebar.undo_trigger.connect(window.on_undo)
            titlebar.redo_trigger.connect(window.on_redo)
            layout.addWidget(titlebar)
            layout.addWidget(self.canvas.gv)
            window.setCentralWidget(body)
            try:
                window.show()
                window.activateWindow()
                self.canvas.gv.setFocus()
                self.app.processEvents()
                QTest.keyClick(self.canvas.gv, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
                self.app.processEvents()
                self.assertFalse(load_watermark_samples(directory))
            finally:
                self.canvas.gv.hide()
                self.canvas.gv.setParent(None)
                window.close()
                window.deleteLater()

    def test_collect_sample_and_fill_share_single_undo(self) -> None:
        from ballontranslator.utils.watermark_templates import load_watermark_samples

        project = self.canvas.imgtrans_proj
        self.panel.rectTool.click()
        controls = self.panel.rectPanel
        composite = np.full((16, 16, 3), 255, np.uint8)
        composite[4:12, 5:11] = (230, 140, 120)
        with tempfile.TemporaryDirectory() as directory, patch.object(self.canvas, 'updateLayers'):
            project.directory = directory
            project.img_array = composite.copy()
            project.inpainted_array = composite.copy()
            project.mask_array = np.zeros((16, 16), np.uint8)
            controls.set_method(6)
            controls.on_inpaint_seg_method_changed()
            controls.dilate_slider.setValue(0)
            controls.sample_fill.setChecked(True)
            self.panel.on_end_create_rect(QRectF(0, 0, 16, 16), 0)
            self.assertEqual(self.canvas.draw_undo_stack.count(), 1)
            self.assertEqual(len(load_watermark_samples(directory)), 1)
            self.assertTrue(np.all(project.inpainted_array == 255))
            self.assertTrue(project.mask_array.any())
            window = SimpleNamespace(drawingPanel=self.panel, canvas=self.canvas,
                                     st_manager=SimpleNamespace(formatpanel=Mock()))
            MainWindow.on_undo(window)
            self.assertFalse(load_watermark_samples(directory))
            self.assertFalse(project.mask_array.any())
            np.testing.assert_array_equal(project.inpainted_array, composite)
            MainWindow.on_redo(window)
            self.assertEqual(len(load_watermark_samples(directory)), 1)
            self.assertTrue(np.all(project.inpainted_array == 255))

    def test_watermark_estimated_from_unknown_backgrounds(self) -> None:
        from ballontranslator.utils.watermark_templates import (
            collect_watermark_sample, load_watermark_templates, restore_watermark,
            export_watermark_samples, import_watermark_samples, load_watermark_samples,
        )
        mask = np.zeros((20, 20), np.uint8)
        mask[3:17, 4:16] = 255
        alpha = (mask[..., None] > 0).astype(np.float32) * .4
        ink = np.array([220, 75, 30], np.float32)

        def compose(background: np.ndarray) -> np.ndarray:
            return np.rint(background * (1 - alpha) + ink * alpha).astype(np.uint8)

        rows, cols = np.indices(mask.shape)
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as imported:
            white = np.full((20, 20, 3), 255, np.uint8)
            self.assertTrue(collect_watermark_sample(directory, compose(white), white[0, 0], mask))
            for index in range(4):
                gray = np.where((rows + cols + index) % 4 < 2, 0, 145 + index * 10).astype(np.uint8)
                background = np.repeat(gray[..., None], 3, axis=2)
                self.assertTrue(collect_watermark_sample(directory, compose(background), None, mask))
            count, templates = load_watermark_templates(directory)
            self.assertEqual(count, 5)
            self.assertEqual(len(templates), 1)
            template = templates[0]
            self.assertIsNotNone(template.confidence)
            np.testing.assert_allclose(template.transmission[template.mask], .6, atol=.02)
            gray = np.repeat(((rows + cols) * 6)[..., None], 3, axis=2).astype(np.uint8)
            result = restore_watermark(compose(gray), templates)
            self.assertIsNotNone(result)
            np.testing.assert_allclose(result[1], gray, atol=2)
            archive = os.path.join(directory, 'samples.zip')
            self.assertEqual(export_watermark_samples(directory, archive), 5)
            self.assertEqual(import_watermark_samples(imported, archive), 5)
            self.assertEqual(sum(sample.background is None for sample in load_watermark_samples(imported)), 4)
            black = np.zeros_like(white)
            self.assertTrue(collect_watermark_sample(directory, compose(black), black[0, 0], mask))
            _, templates = load_watermark_templates(directory)
            self.assertEqual(len(templates), 1)
            self.assertIsNone(templates[0].confidence)

        with tempfile.TemporaryDirectory() as directory:
            reference = np.full((20, 20, 3), 255, np.uint8)
            self.assertTrue(collect_watermark_sample(directory, compose(reference), reference[0, 0], mask))
            for level in (140, 170, 200):
                background = np.repeat(np.full((20, 20, 1), level, np.uint8), 3, axis=2)
                self.assertTrue(collect_watermark_sample(directory, compose(background), None, mask))
            self.assertFalse(load_watermark_templates(directory)[1])

    def test_artwork_recorded_as_flat_background_is_flagged_and_shown(self) -> None:
        from qtpy.QtCore import Qt
        from ballontranslator.ui.watermark_manager_dialog import WatermarkManagerDialog
        from ballontranslator.utils.watermark_templates import (
            analyze_watermark_samples, prepare_watermark_sample, save_watermark_sample,
        )

        alpha = np.zeros((20, 20, 1), np.float32)
        alpha[3:17, 3:17] = .5
        alpha[6:14, 8:12] = .8
        ink = np.float32((230, 120, 170))

        def sample(level: int, band: bool = False, noise: int = 0):
            background = np.full((20, 20, 3), level, np.float32)
            if band:
                # Light screentone crossing a corner of a black panel.
                background[11:, :9] = 150
            image = background * (1 - alpha) + ink * alpha + noise
            return prepare_watermark_sample(np.clip(np.rint(image), 0, 255).astype(np.uint8),
                                            np.full(3, level, np.uint8), np.full((20, 20), 255, np.uint8))

        clean_black, stained_black = sample(0), sample(0, band=True)
        samples = [sample(255), sample(255, noise=-2), clean_black, stained_black]
        variants = analyze_watermark_samples(samples, {})
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0].deviating, (stained_black.name,))
        with tempfile.TemporaryDirectory() as directory:
            for entry in samples:
                self.assertTrue(save_watermark_sample(directory, entry))
            dialog = WatermarkManagerDialog(directory)
            try:
                texts = {dialog.sample_list.item(row).data(Qt.ItemDataRole.UserRole): dialog.sample_list.item(row).text()
                         for row in range(dialog.sample_list.count())}
                self.assertIn('Mismatch', texts[stained_black.name])
                self.assertNotIn('Mismatch', texts[clean_black.name])
                self.assertIn('Mismatch', dialog.detail_status.text())
            finally:
                dialog.deleteLater()

    def test_watermark_variants_split_subpixel_phases_and_named_groups_borrow(self) -> None:
        import cv2
        from ballontranslator.utils.watermark_templates import (
            analyze_watermark_samples, build_watermark_templates, prepare_watermark_sample,
            set_watermark_group_merged, merged_watermark_groups, watermark_group_names,
            save_watermark_sample, save_watermark_management, load_watermark_management,
            export_watermark_samples, import_watermark_samples, load_watermark_templates,
        )

        def sample(shift: float, level: int, ink=(230, 120, 170)):
            # Thin strokes resampled at a half-pixel offset align only loosely,
            # like a watermark stamped on pages scaled by different amounts.
            pattern = np.zeros((80, 80), np.float32)
            for start in range(6, 74, 8):
                pattern[6:-6, start:start + 3] = 1
                pattern[start:start + 3, 6:-6] = 1
            pattern = cv2.warpAffine(pattern, np.float32([[1, 0, shift * 4], [0, 1, shift * 4]]), (80, 80))
            alpha = cv2.resize(pattern, (20, 20), interpolation=cv2.INTER_AREA)[..., None] * .5
            image = np.rint(np.full((20, 20, 3), level, np.float32) * (1 - alpha) + np.float32(ink) * alpha)
            return prepare_watermark_sample(image.astype(np.uint8), np.full(3, level, np.uint8),
                                            np.full((20, 20), 255, np.uint8))

        exact = [sample(0, 255), sample(0, 0)]
        shifted = [sample(.5, 255), sample(.5, 250)]
        other = [sample(0, 255, (40, 200, 90)), sample(0, 0, (40, 200, 90))]
        variants = analyze_watermark_samples(exact + shifted + other, {})
        self.assertEqual([len(variant.samples) for variant in variants], [2, 2, 2])
        self.assertEqual(variants[0].kind, variants[1].kind)
        self.assertNotEqual(variants[0].kind, variants[2].kind)
        restorable = {variant.samples[0].name: variant.template for variant in variants}
        self.assertEqual(set(restorable[exact[0].name].sources), {sample.name for sample in exact})
        self.assertIsNone(restorable[shifted[0].name])
        # A named group asserts one mark, so the low-contrast variant borrows
        # the dark sample of its sibling while keeping its own pixel grid.
        management = {sample.name: {'group': 'Rabbit', 'enabled': True} for sample in exact + shifted}
        variants = analyze_watermark_samples(exact + shifted + other, management)
        named = [variant for variant in variants if variant.group == 'Rabbit']
        self.assertEqual([variant.template.label for variant in named], ['Rabbit #1', 'Rabbit #2'])
        borrowed = next(variant.template for variant in named if variant.samples[0].name in {sample.name for sample in shifted})
        self.assertIn(exact[1].name, borrowed.sources)
        self.assertEqual(len(build_watermark_templates(exact + shifted + other, management)), 3)
        # Merging fits the whole named group as one template.
        set_watermark_group_merged(management, 'Rabbit', True)
        named = [variant for variant in analyze_watermark_samples(exact + shifted + other, management)
                 if variant.group == 'Rabbit']
        self.assertEqual(len(named), 1)
        self.assertEqual(len(named[0].samples), 4)
        self.assertEqual(named[0].template.label, 'Rabbit')
        self.assertIn(exact[1].name, named[0].template.sources)
        self.assertEqual(len(build_watermark_templates(exact + shifted + other, management)), 2)
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as imported:
            for entry in exact + shifted:
                self.assertTrue(save_watermark_sample(directory, entry))
            save_watermark_management(directory, management)
            stored = load_watermark_management(directory)
            self.assertEqual(merged_watermark_groups(stored), {'Rabbit'})
            self.assertEqual(watermark_group_names(stored), ['Rabbit'])
            archive = os.path.join(directory, 'samples.zip')
            self.assertEqual(export_watermark_samples(directory, archive), 4)
            self.assertEqual(import_watermark_samples(imported, archive), 4)
            self.assertEqual(merged_watermark_groups(load_watermark_management(imported)), {'Rabbit'})
            self.assertEqual(len(load_watermark_templates(imported)[1]), 1)

    @staticmethod
    def _stamped(level: np.ndarray, degrees: float, scale: float, ink: tuple[int, int, int]) -> np.ndarray:
        """Render a 30% mark rotated at high resolution, so its borders are truly antialiased."""
        import cv2
        size, detail = level.shape[0], 6
        mark = np.zeros((size * detail, size * detail), np.float32)
        middle = size * detail // 2
        cv2.rectangle(mark, (middle - 150, middle - 84), (middle + 150, middle + 84), 1, 18)
        cv2.line(mark, (middle - 100, middle + 50), (middle - 20, middle - 50), 1, 24)
        cv2.circle(mark, (middle + 70, middle), 36, 1, -1)
        matrix = cv2.getRotationMatrix2D((middle, middle), -degrees, scale)
        mark = cv2.warpAffine(mark, matrix, mark.shape[::-1])
        alpha = cv2.resize(mark, (size, size), interpolation=cv2.INTER_AREA)[..., None] * .3
        return np.rint(level * (1 - alpha) + np.float32(ink) * alpha).astype(np.uint8)

    def _artwork(self) -> np.ndarray:
        """Screentone, strokes and flat areas."""
        import cv2
        page = np.full((100, 100, 3), 235, np.uint8)
        page[::3, ::3] = 90
        cv2.line(page, (0, 80), (99, 30), (10, 10, 10), 3)
        cv2.rectangle(page, (60, 60), (99, 99), (255, 255, 255), -1)
        return page

    def test_transformed_marks_are_found_only_when_requested_and_never_in_bare_artwork(self) -> None:
        from ballontranslator.utils.watermark_matching import match_watermark_contours
        from ballontranslator.utils.watermark_templates import (
            build_watermark_templates, prepare_watermark_sample, restore_watermark,
        )
        artwork = self._artwork()
        for ink, grayscale in (((230, 60, 120), False), ((0, 0, 0), True)):
            with self.subTest(grayscale=grayscale):
                samples = []
                for level in ((255, 0) if not grayscale else (255, 130)):
                    flat = np.full_like(artwork, level)
                    image = self._stamped(flat, 0, 1, ink)
                    mark = np.abs(image.astype(int) - level).max(axis=2) > 3
                    background = np.full(3, level, np.uint8)
                    # Text-like gray marks are only accepted on request.
                    if grayscale:
                        self.assertIsNone(prepare_watermark_sample(image, background, mark * np.uint8(255)))
                        self.assertIsNone(prepare_watermark_sample(image, None, mark * np.uint8(255), grayscale=True))
                    samples.append(prepare_watermark_sample(image, background, mark * np.uint8(255), grayscale=grayscale))
                    self.assertEqual(samples[-1].colored, not grayscale)
                templates = build_watermark_templates(samples, {})
                self.assertEqual(len(templates), 1)
                # Rotated and resized gray marks may fall below their stricter threshold.
                cases = [(0, 1, False), (17, 1, True)] + ([] if grayscale else [(-9, 1.2, True)])
                for degrees, scale, transform in cases:
                    page = self._stamped(artwork, degrees, scale, ink)
                    match = match_watermark_contours(page, templates, transform=transform)
                    self.assertIsNotNone(match)
                    self.assertAlmostEqual(match.placement.degrees, degrees, delta=1.5)
                    restored, _ = match.placed.restore(page, match.position)
                    before = np.abs(page.astype(int) - artwork).sum()
                    self.assertLess(np.abs(restored.astype(int) - artwork).sum(), before * .3)
                self.assertIsNone(match_watermark_contours(artwork, templates, transform=True))
                self.assertIsNone(match_watermark_contours(page, templates, transform=True, stopped=lambda: True))
                if grayscale:
                    self.assertIsNone(restore_watermark(page, templates))

    def test_template_search_runs_off_thread_and_only_after_the_regular_match_failed(self) -> None:
        import time
        from ballontranslator.ui.image_edit import ImageEditMode
        from ballontranslator.utils.watermark_templates import collect_watermark_sample
        artwork = self._artwork()
        rotated = self._stamped(artwork, 15, 1, (230, 60, 120))
        project = self.canvas.imgtrans_proj
        controls = self.panel.rectPanel

        def wait() -> None:
            deadline = time.monotonic() + 20
            while self.panel._template_search is not None and time.monotonic() < deadline:
                self.app.processEvents()
            self.assertIsNone(self.panel._template_search)

        with tempfile.TemporaryDirectory() as directory:
            for level in (255, 0):
                image = self._stamped(np.full_like(artwork, level), 0, 1, (230, 60, 120))
                mark = np.abs(image.astype(int) - level).max(axis=2) > 3
                self.assertTrue(collect_watermark_sample(directory, image, np.full(3, level, np.uint8), mark * np.uint8(255)))
            project.directory = directory
            project.img_array = rotated
            project.inpainted_array = rotated.copy()
            project.mask_array = np.zeros((100, 100), np.uint8)
            self.panel.rectTool.click()
            controls.set_method(5)
            controls.autoChecker.setChecked(True)
            # Off by default: the mismatch is reported at once, as before.
            self.assertFalse(controls.template_transform_checker.isChecked())
            self.panel.on_end_create_rect(QRectF(0, 0, 100, 100), 0)
            self.assertIsNone(self.panel._template_search)
            np.testing.assert_array_equal(project.inpainted_array, rotated)
            controls.template_transform_checker.setChecked(True)
            # A canceled search must not edit the page later.
            self.panel.on_end_create_rect(QRectF(0, 0, 100, 100), 0)
            stop = self.panel._template_search.stop
            self.panel.clearInpaintItems()
            self.assertTrue(stop.is_set())
            wait()
            np.testing.assert_array_equal(project.inpainted_array, rotated)
            self.panel.on_end_create_rect(QRectF(0, 0, 100, 100), 0)
            self.assertIsNotNone(self.panel._template_search)
            with patch.object(self.panel, 'isVisible', return_value=True), patch.object(self.canvas, 'drawMode', return_value=True):
                wait()
            before = np.abs(rotated.astype(int) - artwork).sum()
            self.assertLess(np.abs(project.inpainted_array.astype(int) - artwork).sum(), before * .3)
            self.assertEqual(self.canvas.image_edit_mode, ImageEditMode.RectTool)
            self.assertRegex(controls.template_status.text(), r'Rotation 1[45]\.\d°')
            self.canvas.undo()
            np.testing.assert_array_equal(project.inpainted_array, rotated)

    def test_mark_on_a_colored_page_is_found_beside_thin_lines(self) -> None:
        from ballontranslator.utils.watermark_templates import (
            build_watermark_templates, prepare_watermark_sample, restore_watermark,
        )
        ink = (230, 60, 120)
        samples = []
        for level in (255, 0):
            image = self._stamped(np.full((100, 100, 3), level, np.uint8), 0, 1, ink)
            mark = np.abs(image.astype(int) - level).max(axis=2) > 3
            samples.append(prepare_watermark_sample(image, np.full(3, level, np.uint8), mark * np.uint8(255)))
        templates = build_watermark_templates(samples, {})
        page = np.full((100, 100, 3), (242, 157, 213), np.uint8)
        self.assertIsNone(restore_watermark(page, templates))
        # Lines beside the mark shift the average color of its surroundings.
        for row in range(4, 100, 8):
            page[row:row + 2, :22] = page[row:row + 2, 78:] = (150, 215, 225)
        self.assertIsNone(restore_watermark(page, templates))
        stamped = self._stamped(page, 0, 1, ink)
        name, restored, _ = restore_watermark(stamped, templates)
        self.assertEqual(name, templates[0].name)
        np.testing.assert_allclose(restored.astype(int), page, atol=4)

    def test_erase_watermark_fills_flat_areas_and_restores_artwork(self) -> None:
        from ballontranslator.utils.watermark_templates import collect_watermark_sample
        ink = (230, 60, 120)
        flat = np.full((100, 100, 3), 255, np.uint8)
        flat[4:10, 10:60:4] = 0  # Lettering beside the mark must survive.
        artwork = self._artwork()
        project = self.canvas.imgtrans_proj
        controls = self.panel.rectPanel
        retry = controls.erase_retry_btn
        stack = self.canvas.draw_undo_stack

        def erase(page: np.ndarray) -> np.ndarray:
            project.img_array = page
            project.inpainted_array = page.copy()
            project.mask_array = np.zeros((100, 100), np.uint8)
            self.panel.on_end_create_rect(QRectF(0, 0, 100, 100), 0)
            return project.inpainted_array

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(self.panel, 'isVisible', return_value=True), \
                patch.object(self.canvas, 'drawMode', return_value=True):
            project.directory = directory
            self.panel.rectTool.click()
            controls.set_method(7)
            controls.template_color_mode.setCurrentIndex(controls.template_color_mode.findData('color'))
            controls.autoChecker.setChecked(True)
            # Flat areas need no template; there is nothing to switch to.
            np.testing.assert_array_equal(erase(self._stamped(flat, 0, 1, ink)), flat)
            self.assertFalse(retry.isEnabled())
            stamped = self._stamped(artwork, 0, 1, ink)
            np.testing.assert_array_equal(erase(stamped), stamped)
            self.assertEqual(stack.count(), 1)

            for level in (255, 0):
                image = self._stamped(np.full_like(flat, level), 0, 1, ink)
                mark = np.abs(image.astype(int) - level).max(axis=2) > 3
                self.assertTrue(collect_watermark_sample(directory, image, np.full(3, level, np.uint8), mark * np.uint8(255)))
            self.panel._watermark_changed()
            np.testing.assert_array_equal(erase(self._stamped(flat, 0, 1, ink)), flat)
            self.assertIn('background fill', controls.template_status.text())
            restored = erase(stamped).copy()
            self.assertIn('template restoration', controls.template_status.text())
            before = np.abs(stamped.astype(int) - artwork).sum()
            self.assertLess(np.abs(restored.astype(int) - artwork).sum(), before * .1)
            # Compression noise is cleaned from the paper but not from a line.
            import cv2
            lined = np.full_like(flat, 255)
            cv2.line(lined, (0, 20), (99, 75), (0, 0, 0), 2)
            encoded = cv2.imencode('.jpg', self._stamped(lined, 0, 1, ink), [cv2.IMWRITE_JPEG_QUALITY, 92])[1]
            encoded = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
            controls.template_color_mode.setCurrentIndex(controls.template_color_mode.findData('grayscale'))
            with patch('ballontranslator.ui.drawingpanel._clean_restored_background',
                       side_effect=lambda image, mark: (image, np.zeros_like(mark))):
                noisy = erase(encoded).copy()
            erase(encoded)
            controls.template_color_mode.setCurrentIndex(controls.template_color_mode.findData('color'))
            self.assertIn('template restoration', controls.template_status.text())
            far = cv2.erode((lined.min(axis=2) == 255).astype(np.uint8), np.ones((17, 17), np.uint8)) > 0
            far[:22] = far[-22:] = far[:, :16] = far[:, -16:] = False
            specks = np.count_nonzero(project.inpainted_array[far] != 255)
            self.assertLess(specks, np.count_nonzero(noisy[far] != 255) * .25)
            self.assertLess(project.inpainted_array[lined.max(axis=2) == 0].max(), 70)
            changed = np.any(project.inpainted_array != project.img_array, axis=2)
            self.assertFalse(np.any(changed & (project.mask_array == 0)))
            # Sparse faint dots around the mark are artwork too.
            dotted = np.full_like(flat, 255)
            dotted[::9, ::9] = 225
            erase(self._stamped(dotted, 0, 1, ink))
            self.assertIn('template restoration', controls.template_status.text())
            self.assertLessEqual(np.abs(project.inpainted_array.astype(int) - dotted).max(), 6)
            restored = erase(stamped).copy()
            # Retrying replaces the last step in both directions.
            count = stack.count()
            retry.click()
            self.assertIn('background fill', controls.template_status.text())
            self.assertFalse(np.array_equal(project.inpainted_array, restored))
            retry.click()
            np.testing.assert_array_equal(project.inpainted_array, restored)
            self.assertEqual(stack.count(), count)
            self.canvas.undo()
            np.testing.assert_array_equal(project.inpainted_array, stamped)
            # Only the latest page edit may be replaced.
            self.assertFalse(retry.isEnabled())
            erase(stamped)
            self.assertTrue(retry.isEnabled())
            self.panel.on_end_create_rect(QRectF(0, 0, 10, 10), 1)
            self.assertFalse(retry.isEnabled())
            # A staged rectangle switches its preview without editing the page.
            controls.autoChecker.setChecked(False)
            erase(stamped)
            count = stack.count()
            retry.click()
            self.assertEqual(self.panel.rect_inpaint_dict['erase_choice'], 'fill')
            np.testing.assert_array_equal(project.inpainted_array, stamped)
            self.assertEqual(stack.count(), count)

    @staticmethod
    def _outlined_mark() -> np.ndarray:
        """Coverage of a half opaque outlined letter whose inside is clear."""
        coverage = np.zeros((60, 80, 1), np.float32)
        coverage[15:45, 20:60] = .5
        coverage[19:41, 24:56] = 0
        return coverage

    def test_outlined_mark_keeps_artwork_inside_and_measures_its_opacity(self) -> None:
        from ballontranslator.utils.watermark_templates import (
            analyze_watermark_samples, build_watermark_templates, estimate_watermark_opacity, prepare_watermark_sample,
        )
        coverage = self._outlined_mark()
        ink = np.float32((240, 130, 130))
        rng = np.random.default_rng(3)

        def stamp(page: np.ndarray) -> np.ndarray:
            return np.rint(page * (1 - coverage) + coverage * ink).astype(np.uint8)

        # Collected masks include the inside. Selections also differ in size.
        mask = np.zeros((60, 80), np.uint8)
        mask[15:45, 20:60] = 255
        samples = [prepare_watermark_sample(stamp(np.full((60, 80, 3), 255, np.float32)), np.full(3, 255, np.uint8), mask)]
        for index in range(20):
            page = np.repeat(np.where(rng.random((60, 80, 1)) < .3, 0, 255), 3, axis=2).astype(np.float32)
            taller = mask.copy()
            taller[15 - index % 5:45] |= taller[15:16]
            samples.append(prepare_watermark_sample(stamp(page), None, taller))
        management = {sample.name: {'group': 'Letter', 'enabled': True} for sample in samples}
        self.assertAlmostEqual(estimate_watermark_opacity(analyze_watermark_samples(samples, management)).value, 50, delta=1.5)
        template, = build_watermark_templates(samples, management)
        artwork = np.repeat(rng.integers(0, 256, (60, 80, 1)), 3, axis=2).astype(np.float32)
        top = 15 - (template.mask.shape[0] - 30)
        restored, changed = template.restore(stamp(artwork), (20, top))
        self.assertFalse(changed[19:41, 24:56].any())
        self.assertLess(np.abs(restored.astype(int) - artwork).max(), 8)

    def test_fixed_mark_is_measured_from_all_pages_and_replaces_earlier_samples(self) -> None:
        import time
        from ballontranslator.utils.io_utils import imwrite
        from ballontranslator.utils.watermark_templates import (
            collect_watermark_sample, load_watermark_management, load_watermark_samples, load_watermark_templates,
            save_watermark_management, watermark_group_opacity,
        )
        coverage = self._outlined_mark()
        ink = np.float32((240, 130, 130))
        rng = np.random.default_rng(5)

        def stamp(page: np.ndarray) -> np.ndarray:
            return np.rint(page * (1 - coverage) + coverage * ink).astype(np.uint8)

        def artwork() -> np.ndarray:
            return np.repeat(np.where(rng.random((60, 80, 1)) < .3, 0, 255), 3, axis=2).astype(np.float32)

        project = self.canvas.imgtrans_proj
        controls = self.panel.rectPanel

        def scan(pages: list[np.ndarray]) -> str:
            project.pages = {}
            for index, page in enumerate(pages):
                name = f'{index:03d}.png'
                imwrite(os.path.join(project.directory, name), page, ext='.png')
                project.pages[name] = []
            project.img_array = pages[0]
            project.inpainted_array = pages[0].copy()
            project.mask_array = np.zeros(pages[0].shape[:2], np.uint8)
            self.panel.on_end_create_rect(QRectF(5, 5, 70, 50), 0)
            deadline = time.monotonic() + 30
            while self.panel._page_scan is not None and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(.01)
            self.assertIsNone(self.panel._page_scan)
            return controls.template_status.text()

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(self.panel, 'isVisible', return_value=True), \
                patch.object(self.canvas, 'drawMode', return_value=True):
            project.directory = directory
            self.panel.rectTool.click()
            controls.set_method(6)
            controls.sample_all_pages.setChecked(True)
            # A sample of the same mark with a wrong manual opacity, and one of another mark.
            mask = np.zeros((60, 80), np.uint8)
            mask[15:45, 20:60] = 255
            flat = np.full((60, 80, 3), 255, np.float32)
            collect_watermark_sample(directory, stamp(flat), np.full(3, 255, np.uint8), mask)
            earlier = load_watermark_samples(directory)[0].name
            other_page = np.full((60, 80, 3), 255, np.uint8)
            other_page[20:32, 20:32] = (40, 160, 90)
            collect_watermark_sample(directory, other_page, np.full(3, 255, np.uint8), (other_page[..., 0] < 255).astype(np.uint8) * 255)
            other = next(sample.name for sample in load_watermark_samples(directory) if sample.name != earlier)
            original = {earlier: {'group': 'Letter', 'enabled': True}, '__groups__': {'Letter': {'opacity': 27}}}
            save_watermark_management(directory, original)

            self.assertIn('Too few pages', scan([stamp(artwork()) for _ in range(4)]))
            self.assertIn('No colored watermark', scan([artwork().astype(np.uint8) for _ in range(4)]))
            self.assertEqual(len(load_watermark_samples(directory)), 2)
            self.assertEqual(load_watermark_management(directory), original)

            # Every other page lacks the mark, and no page is purely white or black.
            status = scan([stamp(artwork()) if index % 2 == 0 else artwork().astype(np.uint8) for index in range(60)])
            self.assertIn('30 of 60', status)
            self.assertIn('excluded: 1', status)
            management = load_watermark_management(directory)
            self.assertFalse(management[earlier]['enabled'])
            self.assertTrue(management.get(other, {'enabled': True})['enabled'])
            self.assertIsNone(watermark_group_opacity(management, 'Letter'))
            template, = load_watermark_templates(directory)[1]
            self.assertEqual(template.label, 'Letter')
            page = artwork()
            restored, changed = template.restore(stamp(page), (20, 15))
            self.assertFalse(changed[19:41, 24:56].any())
            self.assertLess(np.abs(restored.astype(int) - page).max(), 12)

            # One undo reverts the samples and the settings, redo repeats both.
            self.assertTrue(self.panel.handle_collection_history())
            self.assertEqual({sample.name for sample in load_watermark_samples(directory)}, {earlier, other})
            self.assertEqual(load_watermark_management(directory), original)
            self.assertTrue(self.panel.handle_collection_history(redo=True))
            self.assertEqual(load_watermark_management(directory), management)
            self.assertEqual(len(load_watermark_samples(directory)), 4)

            # Escape stops a running scan without saving anything.
            self.panel._start_page_scan((5, 5, 75, 55))
            self.assertTrue(self.panel.cancel_sample_selection())
            self.assertIsNone(self.panel._page_scan)
            self.assertEqual(len(load_watermark_samples(directory)), 4)

    def test_erase_all_pages_fills_and_inpaints_opaque_marks(self) -> None:
        from ballontranslator.utils.io_utils import imwrite
        from ballontranslator.utils.watermark_templates import collect_watermark_sample

        shape = np.zeros((14, 60), bool)
        shape[2:12, 4:56] = True
        shape[5:9, 10:50:8] = False

        def stamp(page: np.ndarray) -> np.ndarray:
            page = page.copy()
            page[20:34, 20:80][shape] = (200, 40, 30)
            return page

        paper = np.full((120, 160, 3), 255, np.uint8)
        lined = paper.copy()
        lined[:, 66:70] = 0
        artwork = [paper, lined, np.zeros_like(paper), paper]
        project, panel, manager = self.canvas.imgtrans_proj, self.panel, SimpleNamespace()
        panel.module_manager = manager
        calls: list[np.ndarray] = []

        def draw(image: np.ndarray, mask: np.ndarray, **options: object) -> np.ndarray:
            calls.append(mask.copy())
            return np.full_like(image, 77)

        with tempfile.TemporaryDirectory() as directory, patch.object(pcfg, 'intermediate_imgsave_ext', '.png'), \
                patch.object(pcfg.drawpanel, 'inpainter', 'lama_large_512px'):
            project.directory = directory
            for level in (0, 255):
                page = stamp(np.full_like(paper, level))
                self.assertTrue(collect_watermark_sample(directory, page, np.full(3, level, np.uint8),
                                                         (np.any(page != level, axis=2) * 255).astype(np.uint8)))
            names = [f'{index}.png' for index in range(4)]
            pages = [stamp(page) for page in artwork[:3]] + [paper]
            for name, page in zip(names, pages):
                imwrite(os.path.join(directory, name), page, ext='.png')
            project.pages = {name: [] for name in names}
            project._pagename2idx = {name: index for index, name in enumerate(names)}
            project.set_current_img('3.png')

            def run(prepare) -> str:
                with patch('ballontranslator.ui.drawingpanel.QMessageBox.exec_', lambda box: box.StandardButton.Yes, create=True), \
                        patch.object(manager, 'prepare_draw_inpainter', prepare, create=True), \
                        patch.object(manager, 'inpainter', SimpleNamespace(inpaint=draw), create=True):
                    panel.erase_all_pages()
                return panel.rectPanel.template_status.text()

            # Without a model no page changes, not even those that only need filling.
            self.assertIn('could not be prepared', run(lambda ready, failed: failed() or True))
            self.assertIn('Another task', run(lambda ready, failed: False))
            self.assertFalse(any(os.path.exists(project.get_inpainted_path(name)) for name in names))

            status = run(lambda ready, failed: ready() or True)
            self.assertIn('3 of 4', status)
            self.assertIn('please check: 1\n', status)
            for index in (0, 2):
                np.testing.assert_array_equal(project.load_inpainted_by_imgname(names[index]), artwork[index])
            # Only the surroundings of the line reach the model.
            self.assertEqual(len(calls), 1)
            image = project.load_inpainted_by_imgname('1.png')
            np.testing.assert_array_equal(image[:, :46], 255)
            np.testing.assert_array_equal(image[22:32, 66:70], 77)
            np.testing.assert_array_equal(image[:16], lined[:16])
            self.assertTrue(project.load_mask_by_imgname('1.png')[22:32, 24:76].any(axis=0).all())

        with patch.object(pcfg.drawpanel, 'inpainter', 'LLMInpaint'), tempfile.TemporaryDirectory() as directory:
            project.directory = directory
            for level in (0, 255):
                page = stamp(np.full_like(paper, level))
                collect_watermark_sample(directory, page, np.full(3, level, np.uint8), (np.any(page != level, axis=2) * 255).astype(np.uint8))
            panel.erase_all_pages()
            self.assertIn('without a prompt', panel.rectPanel.template_status.text())

    def test_erase_all_pages_applies_matching_templates_and_can_be_taken_back(self) -> None:
        from ballontranslator.utils.io_utils import imread, imwrite
        from ballontranslator.utils.watermark_templates import collect_watermark_sample

        marks = {(4, 6): (230, 60, 120), (60, 58): (40, 120, 230)}

        def stamp(page: np.ndarray, place: tuple[int, int]) -> np.ndarray:
            page = page.astype(np.float32).copy()
            x, y = place
            area = page[y:y + 24, x:x + 30]
            shape = np.ones((24, 30, 1), bool)
            # The two marks differ in shape as well as in color.
            shape[6:18, 6:12 if x == 4 else 24] = False
            area[:] = np.where(shape, area * .6 + np.float32(marks[place]) * .4, area)
            return np.rint(page).astype(np.uint8)

        rng = np.random.default_rng(2)
        artwork = [np.repeat(np.where(rng.random((100, 100, 1)) < .3, 0, 255), 3, axis=2).astype(np.uint8) for _ in range(6)]
        first, second = marks
        # Page 2 has both marks, page 3 neither, and page 4 colored artwork below one.
        artwork[4][:] = 255
        artwork[4][..., 0] = np.linspace(120, 250, 100).astype(np.uint8)
        placed = [(first,), (second,), (first, second), (), (first,), (second,)]
        project = self.canvas.imgtrans_proj
        panel = self.panel

        def edited(name: str) -> tuple[np.ndarray, np.ndarray]:
            return project.load_inpainted_by_imgname(name), project.load_mask_by_imgname(name)

        def run(redo: bool = False) -> str:
            def answer(box) -> int:
                box.checkBox().setChecked(redo)
                return box.StandardButton.Yes
            with patch('ballontranslator.ui.drawingpanel.QMessageBox.exec_', answer, create=True):
                panel.erase_all_pages()
            return panel.rectPanel.template_status.text()

        with tempfile.TemporaryDirectory() as directory, patch.object(pcfg, 'intermediate_imgsave_ext', '.png'):
            project.directory = directory
            for place in marks:
                for level in (0, 255):
                    page = stamp(np.full((100, 100, 3), level, np.uint8), place)
                    mask = (np.any(page != level, axis=2) * 255).astype(np.uint8)
                    self.assertTrue(collect_watermark_sample(directory, page, np.full(3, level, np.uint8), mask))
            names = [f'{index}.png' for index in range(6)]
            pages = []
            for name, page, places in zip(names, artwork, placed):
                for place in places:
                    page = stamp(page, place)
                pages.append(page)
                imwrite(os.path.join(directory, name), page, ext='.png')
            project.pages = {name: [] for name in names}
            # Text exists on page 1, whose result only the canvas can render.
            project.pages['1.png'] = [object()]
            project._pagename2idx = {name: index for index, name in enumerate(names)}
            project.set_current_img('0.png')

            status = run()
            self.assertIn('5 of 6', status)
            self.assertIn('No watermark found: 3', status)
            self.assertIn('pages with text', status)
            # The current page changes on the canvas and stays undoable there.
            self.assertLess(np.abs(project.inpainted_array.astype(int) - artwork[0]).max(), 6)
            self.assertFalse(os.path.exists(project.get_inpainted_path('0.png')))
            self.assertFalse(os.path.exists(project.get_inpainted_path('3.png')))
            for index in (1, 2, 4, 5):
                image, mask = edited(names[index])
                self.assertLess(np.abs(image.astype(int) - artwork[index]).max(), 6, index)
                np.testing.assert_array_equal(image[mask == 0], pages[index][mask == 0])
            self.assertTrue(os.path.exists(project.get_result_path('2.png')))
            self.assertFalse(os.path.exists(project.get_result_path('1.png')))
            # Nothing is left to erase, and the earlier batch can still be taken back.
            self.assertIn('0 of 6', run())
            self.assertTrue(panel.rectPanel.erase_all_undo_btn.isEnabled())

            # A page edited since keeps its edits. The others return to the original.
            image, mask = edited('5.png')
            image[60:64, 60:64] = 7
            project.save_inpainted('5.png', image)
            panel.undo_erase_all_pages()
            status = panel.rectPanel.template_status.text()
            self.assertIn('restored: 4', status)
            self.assertIn('edited afterwards: 5', status)
            np.testing.assert_array_equal(project.inpainted_array, pages[0])
            self.assertFalse(project.mask_array.any())
            for index in (1, 2, 4):
                image, mask = edited(names[index])
                np.testing.assert_array_equal(image, pages[index])
                self.assertFalse(mask.any())
            np.testing.assert_array_equal(edited('5.png')[0][60:64, 60:64], 7)
            self.assertFalse(panel.rectPanel.erase_all_undo_btn.isEnabled())

            # Erasing again from the original repairs a poor removal, but keeps
            # erased text whose mask reaches further.
            image, mask = pages[1].copy(), np.zeros((100, 100), np.uint8)
            image[56:84, 58:92], mask[56:84, 58:92] = 90, 255
            project.save_inpainted('1.png', image)
            project.save_mask('1.png', mask)
            image, mask = pages[2].copy(), np.zeros((100, 100), np.uint8)
            image[20:60, 10:16], mask[20:60, 10:16] = 200, 255
            project.save_inpainted('2.png', image)
            project.save_mask('2.png', mask)
            run(redo=True)
            image, mask = edited('1.png')
            self.assertLess(np.abs(image.astype(int) - artwork[1]).max(), 6)
            np.testing.assert_array_equal(image[mask == 0], pages[1][mask == 0])
            image, mask = edited('2.png')
            np.testing.assert_array_equal(image[34:60, 10:16], 200)
            self.assertTrue(mask[20:60, 10:16].all())

    def test_sample_color_mode_recognizes_grayscale_marks_but_not_text(self) -> None:
        from ballontranslator.utils.watermark_templates import load_watermark_samples
        project = self.canvas.imgtrans_proj
        page = self._stamped(np.full((100, 100, 3), 255, np.uint8), 0, 1, (0, 0, 0))
        with tempfile.TemporaryDirectory() as directory:
            project.directory = directory
            project.img_array = page
            project.inpainted_array = page.copy()
            project.mask_array = np.zeros((100, 100), np.uint8)
            self.panel.rectTool.click()
            controls = self.panel.rectPanel
            controls.set_method(6)
            mode = controls.sample_color_mode
            mode.setCurrentIndex(mode.findData('color'))
            self.panel.on_end_create_rect(QRectF(5, 5, 90, 90), 0)
            self.assertEqual(load_watermark_samples(directory), [])
            mode.setCurrentIndex(mode.findData('auto'))
            # Opaque black on white is far more likely lettering than a watermark.
            text = np.full_like(page, 255)
            text[40:60, 30:70:4] = 0
            project.img_array = text
            self.panel.on_end_create_rect(QRectF(5, 5, 90, 90), 0)
            self.assertEqual(load_watermark_samples(directory), [])
            self.assertIn('ordinary text', controls.template_status.text())
            project.img_array = page
            self.panel.on_end_create_rect(QRectF(5, 5, 90, 90), 0)
            sample, = load_watermark_samples(directory)
            self.assertFalse(sample.colored)
            self.assertFalse(sample.mask.all())  # The hollow inside is not part of the mark.
            # Without a flat border the page cannot be told from the mark.
            page[:, 80:] = 60
            self.panel.on_end_create_rect(QRectF(5, 5, 90, 90), 0)
            self.assertEqual(len(load_watermark_samples(directory)), 1)
            # The same mode still collects colored marks in color.
            project.img_array = self._stamped(np.full((100, 100, 3), 255, np.uint8), 0, 1, (230, 60, 120))
            self.panel.on_end_create_rect(QRectF(5, 5, 90, 90), 0)
            self.assertEqual(sorted(entry.colored for entry in load_watermark_samples(directory)), [False, True])

    def test_measured_outline_and_removal_override_survive_template_zip(self) -> None:
        from ballontranslator.ui.watermark_manager_dialog import WatermarkManagerDialog
        from ballontranslator.utils.watermark_scan import _measured_bright_outline
        from ballontranslator.utils.watermark_templates import (
            export_watermark_samples, import_watermark_samples, load_watermark_templates,
            prepare_watermark_sample, save_watermark_management, save_watermark_sample,
        )

        shape = np.zeros((30, 48), bool)
        shape[8:21, 10:38] = True
        evidence = np.full((30, 48, 3), 42, np.uint8)
        evidence[9:12, 12:36] = 235
        self.assertFalse(_measured_bright_outline([evidence], shape))
        self.assertTrue(_measured_bright_outline([evidence] * 3, shape))
        ink = np.array((230, 60, 120))
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as target:
            for level in (255, 0):
                pixels = np.full(evidence.shape, level, np.uint8)
                pixels[shape] = np.rint(.7 * level + .3 * ink).astype(np.uint8)
                sample = prepare_watermark_sample(pixels, np.full(3, level, np.uint8), shape,
                                                   opaque_outline=level == 0)
                self.assertTrue(save_watermark_sample(source, sample))
            _, (template,) = load_watermark_templates(source)
            self.assertTrue(template.uses_inpaint)
            dialog = WatermarkManagerDialog(source)
            try:
                for mode, inpaint in (('restore', False), ('inpaint', True), ('auto', True), ('restore', False)):
                    action = dialog.removal_selector
                    action.setCurrentIndex(action.findData(mode))
                    action.activated.emit(action.currentIndex())
                    save_watermark_management(source, dialog.management)
                    _, (template,) = load_watermark_templates(source)
                    self.assertEqual(template.removal, mode)
                    self.assertEqual(template.uses_inpaint, inpaint)
            finally:
                dialog.deleteLater()
            archive = os.path.join(source, 'templates.zip')
            self.assertEqual(export_watermark_samples(source, archive), 2)
            self.assertEqual(import_watermark_samples(target, archive), 2)
            _, (template,) = load_watermark_templates(target)
            self.assertEqual(template.removal, 'restore')
            self.assertTrue(template.opaque_outline)
            self.assertFalse(template.uses_inpaint)

    def test_manual_opacity_restores_from_one_white_sample_in_an_automatic_group(self) -> None:
        from ballontranslator.ui.watermark_manager_dialog import WatermarkManagerDialog
        from ballontranslator.utils.watermark_templates import (
            _normalize_management, analyze_watermark_samples, build_watermark_templates, collect_watermark_sample,
            estimate_watermark_opacity,
            load_watermark_management, load_watermark_samples,
            load_watermark_templates, merged_watermark_groups, restore_watermark, save_watermark_management,
            watermark_group_names, watermark_group_opacity,
        )
        mask = np.zeros((16, 16), np.uint8)
        mask[2:14, 2:14] = 255
        ink = np.full((16, 16, 3), (230, 60, 150), np.float32)
        ink[6:10, 6:10] = 255  # White ink is invisible on the white sample.

        def stamp(level: int) -> np.ndarray:
            image = np.where(mask[..., None] > 0, level * .7 + ink * .3, level)
            return np.rint(image).astype(np.uint8)

        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(collect_watermark_sample(directory, stamp(255), np.full(3, 255, np.uint8), mask))
            name = load_watermark_samples(directory)[0].name
            self.assertEqual(load_watermark_templates(directory)[1], [])
            dialog = WatermarkManagerDialog(directory)
            try:
                # Both options work on an unnamed group, which receives a name.
                self.assertTrue(dialog.merge_checker.isEnabled())
                self.assertFalse(dialog.opacity_slider.isEnabled())
                self.assertIsNone(dialog.variants[0].template)
                dialog.merge_checker.click()
                dialog.opacity_checker.click()
                group, = watermark_group_names(dialog.management)
                self.assertEqual(merged_watermark_groups(dialog.management), {group})
                self.assertTrue(dialog.opacity_slider.isEnabled())
                dialog.sample_list.item(0).setSelected(True)
                dialog.opacity_slider.setValue(30)
                self.assertEqual(watermark_group_opacity(dialog.management, group), 30)
                self.assertIsNotNone(dialog.variants[0].template)
                # Following the slider keeps the selection used for the preview.
                self.assertEqual(len(dialog.sample_list.selectedItems()), 1)
                self.assertFalse(dialog.previews[3].pixmap().isNull())
                # Red ink with a 60 green channel darkens white by 23.1%.
                self.assertIn('23.1% or more', dialog.opacity_estimate.text())
                # Renaming the whole group keeps its settings.
                dialog.group_name.setText('Rabbit')
                dialog._assign_group()
                self.assertEqual(dialog.management['__groups__'], {'Rabbit': {'merge': True, 'opacity': 30}})
                save_watermark_management(directory, dialog.management)
            finally:
                dialog.deleteLater()
            self.assertEqual(watermark_group_opacity(load_watermark_management(directory), 'Rabbit'), 30)
            templates = load_watermark_templates(directory)[1]
            self.assertEqual([template.sources for template in templates], [(name,)])
            # Nothing shows yet that the white center is ink, so it counts as clear.
            self.assertFalse(templates[0].mask[4:8, 4:8].any())
            # A contrasting sample yields a measured value and range, which a
            # manual opacity must not replace.
            self.assertTrue(collect_watermark_sample(directory, stamp(0), np.zeros(3, np.uint8), mask))
            management = load_watermark_management(directory)
            for sample in load_watermark_samples(directory):
                management[sample.name] = {'group': 'Rabbit', 'enabled': True}
            management['__groups__']['Rabbit']['opacity'] = 60
            estimate = estimate_watermark_opacity(analyze_watermark_samples(load_watermark_samples(directory), management))
            self.assertAlmostEqual(estimate.value, 30, delta=.5)
            self.assertLess(estimate.high - estimate.low, 1)
            # The black sample shows that the center is white ink.
            management['__groups__']['Rabbit']['opacity'] = 30
            templates = build_watermark_templates(load_watermark_samples(directory), management)
            for level in (0, 90, 200):
                page = np.pad(stamp(level), ((10, 10), (10, 10), (0, 0)), constant_values=level)
                _, restored, _ = restore_watermark(page, templates)
                self.assertLessEqual(int(np.abs(restored.astype(int) - level).max()), 3)
        # Only the invalid value is dropped from hand-edited settings.
        for opacity in (0, 300, True, '30'):
            self.assertEqual(_normalize_management({'__groups__': {'Rabbit': {'merge': True, 'opacity': opacity}}}),
                             {'__groups__': {'Rabbit': {'merge': True}}})

    def test_watermark_manager_groups_samples_and_excludes_without_deleting(self) -> None:
        from pathlib import Path
        from ballontranslator.ui.watermark_manager_dialog import EXCLUDED_ROW, WatermarkManagerDialog
        from ballontranslator.utils.watermark_templates import (
            collect_watermark_sample, load_watermark_templates, save_watermark_management,
            load_watermark_management, export_watermark_samples, import_watermark_samples,
            load_watermark_samples,
        )
        mask = np.zeros((12, 12), np.uint8)
        mask[3:9, 3:9] = 255
        alpha = mask.astype(np.float32)[..., None] / 255 * 0.5
        ink = np.array([200, 100, 20], np.float32)
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as imported:
            for level in (0, 140, 255):
                background = np.full(3, level, np.uint8)
                image = np.rint(background * (1 - alpha) + ink * alpha).astype(np.uint8)
                self.assertTrue(collect_watermark_sample(directory, image, background, mask))
            by_level = {int(sample.background[0]): sample.name for sample in load_watermark_samples(directory)}
            dialog = WatermarkManagerDialog(directory)

            def item_for(name: str):
                return next(dialog.sample_list.item(row) for row in range(dialog.sample_list.count())
                            if dialog.sample_list.item(row).data(Qt.ItemDataRole.UserRole) == name)

            try:
                self.assertEqual(dialog.sample_list.count(), 3)
                self.assertEqual(len(dialog.variants), 1)
                dialog.sample_list.selectAll()
                dialog.group_name.setText('Rabbit')
                dialog._assign_group()
                self.assertEqual([variant.template.label for variant in dialog.variants], ['Rabbit'])
                self.assertIn('Rabbit', dialog.detail_title.text())
                self.assertEqual(dialog.sample_list.count(), 3)
                self.assertTrue(dialog.merge_checker.isEnabled())
                dialog.merge_checker.setChecked(True)
                self.assertEqual(dialog.management['__groups__'], {'Rabbit': {'merge': True}})
                self.assertEqual(dialog.sample_list.count(), 3)
                dialog.merge_checker.setChecked(False)
                self.assertNotIn('__groups__', dialog.management)
                # Disabling both of the contrast samples makes the group unusable.
                for level in (0, 140):
                    item_for(by_level[level]).setCheckState(Qt.CheckState.Unchecked)
                self.assertIsNone(dialog.variants[0].template)
                self.assertEqual(dialog.sample_list.count(), 1)
                excluded = next(row for row in range(dialog.group_list.count())
                                if dialog.group_list.item(row).data(Qt.ItemDataRole.UserRole) == EXCLUDED_ROW)
                dialog.group_list.setCurrentRow(excluded)
                self.assertEqual(dialog.sample_list.count(), 2)
                item_for(by_level[0]).setCheckState(Qt.CheckState.Checked)
                self.assertIsNotNone(dialog.variants[0].template)
                save_watermark_management(directory, dialog.management)
                self.assertEqual(len(list((Path(directory) / 'assets' / 'watermark_templates').glob('*.npz'))), 3)
                count, templates = load_watermark_templates(directory)
                self.assertEqual(count, 3)
                self.assertEqual(len(templates), 1)
                self.assertEqual(templates[0].label, 'Rabbit')
                archive = str(Path(directory) / 'templates.zip')
                self.assertEqual(export_watermark_samples(directory, archive), 3)
                self.assertEqual(import_watermark_samples(imported, archive), 3)
                self.assertEqual(load_watermark_management(imported), load_watermark_management(directory))
                self.assertEqual(load_watermark_templates(imported)[1][0].label, 'Rabbit')
            finally:
                dialog.deleteLater()

    def test_watermark_manager_deletes_only_confirmed_selected_samples(self) -> None:
        from pathlib import Path
        from qtpy.QtWidgets import QMessageBox
        from ballontranslator.ui.watermark_manager_dialog import WatermarkManagerDialog
        from ballontranslator.utils.watermark_templates import collect_watermark_sample
        mask = np.ones((6, 6), np.uint8) * 255
        with tempfile.TemporaryDirectory() as directory:
            for level in (0, 255):
                background = np.full(3, level, np.uint8)
                image = np.full((6, 6, 3), (110, 50, 30), np.uint8)
                self.assertTrue(collect_watermark_sample(directory, image, background, mask))
            folder = Path(directory) / 'assets' / 'watermark_templates'
            before = {path.name: path.read_bytes() for path in folder.glob('*.npz')}
            project = self.canvas.imgtrans_proj
            project.directory = directory
            dialog = WatermarkManagerDialog(directory)
            dialog.sample_list.item(0).setSelected(True)
            selected = dialog.sample_list.item(0).data(Qt.ItemDataRole.UserRole)
            dialog.delete_button.click()
            self.assertEqual(dialog.sample_list.count(), 1)
            self.assertEqual(dialog.deleted_names, {selected})
            self.assertEqual({p.name: p.read_bytes() for p in folder.glob('*.npz')}, before)
            with patch('ballontranslator.ui.watermark_manager_dialog.QMessageBox.question', return_value=QMessageBox.StandardButton.No):
                dialog.accept()
                self.assertNotEqual(dialog.result(), dialog.DialogCode.Accepted)
            self.assertEqual({p.name: p.read_bytes() for p in folder.glob('*.npz')}, before)
            with patch('ballontranslator.ui.watermark_manager_dialog.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
                dialog.accept()
                self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
            with patch('ballontranslator.ui.watermark_manager_dialog.WatermarkManagerDialog', return_value=dialog), patch.object(dialog, 'exec_', return_value=dialog.DialogCode.Accepted):
                self.panel._manage_watermark_templates()
            self.assertEqual({p.name: p.read_bytes() for p in folder.glob('*.npz')}, {name: data for name, data in before.items() if name != selected + '.npz'})

    def test_unmasked_native_rectangle_skips_segmentation_and_masks_only_the_selection(self) -> None:
        project = self.canvas.imgtrans_proj
        project.inpainted_array = np.full((40, 60, 3), 255, np.uint8)
        project.inpainted_array[15:25, 20:40] = 80
        project.mask_array = np.zeros((40, 60), np.uint8)
        self.panel.initDLModule(self.manager)
        self.panel.rectTool.click()
        self.panel.rectPanel.use_mask_checker.setChecked(False)
        self.panel.rectPanel.autoChecker.setChecked(False)
        pcfg.drawpanel.qwen_padding = QwenPadding(1, 0, 0)
        with (
            patch('ballontranslator.ui.drawingpanel.get_maskseg_method', side_effect=AssertionError('No segmentation')),
            patch.object(self.manager, 'canvas_inpaint') as submit,
        ):
            self.panel.on_end_create_rect(QRectF(20, 15, 20, 10), 0)
            self.panel.rectPanel.inpaint_btn.click()
            # Space activates this same button and can repeat before inference finishes.
            self.panel.rectPanel.inpaint_btn.click()
        submit.assert_called_once()
        request = submit.call_args.args[0]
        self.assertEqual(request['edit_rect'], [20, 15, 40, 25])
        left, top, right, bottom = request['inpaint_rect']
        self.assertTrue(left < 20 and top < 15 and right > 40 and bottom > 25)
        np.testing.assert_array_equal(request['img'], project.inpainted_array[top:bottom, left:right])
        expected_mask = np.zeros((bottom - top, right - left), np.uint8)
        expected_mask[15 - top:25 - top, 20 - left:40 - left] = 255
        np.testing.assert_array_equal(request['mask'], expected_mask)

    def test_unmasked_llm_rectangle_sends_only_the_selection(self) -> None:
        project = self.canvas.imgtrans_proj
        project.inpainted_array = np.full((8, 8, 3), 80, np.uint8)
        project.mask_array = np.zeros((8, 8), np.uint8)
        self.panel.initDLModule(self.manager)
        self.panel.rectTool.click()
        self.panel.rectPanel.use_mask_checker.setChecked(False)
        self.panel.rectPanel.autoChecker.setChecked(False)
        self.panel.on_end_create_rect(QRectF(1, 1, 5, 5), 0)
        self.choose(self.rect.menu, ('openai', 'image_model', 'draw-image'))
        with patch.object(self.manager, 'canvas_inpaint') as submit:
            self.panel.rectPanel.inpaint_btn.click()
        request = submit.call_args.args[0]
        self.assertFalse(request['use_mask'])
        self.assertEqual(request['inpaint_rect'], [1, 1, 6, 6])
        np.testing.assert_array_equal(request['img'], project.inpainted_array[1:6, 1:6])

    def test_masked_llm_rectangle_runs_model_instead_of_background_fill(self) -> None:
        self.choose(self.rect.menu, ('openai', 'image_model', 'draw-image'))
        request = {'img': np.zeros((3, 3, 3), np.uint8), 'mask': np.ones((3, 3), np.uint8),
                   'use_mask': True, 'need_inpaint': False, 'bground_rgb': [255, 255, 255],
                   'ballon_mask': np.ones((3, 3), np.uint8), 'inpaint_rect': [0, 0, 3, 3]}
        with patch.object(pcfg.module, 'check_need_inpaint', True), patch.object(self.panel, 'runInpaint') as run:
            self.panel.inpaintRect(request)
        run.assert_called_once_with(inpaint_dict=request)

    def test_native_background_fill_logs_without_starting_a_worker(self) -> None:
        project = self.canvas.imgtrans_proj
        project.inpainted_array = np.zeros((3, 3, 3), np.uint8)
        project.mask_array = np.zeros((3, 3), np.uint8)
        request = {'img': project.inpainted_array.copy(), 'mask': np.full((3, 3), 255, np.uint8),
                   'use_mask': True, 'need_inpaint': False, 'bground_rgb': [255, 255, 255],
                   'ballon_mask': np.ones((3, 3), np.uint8), 'inpaint_rect': [0, 0, 3, 3]}
        with patch.object(pcfg.module, 'check_need_inpaint', True), \
                patch.object(self.panel, 'runInpaint', side_effect=AssertionError('Unexpected worker')), \
                patch.object(self.canvas, 'updateLayers'), self.assertLogs('BallonTranslator', level='INFO') as logs:
            self.panel.inpaintRect(request)
        self.assertIn('Draw inpaint completed: background fill', '\n'.join(logs.output))
        np.testing.assert_array_equal(project.inpainted_array, np.full((3, 3, 3), 255, np.uint8))

    def test_staged_native_fill_and_full_rectangle_do_not_overwrite_undo(self) -> None:
        project = self.canvas.imgtrans_proj
        project.inpainted_array = np.full((8, 8, 3), 10, np.uint8)
        project.mask_array = np.zeros((8, 8), np.uint8)
        with patch.object(self.canvas, 'updateLayers'), patch.object(pcfg.module, 'check_need_inpaint', True):
            self.canvas.push_undo_command(InpaintUndoCommand(
                self.canvas, np.full((8, 8, 3), 20, np.uint8),
                np.full((8, 8), 255, np.uint8), [0, 0, 8, 8],
            ))
            self.panel.rectTool.click()
            self.panel.rectPanel.autoChecker.setChecked(False)
            self.panel.rectPanel.methodComboBox.setCurrentIndex(0)
            for use_mask in (True, False):
                with self.subTest(use_mask=use_mask), patch.object(self.panel, 'runInpaint') as run:
                    self.panel.rectPanel.use_mask_checker.setChecked(use_mask)
                    self.panel.on_end_create_rect(QRectF(1, 1, 5, 5), 0)
                    self.assertEqual(self.panel.rect_inpaint_dict['need_inpaint'], not use_mask)
                    self.canvas.undo()
                    self.panel.on_rect_inpaintbtn_clicked()
                    run.assert_not_called()
                    np.testing.assert_array_equal(project.inpainted_array, 10)
                    np.testing.assert_array_equal(project.mask_array, 0)
                    self.assertIsNone(self.panel.rect_inpaint_dict)
                    self.assertEqual(self.canvas.draw_undo_stack.index(), 0)
                    self.canvas.redo()
                    np.testing.assert_array_equal(project.inpainted_array, 20)


if __name__ == '__main__':
    unittest.main()
