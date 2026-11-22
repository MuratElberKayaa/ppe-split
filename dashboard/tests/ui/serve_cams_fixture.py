"""FAZ 06-C kamera yönetimi UI fixture'ı: İZOLE '_test' veritabanı + gerçek uygulama (uvicorn) + sahte RTSP sunucusu
(container'ın KENDİ ağ adresinde; SSRF politikası CAMERA_ALLOWED_NETWORKS=<o adres>/32 ile, geri döngü istisnası YOK)
+ sahte dedektör (gerçek /ingest/frame ve /ingest/cameras/report uçları, INGEST_TOKEN ile). Gerçek kamera, gerçek
dedektör, ana DB veya üretim .env kullanılmaz.

    UI_PASSWORD=<geçici parola> python -m tests.ui.serve_cams_fixture       # :8031 dashboard, :8032 YALNIZ TEST kontrolü
Kontrol: GET /info -> {rtsp_host, rtsp_port}; POST /apply?camera=<id> -> dedektör sync (staged) + o sürümle kare gönderir.
Kullanıcılar: ui_admin (admin), ui_user (user = supervisor rolü; cam_a), ui_viewer (viewer; cam_a)."""
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import httpx

from tests.helpers import JPEG_A, frame_payload, lifecycle
from tests.ui.serve_fixture import db, make_users, ui_password

PORT, CTRL_PORT, RTSP_PORT = 8031, 8032, 8554
TOKEN = secrets.token_urlsafe(24)
BASE = f"http://127.0.0.1:{PORT}"
H = {"X-Token": TOKEN}


def own_ip() -> str:
    """Test ağındaki kendi adresimiz: izole DB container'ına giden arayüz (varsayılan Docker köprüsü 172.17/16 her
    zaman yasaklı olduğundan onun adresi KULLANILMAZ). Paket gönderilmez; yalnız yerel arayüz seçilir."""
    from sqlalchemy.engine import make_url
    target = socket.gethostbyname(make_url(os.environ["TEST_DATABASE_URL"]).host)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 5432))
        return s.getsockname()[0]
    finally:
        s.close()


def fake_rtsp(ip: str, stop: threading.Event):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((ip, RTSP_PORT))
    srv.listen(8)
    srv.settimeout(0.5)
    while not stop.is_set():
        try:
            c, _ = srv.accept()
        except OSError:
            continue
        with c:
            try:
                c.settimeout(2)
                c.recv(4096)
                c.sendall(b"RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Digest realm=\"cam\"\r\n\r\n")
            except OSError:
                pass


def post_frame(c, cam, version=None):
    meta = {"health": {"state": "connected", "flags": [], "last_frame_age_sec": 0.1}, "status": "running"}
    if version is not None:
        meta["config_version"] = version
    p = frame_payload(cam=cam, source=f"rtsp://kamera/{cam}", **meta)
    p["name"] = {"cam_a": "Giriş kapısı", "legacy1": "Eski kapı"}.get(cam, cam)
    c.post("/ingest/frame", files={"frame": ("f.jpg", JPEG_A, "image/jpeg")}, data={"payload": json.dumps(p)},
           headers=H).raise_for_status()


APPLIED: dict = {}


def feeder(stop: threading.Event):
    c = httpx.Client(base_url=BASE, timeout=5)
    while not stop.is_set():
        try:
            post_frame(c, "legacy1")
            for cid, ver in list(APPLIED.items()):
                post_frame(c, cid, ver)
        except httpx.HTTPError:
            pass
        stop.wait(1.0)


def seed():
    c = httpx.Client(base_url=BASE, timeout=10)
    run = uuid.uuid4()
    _, evs = lifecycle(run, cam="legacy1")                        # eski (.env) kameranın geçmiş ihlali
    p = frame_payload(evs, cam="legacy1", run_id=run)
    p["name"] = "Eski kapı"
    c.post("/ingest/frame", files={"frame": ("f.jpg", JPEG_A, "image/jpeg")}, data={"payload": json.dumps(p)},
           headers=H).raise_for_status()
    r = c.post("/api/auth/login", json={"username": "ui_admin", "password": ui_password()}, headers={"Origin": BASE})
    r.raise_for_status()
    hdr = {"Origin": BASE, "X-CSRF-Token": r.json()["csrf_token"]}
    c.post("/api/cameras", json={"camera_id": "cam_a", "name": "Giriş kapısı", "site": "A blok", "host": "10.20.0.11",
                                 "path": "/stream1"}, headers=hdr).raise_for_status()


class Ctrl(BaseHTTPRequestHandler):
    def _send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):                                                  # noqa: N802
        self._send(200, {"rtsp_host": IP, "rtsp_port": RTSP_PORT})

    def do_POST(self):                                                 # noqa: N802
        q = parse_qs(urlparse(self.path).query)
        cid = (q.get("camera") or [""])[0]
        c = httpx.Client(base_url=BASE, timeout=5)
        cfg = {x["camera_id"]: x for x in c.get("/ingest/cameras/config", headers=H).json()["cameras"]}
        if cid not in cfg:
            return self._send(404, {})
        v = cfg[cid]["config_version"]
        c.post("/ingest/cameras/report", headers=H, json={"schema": "ppe.camera-config-report/1",
                                                          "cameras": {cid: {"version": v, "result": "staged",
                                                                            "reason": None}}}).raise_for_status()
        if cfg[cid]["enabled"]:
            APPLIED[cid] = v
            post_frame(c, cid, v)
        else:
            APPLIED.pop(cid, None)
        self._send(200, {"camera_id": cid, "version": v})

    def log_message(self, *a):
        pass


IP = None


def main():
    global IP
    url = db("ppe_ui_cams_test")
    IP = own_ip()
    data_dir = "/tmp/ui-cams"
    os.makedirs(f"{data_dir}/snapshots", exist_ok=True)
    make_users(url, (("ui_admin", "admin", None), ("ui_user", "user", ["cam_a"]), ("ui_viewer", "viewer", ["cam_a"])))
    stop = threading.Event()
    threading.Thread(target=fake_rtsp, args=(IP, stop), daemon=True).start()
    env = dict(os.environ, DATABASE_URL=url, DATA_DIR=data_dir, ACTIVE_WINDOW_SEC="3600", INGEST_TOKEN=TOKEN,
               CAMERA_ALLOWED_NETWORKS=f"{IP}/32,10.20.0.0/24", CAMERA_ALLOWED_PORTS=f"554,{RTSP_PORT}",
               HEALTH_TRACK_SEC="1")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", str(PORT),
                             "--log-level", "warning"], env=env)
    for _ in range(100):
        try:
            if httpx.get(f"{BASE}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.2)
    seed()
    threading.Thread(target=feeder, args=(stop,), daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", CTRL_PORT), Ctrl)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"UI kamera fixture hazır: {PORT} (kontrol {CTRL_PORT}, sahte RTSP {IP}:{RTSP_PORT})", flush=True)
    try:
        proc.wait()
    finally:
        stop.set()
        srv.shutdown()


if __name__ == "__main__":
    main()
