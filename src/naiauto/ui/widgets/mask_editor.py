"""인페인팅 마스크 편집기 — 원본 위에 브러시로 칠해서 마스크를 만든다.

마스크는 원본 해상도의 QImage(Grayscale8)로 관리하고, 확정 시 PNG 바이트로
내보낸다. 흰색(255) = 다시 생성할 영역.

## 확대/축소·이동 (v0.31.0)

머리카락 끝, 손가락처럼 작은 부분을 칠하려면 원본을 크게 봐야 한다. 캔버스는
**화면 맞춤 배율 × `zoom`**으로 그리고, 확대해서 화면보다 커진 만큼만 `pan`으로
옮길 수 있다 (원본이 화면 밖으로 완전히 빠져나가지 않게 가둔다).

- 마우스 휠: 커서 아래 지점을 고정한 채 확대/축소
- 가운데·오른쪽 버튼 드래그, 또는 `Space`를 누른 채 왼쪽 드래그: 화면 이동
- `Ctrl`+`+` / `Ctrl`+`-` / `Ctrl`+`0`: 확대 / 축소 / 화면에 맞춤

브러시 크기는 **원본 픽셀 단위** 그대로다 — 확대하면 같은 브러시가 화면에서 크게
보이므로, 커서 자리에 실제 칠해질 크기의 원을 그려 보여 준다.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QBuffer, QByteArray, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ...core.i18n.manager import I18nManager
from .window_chrome import enable_window_controls

DEFAULT_BRUSH = 48
MIN_BRUSH = 4
MAX_BRUSH = 300
#: 마스크 오버레이 불투명도 — 칠한 영역이 눈에 띄면서 아래 원본도 보이는 정도.
MASK_OVERLAY_OPACITY = 0.5

#: 확대 배율 범위 — 화면 맞춤(1.0) 기준. 맞춤보다 작게는 줄이지 않는다
#: (그보다 작으면 칠하기만 불편해지고 얻는 게 없다).
MIN_ZOOM = 1.0
MAX_ZOOM = 16.0
#: 휠 한 칸·단추 한 번에 곱하는 배율.
ZOOM_STEP = 1.25


class MaskCanvas(QWidget):
    """원본을 배경으로 깔고 마스크를 반투명하게 겹쳐 그리는 캔버스."""

    #: 실제 표시 배율(원본 1픽셀이 화면 몇 픽셀인지)이 바뀌었을 때.
    zoom_changed = Signal(float)

    def __init__(self, source: QImage, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source = source
        self._source_pixmap = QPixmap.fromImage(source)
        self._overlay: QImage | None = None
        self._mask = QImage(source.size(), QImage.Format.Format_Grayscale8)
        self._mask.fill(0)
        self.brush_size = DEFAULT_BRUSH
        self.erasing = False
        self.zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._last_point: QPoint | None = None
        self._pan_anchor: QPointF | None = None
        self._pan_start = QPointF(0.0, 0.0)
        self._space_held = False
        self._hover: QPointF | None = None
        self.setMinimumSize(320, 320)
        self.setMouseTracking(True)  # 누르지 않아도 브러시 원이 커서를 따라오게
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)  # Space 이동을 받으려면 포커스가 필요

    # ── 마스크 ───────────────────────────────────────────

    @property
    def mask(self) -> QImage:
        return self._mask

    @mask.setter
    def mask(self, image: QImage) -> None:
        self._mask = image
        self._overlay = None
        self.update()

    # ── 좌표 변환 ────────────────────────────────────────

    def fit_scale(self) -> float:
        """원본 전체가 위젯에 들어가는 배율 (zoom 1.0일 때의 배율)."""
        if self._source.width() == 0 or self._source.height() == 0:
            return 1.0
        return min(self.width() / self._source.width(), self.height() / self._source.height())

    def view_scale(self) -> float:
        """실제 표시 배율 — 원본 1픽셀이 화면 몇 픽셀로 보이는가."""
        return self.fit_scale() * self.zoom

    def _pan_limit(self, scale: float) -> tuple[float, float]:
        """가운데에서 옮길 수 있는 최대 거리. 화면보다 작은 방향은 0 (가운데 고정)."""
        excess_x = self._source.width() * scale - self.width()
        excess_y = self._source.height() * scale - self.height()
        return max(0.0, excess_x / 2), max(0.0, excess_y / 2)

    def _clamp_pan(self) -> None:
        limit_x, limit_y = self._pan_limit(self.view_scale())
        self._pan = QPointF(
            min(max(self._pan.x(), -limit_x), limit_x),
            min(max(self._pan.y(), -limit_y), limit_y),
        )

    def _scaled_rect(self) -> tuple[float, float, float]:
        """(offset_x, offset_y, scale) — 원본의 화면상 왼쪽 위 위치와 배율."""
        scale = self.view_scale()
        offset_x = (self.width() - self._source.width() * scale) / 2 + self._pan.x()
        offset_y = (self.height() - self._source.height() * scale) / 2 + self._pan.y()
        return offset_x, offset_y, scale

    def _widget_to_image_f(self, pos: QPointF) -> QPointF:
        offset_x, offset_y, scale = self._scaled_rect()
        if scale == 0:
            return QPointF(0.0, 0.0)
        return QPointF((pos.x() - offset_x) / scale, (pos.y() - offset_y) / scale)

    def widget_to_image(self, pos: QPointF) -> QPoint:
        point = self._widget_to_image_f(pos)
        # int()는 0 쪽으로 잘라 -0.5가 0(원본 가장자리)이 된다. 원본 밖은 원본 밖으로 둔다.
        return QPoint(math.floor(point.x()), math.floor(point.y()))

    # ── 확대/축소·이동 ───────────────────────────────────

    def set_zoom(self, zoom: float, anchor: QPointF | None = None) -> None:
        """배율을 바꾼다. anchor(위젯 좌표) 아래의 원본 지점은 화면에서 제자리에 남는다."""
        zoom = min(max(zoom, MIN_ZOOM), MAX_ZOOM)
        if anchor is None:
            anchor = QPointF(self.width() / 2, self.height() / 2)
        image_point = self._widget_to_image_f(anchor)
        self.zoom = zoom
        scale = self.view_scale()
        offset_x = anchor.x() - image_point.x() * scale
        offset_y = anchor.y() - image_point.y() * scale
        self._pan = QPointF(
            offset_x - (self.width() - self._source.width() * scale) / 2,
            offset_y - (self.height() - self._source.height() * scale) / 2,
        )
        self._clamp_pan()
        self.update()
        self.zoom_changed.emit(scale)

    def zoom_in(self, anchor: QPointF | None = None) -> None:
        self.set_zoom(self.zoom * ZOOM_STEP, anchor)

    def zoom_out(self, anchor: QPointF | None = None) -> None:
        self.set_zoom(self.zoom / ZOOM_STEP, anchor)

    def reset_view(self) -> None:
        """화면에 맞춤 — 배율 1.0, 가운데 정렬."""
        self.zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.update()
        self.zoom_changed.emit(self.view_scale())

    def pan_by(self, dx: float, dy: float) -> None:
        self._pan = QPointF(self._pan.x() + dx, self._pan.y() + dy)
        self._clamp_pan()
        self.update()

    @property
    def pan(self) -> QPointF:
        return QPointF(self._pan)

    # ── 그리기 ───────────────────────────────────────────

    def paint_stroke(self, start: QPoint, end: QPoint) -> None:
        """이미지 좌표계에서 start→end 선분을 브러시 굵기로 칠한다."""
        painter = QPainter(self._mask)
        color = QColor(0, 0, 0) if self.erasing else QColor(255, 255, 255)
        pen = QPen(color, self.brush_size)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        if start == end:
            painter.drawPoint(start)  # 한 번 클릭 = 점 하나 (drawLine은 아무것도 그리지 않는다)
        else:
            painter.drawLine(start, end)
        painter.end()
        self._overlay = None
        self.update()

    def clear(self) -> None:
        self._mask.fill(0)
        self._overlay = None
        self.update()

    def has_content(self) -> bool:
        """칠해진 픽셀이 하나라도 있는가."""
        # Grayscale8 버퍼를 통째로 훑는다. 축소본 샘플링은 작은 점을 놓칠 수 있다.
        data = self._mask.constBits().tobytes()
        return data.count(0) != len(data)

    def _mask_overlay(self) -> QImage:
        """마스크를 반투명 빨강으로 보여 줄 ARGB 이미지 (칠할 때만 다시 만든다).

        마스크의 회색 강도를 그대로 **알파 채널**로 삼는다 — 칠한 곳(255)만 불투명한
        빨강이 되고 안 칠한 곳(0)은 완전히 투명해진다. 예전에는 마스크를 ARGB 위에
        drawImage로 얹고 SourceIn으로 빨강을 채웠는데, Grayscale8에는 알파 채널이 없어
        모든 픽셀이 불투명으로 변환됐다. 그래서 SourceIn이 화면 전체를 빨갛게 칠했고,
        칠하든 안 칠하든 똑같이 보여 브러시가 동작하지 않는 것처럼 보였다 (v0.3.2).
        """
        if self._overlay is None:
            overlay = QImage(self._mask.size(), QImage.Format.Format_ARGB32)
            overlay.fill(QColor(255, 60, 60))
            overlay.setAlphaChannel(self._mask)
            self._overlay = overlay
        return self._overlay

    # ── Qt 이벤트 ────────────────────────────────────────

    def _starts_pan(self, event) -> bool:
        button = event.button()
        if button in (Qt.MouseButton.MiddleButton, Qt.MouseButton.RightButton):
            return True
        return button == Qt.MouseButton.LeftButton and self._space_held

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt 콜백)
        if self._starts_pan(event):
            self._pan_anchor = event.position()
            self._pan_start = QPointF(self._pan)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.update()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        point = self.widget_to_image(event.position())
        self._last_point = point
        self.paint_stroke(point, point)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self._hover = event.position()
        if self._pan_anchor is not None:
            delta = event.position() - self._pan_anchor
            self._pan = QPointF(self._pan_start.x() + delta.x(), self._pan_start.y() + delta.y())
            self._clamp_pan()
            self.update()
            return
        if self._last_point is None:
            self.update()  # 브러시 원만 옮긴다
            return
        point = self.widget_to_image(event.position())
        self.paint_stroke(self._last_point, point)
        self._last_point = point

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._pan_anchor is not None:
            self._pan_anchor = None
            self._restore_cursor()
            self.update()
        self._last_point = None

    def wheelEvent(self, event) -> None:  # noqa: N802
        steps = event.angleDelta().y() / 120
        if steps == 0:
            event.ignore()
            return
        self.set_zoom(self.zoom * ZOOM_STEP**steps, event.position())
        event.accept()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_held = True
            if self._pan_anchor is None:
                self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_held = False
            if self._pan_anchor is None:
                self._restore_cursor()
            event.accept()
            return
        super().keyReleaseEvent(event)

    def _restore_cursor(self) -> None:
        if self._space_held:
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.unsetCursor()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = None
        self.update()
        super().leaveEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._clamp_pan()
        self.zoom_changed.emit(self.view_scale())

    def paintEvent(self, event) -> None:  # noqa: N802
        offset_x, offset_y, scale = self._scaled_rect()
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(30, 30, 30))
        if scale > 0 and not self._source.isNull():
            # 화면에 보이는 원본 영역만 그린다 — 16배 확대에서 원본 전체를 늘려 그리면 느리다.
            visible = QRectF(
                -offset_x / scale, -offset_y / scale, self.width() / scale, self.height() / scale
            ).intersected(QRectF(0, 0, self._source.width(), self._source.height()))
            painter.save()
            painter.translate(offset_x, offset_y)
            painter.scale(scale, scale)
            # 줄여 볼 땐 부드럽게, 확대해서 볼 땐 픽셀 그대로 — 경계를 정확히 칠할 수 있게.
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, scale < 1)
            painter.drawPixmap(visible, self._source_pixmap, visible)
            painter.setOpacity(MASK_OVERLAY_OPACITY)  # 아래 원본이 비쳐 보이게
            painter.drawImage(visible, self._mask_overlay(), visible)
            painter.restore()
        self._paint_brush_cursor(painter, scale)
        painter.end()

    def _paint_brush_cursor(self, painter: QPainter, scale: float) -> None:
        """커서 자리에 실제로 칠해질 크기의 원 — 흰·검정 두 겹이라 어느 배경에서도 보인다."""
        if self._hover is None or self._pan_anchor is not None or self._space_held:
            return
        radius = self.brush_size * scale / 2
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for color, width in ((QColor(0, 0, 0, 160), 3), (QColor(255, 255, 255, 230), 1)):
            painter.setPen(QPen(color, width))
            painter.drawEllipse(self._hover, radius, radius)


class MaskEditorDialog(QDialog):
    """마스크 편집 다이얼로그. 수락 시 mask_bytes()가 PNG를 돌려준다."""

    def __init__(
        self, i18n: I18nManager, image_bytes: bytes, initial_mask: bytes | None = None, parent=None
    ) -> None:
        super().__init__(parent)
        self._i18n = i18n
        tr = i18n.get_text

        source = QImage()
        source.loadFromData(QByteArray(image_bytes))
        self.canvas = MaskCanvas(source, self)
        if initial_mask:
            existing = QImage()
            if existing.loadFromData(QByteArray(initial_mask)) and not existing.isNull():
                self.canvas.mask = existing.convertToFormat(QImage.Format.Format_Grayscale8).scaled(
                    source.size()
                )

        self.setWindowTitle(tr("mask_editor.title"))
        # 마스크를 크게 놓고 칠할 수 있게 최대화 단추를 붙인다 (모달이라 최소화는 뺀다).
        enable_window_controls(self, minimize=False)
        self.resize(820, 720)

        layout = QVBoxLayout(self)
        hint = QLabel(tr("mask_editor.hint") + "\n" + tr("mask_editor.nav_hint"))
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addWidget(self.canvas, stretch=1)

        controls = QHBoxLayout()
        controls.addWidget(QLabel(tr("mask_editor.brush")))
        self.brush_slider = QSlider(Qt.Orientation.Horizontal)
        self.brush_slider.setRange(MIN_BRUSH, MAX_BRUSH)
        self.brush_slider.setValue(DEFAULT_BRUSH)
        self.brush_slider.valueChanged.connect(self._on_brush_changed)
        controls.addWidget(self.brush_slider, stretch=1)
        self.brush_value = QLabel(str(DEFAULT_BRUSH))
        controls.addWidget(self.brush_value)

        self.eraser_check = QCheckBox(tr("mask_editor.eraser"))
        self.eraser_check.toggled.connect(self._on_eraser_toggled)
        controls.addWidget(self.eraser_check)

        self.clear_button = QPushButton(tr("mask_editor.clear"))
        self.clear_button.clicked.connect(self.canvas.clear)
        controls.addWidget(self.clear_button)
        layout.addLayout(controls)

        bottom = QHBoxLayout()
        bottom.addWidget(QLabel(tr("mask_editor.zoom")))
        self.zoom_out_button = QPushButton("−")
        self.zoom_out_button.setToolTip(tr("mask_editor.zoom_out_tip"))
        self.zoom_out_button.setFixedWidth(32)
        self.zoom_out_button.clicked.connect(lambda: self.canvas.zoom_out())
        bottom.addWidget(self.zoom_out_button)
        self.zoom_label = QLabel()
        self.zoom_label.setMinimumWidth(48)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bottom.addWidget(self.zoom_label)
        self.zoom_in_button = QPushButton("+")
        self.zoom_in_button.setToolTip(tr("mask_editor.zoom_in_tip"))
        self.zoom_in_button.setFixedWidth(32)
        self.zoom_in_button.clicked.connect(lambda: self.canvas.zoom_in())
        bottom.addWidget(self.zoom_in_button)
        self.zoom_fit_button = QPushButton(tr("mask_editor.zoom_fit"))
        self.zoom_fit_button.setToolTip(tr("mask_editor.zoom_fit_tip"))
        self.zoom_fit_button.clicked.connect(self.canvas.reset_view)
        bottom.addWidget(self.zoom_fit_button)
        bottom.addStretch(1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr("mask_editor.done"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("mask_editor.cancel"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        bottom.addWidget(buttons)
        layout.addLayout(bottom)

        # 단축키 — 슬라이더 등 다른 위젯에 포커스가 있어도 창 어디서나 동작한다.
        for sequence, slot in (
            (QKeySequence.StandardKey.ZoomIn, self.canvas.zoom_in),
            (QKeySequence("Ctrl+="), self.canvas.zoom_in),  # 키보드에서 Shift 없이 누르는 +
            (QKeySequence.StandardKey.ZoomOut, self.canvas.zoom_out),
            (QKeySequence("Ctrl+0"), self.canvas.reset_view),
        ):
            shortcut = QShortcut(sequence, self)
            shortcut.activated.connect(lambda s=slot: s())

        self.canvas.zoom_changed.connect(self._on_zoom_changed)
        self._on_zoom_changed(self.canvas.view_scale())
        self.canvas.setFocus()  # 처음부터 Space 이동이 되게

    def _on_zoom_changed(self, scale: float) -> None:
        self.zoom_label.setText(f"{round(scale * 100)}%")
        self.zoom_out_button.setEnabled(self.canvas.zoom > MIN_ZOOM)
        self.zoom_in_button.setEnabled(self.canvas.zoom < MAX_ZOOM)

    def _on_brush_changed(self, value: int) -> None:
        self.canvas.brush_size = value
        self.brush_value.setText(str(value))
        self.canvas.update()  # 브러시 원 크기 갱신

    def _on_eraser_toggled(self, on: bool) -> None:
        self.canvas.erasing = on

    def has_mask(self) -> bool:
        return self.canvas.has_content()

    def mask_bytes(self) -> bytes | None:
        """칠한 내용이 있으면 원본 해상도 흑백 PNG 바이트, 없으면 None."""
        if not self.has_mask():
            return None
        buffer = QBuffer()
        buffer.open(QBuffer.OpenModeFlag.WriteOnly)
        self.canvas.mask.save(buffer, "PNG")
        return bytes(buffer.data())


def qimage_to_png(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QBuffer.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(buffer.data())


__all__ = ["DEFAULT_BRUSH", "MAX_ZOOM", "MIN_ZOOM", "MaskCanvas", "MaskEditorDialog", "qimage_to_png"]
