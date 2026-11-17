"""Map canvas for gui_mission.json frames.

Draws one clickable dot per frame at its GPS position. Clicking a dot emits
`frame_selected(frame_dict)`; connect that to your Additional Data panel.
"""
import json
import math
from pathlib import Path

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QLabel, QSizePolicy, QWidget


# --------------------------------------------------------------------------
# Data helpers (no Qt, easy to test)
# --------------------------------------------------------------------------
def load_frames(path):
    """Return the "frames" list from a mission JSON file."""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)["frames"]


def frame_position(frame):
    """(lat, lon) if the frame can be plotted, else None.

    Uses gps.latitude / gps.longitude (gated by gps.can_plot), so frames with
    no GPS fix are never placed on the map.
    """
    gps = frame.get("gps") or {}
    if not gps.get("can_plot"):
        return None
    lat, lon = gps.get("latitude"), gps.get("longitude")
    if lat is None or lon is None:  # fall back to the pre-computed map position
        pos = gps.get("map_position") or {}
        lat, lon = pos.get("latitude"), pos.get("longitude")
    if lat is None or lon is None:
        return None
    return lat, lon


def _sensor_text(sensor):
    if sensor.get("value") is None:
        why = sensor.get("reason") or sensor.get("match_status") or "no data"
        return f"unavailable ({why})"
    return f"{sensor['value']} {sensor.get('unit', '')}".strip()


def frame_details(frame):
    """Ordered {name: text} dict describing a frame, for the data panel."""
    gps = frame.get("gps") or {}
    pos = frame_position(frame)
    detections = frame.get("detections") or []
    confidences = [d["confidence"] for d in detections if d.get("confidence") is not None]

    rows = {
        "Frame": frame.get("id", "?"),
        "Timestamp": frame.get("timestamp", "?"),
        "GPS": f"{pos[0]:.5f}, {pos[1]:.5f}" if pos else "not plotted",
        "GPS fix": gps.get("fix") or gps.get("reason") or "none",
        "Source file": frame.get("source_file", "?"),
        "Processing": frame.get("processing_status", "?"),
        "Quality": (frame.get("quality") or {}).get("status", "?"),
    }
    reasons = (frame.get("quality") or {}).get("reasons") or []
    if reasons:
        rows["Quality reasons"] = ", ".join(reasons)

    classification = frame.get("classification") or {}
    rows["Classification"] = f"{classification.get('label')} ({classification.get('status')})"
    rows["Detections"] = str(len(detections))
    if confidences:
        rows["Max detection conf."] = f"{max(confidences):.2f}"

    for name, sensor in (frame.get("sensors") or {}).items():
        rows[name] = _sensor_text(sensor)

    rows["Review required"] = str(frame.get("review_required"))
    return rows


# --------------------------------------------------------------------------
# Widget
# --------------------------------------------------------------------------
class MapCanvas(QWidget):
    frame_selected = Signal(dict)

    MARGIN = 50
    DOT_RADIUS = 7

    def __init__(self, parent=None):
        super().__init__(parent)
        self._points = []     # [(frame, lat, lon), ...] plottable frames only
        self._skipped = 0     # frames without a usable GPS fix
        self._selected = None
        self.setMinimumSize(200, 150)
        self.setMouseTracking(True)

    def set_frames(self, frames):
        self._points = []
        for frame in frames:
            pos = frame_position(frame)
            if pos:
                self._points.append((frame, pos[0], pos[1]))
        self._skipped = len(frames) - len(self._points)
        self._selected = None
        self.update()

    def select_frame(self, frame):
        """Highlight a frame programmatically (e.g. from a list panel)."""
        self._selected = frame
        self.update()

    # -- projection --------------------------------------------------------
    def _screen_points(self):
        """Pixel position for each plottable frame (same order as _points)."""
        if not self._points:
            return []
        lat_mid = sum(p[1] for p in self._points) / len(self._points)
        k = math.cos(math.radians(lat_mid))  # shrink longitude so shapes aren't stretched
        xs = [p[2] * k for p in self._points]
        ys = [-p[1] for p in self._points]   # screen y grows downward, latitude grows north

        x_min, x_max, y_min, y_max = min(xs), max(xs), min(ys), max(ys)
        w, h = x_max - x_min, y_max - y_min
        avail_w = max(self.width() - 2 * self.MARGIN, 1)
        avail_h = max(self.height() - 2 * self.MARGIN, 1)

        scales = []
        if w > 0:
            scales.append(avail_w / w)
        if h > 0:
            scales.append(avail_h / h)
        scale = min(scales) if scales else 0.0  # all points identical -> centered

        off_x = (self.width() - w * scale) / 2
        off_y = (self.height() - h * scale) / 2
        return [QPointF(off_x + (x - x_min) * scale, off_y + (y - y_min) * scale)
                for x, y in zip(xs, ys)]

    # -- painting ----------------------------------------------------------
    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor("#2b2b2b"))

        pts = self._screen_points()
        if not pts:
            painter.setPen(QColor("#aaaaaa"))
            painter.drawText(self.rect(), Qt.AlignCenter, "No frames with a GPS fix")
        else:
            painter.setPen(QPen(QColor("#555555"), 1, Qt.DashLine))
            for a, b in zip(pts, pts[1:]):
                painter.drawLine(a, b)

            for (frame, _lat, _lon), pt in zip(self._points, pts):
                selected = frame is self._selected
                painter.setPen(QPen(QColor("#ffffff") if selected else QColor("#1b1b1b"), 2))
                painter.setBrush(QColor("#ffca28") if selected else QColor("#4fc3f7"))
                r = self.DOT_RADIUS + (2 if selected else 0)
                painter.drawEllipse(pt, r, r)

                painter.setPen(QColor("#cccccc"))
                painter.drawText(pt + QPointF(r + 4, 4), frame.get("id", ""))

        if self._skipped:
            painter.setPen(QColor("#888888"))
            painter.drawText(10, self.height() - 10,
                             f"{self._skipped} frame(s) without GPS fix not shown")

    # -- interaction -------------------------------------------------------
    def _frame_at(self, pos):
        hit_r = self.DOT_RADIUS + 4
        best, best_d = None, hit_r
        for (frame, _lat, _lon), pt in zip(self._points, self._screen_points()):
            d = math.hypot(pt.x() - pos.x(), pt.y() - pos.y())
            if d <= best_d:
                best, best_d = frame, d
        return best

    def mouseMoveEvent(self, event):
        over = self._frame_at(event.position()) is not None
        self.setCursor(Qt.PointingHandCursor if over else Qt.ArrowCursor)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        frame = self._frame_at(event.position())
        if frame is not None:
            self._selected = frame
            self.update()
            self.frame_selected.emit(frame)


# --------------------------------------------------------------------------
# Image viewer for the Camera Feed panel
# --------------------------------------------------------------------------
class ImageViewer(QLabel):
    """Shows <image_dir>/<name>.<ext>, scaled to fit while keeping aspect ratio."""

    EXTENSIONS = (".png", ".jpg", ".jpeg", ".bmp")

    def __init__(self, image_dir, parent=None):
        super().__init__("No frame selected", parent)
        self.image_dir = Path(image_dir)

        print(self.image_dir)

        self._pixmap = None
        self.setAlignment(Qt.AlignCenter)
        self.setStyleSheet("background: #1b1b1b; color: #aaaaaa;")
        # Ignored lets the panel shrink below the image's native size
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)

    def show_image(self, name):
        
        path = self.image_dir / f"{name}"

        if path.is_file():
            pixmap = QPixmap(str(path))
            if not pixmap.isNull():
                self._pixmap = pixmap
                self._rescale()
                return
        self._pixmap = None
        self.clear()
        self.setText(f"Image not found: {name}")

    def _rescale(self):
        if self._pixmap is not None:
            self.setPixmap(self._pixmap.scaled(
                self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()

    def show_image_file(self, relative_path):
        path = self.image_dir / relative_path

        pixmap = QPixmap(str(path)) if path.is_file() else QPixmap()
        if pixmap.isNull():
            self._pixmap = None
            self.clear()
            self.setText(f"Image not found: {relative_path}")
            return
        self._pixmap = pixmap
        self._rescale()