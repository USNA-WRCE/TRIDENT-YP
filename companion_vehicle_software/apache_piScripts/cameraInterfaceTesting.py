import requests
from requests.auth import HTTPDigestAuth
import time

IP = "192.168.53.64"
USER = "admin"
PASS = "Admin1234"
CHANNEL = 1

AUTH = HTTPDigestAuth(USER, PASS)
HEADERS = {"Content-Type": "application/xml"}


def go_home():
    url = f"http://{IP}/ISAPI/PTZCtrl/channels/{CHANNEL}/homeposition/goto"
    resp = requests.put(url, auth=HTTPDigestAuth(USER, PASS), timeout=3)
    resp.raise_for_status()
    print("Camera moving to Home position.")

def set_ptz_angle_isapi(pan_deg: float, tilt_deg: float, zoom_level: float = 1.0):
    """
    Moves the camera to an exact pan (azimuth) and tilt (elevation) angle.
    pan_deg:    0.0 to 360.0 degrees
    tilt_deg:   -15.0 to 90.0 degrees (depends on hardware tilt limits)
    zoom_level: 1.0 (1x wide) up to max optical zoom (e.g., 20.0 for 20x)
    """
    url = f"http://{IP}/ISAPI/PTZCtrl/channels/{CHANNEL}/absolute"

    # Hikvision ISAPI expects tenths of a degree / tenths of zoom
    azimuth = int(round((pan_deg % 360) * 10))
    elevation = int(round(tilt_deg * 10))
    absolute_zoom = int(round(zoom_level * 10))

    xml_payload = f"""<?xml version="1.0" encoding="UTF-8"?>
    <PTZData>
        <AbsoluteHigh>
            <elevation>{elevation}</elevation>
            <azimuth>{azimuth}</azimuth>
            <absoluteZoom>{absolute_zoom}</absoluteZoom>
        </AbsoluteHigh>
    </PTZData>"""

    resp = requests.put(url, data=xml_payload, headers=HEADERS, auth=AUTH, timeout=3)
    resp.raise_for_status()
    print(f"Commanded -> Pan: {pan_deg}°, Tilt: {tilt_deg}°, Zoom: {zoom_level}x")

def get_ptz_angle_isapi():
    """Reads the current pan, tilt, and zoom position from the camera."""
    url = f"http://{IP}/ISAPI/PTZCtrl/channels/{CHANNEL}/status"
    resp = requests.get(url, auth=AUTH, timeout=3)
    resp.raise_for_status()
    print("Current Status XML:\n", resp.text)

if __name__ == "__main__":
    # Point to 90.0° Pan (starboard), 10.0° Tilt (slightly down), 1x Zoom
    set_ptz_angle_isapi(pan_deg=90.0, tilt_deg=10.0, zoom_level=2.0)
    
    # Check current position feedback
    get_ptz_angle_isapi()
    time.sleep(5)
    go_home()
