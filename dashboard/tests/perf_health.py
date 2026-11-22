"""FAZ 06-A /api/health/cameras performans ölçümü (dosya adı test_* DEĞİL: normal pytest koşusunda toplanmaz).
Yalnız izole test kümesinde, açıkça verilerek çalıştırılır:

    python tools/reliability/isolated_dashboard_tests.py -q -s -p no:cacheprovider tests/perf_health.py

Kamera sayısı 4/16/64/255 için: canlı kare (gerçek /ingest/frame) + supervisor belgesi (sahte saatli feed) + cameras
tablosu. Ölçüm: önbellekli (normal) ve önbelleksiz (her istekte kamera listesi DB'den) yanıt süresi p50/p95, yanıt
boyutu (admin / kapsamlı izleyici), 10 sn yoklamada ekran başına dakikalık bayt. TestClient süreç içidir: ağ
gecikmesi yoktur (sunucu işleme süresi üst sınırı olarak okunmalı)."""
import json
import statistics
import time

import app as app_module
import camhealth as ch
from tests.helpers import frame_payload, post_frame
from tests.test_camera_health import Clock, cam, client_as, doc, feed_with


def _q(xs):
    xs = sorted(xs)
    return {"p50": round(statistics.median(xs), 2), "p95": round(xs[int(len(xs) * 0.95) - 1], 2),
            "max": round(xs[-1], 2)}


def _time(c, path, n):
    out, size = [], 0
    for _ in range(n):
        t0 = time.perf_counter()
        r = c.get(path)
        out.append((time.perf_counter() - t0) * 1e3)
        assert r.status_code == 200
        size = len(r.content)
    return out, size


def test_perf_health(api, monkeypatch):
    results = {}
    for n in (4, 16, 64, 255):
        with app_module.LOCK:
            app_module.CAMS.clear()
        ids = [f"c{i:03d}" for i in range(n)]
        for cid in ids:
            p = frame_payload(cam=cid, health={"state": "connected", "flags": [], "last_frame_age_sec": 0.1})
            assert post_frame(api, p).status_code == 200
        app_module.flush_heartbeats()
        clock = Clock()
        f, src = feed_with(clock)
        d = doc(cams={cid: cam() for cid in ids})
        clock.t = time.monotonic()
        src.set(d)
        f.poll_once()
        src.set({**d, "seq": d["seq"] + 1})
        f.poll_once()
        monkeypatch.setattr(app_module, "SUP_FEED", f)
        app_module._INVENTORY.at = -1e9
        viewer = client_as("viewer", ids[:4])
        cached, admin_bytes = _time(api, "/api/health/cameras", 200)
        vcached, viewer_bytes = _time(viewer, "/api/health/cameras", 200)
        cold = []
        for _ in range(50):
            app_module._INVENTORY.at = -1e9                     # her istekte DB'den kamera listesi
            t0 = time.perf_counter()
            assert api.get("/api/health/cameras").status_code == 200
            cold.append((time.perf_counter() - t0) * 1e3)
        body = api.get("/api/health/cameras").json()
        assert body["counts"]["HEALTHY"] == n and body["supervisor"]["freshness"] == "fresh"
        results[n] = {"admin_cached_ms": _q(cached), "viewer4_cached_ms": _q(vcached), "admin_inventory_miss_ms": _q(cold),
                      "admin_body_bytes": admin_bytes, "viewer4_body_bytes": viewer_bytes,
                      "admin_bytes_per_min_at_10s_poll": admin_bytes * 6}
    # FAZ 06-B: arka plan izleyicisi (255 kamera) turu, uyarı/geçmiş uçları, dolu izleyicinin belleği
    import tracemalloc
    tracker = ch.HealthTracker({"FATAL": ("critical", 0.0), "DISCONNECTED": ("warning", 0.0)})
    monkeypatch.setattr(app_module, "HEALTH_TRACKER", tracker)
    turns = []
    for _ in range(100):
        t0 = time.perf_counter()
        app_module._track_once()
        turns.append((time.perf_counter() - t0) * 1e3)
    al, al_bytes = _time(api, "/api/health/alerts", 200)
    hist, _ = _time(api, f"/api/health/cameras/{ids[0]}/history", 50)
    tracemalloc.start()
    full = ch.HealthTracker(history_per_entity=50, max_entities=512, alerts_max=200)
    for t in range(60):                                  # 512 kamera, her turda durum değişimi -> geçmiş ve uyarı dolu
        rows = [{"camera_id": f"k{i:03d}", "name": f"Kamera {i}", "state": "FATAL" if t % 2 else "HEALTHY",
                 "reason": "restart_limit_reached", "source": "ingest", "freshness": "fresh", "technical": {}}
                for i in range(512)]
        full.observe({"supervisor": {"state": "HEALTHY", "reason": None, "freshness": "fresh"}, "cameras": rows},
                     float(t), 1.8e9 + t)
    mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    results["tracker"] = {"track_once_255cams_ms": _q(turns), "alerts_api_ms": _q(al), "alerts_body_bytes": al_bytes,
                          "history_api_ms": _q(hist), "full_tracker_512x50": full.stats_view(),
                          "full_tracker_traced_mb": round(mem[0] / 2**20, 2),
                          "full_tracker_observe_ms": full.stats["max_observe_ms"]}
    print("\nPERF_HEALTH " + json.dumps(results, indent=1))
