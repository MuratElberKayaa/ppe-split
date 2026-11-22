"""FAZ 07-A kamera performans satırı (camhealth.performance + /api/health/cameras).

Ölçüm niteliği ayrımı: measured (güncel, analiz sürüyor) / stale (son bilinen, güncel veri yok) / unavailable (ölçüm
yok veya görüntü işlenmiyor — 0 gösterilmez). Gecikme: dosya zaman çizelgesi = ölçülmüş, canlı akış = tahmini.
Sentetik/benchmark ölçümler 'origin' ile işaretlenir. Rol kapsamı korunur; gizli bilgi sızmaz."""
import json
import uuid

import pytest
from fastapi.testclient import TestClient

import app as app_module
import camhealth as ch
import observability as ops
from tests.conftest import login, make_user
from tests.helpers import frame_payload, post_frame


def ing(state="connected", age=0.5, now=1000.0, **h):
    health = {"state": state, "flags": [], "last_frame_age_sec": 0.2, **h}
    return {"mono": now - age, "status": "running", "health": health, "outbox": None, "proc_fps": 11.0}


def perf(ingest, now=1000.0, stale=20.0):
    return ch.performance(ingest, ch.ingest_state(ingest, now, stale) if ingest else None)


# ---------------------------------------------------------------- saf
def test_measured_file_source():
    p = perf(ing(fps_window=12.4, expected_fps=12.5, lag_sec=0.1, lag_basis="file_timeline", origin="production"))
    assert p == {"quality": "measured", "reason": None, "processed_fps": 12.4, "expected_fps": 12.5,
                 "fps_basis": "window", "lag_sec": 0.1, "lag_quality": "measured", "measured_age_sec": 0.5,
                 "origin": "production"}


def test_live_stream_lag_is_estimated_never_measured():
    p = perf(ing(fps_window=10.0, lag_sec=0.4, lag_basis="nominal_fps_assumed"))
    assert p["quality"] == "measured" and p["lag_quality"] == "estimated"
    p = perf(ing(fps_window=10.0, lag_sec=0.4))                  # dayanak bildirilmemiş: tahmini sayılır
    assert p["lag_quality"] == "estimated"


def test_stale_keeps_last_values_but_labels_them():
    p = perf(ing(age=60, fps_window=12.4, lag_sec=0.1, lag_basis="file_timeline"))
    assert (p["quality"], p["reason"], p["processed_fps"], p["measured_age_sec"]) == ("stale", "no_recent_data",
                                                                                       12.4, 60.0)


@pytest.mark.parametrize("state", ["reconnecting", "disconnected", "starting", "ended", None])
def test_not_processing_is_unavailable_not_zero(state):
    p = perf(ing(state=state, fps_window=0.0, lag_sec=0.0))
    assert p["quality"] == "unavailable" and p["reason"] == "not_processing"
    assert p["processed_fps"] is None and p["lag_sec"] is None and p["expected_fps"] is None


def test_no_ingest_is_unavailable():
    assert perf(None) == {"quality": "unavailable", "reason": "no_data", "processed_fps": None, "expected_fps": None,
                          "fps_basis": None, "lag_sec": None, "lag_quality": None, "measured_age_sec": None,
                          "origin": None}


def test_old_detector_without_window_falls_back_to_instant_fps():
    p = perf(ing())                                              # fps_window yok, proc_fps=11.0
    assert p["processed_fps"] == 11.0 and p["fps_basis"] == "instant_1s" and p["quality"] == "measured"


def test_synthetic_origin_is_preserved_and_garbage_rejected():
    assert perf(ing(fps_window=5.0, origin="synthetic"))["origin"] == "synthetic"
    assert perf(ing(fps_window=5.0, origin="prod"))["origin"] is None
    assert perf(ing(fps_window=float("nan")))["processed_fps"] == 11.0   # NaN yok sayılır -> anlık değere düşer


def test_sanitize_health_whitelists_perf_fields():
    h = ops.sanitize_health({"state": "connected", "fps_window": 12.5, "expected_fps": 12.5,
                             "lag_basis": "nominal_fps_assumed", "origin": "synthetic", "instance": "x",
                             "fps_window_src": "rtsp://a:b@c"})
    assert h["fps_window"] == 12.5 and h["expected_fps"] == 12.5
    assert h["lag_basis"] == "nominal_fps_assumed" and h["origin"] == "synthetic"
    assert "instance" not in h and "fps_window_src" not in h
    bad = ops.sanitize_health({"lag_basis": "rtsp://x", "origin": "<script>", "fps_window": "12"})
    assert bad["lag_basis"] is None and bad["origin"] is None and bad["fps_window"] is None


# ---------------------------------------------------------------- API
@pytest.fixture
def no_feed(monkeypatch):
    f = ch.SupervisorFeed(None)
    monkeypatch.setattr(app_module, "SUP_FEED", f)
    app_module._INVENTORY.at = -1e9
    yield f
    app_module._INVENTORY.at = -1e9


def _post(api, cid, **health):
    h = {"state": "connected", "flags": [], "last_frame_age_sec": 0.1, **health}
    p = frame_payload(cam=cid, source=f"rtsp://admin:S3cr3tPw@10.1.2.3/{cid}", health=h)
    assert post_frame(api, p).status_code == 200
    app_module.flush_heartbeats()


def _client(role, cams):
    c = TestClient(app_module.app)
    name = f"p_{role}_{uuid.uuid4().hex[:6]}"
    make_user(name, role, cams)
    login(c, name)
    return c


def test_performance_row_in_api_for_scoped_roles_without_secrets(api, no_feed):
    _post(api, "cam1", fps_window=12.4, expected_fps=12.5, lag_sec=0.2, lag_basis="nominal_fps_assumed",
          origin="synthetic", frame_ms_p95=55.0, inference_ms_p95=31.0)
    _post(api, "cam2", fps_window=9.0, origin="production")
    for role in ("viewer", "supervisor"):
        c = _client(role, ["cam1"])
        body = c.get("/api/health/cameras").json()
        assert [x["camera_id"] for x in body["cameras"]] == ["cam1"], role
        p = body["cameras"][0]["performance"]
        assert (p["quality"], p["processed_fps"], p["lag_quality"], p["origin"]) == ("measured", 12.4, "estimated",
                                                                                     "synthetic")
        blob = json.dumps(body)
        for leak in ("S3cr3tPw", "10.1.2.3", "rtsp", "technical", "inference_ms_p95", "cam2"):
            assert leak not in blob, (role, leak)
    admin = api.get("/api/health/cameras").json()
    c1 = next(x for x in admin["cameras"] if x["camera_id"] == "cam1")
    assert c1["technical"]["ingest"]["inference_ms_p95"] == 31.0 and c1["technical"]["ingest"]["frame_ms_p95"] == 55.0
