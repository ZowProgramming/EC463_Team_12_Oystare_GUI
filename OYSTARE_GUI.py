"""Basic PySide6 framework with Adobe-style dockable panels.

Install:  pip install PySide6 paho-mqtt pymavlink
Run:      python basic_qt_app.py

Drag a panel's title bar to move it, drop it on an edge to dock it, drop it
on another panel to tab it, or drag it out to float it. Layout is saved on
exit and restored on next launch.

Live input: sensor log points arrive over MQTT (topic oystare/#) as JSON, e.g.
{"logged_utc":"2026-11-17T21:38:55.485+00:00","gps":{"lat":0.0,"lon":0.0},
 "conductivity":{"ec_uS_cm":0.0,"salinity_psu":0.0},"ph":{"ph":7.149},
 "temperature":{"temp_c":23.188}}
Each point is added to the map and shown in the data panel.

Control: the Control Panel has throttle / pwm / seconds boxes and a Run button
that launches gui_link_test.py (must sit next to this file) with those values,
exactly like running it from the command line.
"""

import json
import sys
from pathlib import Path
from pprint import pformat

import paho.mqtt.client as mqtt

from PySide6.QtCore import QObject, QProcess, QSettings, Qt, Signal
from PySide6.QtGui import QAction, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDockWidget,
    QDoubleSpinBox,
    QFormLayout,
    QHeaderView,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QWidget,
)

from map_canvas import MapCanvas, ImageViewer, frame_details

# MQTT config
BROKER = "192.168.8.225"
PORT = 1883
USERNAME = "rov"
PASSWORD = "owenisgreat"
TOPICS = ["oystare/#"]

# Link-test script launched by the Control Panel
LINK_TEST_SCRIPT = Path(__file__).parent / "gui_link_test.py"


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


class ControlPanel(QWidget):
    """Input boxes + Run button that launch gui_link_test.py as a subprocess."""

    output = Signal(str)  # raw text from the script, for the log

    def __init__(self, script_path, parent=None):
        super().__init__(parent)
        self.script_path = Path(script_path)

        self.conn = QLineEdit("tcp:127.0.0.1:5760")
        self.conn.setPlaceholderText("blank = default UDP 14550")
        self.throttle = QDoubleSpinBox()
        self.throttle.setRange(1, 100)
        self.throttle.setValue(10)
        self.throttle.setSuffix(" %")

        self.pwm = QSpinBox()
        self.pwm.setRange(0, 2500)
        self.pwm.setSpecialValueText("(use throttle)")  # 0 = not used
        self.pwm.setValue(0)

        self.secs = QDoubleSpinBox()
        self.secs.setRange(0.1, 30)
        self.secs.setValue(2.0)
        self.secs.setSuffix(" s")

        self.no_pulse = QCheckBox("Arm / mode test only (--no-pulse)")

        self.run_btn = QPushButton("Run")
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setEnabled(False)

        form = QFormLayout(self)
        form.addRow("Connection", self.conn)
        form.addRow("Throttle", self.throttle)
        form.addRow("PWM (advanced)", self.pwm)
        form.addRow("Seconds", self.secs)
        form.addRow(self.no_pulse)
        form.addRow(self.run_btn)
        form.addRow(self.stop_btn)

        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.setWorkingDirectory(str(self.script_path.parent))
        self.proc.readyReadStandardOutput.connect(self._read_output)
        self.proc.started.connect(self._on_started)
        self.proc.finished.connect(self._on_finished)

        self.run_btn.clicked.connect(self.run)
        self.stop_btn.clicked.connect(self.stop)

    def build_args(self):
        args = ["-u", str(self.script_path)]  # -u = unbuffered, so output streams live
        conn = self.conn.text().strip()
        if conn:
            args += ["--conn", conn]
        if self.pwm.value() > 0:
            args += ["--pwm", str(self.pwm.value())]
        else:
            args += ["--throttle", f"{self.throttle.value():g}"]
        args += ["--secs", f"{self.secs.value():g}"]
        if self.no_pulse.isChecked():
            args.append("--no-pulse")
        return args

    def run(self):
        if self.proc.state() != QProcess.NotRunning:
            return
        args = self.build_args()
        cmd = "python " + " ".join(args[1:])
        answer = QMessageBox.warning(
            self, "Confirm",
            f"This will run:\n\n{cmd}\n\n"
            "Is the thruster safe (in water / secured) and the kill switch ready?",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        self.output.emit(f"\n$ {cmd}\n")
        self.proc.start(sys.executable, args)

    def stop(self):
        # NOTE: this kills the script outright, so its cleanup (release throttle,
        # HOLD, disarm) does NOT run. Use the physical kill switch if in doubt.
        if self.proc.state() != QProcess.NotRunning:
            self.proc.kill()

    def _on_started(self):
        self.run_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        # Answer the script's "Kill switch ready? Type yes:" prompt;
        # the confirmation dialog above already asked the human.
        self.proc.write(b"yes\n")

    def _on_finished(self, code, status):
        self.run_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.output.emit(f"\n[script exited with code {code}]\n")

    def _read_output(self):
        self.output.emit(bytes(self.proc.readAllStandardOutput()).decode(errors="replace"))

    def shutdown(self):
        if self.proc.state() != QProcess.NotRunning:
            self.proc.kill()
            self.proc.waitForFinished(1000)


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

        # Log widget is created up front so other panels can write to it
        self.log = QTextEdit()
        self.log.setReadOnly(True)

        self.camera_feed = ImageViewer(Path(__file__).parent)
        self.add_panel("Camera Feed", self.camera_feed, Qt.RightDockWidgetArea)

        # Control panel: runs gui_link_test.py with the entered values
        self.control_panel = ControlPanel(LINK_TEST_SCRIPT)
        self.control_panel.output.connect(self.append_raw)
        self.add_panel("Control Panel", self.control_panel, Qt.LeftDockWidgetArea)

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
        self.control_panel.shutdown()
        self.reader.stop()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Log helper
    # ------------------------------------------------------------------
    def append_raw(self, text):
        """Append script output without forcing a newline after every chunk."""
        self.log.moveCursor(QTextCursor.End)
        self.log.insertPlainText(text)
        self.log.moveCursor(QTextCursor.End)

    # ------------------------------------------------------------------
    # Live data handling
    # ------------------------------------------------------------------
    def on_log_line(self, text):
        try:
            d = json.loads(text)
            lat = d["gps"]["lat"]
            lon = d["gps"]["lon"]
            has_fix = True  # not (lat == 0.0 and lon == 0.0)  # 0,0 = placeholder, not a real fix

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
        # Live points have no image data; route them to the sensor display.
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