import os
import sys
import re
import json
import time
import socket
import base64
import struct
import subprocess
import serial
import serial.tools.list_ports
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QGridLayout, QLabel, QPushButton, QComboBox, QDial, QFrame, QTextEdit,
    QSystemTrayIcon, QMenu, QDialog, QListWidget, QListWidgetItem,
    QDialogButtonBox, QLineEdit, QSpinBox
)
from PyQt6.QtGui import QIcon, QPixmap, QPainter, QColor, QAction
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer

# ==========================================
# 80 SIGNALE PRO UMDREHUNG = 4.5° PRO TICK
# ==========================================
PULSES_PER_REV = 80.0
DEGREES_PER_TICK = 360.0 / PULSES_PER_REV
VOLUME_STEP_PER_TICK = 2.0  # Lautstärke-Änderung (0..100) pro Tick
DEFAULT_BAUDRATE = 115200
RECONNECT_INTERVAL_MS = 2000
BUTTON_COOLDOWN_SEC = 0.5
DEFAULT_WS_HOST = "127.0.0.1"
DEFAULT_WS_PORT = 1884
FALLBACK_WS_PORTS = [1824] + list(range(1884, 1894))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
SCRIPTS_DIR = os.path.join(BASE_DIR, "scripts")


def make_scripts_executable():
    if not os.path.isdir(SCRIPTS_DIR) or sys.platform == "win32":
        return
    for entry in os.scandir(SCRIPTS_DIR):
        if not entry.is_file():
            continue
        try:
            mode = os.stat(entry.path).st_mode
            new_mode = mode | 0o755
            if new_mode != mode:
                os.chmod(entry.path, new_mode)
        except Exception as e:
            print(f"Konnte Rechte für {entry.name} nicht setzen: {e}")


def ensure_scripts_dir():
    try:
        os.makedirs(SCRIPTS_DIR, exist_ok=True)
        make_scripts_executable()
    except Exception as e:
        print(f"Konnte scripts-Ordner nicht erstellen: {e}")


def load_config():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config(data):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"Konnte config.json nicht speichern: {e}")


def create_tray_icon():
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#007acc"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 12, 12)
    painter.setPen(QColor("#ffffff"))
    font = painter.font()
    font.setBold(True)
    font.setPointSize(20)
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "A")
    painter.end()
    return QIcon(pixmap)


# ==========================================
# WAVE LINK WEBSOCKET CLIENT (JSON-RPC 2.0)
# ==========================================
class WaveLinkClient:
    """
    Verbindet sich mit Elgato Wave Link über WebSocket (JSON-RPC 2.0)
    und liest ausschließlich echte Ziele (Channels, Mixes, Input/Output Devices)
    sowie sendet Änderungen.
    """
    def __init__(self, host=DEFAULT_WS_HOST, port=DEFAULT_WS_PORT, log_fn=None):
        self.host = host
        self.port = port
        self.log_fn = log_fn or (lambda msg: None)
        self._rpc_id = 1
        self.target_levels = {}  # key -> float (0.0 .. 100.0)

    def _next_id(self):
        self._rpc_id += 1
        return self._rpc_id

    def discover_port(self):
        candidate_paths = []
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if local_app_data:
            candidate_paths.append(
                os.path.join(local_app_data, "Packages", "Elgato.WaveLink_g54w8ztgkx496", "LocalState", "ws-info.json")
            )
            candidate_paths.append(
                os.path.join(local_app_data, "Elgato", "WaveLink", "ws-info.json")
            )
        xdg_config = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        candidate_paths.append(os.path.join(xdg_config, "Elgato", "WaveLink", "ws-info.json"))

        for path in candidate_paths:
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        info = json.load(f)
                        p = info.get("port")
                        if isinstance(p, int) and 1 <= p <= 65535:
                            return p
                except Exception:
                    pass
        return self.port

    def _raw_ws_exchange(self, port, payload_obj, timeout=0.6):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET / HTTP/1.1\r\n"
            f"Host: {self.host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("utf-8")

        sock = socket.create_connection((self.host, port), timeout=timeout)
        sock.settimeout(timeout)
        try:
            sock.sendall(req)
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = sock.recv(1024)
                if not chunk:
                    raise ConnectionError("WebSocket-Handshake fehlgeschlagen")
                resp += chunk
            if b"101" not in resp.split(b"\r\n", 1)[0]:
                raise ConnectionError("Kein HTTP 101 Switching Protocols")

            raw_msg = json.dumps(payload_obj).encode("utf-8")
            mask = os.urandom(4)
            header = bytearray([0x81])
            length = len(raw_msg)
            if length < 126:
                header.append(0x80 | length)
            elif length < 65536:
                header.append(0x80 | 126)
                header.extend(struct.pack("!H", length))
            else:
                header.append(0x80 | 127)
                header.extend(struct.pack("!Q", length))
            header.extend(mask)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(raw_msg))
            sock.sendall(bytes(header) + masked)

            try:
                frame_hdr = sock.recv(2)
                if len(frame_hdr) >= 2:
                    plen = frame_hdr[1] & 0x7F
                    if plen == 126:
                        ext = sock.recv(2)
                        plen = struct.unpack("!H", ext)[0] if len(ext) == 2 else 0
                    elif plen == 127:
                        ext = sock.recv(8)
                        plen = struct.unpack("!Q", ext)[0] if len(ext) == 8 else 0
                    body = b""
                    while len(body) < plen:
                        c = sock.recv(plen - len(body))
                        if not c:
                            break
                        body += c
                    if body:
                        return json.loads(body.decode("utf-8", errors="ignore"))
            except socket.timeout:
                return None
        finally:
            try:
                sock.close()
            except Exception:
                pass
        return None

    def send_rpc(self, method, params=None):
        ports_to_try = []
        discovered = self.discover_port()
        for p in [self.port, discovered] + FALLBACK_WS_PORTS:
            if p and p not in ports_to_try:
                ports_to_try.append(p)

        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
        }
        if params is not None:
            payload["params"] = params

        for p in ports_to_try:
            try:
                res = self._raw_ws_exchange(p, payload)
                self.port = p
                return True, res
            except Exception:
                continue
        return False, None

    def fetch_available_targets(self):
        """
        Holt ausschließlich echte Ziele (Channels, Mixes, Input/Output Devices)
        vom Wave-Link-WebSocket.
        """
        targets = []
        seen = set()

        def add_target(kind, item_id, label, current_val=None):
            if not item_id:
                return
            key = f"{kind}:{item_id}"
            if key in seen:
                return
            seen.add(key)
            if current_val is not None and key not in self.target_levels:
                try:
                    val = float(current_val)
                    if 0.0 <= val <= 1.0:
                        val *= 100.0
                    self.target_levels[key] = max(0.0, min(100.0, val))
                except Exception:
                    pass
            targets.append({
                "key": key,
                "kind": kind,
                "id": str(item_id),
                "label": f"[{kind}] {label} ({item_id})",
            })

        for method, kind, list_keys in [
            ("getChannels", "Channel", ["channels", "items"]),
            ("getMixes", "Mix", ["mixes", "items"]),
            ("getInputDevices", "Input", ["inputDevices", "devices", "items"]),
            ("getOutputDevices", "Output", ["outputDevices", "devices", "items"]),
        ]:
            ok, resp = self.send_rpc(method)
            if not ok or not isinstance(resp, dict):
                continue
            result = resp.get("result")
            items = []
            if isinstance(result, list):
                items = result
            elif isinstance(result, dict):
                for lk in list_keys:
                    if isinstance(result.get(lk), list):
                        items = result[lk]
                        break
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_id = item.get("id") or item.get("identifier") or item.get("name")
                name = item.get("name") or item.get("title") or str(item_id)
                lvl = item.get("level")
                if lvl is None and isinstance(item.get("gain"), dict):
                    lvl = item["gain"].get("value")
                add_target(kind, item_id, name, lvl)

        return targets

    def adjust_target(self, target_key, direction):
        if ":" not in target_key:
            return
        kind, item_id = target_key.split(":", 1)
        current = self.target_levels.get(target_key, 50.0)
        delta = VOLUME_STEP_PER_TICK if direction == "r" else -VOLUME_STEP_PER_TICK
        new_val = max(0.0, min(100.0, current + delta))
        self.target_levels[target_key] = new_val

        norm_val = round(new_val / 100.0, 4)
        pct_val = int(round(new_val))

        if kind == "Channel":
            method = "setChannel"
            params = {"id": item_id, "level": norm_val}
        elif kind == "Mix":
            method = "setMix"
            params = {"id": item_id, "level": norm_val}
        elif kind == "Input":
            method = "setInputDevice"
            params = {"id": item_id, "gain": {"value": pct_val}}
        elif kind == "Output":
            method = "setOutputDevice"
            params = {"outputDevice": {"id": item_id, "level": norm_val}}
        else:
            return

        ok, _ = self.send_rpc(method, params)
        if ok:
            self.log_fn(f"WaveLink [{self.port}] {method} {item_id} -> {pct_val}%")
        else:
            self.log_fn(f"WaveLink nicht erreichbar (Ziel {item_id} lokal -> {pct_val}%)")


# ==========================================
# AUSWAHLMENÜ FÜR DREHREGLER (MEHRFACHAUSWAHL)
# ==========================================
class EncoderTargetDialog(QDialog):
    def __init__(self, cell_id, targets, selected_keys, ws_host, ws_port, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Wave Link Ziele für {cell_id}")
        self.resize(440, 380)

        layout = QVBoxLayout(self)

        conn_row = QHBoxLayout()
        conn_row.addWidget(QLabel("WS Host:"))
        self.host_edit = QLineEdit(ws_host)
        conn_row.addWidget(self.host_edit)
        conn_row.addWidget(QLabel("Port:"))
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(ws_port))
        conn_row.addWidget(self.port_spin)
        layout.addLayout(conn_row)

        layout.addWidget(QLabel("Wähle eine oder mehrere Aktionen/Ziele, die dieser Regler steuert:"))

        self.list_widget = QListWidget()
        for t in targets:
            item = QListWidgetItem(t["label"])
            item.setData(Qt.ItemDataRole.UserRole, t["key"])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            is_checked = t["key"] in selected_keys
            item.setCheckState(Qt.CheckState.Checked if is_checked else Qt.CheckState.Unchecked)
            self.list_widget.addItem(item)
        layout.addWidget(self.list_widget)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def get_selected_keys(self):
        keys = []
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                keys.append(item.data(Qt.ItemDataRole.UserRole))
        return keys

    def get_ws_settings(self):
        return self.host_edit.text().strip() or DEFAULT_WS_HOST, int(self.port_spin.value())


# ==========================================
# 1. SERIAL WORKER THREAD
# ==========================================
class SerialReaderThread(QThread):
    data_received = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    disconnected = pyqtSignal()

    def __init__(self, port, baudrate=DEFAULT_BAUDRATE):
        super().__init__()
        self.port = port
        self.baudrate = baudrate
        self.running = True
        self.ser = None

    def run(self):
        try:
            self.ser = serial.Serial(self.port, self.baudrate, timeout=0.1)
            while self.running:
                if self.ser.in_waiting > 0:
                    line = self.ser.readline().decode('utf-8', errors='ignore').strip()
                    if line:
                        self.data_received.emit(line)
        except Exception as e:
            if self.running:
                self.error_occurred.emit(str(e))
        finally:
            if self.ser and self.ser.is_open:
                try:
                    self.ser.close()
                except Exception:
                    pass
            if self.running:
                self.disconnected.emit()

    def stop(self):
        self.running = False
        if self.ser and self.ser.is_open:
            try:
                self.ser.close()
            except Exception:
                pass
        self.wait()


# ==========================================
# 2. WIDGETS FÜR ROTARY ENCODER & BUTTONS
# ==========================================
class RotaryEncoderWidget(QFrame):
    clicked = pyqtSignal(str)

    def __init__(self, name):
        super().__init__()
        self.cell_name = name
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.angle = 0.0
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet("""
            RotaryEncoderWidget {
                background-color: #2b2b2b;
                border: 1px solid #444;
                border-radius: 8px;
            }
            RotaryEncoderWidget:hover {
                border: 1px solid #00a8ff;
            }
            QLabel { color: #ffffff; background: transparent; font-weight: bold; }
        """)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.title = QLabel(f"{name} (RE)")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.dial = QDial()
        self.dial.setRange(0, 360)
        self.dial.setValue(0)
        self.dial.setNotchesVisible(True)
        self.dial.setWrapping(True)
        self.dial.setEnabled(False)
        self.dial.setFixedSize(85, 85)

        self.val_label = QLabel("0°")
        self.val_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.val_label.setStyleSheet("color: #00d2ff; background: transparent; font-size: 13px;")

        self.binding_label = QLabel("Klick: Ziel wählen")
        self.binding_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.binding_label.setStyleSheet("color: #aaaaaa; background: transparent; font-size: 11px;")

        layout.addWidget(self.title)
        layout.addWidget(self.dial)
        layout.addWidget(self.val_label)
        layout.addWidget(self.binding_label)

    def set_bindings_summary(self, keys):
        if not keys:
            self.binding_label.setText("Klick: Ziel wählen")
        else:
            short = ", ".join(k.split(":", 1)[1] if ":" in k else k for k in keys)
            self.binding_label.setText(short)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.cell_name)
        super().mousePressEvent(event)

    def rotate(self, direction):
        if direction == 'r':
            self.angle = (self.angle + DEGREES_PER_TICK) % 360.0
        elif direction == 'l':
            self.angle = (self.angle - DEGREES_PER_TICK) % 360.0
        else:
            return
        deg = int(round(self.angle)) % 360
        self.dial.setValue(deg)
        self.val_label.setText(f"{deg}°")


class ButtonIndicatorWidget(QFrame):
    def __init__(self, name):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setMinimumSize(110, 110)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.title = QLabel(f"{name} (BTN)")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.status_label = QLabel("RELEASED")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout.addWidget(self.title)
        layout.addWidget(self.status_label)

        self.release_timer = QTimer(self)
        self.release_timer.setSingleShot(True)
        self.release_timer.timeout.connect(lambda: self.set_pressed(False))

        self.set_pressed(False)

    def pulse(self, duration_ms=250):
        self.set_pressed(True)
        self.release_timer.start(duration_ms)

    def set_pressed(self, is_pressed):
        if is_pressed:
            self.setStyleSheet("""
                ButtonIndicatorWidget {
                    background-color: #2ecc71;
                    border: 2px solid #27ae60;
                    border-radius: 8px;
                }
                QLabel { color: #000000; background: transparent; font-weight: bold; }
            """)
            self.status_label.setText("PRESSED")
            self.release_timer.start(250)
        else:
            self.release_timer.stop()
            self.setStyleSheet("""
                ButtonIndicatorWidget {
                    background-color: #2b2b2b;
                    border: 1px solid #444;
                    border-radius: 8px;
                }
                QLabel { color: #aaaaaa; background: transparent; font-weight: bold; }
            """)
            self.status_label.setText("RELEASED")


# ==========================================
# 3. HAUPTFENSTER, TRAY & GRID-LOGIK
# ==========================================
class ArduinoGridApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("DeskDeck Control Center")
        self.resize(900, 700)
        self.setStyleSheet("background-color: #1e1e1e; color: white;")

        ensure_scripts_dir()
        self.config = load_config()
        self.encoder_bindings = self.config.get("encoder_bindings", {})
        if not isinstance(self.encoder_bindings, dict):
            self.encoder_bindings = {}

        ws_host = self.config.get("wavelink_host", DEFAULT_WS_HOST)
        ws_port = int(self.config.get("wavelink_port", DEFAULT_WS_PORT))
        self.wavelink = WaveLinkClient(host=ws_host, port=ws_port, log_fn=self.append_log)

        self.serial_thread = None
        self.widgets_map = {}
        self.last_button_trigger = {}
        self._force_quit = False
        self.manual_disconnect = False
        self._last_missing_notice = ""

        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)

        # --- Top Bar ---
        top_bar = QHBoxLayout()

        self.port_combo = QComboBox()
        self.port_combo.setStyleSheet("background-color: #333; padding: 5px;")
        self.refresh_ports()

        self.refresh_btn = QPushButton("↻")
        self.refresh_btn.setFixedWidth(35)
        self.refresh_btn.setStyleSheet("background-color: #333; padding: 5px;")
        self.refresh_btn.clicked.connect(self.refresh_ports)

        self.connect_btn = QPushButton("Verbinden")
        self.connect_btn.setStyleSheet("background-color: #007acc; padding: 5px 15px; font-weight: bold;")
        self.connect_btn.clicked.connect(self.toggle_connection)

        self.clear_btn = QPushButton("Grid leeren")
        self.clear_btn.setStyleSheet("background-color: #333; padding: 5px 12px;")
        self.clear_btn.clicked.connect(self.clear_grid)

        top_bar.addWidget(QLabel("Port:"))
        top_bar.addWidget(self.port_combo)
        top_bar.addWidget(self.refresh_btn)
        top_bar.addWidget(self.connect_btn)
        top_bar.addWidget(self.clear_btn)
        top_bar.addStretch()

        main_layout.addLayout(top_bar)

        # --- Dynamisches Grid ---
        self.grid_container = QWidget()
        self.grid_layout = QGridLayout(self.grid_container)
        self.grid_layout.setSpacing(12)
        main_layout.addWidget(self.grid_container)
        main_layout.addStretch()

        # --- Serial Debug Log ---
        main_layout.addWidget(QLabel("Serial Monitor (Rohdaten):"))
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumHeight(130)
        self.log_box.setStyleSheet("background-color: #141414; color: #9cdcfe; font-family: monospace;")
        main_layout.addWidget(self.log_box)

        # --- System Tray einrichten ---
        self.setup_tray()

        # --- Auto-Reconnect Timer ---
        self.reconnect_timer = QTimer(self)
        self.reconnect_timer.timeout.connect(self.check_auto_reconnect)
        self.reconnect_timer.start(RECONNECT_INTERVAL_MS)

        QTimer.singleShot(150, self.check_auto_reconnect)

    def open_encoder_menu(self, cell_id):
        targets = self.wavelink.fetch_available_targets()
        current_keys = self.encoder_bindings.get(cell_id, [])
        if not isinstance(current_keys, list):
            current_keys = []

        dlg = EncoderTargetDialog(
            cell_id=cell_id,
            targets=targets,
            selected_keys=current_keys,
            ws_host=self.wavelink.host,
            ws_port=self.wavelink.port,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_host, new_port = dlg.get_ws_settings()
            self.wavelink.host = new_host
            self.wavelink.port = new_port

            selected = dlg.get_selected_keys()
            self.encoder_bindings[cell_id] = selected
            self.config["encoder_bindings"] = self.encoder_bindings
            self.config["wavelink_host"] = new_host
            self.config["wavelink_port"] = new_port
            save_config(self.config)

            widget = self.widgets_map.get(cell_id)
            if isinstance(widget, RotaryEncoderWidget):
                widget.set_bindings_summary(selected)

            self.append_log(f"{cell_id} Ziele aktualisiert: {', '.join(selected) if selected else 'keine'}")

    def find_script_for_cell(self, cell_id):
        if not os.path.isdir(SCRIPTS_DIR):
            return None
        matches = []
        for entry in os.scandir(SCRIPTS_DIR):
            if not entry.is_file():
                continue
            stem, _ = os.path.splitext(entry.name)
            if stem.upper() == cell_id.upper():
                matches.append(entry.path)
        matches.sort()
        return matches[0] if matches else None

    def trigger_button_script(self, cell_id):
        now = time.monotonic()
        last_time = self.last_button_trigger.get(cell_id, 0.0)
        if now - last_time < BUTTON_COOLDOWN_SEC:
            return
        self.last_button_trigger[cell_id] = now

        script_path = self.find_script_for_cell(cell_id)
        if not script_path:
            self.append_log(f"Kein Skript für {cell_id}.* in {SCRIPTS_DIR} gefunden.")
            return

        if sys.platform != "win32":
            try:
                mode = os.stat(script_path).st_mode
                os.chmod(script_path, mode | 0o755)
            except Exception:
                pass

        ext = os.path.splitext(script_path)[1].lower()
        try:
            if ext == ".py":
                cmd = [sys.executable, script_path]
            elif ext == ".sh":
                cmd = ["bash", script_path]
            elif ext == ".ps1":
                cmd = ["powershell", "-ExecutionPolicy", "Bypass", "-File", script_path]
            elif sys.platform == "win32":
                os.startfile(script_path)
                self.append_log(f"Gestartet ({cell_id}): {os.path.basename(script_path)}")
                return
            else:
                cmd = [script_path]

            subprocess.Popen(cmd, cwd=SCRIPTS_DIR)
            self.append_log(f"Gestartet ({cell_id}): {os.path.basename(script_path)}")
        except Exception as e:
            self.append_log(f"Fehler beim Starten von {os.path.basename(script_path)}: {e}")

    def available_port_names(self):
        return [p.device for p in serial.tools.list_ports.comports()]

    def check_auto_reconnect(self):
        if self._force_quit or self.manual_disconnect:
            return
        if self.serial_thread and self.serial_thread.isRunning():
            return

        last_port = self.config.get("last_port")
        if not last_port:
            return

        ports = self.available_port_names()
        self.refresh_ports(available_ports=ports)

        if last_port in ports:
            self._last_missing_notice = ""
            idx = self.port_combo.findText(last_port)
            if idx != -1:
                self.port_combo.setCurrentIndex(idx)
            self.connect_to_port(last_port, is_reconnect=True)
        else:
            if self._last_missing_notice != last_port:
                self._last_missing_notice = last_port
                self.append_log(f"Warte auf {last_port} (Auto-Reconnect aktiv)...")

    def setup_tray(self):
        icon = create_tray_icon()
        self.setWindowIcon(icon)

        self.tray_icon = QSystemTrayIcon(icon, self)
        self.tray_icon.setToolTip("DeskDeck Control Center")

        tray_menu = QMenu(self)
        show_action = QAction("Öffnen", self)
        show_action.triggered.connect(self.show_from_tray)

        quit_action = QAction("Beenden", self)
        quit_action.triggered.connect(self.quit_app)

        tray_menu.addAction(show_action)
        tray_menu.addSeparator()
        tray_menu.addAction(quit_action)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self.on_tray_activated)
        self.tray_icon.show()

    def on_tray_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_from_tray()

    def show_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_app(self):
        self._force_quit = True
        self.reconnect_timer.stop()
        if self.serial_thread and self.serial_thread.isRunning():
            self.serial_thread.stop()
        self.tray_icon.hide()
        QApplication.quit()

    def closeEvent(self, event):
        if self._force_quit:
            self.reconnect_timer.stop()
            if self.serial_thread and self.serial_thread.isRunning():
                self.serial_thread.stop()
            event.accept()
            return

        if QSystemTrayIcon.isSystemTrayAvailable() and self.tray_icon.isVisible():
            event.ignore()
            self.hide()

    def append_log(self, text):
        self.log_box.append(text)
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def clear_grid(self):
        for widget in self.widgets_map.values():
            self.grid_layout.removeWidget(widget)
            widget.deleteLater()
        self.widgets_map.clear()

    def refresh_ports(self, available_ports=None):
        if available_ports is None:
            available_ports = self.available_port_names()
        current = self.port_combo.currentText()
        preferred = current or self.config.get("last_port", "")
        self.port_combo.clear()
        for device in available_ports:
            self.port_combo.addItem(device)
        if preferred:
            idx = self.port_combo.findText(preferred)
            if idx != -1:
                self.port_combo.setCurrentIndex(idx)

    def on_thread_disconnected(self):
        self.serial_thread = None
        self.connect_btn.setText("Verbinden")
        self.connect_btn.setStyleSheet("background-color: #007acc; padding: 5px 15px; font-weight: bold;")
        if not self._force_quit and not self.manual_disconnect:
            self.append_log("Verbindung unterbrochen – versuche Auto-Reconnect...")

    def connect_to_port(self, port, is_reconnect=False):
        if not port:
            return
        if self.serial_thread and self.serial_thread.isRunning():
            self.serial_thread.stop()

        self.manual_disconnect = False
        self.config["last_port"] = port
        self.config["baudrate"] = DEFAULT_BAUDRATE
        save_config(self.config)

        self.serial_thread = SerialReaderThread(port, baudrate=DEFAULT_BAUDRATE)
        self.serial_thread.data_received.connect(self.process_serial_line)
        self.serial_thread.error_occurred.connect(lambda err: self.append_log(f"FEHLER: {err}"))
        self.serial_thread.disconnected.connect(self.on_thread_disconnected)
        self.serial_thread.start()

        self.connect_btn.setText("Trennen")
        self.connect_btn.setStyleSheet("background-color: #c0392b; padding: 5px 15px; font-weight: bold;")
        prefix = "Auto-Reconnect mit" if is_reconnect else "Verbunden mit"
        self.append_log(f"{prefix} {port}")

    def disconnect_port(self, manual=True):
        self.manual_disconnect = manual
        if self.serial_thread and self.serial_thread.isRunning():
            self.serial_thread.stop()
        self.serial_thread = None
        self.connect_btn.setText("Verbinden")
        self.connect_btn.setStyleSheet("background-color: #007acc; padding: 5px 15px; font-weight: bold;")
        if manual:
            self.append_log("Manuell getrennt (Auto-Reconnect pausiert).")

    def toggle_connection(self):
        if self.serial_thread and self.serial_thread.isRunning():
            self.disconnect_port(manual=True)
        else:
            self.connect_to_port(self.port_combo.currentText(), is_reconnect=False)

    def get_or_create_widget(self, row_letter, col_num, is_encoder):
        cell_id = f"{row_letter}{col_num}"
        if cell_id not in self.widgets_map:
            row_idx = max(0, ord(row_letter) - ord('A'))
            col_idx = max(0, col_num - 1)

            if is_encoder:
                widget = RotaryEncoderWidget(cell_id)
                widget.clicked.connect(self.open_encoder_menu)
                bound_keys = self.encoder_bindings.get(cell_id, [])
                if isinstance(bound_keys, list):
                    widget.set_bindings_summary(bound_keys)
            else:
                widget = ButtonIndicatorWidget(cell_id)

            widget.show()
            self.widgets_map[cell_id] = widget
            self.grid_layout.addWidget(widget, row_idx, col_idx)
        return self.widgets_map[cell_id]

    def process_serial_line(self, line):
        self.append_log(line)

        cleaned = re.sub(r'^\s*layout\s*[:=-]\s*', '', line.strip(), flags=re.IGNORECASE)
        tokens = [t.strip() for t in re.split(r'[,;]+', cleaned) if t.strip()]

        for token in tokens:
            match = re.match(r'^([A-Za-z]+)(\d+)\s*(?:\(([^)]+)\))?\s*[_:=-]?\s*(.*)$', token)
            if not match:
                continue

            row_letter = match.group(1).upper()
            col_num = int(match.group(2))
            cell_id = f"{row_letter}{col_num}"
            paren_tag = (match.group(3) or "").upper()
            rest = match.group(4).strip().lower()

            type_tag = paren_tag
            action = rest
            if not type_tag and rest in ["re", "b", "btn", "button", "enc", "encoder"]:
                type_tag = "RE" if rest in ["re", "enc", "encoder"] else "B"
                action = ""

            if action == "":
                is_encoder = (type_tag == "RE")
                widget = self.get_or_create_widget(row_letter, col_num, is_encoder=is_encoder)
                if isinstance(widget, ButtonIndicatorWidget) and not type_tag:
                    widget.pulse()
                    self.trigger_button_script(cell_id)
                continue

            is_encoder = (type_tag == "RE") or (action in ['l', 'r'] and type_tag not in ["B", "BTN"])
            widget = self.get_or_create_widget(row_letter, col_num, is_encoder=is_encoder)

            if isinstance(widget, RotaryEncoderWidget):
                if action in ['r', 'l']:
                    widget.rotate(action)
                    selected_keys = self.encoder_bindings.get(cell_id, [])
                    if isinstance(selected_keys, list):
                        for tkey in selected_keys:
                            self.wavelink.adjust_target(tkey, action)
            elif isinstance(widget, ButtonIndicatorWidget):
                if action in ['0', 'rel', 'released', 'up', 'low', 'off', 'false']:
                    widget.set_pressed(False)
                else:
                    widget.set_pressed(True)
                    self.trigger_button_script(cell_id)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    window = ArduinoGridApp()
    window.show()
    sys.exit(app.exec())
