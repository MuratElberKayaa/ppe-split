"""FAZ 05 veri bütünlüğü: supervisor altında GERÇEK outbox (SQLite WAL) + GERÇEK DurableSender ile çökme/yeniden
başlatma döngüsü. Senaryo:
  1. Olaylar outbox'a commit edilir; dashboard kapalı (503) -> teslim edilemez.
  2. Kamera süreci çöker (os._exit), dedektör fail-fast ile çıkar, supervisor yeniden başlatır.
  3. Dashboard açılır ama ilk teslimin ACK'i kaybolur (sunucu kaydeder, yanıt istemci zaman aşımından sonra gelir);
     yeni oturum da teslim tamamlanmadan çöker; üçüncü oturum bekleyenleri aynı kimliklerle gönderir.
  4. Sonuç: kayıp yok, sunucu tarafında mükerrer kayıt yok (event_id tekilleştirmesi), outbox boş, WAL bütünlüğü
     sağlam, teslim edilen gövdeler (snapshot) diskte kalmamış, alakasız dosyalar (snapshot klasörü) silinmemiş.
Sunucu tarafı tekilleştirmenin PostgreSQL karşılığı dashboard testlerindedir (test_ingest_events
::test_replay_after_lost_ack_is_idempotent, test_ingest::test_concurrent_duplicate_requests_single_row); bu test
dedektör tarafı sözleşmesini (aynı kimlik + aynı gövde ile yeniden gönderim) süreç çökmesi boyunca doğrular."""
import hashlib
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from supervisor import Supervisor
from tests.conftest import wait_until
from tests.test_supervisor_process import Running, make_cfg


class FakeDashboard:
    def __init__(self):
        self.mode, self.lose_ack, self.ack_delay = "down", 0, 1.5
        self.stored, self.bodies, self.received, self.requests = {}, {}, [], 0
        self.lock = threading.Lock()
        dash = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                delay = 0.0
                with dash.lock:
                    dash.requests += 1
                    if self.path != "/ingest/events" or dash.mode == "down":
                        code = 503 if dash.mode == "down" else 200
                    else:
                        evs = json.loads(raw)["events"]
                        for e in evs:
                            eid = e["event_id"]
                            dash.received.append(eid)
                            body = json.dumps(e, sort_keys=True)
                            if eid in dash.bodies:
                                assert dash.bodies[eid] == body, "aynı event_id farklı gövdeyle geldi"
                            dash.bodies.setdefault(eid, body)
                            dash.stored.setdefault(eid, e)          # PostgreSQL UNIQUE(event_id) karşılığı
                        code = 200
                        if dash.lose_ack > 0:
                            dash.lose_ack -= 1
                            delay = dash.ack_delay                  # kaydedildi, ama ACK istemciye geç ulaşır
                if delay:
                    time.sleep(delay)
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except OSError:
                    pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def dash():
    d = FakeDashboard()
    yield d
    d.close()


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_events_survive_crash_restart_and_lost_ack_without_loss_or_duplicates(tmp_path, monkeypatch, dash):
    sd, ob = tmp_path / "state", tmp_path / "outbox"
    sd.mkdir()
    ob.mkdir()
    snaps = tmp_path / "data" / "snapshots"                 # dashboard snapshot klasörü benzeri: dokunulmamalı
    snaps.mkdir(parents=True)
    (snaps / "alert_x.jpg").write_bytes(b"\xff\xd8" + b"x" * 1000)
    (ob / "baska_dosya.txt").write_text("dokunma", encoding="utf-8")
    before = {p: _sha(p) for p in (snaps / "alert_x.jpg", ob / "baska_dosya.txt")}
    monkeypatch.setenv("FAKE_STATE_DIR", str(sd))
    monkeypatch.setenv("OUTBOX_DIR", str(ob))
    monkeypatch.setenv("FAKE_MAX_LIFETIME", "60")
    monkeypatch.setenv("FAKE_DASHBOARD_URL", dash.url)
    monkeypatch.setenv("FAKE_PLAN", json.dumps([
        {"cams": ["camA"], "outbox": {"emit": 25, "send_timeout": 0.5, "worker_crash_after": 0.8}},
        {"cams": ["camA"], "outbox": {"send_timeout": 0.5, "worker_crash_after": 0.9}},
        {"cams": ["camA"], "outbox": {"send_timeout": 0.5}},
    ]))
    r = Running(Supervisor(make_cfg(tmp_path)))
    try:
        assert wait_until(lambda: (sd / "emitted_camA.json").exists(), 15)
        emitted = json.loads((sd / "emitted_camA.json").read_text())
        assert wait_until(lambda: dash.requests >= 1, 10)    # teslim denendi ve 503 aldı
        assert wait_until(lambda: r.sup.starts >= 2, 15)     # 1. oturum çöktü, yeniden başlatıldı
        with dash.lock:
            dash.mode, dash.lose_ack = "ok", 1
        assert wait_until(lambda: len(dash.stored) == len(emitted), 30), (len(dash.stored), r.sup.starts)
        assert wait_until(lambda: (r.sup.last_eval.get("cameras", {}).get("camA", {}).get("delivery") or {})
                          .get("pending") == 0, 20), r.sup.last_eval
    finally:
        rc = r.stop()
    assert rc == 0 and r.sup.starts >= 3
    exits = [e for e in r.sup.history if e["event"] == "detector_exit"]
    assert [e["reason"] for e in exits[:2]] == ["camera_worker_failed", "camera_worker_failed"]

    # kayıp yok, mükerrer kayıt yok, ACK kaybı gerçekten tekrar gönderime yol açtı
    assert set(dash.stored) == set(emitted) and len(dash.stored) == 25
    assert len(dash.received) > len(set(dash.received)), "tekrar gönderim gözlenmedi (ACK kaybı senaryosu çalışmadı)"

    # outbox: bütünlük, WAL, boş kuyruk, teslim edilen gövde diskte yok
    db = sqlite3.connect(f"file:{ob / 'camA.sqlite3'}?mode=ro", uri=True)
    try:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        rows = dict(db.execute("SELECT state, count(*) FROM outbox GROUP BY state").fetchall())
        assert rows.get("pending", 0) == 0 and rows.get("dead", 0) == 0 and rows.get("quarantined", 0) == 0
        assert db.execute("SELECT count(*) FROM outbox WHERE state = 'delivered' AND body != ''").fetchone()[0] == 0
        assert db.execute("SELECT count(DISTINCT msg_id) FROM outbox").fetchone()[0] == \
               db.execute("SELECT count(*) FROM outbox").fetchone()[0]
    finally:
        db.close()

    # supervisor yalnız kendi dosyalarına dokundu
    assert {p: _sha(p) for p in before} == before
    own = {"supervisor.lock", "supervisor.status.json", "supervisor.events.jsonl", "detector.state.json",
           "detector.log", "detector.stop", "export"}                    # export/: FAZ 06-A dashboard dışa aktarımı
    assert {p.name.removesuffix(".tmp") for p in (tmp_path / "run").iterdir()} <= own
    assert {p.name.removesuffix(".tmp") for p in (tmp_path / "run" / "export").iterdir()} == {"supervisor.health.json"}
