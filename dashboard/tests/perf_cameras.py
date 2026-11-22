"""FAZ 06-C /api/cameras ve izleyici turu performansı (dosya adı test_* DEĞİL: normal koşuda toplanmaz).

    python tools/reliability/isolated_dashboard_tests.py -q -s -p no:cacheprovider tests/perf_cameras.py

Yönetilen kamera sayısı 4/64/255: her biri camera_configs satırı + canlı kare (config_version'lı). Ölçülen: admin ve
kapsamlı izleyici için /api/cameras p50/p95 + yanıt boyutu, /ingest/cameras/config süresi, envanter katmanlı arka plan
izleyici turu. Süreç içi istemci (ağ yok); gerçek model/GPU sonucu DEĞİLDİR."""
import json
import statistics
import time
import uuid

import app as app_module
import camhealth as ch
from tests.conftest import ORIGIN, login, make_user
from tests.helpers import frame_payload, post_frame

TOKEN = "perf-" + uuid.uuid4().hex


def _q(xs):
    xs = sorted(xs)
    return {"p50": round(statistics.median(xs), 2), "p95": round(xs[int(len(xs) * 0.95) - 1], 2), "max": round(xs[-1], 2)}


def _time(c, path, n, headers=None):
    out, size = [], 0
    for _ in range(n):
        t0 = time.perf_counter()
        r = c.get(path, headers=headers)
        out.append((time.perf_counter() - t0) * 1e3)
        assert r.status_code == 200, r.text
        size = len(r.content)
    return out, size


def test_perf_cameras(api, monkeypatch, engine):
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    monkeypatch.setattr(app_module, "INGEST_TOKEN", TOKEN)
    monkeypatch.setattr(app_module, "SUP_FEED", ch.SupervisorFeed(None))
    results, made = {}, 0
    for n in (4, 64, 255):
        for i in range(made, n):
            cid = f"c{i:03d}"
            r = api.post("/api/cameras", json={"camera_id": cid, "name": f"Kamera {i}", "site": "Saha",
                                               "host": f"10.{i // 250}.{i % 250}.10", "path": "/s"}, headers=ORIGIN)
            assert r.status_code == 201, r.text
            p = frame_payload(cam=cid, config_version=1, health={"state": "connected", "flags": []})
            assert post_frame(api, p, headers={"X-Token": TOKEN}).status_code == 200
        made = n
        app_module.flush_heartbeats()
        app_module._INVENTORY.at = -1e9
        v = TestClient(app_module.app)
        name = f"pv_{uuid.uuid4().hex[:6]}"
        make_user(name, "viewer", ["c000", "c001", "c002", "c003"])
        login(v, name)
        adm, adm_b = _time(api, "/api/cameras", 100)
        vie, vie_b = _time(v, "/api/cameras", 100)
        cfg, cfg_b = _time(api, "/ingest/cameras/config", 50, headers={"X-Token": TOKEN})
        tracker = ch.HealthTracker()
        monkeypatch.setattr(app_module, "HEALTH_TRACKER", tracker)
        turns = []
        for _ in range(50):
            t0 = time.perf_counter()
            app_module._track_once()
            turns.append((time.perf_counter() - t0) * 1e3)
        body = api.get("/api/cameras").json()
        assert sum(c["config"]["state"] == "APPLIED" for c in body["cameras"]) == n   # kareler sürüm 1'i bildirdi
        results[n] = {"admin_ms": _q(adm), "admin_bytes": adm_b, "viewer4_ms": _q(vie), "viewer4_bytes": vie_b,
                      "detector_config_ms": _q(cfg), "detector_config_bytes": cfg_b, "tracker_turn_ms": _q(turns)}
    with engine.connect() as c:
        size = c.execute(text("SELECT pg_total_relation_size('camera_configs')")).scalar()
    results["camera_configs_bytes_255"] = size
    print("\nPERF_CAMERAS " + json.dumps(results, indent=1))
