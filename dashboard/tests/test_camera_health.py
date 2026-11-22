"""FAZ 06-A kamera ve süreç gözetimi sağlığı (camhealth.py + /api/health/cameras).

Saf kısım (DB'siz): sözleşme doğrulaması (fail-closed), tazelik (dashboard monotonic saati; yanlış zaman damgası
yanıltmaz), tekrar/eski dosya reddi, oturum yalıtımı, durum eşlemesi (yalnız kötüleştirme), bilinmeyen != sağlıklı.
API kısmı (izole PostgreSQL + sınırlı ppe_app rolü): kimlik doğrulama, rol + kamera kapsamı, admin teknik ayrıntısı,
gizli bilgi sızmaması, supervisor durunca eski HEALTHY'nin geçersizleşmesi, telemetrinin incident kayıtlarına
karışmaması, kamera listesi okunamazken davranış. Supervisor belgesi: tests/fixtures/supervisor_health_v1.json
(detector/tests/test_health_export.py aynı dosyayı supervisor.health_export çıktısıyla birebir karşılaştırır)."""
import copy
import json
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_module
import camhealth as ch
from tests.conftest import count, login, make_user
from tests.helpers import frame_payload, lifecycle, post_frame

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "supervisor_health_v1.json").read_text(encoding="utf-8"))
WALL = 1_800_000_000.0                       # golden generated_at (2027-01-15T08:00:00Z)
IID2 = "c3" * 8


def doc(seq=1, iid=None, cams=None, **sup):
    d = copy.deepcopy(GOLDEN)
    d["seq"] = seq
    if iid:
        d["instance_id"] = iid
    if cams is not None:
        d["cameras"] = cams
    d["supervisor"].update(sup)
    return d


def cam(**over):
    c = copy.deepcopy(GOLDEN["cameras"]["camA"])
    c.update(over)
    return c


class Clock:
    def __init__(self):
        self.t, self.w = 1000.0, WALL

    def mono(self):
        return self.t

    def wall(self):
        return self.w

    def tick(self, s):
        self.t += s
        self.w += s


class Src:
    """Bellekteki 'dosya' (feed._read yerine): None = yok, bytes = içerik, OSError = okunamadı."""

    def __init__(self):
        self.v = None

    def set(self, d):
        self.v = d if isinstance(d, (bytes, type(None), OSError)) else json.dumps(d).encode()

    def read(self):
        if isinstance(self.v, OSError):
            raise self.v
        return self.v


def feed_with(clock, stale=15.0, skew=300.0):
    src = Src()
    f = ch.SupervisorFeed("/run/ppe-supervisor/supervisor.health.json", stale_sec=stale, max_skew_sec=skew,
                          clock=clock.mono, wall=clock.wall)
    f._read = src.read
    return f, src


def confirmed(clock, d=None, **kw):
    """İki ardışık seq'i gözlenmiş (doğrulanmış) feed."""
    f, src = feed_with(clock, **kw)
    d = d or doc()
    src.set(d)
    f.poll_once()
    src.set({**d, "seq": d["seq"] + 1})
    clock.tick(1)
    f.poll_once()
    return f, src


def wait_poll(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def ing(state="connected", status="running", flags=(), age=0.5, now=1000.0, outbox=None, lfa=0.2):
    return {"mono": now - age, "status": status, "health": {"state": state, "flags": list(flags),
                                                            "last_frame_age_sec": lfa}, "outbox": outbox}


# ================================================================ sözleşme doğrulaması (fail-closed)
def test_golden_document_is_valid():
    d = ch.parse_export(json.dumps(GOLDEN).encode())
    assert d["instance_id"] == GOLDEN["instance_id"] and d["cameras"]["camA"]["health"] == "healthy"
    assert d["generated_ts"] == WALL


@pytest.mark.parametrize("mutate,code", [
    (lambda d: d.update(schema="ppe.supervisor-health/2"), "schema"),
    (lambda d: d.update(instance_id="XYZ"), "instance_id"),
    (lambda d: d.update(seq=-1), "seq:int"),
    (lambda d: d.update(seq="5"), "seq:int"),
    (lambda d: d.update(seq=True), "seq:int"),
    (lambda d: d.update(generated_at="dün"), "generated_at:format"),
    (lambda d: d["supervisor"].update(state="exploded"), "supervisor.state:enum"),
    (lambda d: d["supervisor"].update(reason="kamera rtsp://u:p@h açılamadı"), "supervisor.reason:code"),
    (lambda d: d["detector"].update(session_id="../../etc"), "detector.session_id"),
    (lambda d: d["cameras"]["camA"].update(health="great"), "cameras.camA:enum"),
    (lambda d: d["cameras"]["camA"].update(heartbeat_age_sec="1"), "cameras.camA:number"),
    (lambda d: d["cameras"]["camA"].update(heartbeat_age_sec=-3), "cameras.camA:number"),
    (lambda d: d["cameras"]["camA"].update(flags="no_signal"), "cameras.camA:list"),
    (lambda d: d["cameras"].update({"bad id!": d["cameras"]["camA"]}), "cameras:id"),
    (lambda d: d.update(cameras={f"c{i}": d["cameras"]["camA"] for i in range(257)}), "cameras:too_many"),
    (lambda d: d.pop("detector"), "detector:object"),
    (lambda d: d.update(cameras=[]), "cameras:object"),
])
def test_malformed_documents_are_rejected_whole(mutate, code):
    d = copy.deepcopy(GOLDEN)
    mutate(d)
    with pytest.raises(ch.InvalidTelemetry) as e:
        ch.parse_export(json.dumps(d).encode())
    assert e.value.code == code


def test_oversized_and_partial_documents():
    with pytest.raises(ch.InvalidTelemetry):
        ch.parse_export(b" " * (ch.MAX_BYTES + 1))
    for raw in (b'{"schema": "ppe.sup', b"", b"\xff\xfe"):
        with pytest.raises(ch.TransientRead):
            ch.parse_export(raw)


def test_invalid_document_is_fail_closed_and_logged_by_code_only():
    clock, logged = Clock(), []
    f, src = confirmed(clock)
    f.on_invalid = logged.append
    assert f.view()["freshness"] == "fresh"
    bad = doc(seq=3)
    bad["cameras"]["camA"]["health"] = "great"
    src.set(bad)
    f.poll_once()
    v = f.view()
    assert v["freshness"] == "invalid" and v["doc"] is None and logged == ["cameras.camA:enum"]
    assert ch.evaluate_camera("camA", v, ing(), 1001.0, 20.0)["state"] != "HEALTHY"
    assert ch.supervisor_state(v) == ("UNKNOWN", "invalid_telemetry")


# ================================================================ tazelik / tekrar / oturum
def test_first_sight_is_unconfirmed_until_seq_advances():
    clock = Clock()
    f, src = feed_with(clock)
    src.set(doc(seq=7))
    f.poll_once()
    v = f.view()
    assert v["freshness"] == "stale" and not v["confirmed"] and v["doc"] is None      # dashboard yeni açıldı
    clock.tick(1)
    f.poll_once()                                                                       # değişmedi
    assert f.view()["freshness"] == "stale"
    src.set(doc(seq=8))
    f.poll_once()
    assert f.view()["freshness"] == "fresh" and f.view()["age_sec"] == 0.0


def test_freshness_uses_observed_change_not_file_timestamps():
    clock = Clock()
    f, src = confirmed(clock)
    clock.tick(14)
    assert f.view()["freshness"] == "fresh"
    d = doc(seq=2)                                                     # aynı seq, YENİ generated_at: değişim değil
    d["generated_at"] = "2027-01-15T08:00:20Z"
    src.set(d)
    f.poll_once()
    clock.tick(2)
    v = f.view()
    assert v["freshness"] == "stale" and v["doc"] is None                 # zaman damgası tazelemez
    assert ch.supervisor_state(v) == ("UNKNOWN", "supervisor_unavailable")


def test_wall_clock_jump_on_dashboard_does_not_change_freshness():
    clock = Clock()
    f, src = confirmed(clock)
    clock.w += 86400 * 3                                     # dashboard duvar saati ileri atladı (monotonic değil)
    assert f.view()["freshness"] == "fresh"
    clock.t += 16
    assert f.view()["freshness"] == "stale"


def test_large_clock_skew_rejects_but_small_skew_is_informational():
    clock = Clock()
    clock.w += 120
    f, src = confirmed(clock)
    v = f.view()
    assert v["freshness"] == "fresh" and 115 <= v["skew_sec"] <= 125
    clock.w += 400
    src.set(doc(seq=9))
    f.poll_once()
    v = f.view()
    assert (v["freshness"], v["reason"]) == ("invalid", "clock_skew") and v["doc"] is None


def test_seq_regression_same_instance_is_rejected_as_replay():
    clock = Clock()
    f, src = confirmed(clock, d=doc(seq=50))
    src.set(doc(seq=40))                                                 # geri konmuş eski dosya (aynı örnek)
    f.poll_once()
    v = f.view()
    assert (v["freshness"], v["invalid_reason"]) == ("invalid", "seq_regressed") and f.stats["replays"] == 1
    src.set(doc(seq=52))                                                 # gerçek yazar devam ediyor
    f.poll_once()
    assert f.view()["freshness"] == "fresh"


def test_old_file_from_other_instance_never_becomes_fresh():
    clock = Clock()
    f, src = confirmed(clock)
    src.set(doc(seq=999, iid=IID2))                                      # başka (eski) örneğin dosyası, büyük seq
    for _ in range(30):
        clock.tick(1)
        f.poll_once()
        assert f.view()["freshness"] == "stale"


def test_new_instance_and_session_do_not_inherit_previous_state():
    clock = Clock()
    f, src = confirmed(clock)
    v = f.view()
    assert ch.evaluate_camera("camA", v, ing(now=1001.0), 1001.0, 20.0)["state"] == "HEALTHY"
    d2 = doc(seq=1, iid=IID2, cams={"camA": cam(health="starting", state="starting", heartbeat_age_sec=None,
                                                last_frame_age_sec=None, restarts=None, last_exit=None)})
    d2["detector"]["session_id"] = "d4" * 8
    src.set(d2)
    f.poll_once()
    assert f.view()["freshness"] == "stale"                              # yeni örnek doğrulanana kadar kullanılmaz
    clock.tick(1)
    src.set({**d2, "seq": 2})
    f.poll_once()
    v = f.view()
    assert v["freshness"] == "fresh" and v["doc"]["detector"]["session_id"] == "d4" * 8
    r = ch.evaluate_camera("camA", v, ing(now=1002.0), 1002.0, 20.0)
    assert (r["state"], r["reason"]) == ("RESTARTING", "starting") and r["restarts"] is None
    assert r["last_frame_age_sec"] == 0.5 + 0.2                          # yalnız taze ingest; eski oturum değeri yok


def test_transient_read_errors_and_missing_file():
    clock = Clock()
    f, src = confirmed(clock)
    src.set(b'{"schema": "pp')
    f.poll_once()
    src.set(OSError("sharing violation"))
    f.poll_once()
    assert f.view()["freshness"] == "fresh" and f.stats["read_errors"] == 2        # durum değişmez
    src.set(None)
    f.poll_once()
    v = f.view()
    assert v["freshness"] == "missing" and v["doc"] is None
    src.set(doc(seq=5))                                                  # aynı örnek, ilerlemiş seq: devam
    f.poll_once()
    assert f.view()["freshness"] == "fresh"


def test_stale_limit_follows_writer_interval_but_is_capped():
    f = ch.SupervisorFeed("x", stale_sec=15)
    assert f.stale_limit({"interval_sec": 2.0}) == 15 and f.stale_limit({"interval_sec": 10}) == 50
    assert f.stale_limit({"interval_sec": 3600}) == 120


def test_disabled_feed_and_real_file_poller(tmp_path):
    f = ch.SupervisorFeed(None)
    f.start()
    assert f.view()["freshness"] == "disabled" and f._thread is None
    p = tmp_path / "supervisor.health.json"
    f = ch.SupervisorFeed(p, poll_sec=0.02, stale_sec=0.5)
    f.start()
    try:
        assert wait_poll(lambda: f.stats["polls"] > 0)
        p.write_text(json.dumps(doc(seq=1)), encoding="utf-8")          # golden: 2027 tarihli -> saat farkı reddi
        assert wait_poll(lambda: f.seq == 1)
        p.write_text(json.dumps(doc(seq=2)), encoding="utf-8")
        assert wait_poll(lambda: f.view()["reason"] == "clock_skew")
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for s in (3, 4, 5):
            p.write_text(json.dumps({**doc(seq=s), "interval_sec": 0.05, "generated_at": now}), encoding="utf-8")
            time.sleep(0.1)
        assert f.view()["freshness"] == "fresh"
        time.sleep(0.8)
        assert f.view()["freshness"] == "stale"
    finally:
        f.stop()


# ================================================================ durum eşlemesi
@pytest.mark.parametrize("kw,state,reason", [
    ({}, "HEALTHY", None),
    ({"status": "reconnecting", "state": "reconnecting"}, "DISCONNECTED", "camera_unreachable"),
    ({"state": "disconnected"}, "DISCONNECTED", "camera_unreachable"),
    ({"flags": ["no_signal"]}, "DEGRADED", "no_signal"),
    ({"flags": ["frozen"]}, "DEGRADED", "frozen"),
    ({"flags": ["stalled", "lagging"]}, "DEGRADED", "stalled"),
    ({"flags": ["unevaluated_long"]}, "HEALTHY", None),                  # kapsam notu sağlık arızası değil
    ({"outbox": {"state": "backoff", "warnings": []}}, "DEGRADED", "delivery"),
    ({"state": "starting"}, "RESTARTING", "starting"),
    ({"status": "finished", "state": "ended"}, "UNKNOWN", "analysis_ended"),
    ({"state": None}, "UNKNOWN", "health_not_reported"),
    ({"age": 25}, "UNKNOWN", "no_recent_data"),
])
def test_ingest_only_mapping(kw, state, reason):
    r = ch.ingest_state(ing(**kw), 1000.0, 20.0)
    assert (r["state"], r["reason"]) == (state, reason)


def test_disconnect_and_undetectable_image_are_distinct():
    disc = ch.ingest_state(ing(status="reconnecting", state="reconnecting"), 1000.0, 20.0)
    blank = ch.ingest_state(ing(flags=["no_signal"]), 1000.0, 20.0)
    assert disc["state"] == "DISCONNECTED" and blank["state"] == "DEGRADED"


@pytest.mark.parametrize("c,state,reason", [
    (cam(), "HEALTHY", None),
    (cam(health="disconnected", state="camera_unavailable", reason="reconnecting"), "DISCONNECTED", "camera_unreachable"),
    (cam(health="degraded", state="ok", severity="degraded", flags=["frozen"]), "DEGRADED", "frozen"),
    (cam(health="degraded", state="ok", severity="degraded", flags=["delivery_backoff"]), "DEGRADED", "delivery"),
    (cam(health="degraded", state="stalled"), "DEGRADED", "stalled"),
    (cam(health="restarting", state="restarting", reason="exit_1"), "RESTARTING", "worker_crash"),
    (cam(health="restarting", state="restarting", reason="circuit_open"), "RESTARTING", "restart_suppressed"),
    (cam(health="restarting", state="restarting", reason="waiting_memory"), "RESTARTING", "insufficient_memory"),
    (cam(health="restarting", state="hung", reason="no_frames_while_connected"), "RESTARTING", "analysis_hung"),
    (cam(health="fatal", state="failed", reason="restart_storm"), "FATAL", "restart_limit_reached"),
    (cam(health="fatal", state="failed", reason="instance_conflict"), "FATAL", "instance_conflict"),
    (cam(health="starting", state="waiting_first_frame"), "RESTARTING", "starting"),
    (cam(health="stopped", state="ended"), "UNKNOWN", "stopped"),
    (cam(health="unknown", state="no_health"), "UNKNOWN", "health_not_reported"),
])
def test_supervisor_camera_mapping(c, state, reason):
    clock = Clock()
    f, _ = confirmed(clock, d=doc(cams={"camA": c}))
    r = ch.evaluate_camera("camA", f.view(), ing(now=clock.t), clock.t, 20.0)
    assert (r["state"], r["reason"], r["source"]) == (state, reason, "supervisor")


def test_sources_only_ever_downgrade():
    clock = Clock()
    f, _ = confirmed(clock)
    v, now = f.view(), clock.t
    assert ch.evaluate_camera("camA", v, None, now, 20.0)["reason"] == "dashboard_not_receiving"
    assert ch.evaluate_camera("camA", v, ing(age=30, now=now), now, 20.0)["state"] == "DEGRADED"
    r = ch.evaluate_camera("camA", v, ing(status="reconnecting", state="reconnecting", now=now), now, 20.0)
    assert (r["state"], r["source"]) == ("DISCONNECTED", "supervisor+ingest")
    f2, _ = confirmed(Clock(), d=doc(cams={"camA": cam(health="fatal", state="failed", reason="restart_storm")}))
    assert ch.evaluate_camera("camA", f2.view(), ing(now=1001.0), 1001.0, 20.0)["state"] == "FATAL"   # ingest iyileştirmez


def test_camera_known_only_from_stale_supervisor_is_unknown_no_recent_data():
    clock = Clock()
    f, _ = confirmed(clock, d=doc(cams={"camF": cam(health="fatal", state="failed", reason="restart_storm")}))
    clock.tick(30)
    r = ch.evaluate_camera("camF", f.view(), None, clock.t, 20.0)
    assert (r["state"], r["reason"], r["freshness"]) == ("UNKNOWN", "no_recent_data", "stale")
    assert ch.evaluate_camera("camX", f.view(), None, clock.t, 20.0)["reason"] == "no_data"


def test_supervisor_configured_but_unavailable_never_shows_healthy():
    clock = Clock()
    f, src = feed_with(clock)
    src.set(None)
    f.poll_once()
    r = ch.evaluate_camera("camA", f.view(), ing(now=clock.t), clock.t, 20.0)
    assert (r["state"], r["reason"], r["source"]) == ("DEGRADED", "supervisor_unavailable", "ingest")
    off = ch.SupervisorFeed(None).view()
    assert ch.evaluate_camera("camA", off, ing(now=clock.t), clock.t, 20.0)["state"] == "HEALTHY"   # yalnız ingest modu
    assert ch.supervisor_state(off) == ("UNKNOWN", "not_configured")


@pytest.mark.parametrize("state,reason,expect", [
    ("running", None, ("HEALTHY", None)), ("backoff", "exit_1", ("RESTARTING", "restart_backoff")),
    ("restarting", "hang:camA:hung", ("RESTARTING", "analysis_hung")),
    ("circuit_open", "exit_1", ("RESTARTING", "restart_suppressed")),
    ("waiting_memory", "insufficient_memory", ("RESTARTING", "insufficient_memory")),
    ("fatal", "restart_storm", ("FATAL", "restart_limit_reached")), ("fatal", "python_not_found", ("FATAL", "configuration")),
    ("stopped", "user_stop", ("UNKNOWN", "stopped")), ("starting", None, ("RESTARTING", "starting")),
])
def test_supervisor_level_mapping(state, reason, expect):
    f, _ = confirmed(Clock(), d=doc(state=state, reason=reason))
    assert ch.supervisor_state(f.view()) == expect


def test_no_events_is_never_a_health_input():
    """Olay sayısı/zamanı hiçbir girdide yok: olaysız saatlerce çalışan kamera sağlıklı kalır."""
    clock = Clock()
    f, _ = confirmed(clock)
    r = ch.evaluate_camera("camA", f.view(), ing(now=clock.t), clock.t, 20.0)
    assert r["state"] == "HEALTHY" and "event" not in json.dumps(r)


def test_build_sorts_problems_first_counts_and_strips_technical():
    clock = Clock()
    f, _ = confirmed(clock, d=doc(cams={"camA": cam(), "camB": cam(health="fatal", state="failed",
                                                                    reason="restart_storm")}))
    rows = [{"camera_id": "camA", "name": "Giriş", "ingest": ing(now=clock.t)},
            {"camera_id": "camB", "name": "Depo", "ingest": ing(now=clock.t)},
            {"camera_id": "camZ", "name": "Arşiv", "last_seen_at": "2026-01-01T00:00:00Z", "ingest": None}]
    out = ch.build(f.view(), rows, now=clock.t, now_wall=clock.w, technical=False, ingest_stale_sec=20.0)
    assert [c["camera_id"] for c in out["cameras"]] == ["camB", "camZ", "camA"]
    assert out["counts"] == {"HEALTHY": 1, "DEGRADED": 0, "DISCONNECTED": 0, "RESTARTING": 0, "FATAL": 1, "UNKNOWN": 1}
    assert "technical" not in json.dumps(out)
    tech = ch.build(f.view(), rows, now=clock.t, now_wall=clock.w, technical=True, ingest_stale_sec=20.0)
    assert tech["supervisor"]["technical"]["session_id"] == GOLDEN["detector"]["session_id"]
    assert tech["cameras"][2]["technical"]["supervisor"]["delivery"]["state"] == "ok"


# ================================================================ API
@pytest.fixture
def health(monkeypatch):
    """Uygulamaya elle yoklanan, sahte saatli feed takılır; kamera listesi önbelleği sıfırlanır."""
    clock = Clock()
    f, src = feed_with(clock)
    monkeypatch.setattr(app_module, "SUP_FEED", f)
    app_module._INVENTORY.at = -1e9
    yield type("H", (), {"feed": f, "src": src, "clock": clock})
    app_module._INVENTORY.at = -1e9


def live(api_client, cam_id, **meta):
    meta.setdefault("health", {"state": "connected", "flags": [], "last_frame_age_sec": 0.1})
    p = frame_payload(cam=cam_id, source=f"rtsp://admin:S3cr3tPw@10.1.2.3/{cam_id}?token=tok-canary-77", **meta)
    assert post_frame(api_client, p).status_code == 200
    app_module.flush_heartbeats()


def confirm(h, d):
    """Feed'e iki ardışık belge (doğrulanmış) ve dashboard saati = gerçek monotonic (ingest yaşlarıyla tutarlı)."""
    h.clock.t = time.monotonic()
    h.src.set(d)
    h.feed.poll_once()
    h.src.set({**d, "seq": d["seq"] + 1})
    h.feed.poll_once()


def client_as(role, cameras=None):
    c = TestClient(app_module.app)
    name = f"h_{role}_{uuid.uuid4().hex[:6]}"
    make_user(name, role, cameras)
    login(c, name)
    return c


def three_cams(api, h):
    for cid in ("cam1", "cam2"):
        live(api, cid)
    confirm(h, doc(cams={"cam1": cam(), "cam2": cam(), "cam3": cam(health="fatal", state="failed",
                                                                  reason="restart_storm")}))


def test_endpoints_require_session(anon, health):
    assert anon.get("/api/health/cameras").status_code == 401
    assert anon.get("/api/health/cameras/cam1").status_code == 401


def test_viewer_and_supervisor_see_only_scoped_cameras_without_technical(api, health):
    three_cams(api, health)
    for role in ("viewer", "supervisor"):
        c = client_as(role, ["cam1"])
        body = c.get("/api/health/cameras").json()
        assert [x["camera_id"] for x in body["cameras"]] == ["cam1"], role
        assert body["cameras"][0]["state"] == "HEALTHY" and body["counts"]["HEALTHY"] == 1
        blob = json.dumps(body)
        for leak in ("cam2", "cam3", "technical", "session_id", "instance_id", GOLDEN["detector"]["session_id"],
                     "health_reason", "restart_storm"):
            assert leak not in blob, (role, leak)
        for other in ("cam2", "cam3", "nope", "bad id"):
            assert c.get(f"/api/health/cameras/{other}").status_code == 404     # var/yok bilgisi sızmaz
        one = c.get("/api/health/cameras/cam1").json()
        assert one["camera"]["camera_id"] == "cam1" and "technical" not in json.dumps(one)


def test_admin_sees_all_with_technical_details(api, health):
    three_cams(api, health)
    body = api.get("/api/health/cameras").json()
    assert [x["camera_id"] for x in body["cameras"]] == ["cam3", "cam1", "cam2"]
    c3 = body["cameras"][0]
    assert (c3["state"], c3["reason"]) == ("FATAL", "restart_limit_reached")
    assert c3["technical"]["supervisor"]["reason"] == "restart_storm"
    assert body["supervisor"]["technical"]["session_id"] == GOLDEN["detector"]["session_id"]
    assert body["supervisor"]["state"] == "HEALTHY" and body["supervisor"]["freshness"] == "fresh"
    assert body["cameras"][1]["technical"]["ingest"]["status"] == "running"


def test_no_secrets_paths_or_pids_in_any_role_response(api, health):
    three_cams(api, health)
    for c in (api, client_as("viewer", None), client_as("supervisor", None)):
        blob = json.dumps(c.get("/api/health/cameras").json())
        for s in ("S3cr3tPw", "admin:", "10.1.2.3", "rtsp", "tok-canary-77", "token", "/run/ppe-supervisor",
                  "supervisor.health.json", '"pid"', "source_ref", '"error"', "videos/"):
            assert s not in blob, s


def test_supervisor_stop_invalidates_old_healthy(api, health):
    three_cams(api, health)
    assert api.get("/api/health/cameras/cam1").json()["camera"]["state"] == "HEALTHY"
    health.clock.t += 16                                    # supervisor yazmayı bıraktı (öldü/durdu)
    body = api.get("/api/health/cameras").json()
    states = {c["camera_id"]: (c["state"], c["reason"]) for c in body["cameras"]}
    assert states["cam1"] == ("DEGRADED", "supervisor_unavailable")         # kare geliyor ama gözetim yok
    assert states["cam3"] == ("UNKNOWN", "no_recent_data")                   # eski FATAL de kullanılmıyor
    assert body["supervisor"]["state"] == "UNKNOWN" and body["supervisor"]["freshness"] == "stale"
    assert body["counts"]["HEALTHY"] == 0


def test_feed_disabled_uses_ingest_only(api, monkeypatch):
    monkeypatch.setattr(app_module, "SUP_FEED", ch.SupervisorFeed(None))
    app_module._INVENTORY.at = -1e9
    live(api, "cam1")
    live(api, "cam2", status="reconnecting", health={"state": "reconnecting", "flags": []})
    body = api.get("/api/health/cameras").json()
    assert {c["camera_id"]: c["state"] for c in body["cameras"]} == {"cam1": "HEALTHY", "cam2": "DISCONNECTED"}
    assert body["supervisor"]["freshness"] == "disabled" and body["supervisor"]["reason"] == "not_configured"


def test_db_known_camera_without_data_is_unknown_not_missing(api, health, engine):
    from sqlalchemy import text
    with engine.begin() as c:
        c.execute(text("INSERT INTO cameras (id, name, last_seen_at) VALUES ('old_cam', 'Eski kamera', now() - "
                       "interval '3 days')"))
    body = api.get("/api/health/cameras").json()
    row = [c for c in body["cameras"] if c["camera_id"] == "old_cam"][0]
    assert (row["state"], row["reason"], row["source"]) == ("UNKNOWN", "no_data", "inventory")
    assert row["last_seen_at"] is not None and row["name"] == "Eski kamera"
    assert client_as("viewer", ["cam1"]).get("/api/health/cameras").json()["cameras"] == []


def test_inventory_unavailable_still_serves_live_cameras(api, health, monkeypatch):
    monkeypatch.setattr(app_module._INVENTORY, "fn", lambda: None)
    live(api, "cam1")
    body = api.get("/api/health/cameras").json()
    assert body["inventory"] == "unavailable" and [c["camera_id"] for c in body["cameras"]] == ["cam1"]


def test_health_reads_do_not_write_or_mix_with_incidents(api, health, engine):
    run = uuid.uuid4()
    inc, evs = lifecycle(run)
    p = frame_payload(evs, run_id=run, health={"state": "connected", "flags": ["no_signal"]})
    assert post_frame(api, p).status_code == 200
    app_module.flush_heartbeats()
    confirm(health, doc(cams={"cam1": cam(health="fatal", state="failed", reason="restart_storm")}))
    tables = ("incidents", "violation_events", "detector_runs", "cameras", "person_run_reports")
    before = {t: count(engine, t) for t in tables}
    audit_before = count(engine, "audit_log")
    for _ in range(20):
        assert api.get("/api/health/cameras").status_code == 200
        assert api.get("/api/health/cameras/cam1").status_code == 200
    assert {t: count(engine, t) for t in tables} == before
    assert count(engine, "audit_log") == audit_before
    hist = api.get(f"/api/history/incidents/{inc}").json()
    assert hist["incident_id"] == str(inc) and hist["status"] == "closed"          # incident yaşam döngüsü aynı
    assert "health" not in json.dumps(hist) and "FATAL" not in json.dumps(hist)


def test_me_permission_and_ops_metrics_feed_stats(api, health):
    assert api.get("/api/auth/me").json()["permissions"]["camera_health"] is True
    assert client_as("viewer").get("/api/auth/me").json()["permissions"]["camera_health"] is True
    confirm(health, doc())
    m = api.get("/api/ops/metrics").json()["supervisor_health"]
    assert m["freshness"] == "fresh" and m["feed"]["changes"] == 1
    assert client_as("supervisor").get("/api/ops/metrics").status_code == 403
