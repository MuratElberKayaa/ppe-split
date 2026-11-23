"""FAZ 06-A kamera sağlığı UI fixture'ı: İZOLE '_test' veritabanı + sahte supervisor (dışa aktarım dosyasını gerçek
'ppe.supervisor-health/1' sözleşmesiyle 1 sn'de bir atomik yazar) + gerçek /ingest/frame uçlarına kare gönderen sahte
dedektör. Ana DB'ye, gerçek supervisor'a ve gerçek kameralara dokunmaz; görüntüler birkaç baytlık test JPEG'idir.

    UI_PASSWORD=<geçici parola> python -m tests.ui.serve_health_fixture     # tests konteynerinde
    :8021 dashboard, :8022 YALNIZ TEST kontrolü (POST /pause = supervisor öldü/yazmıyor, POST /resume)

Kameralar (her durum bir kez): cam_ok sağlıklı, cam_disc bağlantı yok, cam_deg görüntü donmuş, cam_rst devre kesici
açık (yeniden başlatma askıda), cam_fatal denemeler tükendi, cam_unk yalnız DB'de (veri yok; adı XSS denemesi).
Kullanıcılar: ui_admin (admin), ui_user (user = supervisor rolü; cam_ok + cam_disc), ui_viewer (viewer; cam_ok).
Parola kaynak kodda YOKTUR (UI_PASSWORD)."""
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from sqlalchemy import create_engine, text

import camhealth
from tests.helpers import JPEG_A
from tests.ui.serve_fixture import XSS, db, make_users

PORT, CTRL_PORT = 8021, 8022
EXPORT = "/tmp/ui-health/export/supervisor.health.json"
CAMS = {"cam_ok": "Giriş kapısı", "cam_disc": "Otopark girişi", "cam_deg": "Depo", "cam_rst": "Kule vinci",
        "cam_fatal": "Arka kapı"}
PAUSED = threading.Event()


def _cam(health, state, reason=None, flags=(), hb=1.2, lfa=0.3, restarts=0, breaker="closed", nxt=None, blocked=False):
    return {"health": health, "state": state, "reason": reason, "severity": "ok" if health == "healthy" else "critical",
            "flags": list(flags), "heartbeat_age_sec": hb, "last_frame_age_sec": lfa, "reconnects": 0,
            "restarts": restarts, "last_restart_age_sec": 95.0 if restarts else None,
            "last_exit": {"class": "crash", "reason": "exit_1", "age_sec": 96.0, "forced": False} if restarts else None,
            "breaker": breaker, "next_start_in_sec": nxt, "memory_blocked": blocked,
            "delivery": {"state": "ok", "pending": 0, "oldest_pending_age_sec": None, "dead_letters": 0,
                         "quarantine": 0, "warnings": []}}


def export_doc(seq: int, instance: str) -> dict:
    return {
        "schema": camhealth.SCHEMA, "instance_id": instance, "seq": seq,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "interval_sec": 1.0,
        "supervisor": {"state": "running", "reason": None, "health": "degraded", "health_reason": "cameras:degraded",
                       "uptime_sec": 3600.0, "breaker": {"state": "closed", "trips": 0, "consecutive_failures": 0},
                       "next_start_in_sec": None, "memory_gate": {"blocked": False, "available_mb": 6000,
                                                                  "required_mb": 2048},
                       "last_critical": {"reason": "cam_fatal:failed", "age_sec": 300.0}, "camera_restart": True},
        "detector": {"session_id": "5e55" * 4, "state": "running", "uptime_sec": 3500.0, "starts": 2, "restarts": 1,
                     "last_restart_age_sec": 3500.0, "last_exit": {"class": "crash", "reason": "exit_1",
                                                                  "age_sec": 3501.0, "forced": False},
                     "main_loop": {"state": "running", "heartbeat_age_sec": 0.5}},
        "cameras": {
            "cam_ok": _cam("healthy", "ok"),
            "cam_disc": _cam("disconnected", "camera_unavailable", "reconnecting", lfa=None),
            "cam_deg": _cam("degraded", "ok", flags=["frozen"]),
            "cam_rst": _cam("restarting", "restarting", "circuit_open", hb=None, lfa=None, restarts=3, breaker="open",
                            nxt=600.0),
            "cam_fatal": _cam("fatal", "failed", "restart_storm", hb=None, lfa=None, restarts=5, breaker="open"),
        }}


def supervisor_writer(stop: threading.Event):
    """Sahte supervisor: gerçek supervisor gibi tmp + os.replace ile yazar; PAUSED iken yazmaz (öldü)."""
    os.makedirs(os.path.dirname(EXPORT), exist_ok=True)
    instance, seq = uuid.uuid4().hex[:16], 0
    camhealth.parse_export(json.dumps(export_doc(1, instance)).encode())   # sözleşmeye uymuyorsa hemen düş
    while not stop.is_set():
        if not PAUSED.is_set():
            seq += 1
            with open(EXPORT + ".tmp", "w", encoding="utf-8") as f:
                json.dump(export_doc(seq, instance), f)
            os.replace(EXPORT + ".tmp", EXPORT)
        stop.wait(1.0)


def _payload(cid, status, state, flags=()):
    health = {"state": state, "flags": list(flags), "last_frame_age_sec": 0.2, "uptime_sec": 3500, "proc_fps": 12.0}
    if state == "connected":                         # FAZ 07-A performans satırı (sentetik ölçüm olarak işaretli)
        health.update(fps_window=12.4, expected_fps=12.5, lag_sec=0.3, lag_basis="nominal_fps_assumed",
                      origin="synthetic")
        # FAZ 07-A.1 kare tazeliği: cam_deg 'fresh' politikası (ölçülmüş yaş + atlanan kare), diğerleri sıralı (fifo)
        health.update(frame_policy="fifo", queue_backlog_min_sec=1.2)      # FAZ 07-A.2: kuyruk alt sınırı
        if cid == "cam_deg":
            health.update(frame_policy="fresh", frame_age_sec=0.18, frame_age_p95_sec=0.24, drop_ratio=0.34,
                          stale_drops=2, source_timestamp="pts", arrival_delay_sec=0.4, queue_backlog_min_sec=None)
    return {"cam": cid, "name": CAMS[cid], "meta": {
        "source": f"rtsp://admin:UiS3cret@10.9.9.9/{cid}", "source_kind": "rtsp", "fps": 25.0, "width": 1280,
        "height": 720, "status": status, "error": None, "loop": 1, "proc_fps": 12.0, "health": health},
        "summary": {"t": 1.0, "people": 0, "ok": 0, "viol": 0, "analyzing": 0, "raw_helmets": 0, "raw_vests": 0},
        "people": [], "events": []}


def feeder(base: str, stop: threading.Event):
    c = httpx.Client(base_url=base, timeout=5)
    plan = [("cam_ok", "running", "connected", ()), ("cam_deg", "running", "connected", ("frozen",)),
            ("cam_disc", "reconnecting", "reconnecting", ())]
    while not stop.is_set():
        for cid, status, state, flags in plan:
            try:
                c.post("/ingest/frame", files={"frame": ("f.jpg", JPEG_A, "image/jpeg")},
                       data={"payload": json.dumps(_payload(cid, status, state, flags))})
            except httpx.HTTPError:
                pass
        stop.wait(0.5)


class Ctrl(BaseHTTPRequestHandler):
    def do_POST(self):                                               # noqa: N802
        if self.path == "/pause":
            PAUSED.set()
        elif self.path == "/resume":
            PAUSED.clear()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


def main():
    url = db("ppe_ui_health_test")
    data_dir = "/tmp/ui-health"
    os.makedirs(f"{data_dir}/snapshots", exist_ok=True)
    make_users(url, (("ui_admin", "admin", None), ("ui_user", "user", ["cam_ok", "cam_disc"]),
                     ("ui_viewer", "viewer", ["cam_ok"])))
    eng = create_engine(url)
    with eng.begin() as c:                                           # yalnız DB'de bilinen, veri gelmeyen kamera
        c.execute(text("INSERT INTO cameras (id, name, last_seen_at) VALUES ('cam_unk', :n, now() - interval '2 days')"),
                  {"n": XSS})
    eng.dispose()
    stop = threading.Event()
    threading.Thread(target=supervisor_writer, args=(stop,), daemon=True).start()
    env = dict(os.environ, DATABASE_URL=url, DATA_DIR=data_dir, ACTIVE_WINDOW_SEC="3600", INGEST_TOKEN="",
               SUPERVISOR_HEALTH_FILE=EXPORT, SUPERVISOR_HEALTH_STALE_SEC="4", SUPERVISOR_HEALTH_POLL_SEC="0.5",
               # FAZ 06-B: izleyici açık, bekleme süreleri test için kısa (üretim: 60 / 300 sn)
               HEALTH_TRACK_SEC="0.5", HEALTH_ALERT_DISCONNECTED_SEC="3", HEALTH_ALERT_UNKNOWN_SEC="3",
               HEALTH_ALERT_DEGRADED_SEC="6", HEALTH_ALERT_RESTARTING_SEC="6")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", str(PORT),
                             "--log-level", "warning"], env=env)
    base = f"http://127.0.0.1:{PORT}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.2)
    threading.Thread(target=feeder, args=(base, stop), daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", CTRL_PORT), Ctrl)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"UI sağlık fixture hazır: {PORT} (kontrol {CTRL_PORT})", flush=True)
    try:
        proc.wait()
    finally:
        stop.set()
        srv.shutdown()


if __name__ == "__main__":
    main()
