"""Pixel-comparison regression tests for issue #975 (links #866) — drag ghosting.

With ``MinimalViewportUpdate``, dragging a component leaves leftover pixels on
the viewport whenever anything is painted *outside* what Qt invalidates
automatically (the moving item's old and new ``boundingRect()``):

1. Selection/hover/locked/grading outlines drawn wider than ``_symbol_rect()``
   on ``OpAmp``, ``BJTNPN``, and ``BJTPNP`` when component labels and values
   are both hidden.
2. Node-label boxes drawn in ``CircuitCanvasView.drawForeground()`` at node
   centroids.
3. Operating-point voltage and branch-current boxes drawn in
   ``CircuitCanvasView.drawForeground()``.

Each test drags a component with real mouse events, captures the viewport via
``QScreen.grabWindow()`` (unlike ``view.grab()``, which forces a fresh full
repaint and would hide ghosts), forces a full viewport repaint, captures again,
and asserts zero differing pixels between the two images.
"""

import pytest
from controllers.circuit_controller import CircuitController
from GUI.circuit_canvas import CircuitCanvasView
from models.circuit import CircuitModel
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QImage, QMouseEvent
from PyQt6.QtWidgets import QApplication, QGraphicsView


def _count_diff_pixels(img_a: QImage, img_b: QImage) -> int:
    """Return the number of pixels that differ between two equal-sized QImages."""
    a = img_a.convertToFormat(QImage.Format.Format_ARGB32)
    b = img_b.convertToFormat(QImage.Format.Format_ARGB32)
    assert a.size() == b.size()
    bytes_a = a.constBits().asstring(a.sizeInBytes())
    bytes_b = b.constBits().asstring(b.sizeInBytes())
    if bytes_a == bytes_b:
        return 0
    diff = 0
    for i in range(0, len(bytes_a), 4):
        if bytes_a[i : i + 4] != bytes_b[i : i + 4]:
            diff += 1
    return diff


def _grab_viewport(canvas: CircuitCanvasView) -> QImage:
    """Capture the on-screen viewport pixels without forcing a repaint."""
    app = QApplication.instance()
    screen = app.primaryScreen()
    return screen.grabWindow(canvas.winId()).toImage()


def _drag_component(canvas: CircuitCanvasView, comp_item, deltas: list[tuple[int, int]]) -> None:
    """Simulate a multi-step mouse drag of ``comp_item`` through ``deltas`` in view coords."""
    viewport = canvas.viewport()
    start_view = canvas.mapFromScene(comp_item.scenePos())
    start_pos = QPointF(start_view)
    global_start = QPointF(viewport.mapToGlobal(start_view))

    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        start_pos,
        global_start,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(viewport, press)
    QApplication.processEvents()

    cur = QPoint(start_view)
    for dx, dy in deltas:
        cur = QPoint(cur.x() + dx, cur.y() + dy)
        cur_f = QPointF(cur)
        global_f = QPointF(viewport.mapToGlobal(cur))
        move = QMouseEvent(
            QEvent.Type.MouseMove,
            cur_f,
            global_f,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(viewport, move)
        QApplication.processEvents()

    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(cur),
        QPointF(viewport.mapToGlobal(cur)),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(viewport, release)
    QApplication.processEvents()


def _assert_no_drag_ghosts(canvas: CircuitCanvasView, comp_item, deltas: list[tuple[int, int]]) -> None:
    """Drag ``comp_item`` and assert 0 leftover ghost pixels after full repaint."""
    initial_pos = comp_item.pos()
    _drag_component(canvas, comp_item, deltas)
    assert comp_item.pos() != initial_pos, "precondition failed: drag did not move component"

    before_repaint = _grab_viewport(canvas)
    canvas.scene().update()
    canvas.viewport().repaint()
    QApplication.processEvents()
    after_repaint = _grab_viewport(canvas)

    leftover = _count_diff_pixels(before_repaint, after_repaint)
    assert leftover == 0, f"Detected {leftover} leftover ghost pixels after drag"


@pytest.fixture
def make_canvas(qtbot):
    """Factory fixture creating a shown ``CircuitCanvasView`` with clean teardown."""
    created = []

    def _create(zoom: float = 1.0) -> tuple[CircuitCanvasView, CircuitController]:
        ctrl = CircuitController(CircuitModel())
        canvas = CircuitCanvasView(ctrl)
        canvas.resize(600, 450)
        if zoom != 1.0:
            canvas.scale(zoom, zoom)
        qtbot.addWidget(canvas)
        canvas.show()
        canvas.centerOn(0, 0)
        QApplication.processEvents()
        created.append(canvas)
        return canvas, ctrl

    yield _create

    for canvas in created:
        canvas._scene.clearSelection()
        canvas._scene.clear()
        canvas.close()


class TestComponentDragGhosting:
    """Pixel-comparison tests ensuring dragging leaves 0 ghost pixels."""

    def test_minimal_viewport_update_mode_preserved(self, make_canvas):
        """MinimalViewportUpdate must remain active (no full-viewport workaround)."""
        canvas, _ = make_canvas()
        assert canvas.viewportUpdateMode() == QGraphicsView.ViewportUpdateMode.MinimalViewportUpdate

    @pytest.mark.parametrize("comp_type", ["Op-Amp", "BJT NPN", "BJT PNP"])
    @pytest.mark.parametrize("zoom", [1.0, 1.37])
    def test_selected_narrow_symbol_hidden_labels_no_ghosts(self, make_canvas, comp_type, zoom):
        """Dragging selected Op-Amp / BJT with hidden labels must leave 0 ghost pixels."""
        canvas, ctrl = make_canvas(zoom=zoom)
        canvas.show_component_labels = False
        canvas.show_component_values = False

        comp_data = ctrl.add_component(comp_type, (-80, -40))
        comp_item = canvas.components[comp_data.component_id]
        comp_item.setSelected(True)
        canvas.scene().update()
        canvas.viewport().repaint()
        QApplication.processEvents()

        _assert_no_drag_ghosts(canvas, comp_item, [(40, 20), (40, 20), (40, 20)])

    @pytest.mark.parametrize("zoom", [1.0, 1.37])
    def test_wired_circuit_node_labels_no_ghosts(self, make_canvas, zoom):
        """Dragging a wired component with default node labels must leave 0 ghost pixels."""
        canvas, ctrl = make_canvas(zoom=zoom)
        assert canvas.show_node_labels is True

        v1 = ctrl.add_component("Voltage Source", (-120, 0))
        r1 = ctrl.add_component("Resistor", (40, 0))
        ctrl.add_wire(v1.component_id, 0, r1.component_id, 0)
        canvas.scene().update()
        canvas.viewport().repaint()
        QApplication.processEvents()

        comp_item = canvas.components[r1.component_id]
        _assert_no_drag_ghosts(canvas, comp_item, [(40, 40), (40, 20), (20, 40)])

    @pytest.mark.parametrize("zoom", [0.75, 1.0, 1.37])
    def test_op_voltage_and_current_boxes_no_ghosts(self, make_canvas, zoom):
        """Dragging after OP simulation must leave 0 ghost pixels from OP boxes."""
        canvas, ctrl = make_canvas(zoom=zoom)
        v1 = ctrl.add_component("Voltage Source", (-120, 0))
        r1 = ctrl.add_component("Resistor", (40, 0))
        gnd = ctrl.add_component("Ground", (40, 120))
        ctrl.add_wire(v1.component_id, 0, r1.component_id, 0)
        ctrl.add_wire(r1.component_id, 1, gnd.component_id, 0)
        ctrl.add_wire(v1.component_id, 1, gnd.component_id, 0)

        voltages = {node.get_label(): 5.0 for node in canvas.nodes}
        currents = {r1.component_id.lower(): 0.005, v1.component_id.lower(): -0.005}
        canvas.set_op_results(voltages, currents)
        canvas.viewport().repaint()
        QApplication.processEvents()

        comp_item = canvas.components[r1.component_id]
        _assert_no_drag_ghosts(canvas, comp_item, [(40, -40), (40, -20), (40, 0)])

    def test_group_drag_wired_op_no_ghosts(self, make_canvas):
        """Group-dragging multiple wired components with OP boxes leaves 0 ghost pixels."""
        canvas, ctrl = make_canvas(zoom=1.37)
        v1 = ctrl.add_component("Voltage Source", (-120, 0))
        r1 = ctrl.add_component("Resistor", (40, 0))
        gnd = ctrl.add_component("Ground", (40, 120))
        ctrl.add_wire(v1.component_id, 0, r1.component_id, 0)
        ctrl.add_wire(r1.component_id, 1, gnd.component_id, 0)
        ctrl.add_wire(v1.component_id, 1, gnd.component_id, 0)

        voltages = {node.get_label(): 5.0 for node in canvas.nodes}
        currents = {r1.component_id.lower(): 0.005, v1.component_id.lower(): -0.005}
        canvas.set_op_results(voltages, currents)

        r1_item = canvas.components[r1.component_id]
        v1_item = canvas.components[v1.component_id]
        r1_item.setSelected(True)
        v1_item.setSelected(True)
        canvas.scene().update()
        canvas.viewport().repaint()
        QApplication.processEvents()

        _assert_no_drag_ghosts(canvas, r1_item, [(40, -40), (40, 0)])
