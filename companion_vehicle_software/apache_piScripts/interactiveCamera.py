import threading
import time
import tkinter as tk
from tkinter import ttk
import xml.etree.ElementTree as ET
import requests
from requests.auth import HTTPDigestAuth

IP = "192.168.53.64"
USER = "admin"
PASS = "Admin1234"
CHANNEL = 1

AUTH = HTTPDigestAuth(USER, PASS)
HEADERS = {"Content-Type": "application/xml"}
NS = {"hik": "http://www.hikvision.com/ver20/XMLSchema"}


class HikvisionPTZController:
    def __init__(self, ip: str, user: str, password: str, channel: int = 1):
        self.base_url = f"http://{ip}/ISAPI/PTZCtrl/channels/{channel}"
        self.auth = HTTPDigestAuth(user, password)
        self.session = requests.Session()
        self.session.auth = self.auth
        self.session.headers.update({"Content-Type": "application/xml"})

    def continuous_move(self, pan: int = 0, tilt: int = 0, zoom: int = 0):
        """
        pan:  -100 (left) to 100 (right)
        tilt: -100 (down) to 100 (up)
        zoom: -100 (out)  to 100 (in)
        """
        xml_payload = f"""<?xml version="1.0" encoding="UTF-8"?>
        <PTZData>
            <pan>{pan}</pan>
            <tilt>{tilt}</tilt>
            <zoom>{zoom}</zoom>
        </PTZData>"""
        try:
            self.session.put(f"{self.base_url}/continuous", data=xml_payload, timeout=1.5)
        except requests.RequestException as e:
            print(f"Continuous move error: {e}")

    def stop(self):
        self.continuous_move(0, 0, 0)

    def set_absolute(self, pan_deg: float, tilt_deg: float, zoom_level: float):
        azimuth = int(round((pan_deg % 360) * 10))
        elevation = int(round(tilt_deg * 10))
        abs_zoom = int(round(zoom_level * 10))

        xml_payload = f"""<?xml version="1.0" encoding="UTF-8"?>
        <PTZData>
            <AbsoluteHigh>
                <elevation>{elevation}</elevation>
                <azimuth>{azimuth}</azimuth>
                <absoluteZoom>{abs_zoom}</absoluteZoom>
            </AbsoluteHigh>
        </PTZData>"""
        try:
            self.session.put(f"{self.base_url}/absolute", data=xml_payload, timeout=2.0)
        except requests.RequestException as e:
            print(f"Absolute move error: {e}")

    def get_status(self):
        try:
            resp = self.session.get(f"{self.base_url}/status", timeout=1.5)
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            pan = int(root.find(".//hik:azimuth", NS).text) / 10.0
            tilt = int(root.find(".//hik:elevation", NS).text) / 10.0
            zoom = int(root.find(".//hik:absoluteZoom", NS).text) / 10.0
            return pan, tilt, zoom
        except Exception:
            return None


class PTZControlGUI:
    def __init__(self, root: tk.Tk, ptz: HikvisionPTZController):
        self.root = root
        self.ptz = ptz
        self.running = True

        self.root.title("Apache3 Hikvision PTZ Control")
        self.root.resizable(False, False)
        self.root.configure(padx=16, pady=16)

        self.speed_var = tk.IntVar(value=45)
        self.status_var = tk.StringVar(value="Pan: ---°   Tilt: ---°   Zoom: ---x")

        self._build_ui()
        self._start_status_poller()

        # Ensure camera stops if window is closed mid-move
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _send_async(self, func, *args):
        threading.Thread(target=func, args=args, daemon=True).start()

    def _bind_hold_button(self, btn: tk.Button, pan_dir: int, tilt_dir: int, zoom_dir: int):
        """Starts movement on mouse press, stops on mouse release."""
        def on_press(_event):
            spd = self.speed_var.get()
            self._send_async(
                self.ptz.continuous_move,
                pan_dir * spd,
                tilt_dir * spd,
                zoom_dir * spd,
            )

        def on_release(_event):
            self._send_async(self.ptz.stop)

        btn.bind("<ButtonPress-1>", on_press)
        btn.bind("<ButtonRelease-1>", on_release)

    def _build_ui(self):
        # --- Live Telemetry Banner ---
        status_lbl = ttk.Label(
            self.root, textvariable=self.status_var, font=("Consolas", 11, "bold")
        )
        status_lbl.grid(row=0, column=0, columnspan=2, pady=(0, 12))

        # --- Left Frame: Directional Pad ---
        dpad_frame = ttk.LabelFrame(self.root, text="Pan / Tilt (Hold)", padding=10)
        dpad_frame.grid(row=1, column=0, padx=(0, 12), sticky="ns")

        btn_cfg = {"width": 6, "height": 2, "font": ("Arial", 11, "bold")}

        btn_up_left = tk.Button(dpad_frame, text="↖", **btn_cfg)
        btn_up = tk.Button(dpad_frame, text="▲", **btn_cfg)
        btn_up_right = tk.Button(dpad_frame, text="↗", **btn_cfg)

        btn_left = tk.Button(dpad_frame, text="◄", **btn_cfg)
        btn_stop = tk.Button(
            dpad_frame, text="STOP", bg="#d9534f", fg="white",
            command=lambda: self._send_async(self.ptz.stop), **btn_cfg
        )
        btn_right = tk.Button(dpad_frame, text="►", **btn_cfg)

        btn_dn_left = tk.Button(dpad_frame, text="↙", **btn_cfg)
        btn_down = tk.Button(dpad_frame, text="▼", **btn_cfg)
        btn_dn_right = tk.Button(dpad_frame, text="↘", **btn_cfg)

        btn_up_left.grid(row=0, column=0, padx=2, pady=2)
        btn_up.grid(row=0, column=1, padx=2, pady=2)
        btn_up_right.grid(row=0, column=2, padx=2, pady=2)

        btn_left.grid(row=1, column=0, padx=2, pady=2)
        btn_stop.grid(row=1, column=1, padx=2, pady=2)
        btn_right.grid(row=1, column=2, padx=2, pady=2)

        btn_dn_left.grid(row=2, column=0, padx=2, pady=2)
        btn_down.grid(row=2, column=1, padx=2, pady=2)
        btn_dn_right.grid(row=2, column=2, padx=2, pady=2)

        # Note: Flip tilt_dir (+1 / -1) if up/down is inverted on your dome
        self._bind_hold_button(btn_up_left, -1, 1, 0)
        self._bind_hold_button(btn_up, 0, 1, 0)
        self._bind_hold_button(btn_up_right, 1, 1, 0)
        self._bind_hold_button(btn_left, -1, 0, 0)
        self._bind_hold_button(btn_right, 1, 0, 0)
        self._bind_hold_button(btn_dn_left, -1, -1, 0)
        self._bind_hold_button(btn_down, 0, -1, 0)
        self._bind_hold_button(btn_dn_right, 1, -1, 0)

        # --- Right Frame: Zoom & Speed ---
        right_frame = ttk.LabelFrame(self.root, text="Zoom & Speed", padding=10)
        right_frame.grid(row=1, column=1, sticky="nsew")

        btn_zoom_in = tk.Button(right_frame, text="Zoom +", width=12, height=2, font=("Arial", 10, "bold"))
        btn_zoom_out = tk.Button(right_frame, text="Zoom -", width=12, height=2, font=("Arial", 10, "bold"))
        btn_zoom_in.pack(pady=(0, 6))
        btn_zoom_out.pack(pady=(0, 12))

        self._bind_hold_button(btn_zoom_in, 0, 0, 1)
        self._bind_hold_button(btn_zoom_out, 0, 0, -1)

        ttk.Label(right_frame, text="Speed (1–100):").pack(anchor="w")
        speed_slider = ttk.Scale(
            right_frame, from_=10, to=100, variable=self.speed_var, orient="horizontal"
        )
        speed_slider.pack(fill="x", pady=(2, 0))

        # --- Bottom Frame: Direct Angle / Absolute Move ---
        abs_frame = ttk.LabelFrame(self.root, text="Absolute Position (Degrees / Zoom)", padding=10)
        abs_frame.grid(row=2, column=0, columnspan=2, pady=(12, 0), sticky="ew")

        ttk.Label(abs_frame, text="Pan (°):").grid(row=0, column=0, padx=(0, 4))
        self.pan_entry = ttk.Entry(abs_frame, width=7)
        self.pan_entry.insert(0, "0.0")
        self.pan_entry.grid(row=0, column=1, padx=(0, 10))

        ttk.Label(abs_frame, text="Tilt (°):").grid(row=0, column=2, padx=(0, 4))
        self.tilt_entry = ttk.Entry(abs_frame, width=7)
        self.tilt_entry.insert(0, "0.0")
        self.tilt_entry.grid(row=0, column=3, padx=(0, 10))

        ttk.Label(abs_frame, text="Zoom (x):").grid(row=0, column=4, padx=(0, 4))
        self.zoom_entry = ttk.Entry(abs_frame, width=6)
        self.zoom_entry.insert(0, "1.0")
        self.zoom_entry.grid(row=0, column=5, padx=(0, 10))

        go_btn = ttk.Button(abs_frame, text="Go", command=self._on_go_absolute)
        go_btn.grid(row=0, column=6)

    def _on_go_absolute(self):
        try:
            pan = float(self.pan_entry.get())
            tilt = float(self.tilt_entry.get())
            zoom = float(self.zoom_entry.get())
            self._send_async(self.ptz.set_absolute, pan, tilt, zoom)
        except ValueError:
            print("Invalid number entered for Pan, Tilt, or Zoom.")

    def _start_status_poller(self):
        def poll():
            while self.running:
                pos = self.ptz.get_status()
                if pos:
                    pan, tilt, zoom = pos
                    self.status_var.set(f"Pan: {pan:5.1f}°   Tilt: {tilt:5.1f}°   Zoom: {zoom:4.1f}x")
                time.sleep(0.4)

        threading.Thread(target=poll, daemon=True).start()

    def _on_close(self):
        self.running = False
        self.ptz.stop()
        self.root.destroy()


if __name__ == "__main__":
    controller = HikvisionPTZController(IP, USER, PASS, CHANNEL)
    root = tk.Tk()
    app = PTZControlGUI(root, controller)
    root.mainloop()