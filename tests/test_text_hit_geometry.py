import os
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from qtpy.QtCore import QEvent, QPointF, QRectF
from qtpy.QtWidgets import QApplication, QWidget

from ballontranslator.ui.canvas import Canvas
from ballontranslator.ui.text_engine.item import TextBlkItem
from ballontranslator.utils.fontformat import FontFormat
from ballontranslator.utils.textblock import TextBlock


class TextHitGeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.host = QWidget()
        self.canvas = Canvas(self.host)
        self.item = TextBlkItem(TextBlock(
            [100, 100, 300, 400], _bounding_rect=[100, 100, 200, 300],
            translation='private text', fontformat=FontFormat(font_size=20),
        ), 0)
        self.canvas.attach_text_item(self.item)
        self.app.processEvents()

    def tearDown(self) -> None:
        self.host.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_nearly_coincident_ink_bounds_keep_logical_interior_selectable(self) -> None:
        self.item.setRect([100, 100, 494, 1116])
        ink = QRectF(1e-12, 1e-13, 494.0, 1116.0000001)
        controller = self.item.geometry_controller
        with patch.object(controller, '_source_ink_bounds', return_value=ink):
            for x, y in ((1, 1), (247, 558), (493, 1115)):
                point = QPointF(x, y)
                self.assertTrue(self.item.contains(point))
                self.assertIn(self.item, self.canvas.items(self.item.mapToScene(point)))

    def test_ink_union_keeps_overhang_without_filling_unrelated_corner(self) -> None:
        controller = self.item.geometry_controller
        logical = controller.logical_rect()
        ink = QRectF(logical.right() - 10, -20, 40, 40)
        with patch.object(controller, '_source_ink_bounds', return_value=ink):
            self.assertTrue(self.item.contains(QPointF(logical.right() + 10, -10)))
            self.assertTrue(self.item.contains(logical.center()))
            self.assertFalse(self.item.contains(QPointF(logical.left() + 1, -10)))



if __name__ == '__main__':
    unittest.main()
