"""Basic PySide6 framework with Adobe-style dockable panels.

Install:  pip install PySide6
Run:      python basic_qt_app.py

Drag a panel's title bar to move it, drop it on an edge to dock it, drop it
on another panel to tab it, or drag it out to float it. Layout is saved on
exit and restored on next launch.

Live input: the terminal you launched from continuously prompts for a JSON
log point, e.g.
{"logged_utc":"2026-11-17T21:38:55.485+00:00","gps":{"lat":0.0,"lon":0.0},
 "conductivity":{"ec_uS_cm":0.0,"salinity_psu":0.0},"ph":{"ph":7.149},
 "temperature":{"temp_c":23.188}}
(paste it on a single line). Each point is added to the map and shown in the
data panel.
"""


# {"logged_utc":"2026-11-17T21:38:55.485+00:00","gps":{"lat":41.93003,"lon":-70.01997},"conductivity":{"ec_uS_cm":0.0,"salinity_psu":0.0},"ph":{"ph":7.149},"temperature":{"temp_c":23.188}}
import json
import sys
from pathlib import Path
from pprint import pformat

import paho.mqtt.client as mqtt

from PySide6.QtCore import QObject, QSettings, Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDockWidget,
    QHeaderView,
    QListWidget,
    QMainWindow,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
)

from map_canvas import MapCanvas, ImageViewer, frame_details

# MQTT config
BROKER = "10.210.31.227"
PORT = 1883
USERNAME = "rov"
PASSWORD = "owenisgreat"
TOPICS = ["oystare/#"]

class DataPanel(QTableWidget):
    """Displays name/value pairs. Call set_value() to add or update a row."""

    def __init__(self, parent=None):
        super().__init__(0, 2, parent)
        self.setHorizontalHeaderLabels(["Name", "Value"])
        self.verticalHeader().hide()
        self.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setWordWrap(True)
        self._rows = {}  # name -> row index

    def set_value(self, name, value):
        text = value if isinstance(value, str) else pformat(value)
        row = self._rows.get(name)
        if row is None:
            row = self.rowCount()
            self.insertRow(row)
            self._rows[name] = row
            self.setItem(row, 0, QTableWidgetItem(str(name)))
            self.setItem(row, 1, QTableWidgetItem())
        self.item(row, 1).setText(text)
        self.resizeRowToContents(row)

    def set_values(self, mapping):
        for name, value in mapping.items():
            self.set_value(name, value)

    def clear_values(self):
        self.setRowCount(0)
        self._rows.clear()

class MqttReader(QObject):
    """Subscribes to MQTT topics and emits each message payload as text.

    paho runs its network loop on its own thread; emitting a Signal from there
    is safe because Qt queues it to the GUI thread.
    """

    line_received = Signal(str)
    status = Signal(str)

    def __init__(self):
        super().__init__()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.username_pw_set(USERNAME, PASSWORD)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def start(self):
        # connect_async + loop_start: never blocks the GUI, and retries
        # automatically if the broker is unreachable at launch.
        self.client.connect_async(BROKER, PORT, keepalive=60)
        self.client.loop_start()

    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        self.status.emit(f"MQTT connected: {reason_code}")
        client.subscribe([(topic, 0) for topic in TOPICS])  # re-runs on reconnect

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        self.status.emit(f"MQTT disconnected: {reason_code}")

    def _on_message(self, client, userdata, msg):
        self.line_received.emit(msg.payload.decode(errors="replace"))

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Basic Qt Framework")
        self.resize(1200, 800)

        # Allow panels to be nested, tabbed, and animated when moved
        self.setDockOptions(
            QMainWindow.AnimatedDocks
            | QMainWindow.AllowNestedDocks
            | QMainWindow.AllowTabbedDocks
        )

        # Central area: the map
        self.map_canvas = MapCanvas()
        self.setCentralWidget(self.map_canvas)

        self.camera_feed = ImageViewer(Path(__file__).parent)
        self.add_panel("Camera Feed", self.camera_feed, Qt.RightDockWidgetArea)

        # Dockable panels: add as many as you like
        self.add_panel("Control Panel", QListWidget(), Qt.LeftDockWidgetArea)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.add_panel("Log", self.log, Qt.BottomDockWidgetArea)

        self.data_panel = DataPanel()
        self.add_panel("Additional Data", self.data_panel, Qt.BottomDockWidgetArea)

        # Live data points shown on the map
        self.frames = []
        self.map_canvas.frame_selected.connect(self.show_frame_details)
        self.map_canvas.set_frames(self.frames)

        # List of Points
        self.points_list = QListWidget()
        self.points_list.currentRowChanged.connect(self.on_point_row_selected)
        self.add_panel("Points", self.points_list, Qt.LeftDockWidgetArea)

        self.build_menu()

        # Remember the default layout so it can be reset, then restore saved one
        self.default_state = self.saveState()
        self.load_layout()

        # Start listening for pasted log points
                # Start listening for MQTT log points
        self.reader = MqttReader()
        self.reader.line_received.connect(self.on_log_line)
        self.reader.status.connect(self.log.append)
        self.reader.start()

    def add_panel(self, title, widget, area):
        """Create a dockable panel and add it to the window."""
        dock = QDockWidget(title, self)
        dock.setObjectName(title)  # required for saving/restoring layout
        dock.setWidget(widget)
        dock.setAllowedAreas(Qt.AllDockWidgetAreas)
        self.addDockWidget(area, dock)
        return dock

    def build_menu(self):
        view_menu = self.menuBar().addMenu("&View")

        # One show/hide toggle per panel
        for dock in self.findChildren(QDockWidget):
            view_menu.addAction(dock.toggleViewAction())

        view_menu.addSeparator()
        reset = QAction("Reset Layout", self)
        reset.triggered.connect(lambda: self.restoreState(self.default_state))
        view_menu.addAction(reset)

    def load_layout(self):
        settings = QSettings("MyApp", "BasicQtFramework")
        geometry = settings.value("geometry")
        state = settings.value("state")
        if geometry:
            self.restoreGeometry(geometry)
        if state:
            self.restoreState(state)

    def closeEvent(self, event):
        settings = QSettings("MyApp", "BasicQtFramework")
        settings.setValue("geometry", self.saveGeometry())
        settings.setValue("state", self.saveState())
        self.reader.stop()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Live data handling
    # ------------------------------------------------------------------
    def on_log_line(self, text):
        try:
            d = json.loads(text)
            lat = d["gps"]["lat"]
            lon = d["gps"]["lon"]
            has_fix = True #not (lat == 0.0 and lon == 0.0)  # 0,0 = placeholder, not a real fix

            frame = {
                "source": "live",
                "id": f"#{len(self.frames) + 1}",   # label drawn next to the dot
                "timestamp": d["logged_utc"],
                "gps": {
                    "can_plot": has_fix,
                    "latitude": lat,
                    "longitude": lon,
                },
                "lat": lat,
                "lon": lon,
                "ec_uS_cm": d["conductivity"]["ec_uS_cm"],
                "salinity_psu": d["conductivity"]["salinity_psu"],
                "ph": d["ph"]["ph"],
                "temp_c": d["temperature"]["temp_c"],
            }
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            self.log.append(f"Bad input ({type(e).__name__}: {e})")
            return

        self.frames.append(frame)
        self.map_canvas.set_frames(self.frames)  # redraw with the new point
        label = f"{frame['id']}  {frame['timestamp']}"
        if not frame["gps"]["can_plot"]:
            label += "  (no GPS)"
        self.points_list.addItem(label)
        self.points_list.setCurrentRow(self.points_list.count() - 1)  # select newest
        self.log.append(f"Added point #{len(self.frames)} @ {frame['timestamp']}")

    def show_live_details(self, frame):
        self.data_panel.clear_values()
        self.data_panel.set_values({
            "Time (UTC)": frame["timestamp"],
            "Position": (frame["lat"], frame["lon"]),
            "Conductivity (µS/cm)": frame["ec_uS_cm"],
            "Salinity (PSU)": frame["salinity_psu"],
            "pH": frame["ph"],
            "Temperature (°C)": frame["temp_c"],
        })

    def show_frame_details(self, frame):
        # Live points have no image data; route them to the sensor display.
        if frame.get("source") == "live":
            self.show_live_details(frame)
            return
        self.data_panel.clear_values()
        self.data_panel.set_values(frame_details(frame))
        self.camera_feed.show_image(frame["processed_frame"])

    def on_point_row_selected(self, row):
        if 0 <= row < len(self.frames):
            frame = self.frames[row]
            self.map_canvas.select_frame(frame)
            self.show_frame_details(frame)

    def _select_row_for(self, frame):
        """Sync the list selection to a frame without re-triggering the list's signal."""
        for i, f in enumerate(self.frames):
            if f is frame:
                self.points_list.blockSignals(True)
                self.points_list.setCurrentRow(i)
                self.points_list.blockSignals(False)
                return

    def show_frame_details(self, frame):
        self._select_row_for(frame)   # keeps the list in sync when you click a map dot
        if frame.get("source") == "live":
            self.show_live_details(frame)
            return
        self.data_panel.clear_values()
        self.data_panel.set_values(frame_details(frame))
        self.camera_feed.show_image(frame["processed_frame"])

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())