import os
import unittest
from unittest.mock import Mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from qtpy.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QHBoxLayout, QWidget

from ballontranslator.ui.canvas import Canvas
from ballontranslator.ui.drawingpanel import DrawingPanel
from ballontranslator.ui.image_edit import ImageEditMode, PenShape
from ballontranslator.ui.mainwindow import MainWindow
from ballontranslator.ui.misc import pixmap2ndarray
from ballontranslator.utils.config import DrawPanelConfig, pcfg
from ballontranslator.utils.proj_imgtrans import ProjImgTrans


class InpaintPolygonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.old_config = pcfg.drawpanel.copy()
        self.canvas = Canvas()
        self.project = ProjImgTrans()
        self.project.img_array = np.full((100, 100, 3), 240, np.uint8)
        self.project.inpainted_array = np.full((100, 100, 3), 180, np.uint8)
        self.project.mask_array = np.zeros((100, 100), np.uint8)
        self.canvas.imgtrans_proj = self.project
        self.panel = DrawingPanel(self.canvas)
        self.panel.module_manager = Mock()
        self.window = QWidget()
        self.window.canvas = self.canvas
        layout = QHBoxLayout(self.window)
        layout.addWidget(self.canvas.gv)
        layout.addWidget(self.panel)
        self.window.resize(800, 500)
        self.window.show()
        self.canvas.updateCanvas()
        self.canvas.setPaintMode(True)
        self.panel.setCurrentToolByName('inpaint')
        combo = self.panel.inpaintConfigPanel.shapeCombobox
        combo.setCurrentIndex(combo.findData(PenShape.Polygon))
        self.app.processEvents()

    def tearDown(self) -> None:
        self.window.close()
        self.window.deleteLater()
        self.canvas.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        pcfg.drawpanel = self.old_config

    def click(self, x: float, y: float, button=Qt.MouseButton.LeftButton,
              modifiers=Qt.KeyboardModifier.NoModifier) -> None:
        QTest.mouseClick(self.canvas.gv.viewport(), button,
                        modifiers,
                        self.canvas.gv.mapFromScene(QPointF(x, y)))

    def add_triangle(self) -> None:
        for x, y in ((20, 20), (80, 20), (50, 80)):
            self.click(x, y)

    def test_crosshair_survives_vertex_clicks_and_preview_hover(self) -> None:
        viewport = self.canvas.gv.viewport()
        for x, y in ((20, 20), (80, 20), (50, 80)):
            self.click(x, y)
            for hover_x, hover_y in ((x, y), (50, 35), (20, 20), (90, 90)):
                QTest.mouseMove(viewport, self.canvas.gv.mapFromScene(
                    QPointF(hover_x, hover_y)))
                self.app.processEvents()
                self.assertEqual(viewport.cursor().shape(), Qt.CursorShape.CrossCursor)

    def test_close_near_start_submits_only_polygon_interior_and_undoes(self) -> None:
        self.add_triangle()
        submit = self.panel.module_manager.canvas_inpaint
        submit.assert_not_called()
        self.click(23, 22)
        submit.assert_called_once()
        request = submit.call_args.args[0]
        x, y, right, bottom = request['inpaint_rect']
        self.assertEqual(request['mask'][35-y, 50-x], 255)
        self.assertEqual(request['mask'][75-y, 25-x], 0)
        self.assertFalse(self.canvas._inpaint_polygon_points)
        self.assertEqual(self.canvas.image_edit_mode, ImageEditMode.NONE)
        before = self.project.inpainted_array.copy()
        result = request['img'].copy()
        result[request['mask'] > 0] = 100
        self.panel.on_inpaint_finished({**request, 'inpainted': result})
        self.assertEqual(self.project.inpainted_array[35, 50, 0], 100)
        self.assertEqual(self.project.inpainted_array[75, 25, 0], 180)
        self.canvas.undo()
        np.testing.assert_array_equal(self.project.inpainted_array, before)
        self.assertFalse(self.project.mask_array.any())
        self.canvas.redo()
        self.assertEqual(self.project.inpainted_array[35, 50, 0], 100)

    def test_right_polygon_restores_only_interior_and_supports_history(self) -> None:
        for close_with_enter in (False, True):
            with self.subTest(close_with_enter=close_with_enter):
                self.project.mask_array[:] = 255
                before = self.project.inpainted_array.copy()
                for x, y in ((20, 20), (80, 20), (50, 80)):
                    self.click(x, y, Qt.MouseButton.RightButton)
                if close_with_enter:
                    QTest.keyClick(self.canvas.gv.viewport(), Qt.Key.Key_Return)
                else:
                    self.click(20, 20, Qt.MouseButton.RightButton)
                self.panel.module_manager.canvas_inpaint.assert_not_called()
                self.assertEqual(self.project.inpainted_array[35, 50, 0], 240)
                self.assertEqual(self.project.mask_array[35, 50], 0)
                self.assertEqual(self.project.inpainted_array[75, 25, 0], 180)
                self.assertEqual(self.project.mask_array[75, 25], 255)
                self.assertFalse(self.canvas._inpaint_polygon_points)
                self.canvas.undo()
                np.testing.assert_array_equal(self.project.inpainted_array, before)
                self.assertTrue((self.project.mask_array == 255).all())
                self.canvas.redo()
                self.assertEqual(self.project.inpainted_array[35, 50, 0], 240)
                self.canvas.undo()

    def test_enter_closes_and_ctrl_click_bypasses_start_snapping(self) -> None:
        self.add_triangle()
        self.click(22, 21, modifiers=Qt.KeyboardModifier.ControlModifier)
        self.panel.module_manager.canvas_inpaint.assert_not_called()
        self.assertEqual(len(self.canvas._inpaint_polygon_points), 4)
        self.assertFalse(self.canvas._inpaint_polygon_near_start(
            QPointF(20, 20), Qt.KeyboardModifier.ControlModifier))
        QTest.keyClick(self.canvas.gv.viewport(), Qt.Key.Key_Return)
        self.panel.module_manager.canvas_inpaint.assert_called_once()
        self.assertFalse(self.canvas._inpaint_polygon_points)

    def test_start_snap_is_viewport_distance_at_multiple_zooms(self) -> None:
        for scale in (0.5, 2.0):
            with self.subTest(scale=scale):
                self.canvas.cancel_inpaint_polygon()
                self.canvas._set_scene_scale(scale)
                for point in ((20, 20), (80, 20), (50, 80)):
                    scene_pos = self.canvas.baseLayer.mapToScene(QPointF(*point))
                    self.canvas._add_inpaint_polygon_vertex(scene_pos)
                start = self.canvas.gv.mapFromScene(
                    self.canvas.baseLayer.mapToScene(QPointF(20, 20)))
                self.assertTrue(self.canvas._inpaint_polygon_near_start(
                    self.canvas.gv.mapToScene(start + QPoint(3, 0))))
                self.assertFalse(self.canvas._inpaint_polygon_near_start(
                    self.canvas.gv.mapToScene(start + QPoint(6, 0))))

    def test_cancel_boundaries_never_submit(self) -> None:
        for boundary in ('escape', 'right-click', 'brush', 'tool', 'history', 'hide', 'page'):
            with self.subTest(boundary=boundary):
                self.panel.show()
                self.canvas.setPaintMode(True)
                self.panel.setCurrentToolByName('inpaint')
                combo = self.panel.inpaintConfigPanel.shapeCombobox
                combo.setCurrentIndex(combo.findData(PenShape.Polygon))
                self.add_triangle()
                if boundary == 'escape':
                    MainWindow.shortcutEscape(self.window)
                elif boundary == 'right-click':
                    self.click(30, 30, Qt.MouseButton.RightButton)
                elif boundary == 'brush':
                    combo.setCurrentIndex(combo.findData(PenShape.Circle))
                elif boundary == 'tool':
                    self.panel.setCurrentToolByName('pen')
                elif boundary == 'history':
                    self.canvas.undo()
                elif boundary == 'hide':
                    self.panel.hide()
                elif boundary == 'page':
                    self.canvas.updateCanvas()
                self.assertFalse(self.canvas._inpaint_polygon_points)
                self.assertFalse(self.canvas.inpaint_polygon_preview.isVisible())
                self.panel.module_manager.canvas_inpaint.assert_not_called()

    def test_polygon_clips_to_page_and_ignores_degenerate_area(self) -> None:
        for point in ((10, 10), (120, 10), (120, 120), (10, 120), (10, 10)):
            self.canvas._add_inpaint_polygon_vertex(QPointF(*point))
        submit = self.panel.module_manager.canvas_inpaint
        submit.assert_called_once()
        request = submit.call_args.args[0]
        x1, y1, x2, y2 = request['inpaint_rect']
        self.assertGreaterEqual(x1, 0)
        self.assertGreaterEqual(y1, 0)
        self.assertLessEqual(x2, 100)
        self.assertLessEqual(y2, 100)
        self.assertEqual(request['mask'][99-y1, 99-x1], 255)
        self.panel.on_inpaint_failed()
        submit.reset_mock()
        for point in ((20, 20), (40, 40), (60, 60), (20, 20)):
            self.canvas._add_inpaint_polygon_vertex(QPointF(*point))
        submit.assert_not_called()
        self.assertFalse(self.canvas._inpaint_polygon_points)

    def test_preview_is_not_exported_or_saved_and_shape_round_trips(self) -> None:
        before = pixmap2ndarray(self.canvas.render_result_img())
        self.add_triangle()
        self.assertTrue(self.canvas.inpaint_polygon_preview.isVisible())
        np.testing.assert_array_equal(before, pixmap2ndarray(self.canvas.render_result_img()))
        self.assertTrue(self.canvas.inpaint_polygon_preview.isVisible())
        self.assertFalse(self.project.mask_array.any())
        self.assertTrue(self.canvas.draw_undo_stack.isClean())
        settings = DrawPanelConfig(inpainter_shape=PenShape.Polygon)
        self.panel.set_config(settings)
        self.assertEqual(self.panel.inpaintConfigPanel.shape, PenShape.Polygon)
        self.assertEqual(pcfg.drawpanel.inpainter_shape, PenShape.Polygon)


if __name__ == '__main__':
    unittest.main()
