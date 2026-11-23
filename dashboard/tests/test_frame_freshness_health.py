"""FAZ 07-A.1 kare tazeliği: dedektör sağlık özetinin beyaz listesi, kamera sağlık eşlemesi (eski/atlanan kare
HEALTHY gösterilmez), 'Kare tazeliği' satırının nitelik ayrımı (measured / stale / not_observable / not_applicable /
unavailable) ve rol kapsamlı API'de gizli bilgi sızmaması."""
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


def fresh(ingest, now=1000.0, stale=20.0):
    return ch.frame_freshness(ingest, ch.ingest_state(ingest, now, stale) if ingest else None)


# ---------------------------------------------------------------- beyaz liste
def test_sanitize_health_passes_freshness_fields_and_rejects_garbage():
    h = ops.sanitize_health({"state": "connected", "frame_policy": "fresh", "frame_age_sec": 0.12,
                             "frame_age_p95_sec": 0.2, "drop_ratio": 0.33, "stale_drops": 4,
                             "lag_basis": "host_frame_age", "flags": ["stale_frames", "frames_dropped", "evil"],
                             "frame_src": "rtsp://a:b@c"})
    assert (h["frame_policy"], h["frame_age_sec"], h["frame_age_p95_sec"], h["drop_ratio"], h["stale_drops"]) == \
        ("fresh", 0.12, 0.2, 0.33, 4)
    assert h["lag_basis"] == "host_frame_age" and h["flags"] == ["stale_frames", "frames_dropped"]
    assert "frame_src" not in h
    bad = ops.sanitize_health({"frame_policy": "rtsp://x", "frame_age_sec": "0.1", "drop_ratio": True,
                               "stale_drops": float("nan")})
    assert bad["frame_policy"] is None and bad["frame_age_sec"] is None and bad["drop_ratio"] is None
    assert bad["stale_drops"] is None


# ---------------------------------------------------------------- sağlık eşlemesi
@pytest.mark.parametrize("flags,reason", [
    (["stale_frames"], "stale_frames"),
    (["frames_dropped"], "frames_dropped"),
    (["frames_dropped", "stale_frames"], "stale_frames"),        # öncelik: eski kare > kapsam düşmesi
    (["lagging", "frames_dropped"], "lagging"),
    (["stalled", "stale_frames"], "stalled"),
])
def test_connected_but_stale_or_dropping_is_degraded_never_healthy(flags, reason):
    r = ch.ingest_state(ing(flags=flags), 1000.0, 20.0)
    assert (r["state"], r["reason"]) == ("DEGRADED", reason)


@pytest.mark.parametrize("flags,reason", [(["stale_frames"], "stale_frames"), (["frames_dropped"], "frames_dropped")])
def test_supervisor_degraded_label_maps_new_flags(flags, reason):
    c = {"health": "degraded", "state": "ok", "reason": None, "flags": flags}
    assert ch.supervisor_camera_state(c, "running") == ("DEGRADED", reason)
    assert reason in ch.CATEGORIES


# ---------------------------------------------------------------- 'Kare tazeliği' satırı
def test_fresh_policy_is_measured():
    f = fresh(ing(frame_policy="fresh", frame_age_sec=0.12, frame_age_p95_sec=0.2, drop_ratio=0.33, stale_drops=2))
    assert f == {"quality": "measured", "policy": "fresh", "frame_age_sec": 0.12, "frame_age_p95_sec": 0.2,
                 "drop_ratio": 0.33, "stale_drops": 2, "last_analysis_age_sec": 0.7, "measured_age_sec": 0.5}


def test_fifo_live_is_not_observable_never_zero():
    f = fresh(ing(frame_policy="fifo", frame_age_sec=0.0, drop_ratio=0.0))
    assert f["quality"] == "not_observable" and f["frame_age_sec"] is None and f["drop_ratio"] is None


def test_file_is_not_applicable():
    assert fresh(ing(frame_policy="file"))["quality"] == "not_applicable"


def test_stale_ingest_keeps_last_values_labelled_stale():
    f = fresh(ing(age=60, frame_policy="fresh", frame_age_sec=0.1))
    assert f["quality"] == "stale" and f["frame_age_sec"] == 0.1 and f["measured_age_sec"] == 60.0


@pytest.mark.parametrize("state", ["reconnecting", "disconnected", "starting", None])
def test_not_processing_is_unavailable(state):
    f = fresh(ing(state=state, frame_policy="fresh", frame_age_sec=0.1))
    assert f["quality"] == "unavailable" and f["frame_age_sec"] is None


def test_no_ingest_or_old_detector_is_unavailable():
    assert fresh(None)["quality"] == "unavailable"
    assert fresh(ing())["quality"] == "unavailable"              # frame_policy bildirmeyen eski dedektör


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
    name = f"f_{role}_{uuid.uuid4().hex[:6]}"
    make_user(name, role, cams)
    login(c, name)
    return c


def test_freshness_in_api_scoped_degraded_and_secret_free(api, no_feed):
    _post(api, "cam1", frame_policy="fresh", frame_age_sec=0.15, frame_age_p95_sec=0.21, drop_ratio=0.34,
          stale_drops=0, lag_basis="host_frame_age", flags=["frames_dropped"])
    _post(api, "cam2", frame_policy="fifo")
    for role in ("viewer", "supervisor"):
        c = _client(role, ["cam1"])
        body = c.get("/api/health/cameras").json()
        assert [x["camera_id"] for x in body["cameras"]] == ["cam1"], role
        cam = body["cameras"][0]
        assert cam["state"] == "DEGRADED" and cam["reason"] == "frames_dropped"     # bağlı ama HEALTHY değil
        f = cam["frame_freshness"]
        assert (f["quality"], f["policy"], f["frame_age_sec"], f["drop_ratio"]) == ("measured", "fresh", 0.15, 0.34)
        assert cam["performance"]["lag_quality"] == "estimated" or cam["performance"]["lag_sec"] is None
        blob = json.dumps(body)
        for leak in ("S3cr3tPw", "10.1.2.3", "rtsp", "technical", "cam2"):
            assert leak not in blob, (role, leak)
    admin = api.get("/api/health/cameras").json()
    c2 = next(x for x in admin["cameras"] if x["camera_id"] == "cam2")
    assert c2["frame_freshness"]["quality"] == "not_observable"
