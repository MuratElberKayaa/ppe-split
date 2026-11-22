"""FAZ 06-B: kamera durum geçmişi ve panel içi uyarılar (camhealth.HealthTracker + /api/health/alerts +
/api/health/cameras/{id}/history).

Saf kısım: geçişler, sınırlı geçmiş, bekleme süreleri (kısa kesinti uyarı üretmez), epizot başına tek uyarı, bilgi
kaybının çözüm sayılmaması, süreç düzeyi sorunda kamera uyarılarının tek supervisor uyarısında toplanması (yağmur yok),
sessiz nedenler, sınırlar. API kısmı (izole PostgreSQL): kimlik doğrulama, kamera kapsamı, teknik alan yok, DB'ye yazmama,
arka plan izleyicisinin gerçek ingest + supervisor belgesiyle beslenmesi."""
import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

import app as app_module
import camhealth as ch
from tests.conftest import count, login, make_user
from tests.helpers import frame_payload, post_frame
from tests.test_camera_health import cam, doc, feed_with, Clock

W0 = 1_800_000_000.0


def row(cid, state="HEALTHY", reason=None, source="ingest", freshness="fresh", sup_state=None, name=None):
    return {"camera_id": cid, "name": name or f"Kamera {cid}", "state": state, "reason": reason, "source": source,
            "freshness": freshness, "technical": {"supervisor": {"state": sup_state} if sup_state else None}}


def rep(*cams, sup="HEALTHY", sup_reason=None, fresh="fresh"):
    return {"supervisor": {"state": sup, "reason": sup_reason, "freshness": fresh}, "cameras": list(cams)}


class T:
    """Sahte saatli izleyici sürücüsü."""

    def __init__(self, **kw):
        self.tr = ch.HealthTracker(started_wall=W0, **kw)
        self.t = 0.0

    def at(self, t, report):
        self.t = t
        self.tr.observe(report, t, W0 + t)
        return self

    def view(self, ok=lambda c: True):
        return self.tr.alerts_view(ok, W0 + self.t)


# ================================================================ geçmiş
def test_history_records_state_changes_with_durations_newest_first():
    d = T()
    d.at(0, rep(row("c1"))).at(5, rep(row("c1"))).at(10, rep(row("c1", "DISCONNECTED", "camera_unreachable")))
    d.at(12, rep(row("c1", "DISCONNECTED", "camera_unreachable"))).at(40, rep(row("c1")))
    h = d.tr.history("c1")
    assert [x["state"] for x in h] == ["HEALTHY", "DISCONNECTED", "HEALTHY"]
    assert h[0]["prev_state"] == "DISCONNECTED" and h[0]["prev_duration_sec"] == 30.0
    assert h[1]["prev_duration_sec"] == 10.0 and h[2]["prev_state"] is None           # ilk gözlem
    assert h[0]["at"] == "2027-01-15T08:00:40Z"


def test_reason_change_alone_does_not_create_history_entry():
    d = T()
    d.at(0, rep(row("c1", "DEGRADED", "frozen"))).at(5, rep(row("c1", "DEGRADED", "no_signal")))
    assert len(d.tr.history("c1")) == 1


def test_history_and_entities_and_alerts_are_bounded():
    d = T(history_per_entity=5, max_entities=3, alerts_max=4)
    for i in range(40):
        d.at(i, rep(*[row(f"c{k}", "FATAL" if i % 2 else "HEALTHY", "restart_limit_reached") for k in range(6)]))
    s = d.tr.stats_view()
    assert s["cameras"] == 3 and s["entities"] == 4 and s["dropped_entities"] > 0     # supervisor sınıra dahil değil
    assert all(len(d.tr.history(f"c{k}")) == 5 for k in range(3)) and d.tr.history("c5") == []
    assert s["alerts_stored"] == 4 and s["alerts_opened"] == 60


# ================================================================ uyarı kuralları
def test_fatal_alerts_immediately_disconnected_only_after_dwell():
    d = T()
    d.at(0, rep(row("f", "FATAL", "restart_limit_reached"), row("d", "DISCONNECTED", "camera_unreachable")))
    v = d.view()
    assert [(a["camera_id"], a["severity"]) for a in v["open"]] == [("f", "critical")]
    d.at(59, rep(row("f", "FATAL", "restart_limit_reached"), row("d", "DISCONNECTED", "camera_unreachable")))
    assert len(d.view()["open"]) == 1
    d.at(61, rep(row("f", "FATAL", "restart_limit_reached"), row("d", "DISCONNECTED", "camera_unreachable")))
    v = d.view()
    assert [a["camera_id"] for a in v["open"]] == ["f", "d"] and v["counts"] == {"open": 2, "critical": 1}
    a = [x for x in v["open"] if x["camera_id"] == "d"][0]
    assert a["started_at"] == "2027-01-15T08:00:00Z" and a["duration_sec"] == 61.0


def test_short_flap_produces_history_but_no_alert():
    d = T()
    for t in range(0, 600, 10):                          # 50 sn kopuk / 10 sn bağlı, sürekli
        d.at(t, rep(row("c1", "DISCONNECTED" if (t // 10) % 6 else "HEALTHY", "camera_unreachable")))
    assert d.view()["open"] == [] and len(d.tr.history("c1")) > 10


@pytest.mark.parametrize("state,reason,dwell", [("DEGRADED", "frozen", 300), ("RESTARTING", "restart_suppressed", 300),
                                                ("RESTARTING", "starting", 300), ("UNKNOWN", "no_recent_data", 60)])
def test_dwell_per_state(state, reason, dwell):
    d = T()
    d.at(0, rep(row("c1", state, reason))).at(dwell - 1, rep(row("c1", state, reason)))
    assert d.view()["open"] == []
    d.at(dwell, rep(row("c1", state, reason)))
    assert [a["state"] for a in d.view()["open"]] == [state]


@pytest.mark.parametrize("state,reason", [("UNKNOWN", "stopped"), ("UNKNOWN", "analysis_ended"), ("UNKNOWN", "no_data"),
                                          ("DEGRADED", "supervisor_unavailable"), ("HEALTHY", None)])
def test_quiet_reasons_never_alert(state, reason):
    d = T()
    d.at(0, rep(row("c1", state, reason))).at(10_000, rep(row("c1", state, reason)))
    assert d.view()["open"] == []


def test_alert_resolves_on_known_state_and_is_listed_as_recent():
    d = T()
    d.at(0, rep(row("c1", "FATAL", "restart_limit_reached"))).at(100, rep(row("c1")))
    v = d.view()
    assert v["open"] == [] and len(v["recent"]) == 1
    r = v["recent"][0]
    assert (r["state"], r["resolved_state"], r["duration_sec"]) == ("FATAL", "HEALTHY", 100.0)
    d.at(100 + 86401, rep(row("c1")))
    assert d.view()["recent"] == []                       # 24 saatten eski çözülmüş uyarı listelenmez


def test_information_loss_is_not_resolution_and_same_alert_continues():
    d = T()
    d.at(0, rep(row("c1", "FATAL", "restart_limit_reached")))
    aid = d.view()["open"][0]["id"]
    d.at(30, rep(row("c1", "UNKNOWN", "no_recent_data")))         # bilgi kaybı: uyarı AÇIK kalır
    v = d.view()["open"]
    assert [a["id"] for a in v] == [aid] and v[0]["current_state"] == "UNKNOWN" and v[0]["state"] == "FATAL"
    d.at(200, rep(row("c1", "UNKNOWN", "no_recent_data")))         # UNKNOWN için ikinci uyarı açılmaz
    assert len(d.view()["open"]) == 1
    d.at(210, rep(row("c1", "FATAL", "restart_limit_reached")))   # aynı duruma döndü: aynı uyarı
    assert [a["id"] for a in d.view()["open"]] == [aid]
    d.at(220, rep(row("c1", "DISCONNECTED", "camera_unreachable")))  # kanıtlı başka durum: çözülür
    v = d.view()
    assert v["open"] == [] and v["recent"][0]["resolved_state"] == "DISCONNECTED"


def test_process_level_problem_raises_one_supervisor_alert_not_a_storm():
    d = T()
    cams = lambda st, rs, sup_st: [row(f"c{i}", st, rs, source="supervisor", sup_state=sup_st) for i in range(8)]  # noqa: E731
    d.at(0, rep(*cams("HEALTHY", None, "ok")))
    d.at(10, rep(*cams("FATAL", "restart_limit_reached", "detector_not_running"), sup="FATAL",
                 sup_reason="restart_limit_reached"))
    v = d.view()
    assert [(a["scope"], a["severity"]) for a in v["open"]] == [("supervisor", "critical")]
    # supervisor susarsa: yalnız supervisor kaynaklı kameralar UNKNOWN; tek supervisor uyarısı
    d2 = T()
    d2.at(0, rep(*cams("HEALTHY", None, "ok")))
    stale = [row(f"c{i}", "UNKNOWN", "no_recent_data", source="supervisor", freshness="stale") for i in range(8)]
    d2.at(10, rep(*stale, sup="UNKNOWN", sup_reason="supervisor_unavailable", fresh="stale"))
    d2.at(100, rep(*stale, sup="UNKNOWN", sup_reason="supervisor_unavailable", fresh="stale"))
    assert [a["scope"] for a in d2.view()["open"]] == ["supervisor"]


def test_camera_level_fatal_while_detector_runs_still_alerts():
    d = T()
    d.at(0, rep(row("c1", "FATAL", "restart_limit_reached", source="supervisor", sup_state="failed"),
                row("c2", source="supervisor", sup_state="ok")))
    assert [a["camera_id"] for a in d.view()["open"]] == ["c1"]


def test_supervisor_disabled_never_alerts_and_stopped_is_quiet():
    d = T()
    d.at(0, rep(row("c1"), sup="UNKNOWN", sup_reason="not_configured", fresh="disabled"))
    d.at(1000, rep(row("c1"), sup="UNKNOWN", sup_reason="not_configured", fresh="disabled"))
    assert d.view()["open"] == [] and d.tr.history(ch.SUPERVISOR) == []
    d.at(1001, rep(row("c1"), sup="UNKNOWN", sup_reason="stopped", fresh="fresh"))
    d.at(5000, rep(row("c1"), sup="UNKNOWN", sup_reason="stopped", fresh="fresh"))
    assert d.view()["open"] == []


def test_supervisor_unavailable_alerts_after_dwell():
    d = T()
    d.at(0, rep(sup="UNKNOWN", sup_reason="supervisor_unavailable", fresh="stale"))
    assert d.view()["open"] == []                         # açılış: feed henüz doğrulanmamış (yanlış alarm yok)
    d.at(60, rep(sup="UNKNOWN", sup_reason="supervisor_unavailable", fresh="stale"))
    assert [a["scope"] for a in d.view()["open"]] == ["supervisor"]


def test_scope_filter_and_supervisor_alert_visibility():
    d = T()
    d.at(0, rep(row("cam_a", "FATAL", "restart_limit_reached"), row("cam_b", "FATAL", "restart_limit_reached"),
                sup="FATAL", sup_reason="restart_limit_reached"))
    v = d.view(lambda c: c == "cam_a")
    assert sorted((a["scope"], a["camera_id"] or "") for a in v["open"]) == [("camera", "cam_a"), ("supervisor", "")]
    assert "cam_b" not in json.dumps(v)


def test_custom_rules_from_config():
    d = T(rules={"DISCONNECTED": ("critical", 5.0)})
    d.at(0, rep(row("c1", "FATAL", "restart_limit_reached"), row("c2", "DISCONNECTED", "camera_unreachable")))
    d.at(5, rep(row("c1", "FATAL", "restart_limit_reached"), row("c2", "DISCONNECTED", "camera_unreachable")))
    assert [(a["camera_id"], a["severity"]) for a in d.view()["open"]] == [("c2", "critical")]


def test_observe_cost_is_small_for_many_cameras():
    d = T()
    rows = [row(f"c{i:03d}", "DEGRADED" if i % 3 else "HEALTHY", "frozen") for i in range(255)]
    for t in range(20):
        d.at(t, rep(*rows))
    assert d.tr.stats["max_observe_ms"] < 50


# ================================================================ API
@pytest.fixture
def alerts(monkeypatch):
    clock = Clock()
    f, src = feed_with(clock)
    tracker = ch.HealthTracker({"FATAL": ("critical", 0.0), "DISCONNECTED": ("warning", 0.0)})
    monkeypatch.setattr(app_module, "SUP_FEED", f)
    monkeypatch.setattr(app_module, "HEALTH_TRACKER", tracker)
    app_module._INVENTORY.at = -1e9
    yield type("A", (), {"feed": f, "src": src, "clock": clock, "tracker": tracker})
    app_module._INVENTORY.at = -1e9


def client_as(role, cameras=None):
    c = TestClient(app_module.app)
    name = f"a_{role}_{uuid.uuid4().hex[:6]}"
    make_user(name, role, cameras)
    login(c, name)
    return c


def seed(api, a):
    for cid, status, state in (("cam1", "running", "connected"), ("cam2", "reconnecting", "reconnecting")):
        p = frame_payload(cam=cid, status=status, source=f"rtsp://admin:AlS3cret@10.7.7.7/{cid}",
                          health={"state": state, "flags": [], "last_frame_age_sec": 0.1})
        assert post_frame(api, p).status_code == 200
    app_module.flush_heartbeats()
    d = doc(cams={"cam1": cam(), "cam2": cam(health="disconnected", state="camera_unavailable", reason="reconnecting"),
                  "cam3": cam(health="fatal", state="failed", reason="restart_storm")})
    a.clock.t = time.monotonic()
    a.src.set(d)
    a.feed.poll_once()
    a.src.set({**d, "seq": d["seq"] + 1})
    a.feed.poll_once()
    app_module._track_once()                              # arka plan turu (gerçek ingest + supervisor belgesi)


def test_endpoints_require_session(anon, alerts):
    assert anon.get("/api/health/alerts").status_code == 401
    assert anon.get("/api/health/cameras/cam1/history").status_code == 401


def test_tracker_fed_from_real_ingest_and_supervisor_doc(api, alerts):
    seed(api, alerts)
    v = api.get("/api/health/alerts").json()
    assert sorted((a["camera_id"], a["state"], a["severity"]) for a in v["open"]) == \
        [("cam2", "DISCONNECTED", "warning"), ("cam3", "FATAL", "critical")]
    assert v["counts"] == {"open": 2, "critical": 1} and v["poll_after_sec"] == 30
    body = api.get("/api/health/cameras").json()
    by = {c["camera_id"]: c for c in body["cameras"]}
    assert by["cam3"]["alert"]["severity"] == "critical" and by["cam1"]["alert"] is None
    assert body["alerts"] == {"open": 2, "critical": 1} and body["supervisor"]["alert"] is None
    h = api.get("/api/health/cameras/cam2/history").json()
    assert h["history"][0]["state"] == "DISCONNECTED" and h["tracking_since"]


def test_resolution_flows_through_api(api, alerts):
    seed(api, alerts)
    p = frame_payload(cam="cam2", health={"state": "connected", "flags": [], "last_frame_age_sec": 0.1})
    assert post_frame(api, p).status_code == 200
    d = doc(seq=10, cams={"cam1": cam(), "cam2": cam(), "cam3": cam(health="fatal", state="failed",
                                                                     reason="restart_storm")})
    alerts.src.set(d)
    alerts.feed.poll_once()
    app_module._track_once()
    v = api.get("/api/health/alerts").json()
    assert [a["camera_id"] for a in v["open"]] == ["cam3"]
    assert v["recent"][0]["camera_id"] == "cam2" and v["recent"][0]["resolved_state"] == "HEALTHY"
    hist = api.get("/api/health/cameras/cam2/history").json()["history"]
    assert [x["state"] for x in hist[:2]] == ["HEALTHY", "DISCONNECTED"]


def test_scoped_roles_see_only_their_alerts_and_history(api, alerts):
    seed(api, alerts)
    for role in ("viewer", "supervisor"):
        c = client_as(role, ["cam2"])
        v = c.get("/api/health/alerts").json()
        assert [a["camera_id"] for a in v["open"]] == ["cam2"], role
        blob = json.dumps(v)
        assert "cam3" not in blob and "cam1" not in blob and "technical" not in blob
        assert c.get("/api/health/cameras/cam2/history").status_code == 200
        for other in ("cam1", "cam3", "nope", "bad id"):
            assert c.get(f"/api/health/cameras/{other}/history").status_code == 404
        assert c.get("/api/health/cameras").json()["alerts"] == {"open": 1, "critical": 0}


def test_alert_payloads_hold_no_secrets_and_reads_write_nothing(api, alerts, engine):
    seed(api, alerts)
    tables = ("incidents", "violation_events", "detector_runs", "cameras", "audit_log")
    before = {t: count(engine, t) for t in tables}
    for _ in range(10):
        blob = json.dumps(api.get("/api/health/alerts").json())
        blob += json.dumps(api.get("/api/health/cameras/cam2/history").json())
    assert {t: count(engine, t) for t in tables} == before
    for s in ("AlS3cret", "admin:", "10.7.7.7", "rtsp", "session_id", "instance_id"):
        assert s not in blob, s


def test_ops_metrics_include_tracker_stats(api, alerts):
    seed(api, alerts)
    t = api.get("/api/ops/metrics").json()["supervisor_health"]["tracker"]
    assert t["cameras"] == 3 and t["entities"] == 4 and t["alerts_open"] == 2 and t["observations"] == 1


def test_background_loop_survives_errors(monkeypatch):
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("x")
    monkeypatch.setattr(app_module, "_track_once", boom)
    import threading
    stop = threading.Event()
    t = threading.Thread(target=app_module._track_loop, args=(stop, 0.01), daemon=True)
    t.start()
    time.sleep(0.15)
    stop.set()
    t.join(2)
    assert len(calls) >= 3 and not t.is_alive()


def test_index_script_has_no_duplicate_function_declarations():
    """FAZ 06-B'de yakalanan gerileme: aynı adlı ikinci fonksiyon bildirimi öncekini sessizce ezer (loadHistory)."""
    import re
    from collections import Counter
    html = (app_module.STATIC / "index.html").read_text(encoding="utf-8")
    names = re.findall(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", html, re.M)
    consts = re.findall(r"^(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=", html, re.M)
    dup = [n for n, c in Counter(names + consts).items() if c > 1]
    assert len(names) > 50 and dup == [], dup


def test_tracker_disabled_in_tests_by_default():
    assert app_module.HEALTH_TRACK_SEC == 0 and not any(th.name == "health-tracker" for th in __import__("threading").enumerate())
