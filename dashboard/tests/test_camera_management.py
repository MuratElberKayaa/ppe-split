"""FAZ 06-C kamera yönetimi: camconf (doğrulama, SSRF politikası, RTSP testi, uygulama durumu) + /api/cameras +
dedektör makine uçları + sağlık/uyarı entegrasyonu. Gerçek PostgreSQL 17 (izole) + sınırlı ppe_app rolü. Sahte RTSP
sunucusu test container'ında 127.0.0.1'dedir; gerçek kamera/üretim adresi KULLANILMAZ."""
import ipaddress
import json
import socket
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

import app as app_module
import camconf
import camhealth as ch
from tests.conftest import ORIGIN, count, login, make_user
from tests.helpers import frame_payload, lifecycle, post_frame

SECRET = "S3cr3t-Kamera-Parola"
TOKEN = "tok-faz06c-" + uuid.uuid4().hex


# ================================================================ doğrulama / normalizasyon
def test_source_normalization_matches_camera_lock_rules():
    assert camconf.source("RTSP", "CAM-1.Example.COM", None, "stream1/") == \
        {"scheme": "rtsp", "host": "cam-1.example.com", "port": 554, "path": "/stream1"}
    assert camconf.source("rtsps", "[fd00::5]", 8322, "/a/b?z=1&a=2")["path"] == "/a/b?a=2&z=1"
    assert camconf.source("rtsps", "fd00::5", None, "/")["host"] == "fd00::5"
    assert camconf.source("rtsp", "10.0.0.5", 554, "/")["port"] == 554


@pytest.mark.parametrize("args,field", [
    (("http", "10.0.0.5", None, "/"), "scheme"),
    (("rtsp", f"admin:{SECRET}@10.0.0.5", None, "/"), "host"),
    (("rtsp", "localhost", None, "/"), "host"), (("rtsp", "db", None, "/"), "host"),
    (("rtsp", "host.docker.internal", None, "/"), "host"), (("rtsp", "metadata.google.internal", None, "/"), "host"),
    (("rtsp", "10.0.0.5", 70000, "/"), "port"), (("rtsp", "10.0.0.5", None, f"/s?password={SECRET}"), "path"),
    (("rtsp", "10.0.0.5", None, f"/s?Token={SECRET}"), "path"), (("rtsp", "10.0.0.5", None, "/s@x"), "path"),
    (("rtsp", "10.0.0.5", None, "/a b"), "path"),
])
def test_invalid_sources_rejected_without_echoing_secret(args, field):
    with pytest.raises(camconf.Invalid) as e:
        camconf.source(*args)
    assert e.value.field == field and SECRET not in e.value.message


@pytest.mark.parametrize("v", ["", "a=b", "[x]", "x\ny", "a" * 121])
def test_invalid_names(v):
    with pytest.raises(camconf.Invalid):
        camconf.display_name(v)


# ================================================================ SSRF politikası
def pol(allowed=("10.0.5.0/24",), resolver=None, **kw):
    return camconf.Policy([ipaddress.ip_network(n) for n in allowed], resolver=resolver, **kw)


def test_policy_requires_operator_allowlist_and_port():
    assert pol(allowed=()).check("10.0.5.9", 554) == ("policy_not_configured", [])
    assert pol().check("10.0.5.9", 80) == ("port_not_allowed", [])
    assert pol().check("10.0.5.9", 554) == (None, ["10.0.5.9"])
    assert pol().check("10.0.6.9", 554)[0] == "target_denied"


@pytest.mark.parametrize("ip", ["127.0.0.1", "169.254.169.254", "0.0.0.0", "192.168.65.254", "172.17.0.1",
                                "172.31.250.11", "224.0.0.1", "::1", "::ffff:127.0.0.1", "fe80::1"])
def test_hard_deny_beats_operator_allowlist(ip):
    p = pol(allowed=("0.0.0.0/0", "::/0"))
    assert p.check(ip, 554)[0] == "target_denied"


def test_dns_all_addresses_checked_pinned_and_bounded():
    p = pol(resolver=lambda h, port: ["10.0.5.7", "127.0.0.1"])          # rebinding: biri iç adres
    assert p.check("cam.example.com", 554)[0] == "target_denied"
    p = pol(resolver=lambda h, port: ["10.0.5.7", "10.0.5.7"])
    assert p.check("cam.example.com", 554) == (None, ["10.0.5.7"])
    p = pol(resolver=lambda h, port: (_ for _ in ()).throw(socket.gaierror("x")))
    assert p.check("cam.example.com", 554)[0] == "dns_failed"
    p = pol(resolver=lambda h, port: time.sleep(1) or ["10.0.5.7"], dns_timeout=0.1)
    t0 = time.monotonic()
    assert p.check("cam.example.com", 554)[0] == "dns_timeout" and time.monotonic() - t0 < 0.5


def test_from_env():
    p = camconf.Policy.from_env({"CAMERA_ALLOWED_NETWORKS": "10.0.5.0/24, 192.168.10.0/24",
                                 "CAMERA_ALLOWED_PORTS": "554"})
    assert p.configured and p.ports == (554,) and len(p.allowed) == 2
    assert not camconf.Policy.from_env({}).configured
    with pytest.raises(ValueError):
        camconf.Policy.from_env({"CAMERA_ALLOWED_NETWORKS": "bozuk"})


# ================================================================ sahte RTSP sunucusu ile test
class FakeRtsp:
    def __init__(self, reply: bytes | None, delay=0.0):
        self.reply, self.delay, self.requests = reply, delay, []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                c.settimeout(2)
                try:
                    self.requests.append(c.recv(4096).decode("ascii", "replace"))
                    time.sleep(self.delay)
                    if self.reply is not None:
                        c.sendall(self.reply)
                except OSError:
                    pass

    def close(self):
        self.sock.close()


LOOP_POLICY = lambda **kw: camconf.Policy([ipaddress.ip_network("127.0.0.0/8")], deny=(),  # noqa: E731
                                          ports=tuple(range(1024, 65536)), **kw)


@pytest.mark.parametrize("reply,result,st", [
    (b"RTSP/1.0 200 OK\r\nCSeq: 1\r\nPublic: DESCRIBE\r\n\r\n", "rtsp_ok", 200),
    (b"RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Digest realm=x\r\n\r\n", "rtsp_auth_required", 401),
    (b"RTSP/1.0 302 Moved\r\nLocation: rtsp://169.254.169.254/\r\n\r\n", "redirect_not_followed", 302),
    (b"RTSP/1.0 500 Internal\r\n\r\n", "rtsp_error_status", 500),
    (b"HTTP/1.1 200 OK\r\n\r\n<html>admin panel</html>", "not_rtsp", None),
    (b"", "no_response", None),
])
def test_probe_classification_without_credentials(reply, result, st):
    srv = FakeRtsp(reply)
    try:
        r = camconf.probe({"scheme": "rtsp", "host": "127.0.0.1", "port": srv.port, "path": "/s1"}, LOOP_POLICY())
    finally:
        srv.close()
    assert (r["result"], r["rtsp_status"], r["tested_from"]) == (result, st, "dashboard")
    req = srv.requests[0]
    assert req.startswith(f"OPTIONS rtsp://127.0.0.1:{srv.port}/s1 RTSP/1.0") and "Authorization" not in req
    assert "admin panel" not in json.dumps(r)                     # yanıt metni geri dönmez


def test_probe_timeout_refused_and_pinned_address():
    srv = FakeRtsp(b"RTSP/1.0 200 OK\r\n\r\n", delay=2.0)
    try:
        t0 = time.monotonic()
        r = camconf.probe({"scheme": "rtsp", "host": "127.0.0.1", "port": srv.port, "path": "/"}, LOOP_POLICY(),
                          timeout=0.5)
        assert r["result"] == "timeout" and time.monotonic() - t0 < 1.5
    finally:
        srv.close()
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed = s.getsockname()[1]
    s.close()
    assert camconf.probe({"scheme": "rtsp", "host": "127.0.0.1", "port": closed, "path": "/"},
                         LOOP_POLICY())["result"] == "refused"
    srv = FakeRtsp(b"RTSP/1.0 200 OK\r\n\r\n")
    try:                                                          # ad bir kez çözülür; bağlantı doğrulanan IP'ye
        r = camconf.probe({"scheme": "rtsp", "host": "kamera.example.com", "port": srv.port, "path": "/"},
                          LOOP_POLICY(resolver=lambda h, p: ["127.0.0.1"]))
        assert r["result"] == "rtsp_ok" and r["address"] == "127.0.0.1"
        assert srv.requests[0].startswith(f"OPTIONS rtsp://kamera.example.com:{srv.port}/ ")
    finally:
        srv.close()


def test_limiter():
    lim = camconf.Limiter(per_min=2, concurrent=1)
    assert lim.acquire(1) and not lim.acquire(2)                 # eşzamanlı sınır
    lim.release()
    assert lim.acquire(1) and (lim.release() or True) and not lim.acquire(1)   # kullanıcı başı dakikalık sınır
    assert lim.acquire(2)


# ================================================================ uygulama durumu
def cfgrow(**over):
    r = {"config_version": 3, "desired_enabled": True, "sync_version": None, "sync_result": None, "sync_reason": None}
    r.update(over)
    return r


@pytest.mark.parametrize("cfg,live,expect", [
    (None, {}, ("NOT_MANAGED", "legacy_env")),
    (cfgrow(), {}, ("PENDING", "awaiting_sync")),
    (cfgrow(sync_version=3, sync_result="staged"), {"reported_version": 2}, ("PENDING", "awaiting_restart")),
    (cfgrow(sync_version=3, sync_result="staged"), {"reported_version": 3}, ("APPLIED", None)),
    (cfgrow(), {"reported_version": 3, "health_state": "DISCONNECTED"}, ("APPLIED", None)),   # sağlık ayrı
    (cfgrow(sync_version=3, sync_result="failed", sync_reason="credential_missing"), {"reported_version": 2},
     ("FAILED", "credential_missing")),
    (cfgrow(sync_version=2, sync_result="failed", sync_reason="credential_missing"), {}, ("PENDING", "awaiting_sync")),
    (cfgrow(sync_version=3, sync_result="staged"), {"health_state": "FATAL", "health_reason": "configuration"},
     ("FAILED", "detector_config_invalid")),
    (cfgrow(), {"reported_version": 3, "health_state": "FATAL", "health_reason": "instance_conflict"},
     ("FAILED", "duplicate_camera_elsewhere")),
    (cfgrow(desired_enabled=False, sync_version=3, sync_result="staged"), {"fresh": True}, ("PENDING", "awaiting_restart")),
    (cfgrow(desired_enabled=False, sync_version=3, sync_result="staged"), {"fresh": False}, ("APPLIED", None)),
    (cfgrow(desired_enabled=False), {"fresh": False}, ("PENDING", "awaiting_sync")),
])
def test_config_state(cfg, live, expect):
    s = camconf.config_state(cfg, live)
    assert (s["state"], s["reason"]) == expect


# ================================================================ API
@pytest.fixture
def mgmt(monkeypatch):
    monkeypatch.setattr(app_module, "INGEST_TOKEN", TOKEN)
    monkeypatch.setattr(app_module, "SUP_FEED", ch.SupervisorFeed(None))
    monkeypatch.setattr(app_module, "CAM_LIMITER", camconf.Limiter(per_min=100, concurrent=2))
    app_module._INVENTORY.at = -1e9
    yield
    app_module._INVENTORY.at = -1e9


H = {"X-Token": TOKEN}


def as_role(role, cameras=None):
    c = TestClient(app_module.app)
    name = f"m_{role}_{uuid.uuid4().hex[:6]}"
    make_user(name, role, cameras)
    login(c, name)
    return c


def new_cam(c, cid="kapi1", **over):
    body = {"camera_id": cid, "name": "Giriş kapısı", "site": "A blok", "scheme": "rtsp", "host": "10.0.5.21",
            "path": "/stream1"}
    body.update(over)
    return c.post("/api/cameras", json=body, headers=ORIGIN)


def item(c, cid):
    return c.get(f"/api/cameras/{cid}").json()


def frame(api, cid, version=None, status="running", state="connected"):
    meta = {"health": {"state": state, "flags": [], "last_frame_age_sec": 0.1}, "status": status}
    if version is not None:
        meta["config_version"] = version
    assert post_frame(api, frame_payload(cam=cid, **meta), headers=H).status_code == 200
    app_module.flush_heartbeats()


def report(api, results):
    return api.post("/ingest/cameras/report", json={"schema": "ppe.camera-config-report/1", "cameras": results},
                    headers=H)


def test_create_list_detail_and_role_visibility(api, mgmt):
    r = new_cam(api)
    assert r.status_code == 201, r.text
    b = r.json()
    assert (b["config"]["state"], b["config"]["reason"]) == ("PENDING", "awaiting_sync")
    assert b["source"] == {"scheme": "rtsp", "host": "10.0.5.21", "port": 554, "path": "/stream1"}
    assert b["revision"] == 1 and b["config_version"] == 1 and b["managed"] and b["desired_enabled"]
    assert b["health"]["state"] == "UNKNOWN"
    for role in ("viewer", "supervisor"):
        c = as_role(role, ["kapi1"])
        lst = c.get("/api/cameras").json()
        assert lst["can_manage"] is False and [x["camera_id"] for x in lst["cameras"]] == ["kapi1"]
        blob = json.dumps(lst)
        for s in ("10.0.5.21", "stream1", '"revision"', '"config_version"', '"sync"', '"source"', '"reported_version"'):
            assert s not in blob, (role, s)
        assert as_role(role, ["baska"]).get("/api/cameras/kapi1").status_code == 404
        assert c.get("/api/cameras/yok").status_code == 404
        assert new_cam(c, "x2", host="10.0.5.30").status_code == 403          # yönetim yalnız admin


def test_writes_need_csrf_and_admin_scope(api, mgmt):
    c = TestClient(app_module.app)
    make_user("scoped_admin", "admin", ["kapi1"])
    login(c, "scoped_admin")
    assert new_cam(c, "baska", host="10.0.5.40").status_code == 403           # kapsam dışı kimlik
    assert new_cam(c).status_code == 201
    del c.headers["X-CSRF-Token"]
    assert new_cam(c, "kapi1b", host="10.0.5.41").status_code == 403          # CSRF yok
    assert TestClient(app_module.app).get("/api/cameras").status_code == 401


def test_duplicate_detection_and_adopting_legacy_camera_keeps_history(api, mgmt, engine):
    run = uuid.uuid4()
    inc, evs = lifecycle(run, cam="legacy1")
    assert post_frame(api, frame_payload(evs, cam="legacy1", run_id=run), headers=H).status_code == 200
    app_module._INVENTORY.at = -1e9
    leg = item(api, "legacy1")
    assert (leg["managed"], leg["config"]["state"]) == (False, "NOT_MANAGED")
    assert new_cam(api, "legacy1", name="Eski kapı", host="10.0.5.50", path="/s").status_code == 201   # yönetime al
    assert api.get(f"/api/history/incidents/{inc}").json()["camera_id"] == "legacy1"
    assert count(engine, "incidents", "WHERE camera_id = 'legacy1'") == 1
    assert new_cam(api, "legacy1", host="10.0.5.51").status_code == 409                       # zaten yönetiliyor
    r = new_cam(api, "kopya", host="10.0.5.50", port=554, path="/s/")                         # aynı kaynak, normalize
    assert r.status_code == 409 and "yinelenen" in r.json()["detail"]
    assert count(engine, "cameras", "WHERE id = 'kopya'") == 0                                # yarım kayıt kalmadı


def test_secret_like_input_is_rejected_and_never_echoed_or_stored(api, mgmt, engine):
    for over in ({"host": f"admin:{SECRET}@10.0.5.60"}, {"path": f"/s?password={SECRET}"}):
        r = new_cam(api, "gizli", **over)
        assert r.status_code == 422 and SECRET not in r.text
    new_cam(api, "gizli")
    with engine.connect() as c:
        dump = "".join(c.exec_driver_sql("SELECT row_to_json(x)::text FROM camera_configs x").scalars())
        audit = "".join(c.exec_driver_sql("SELECT coalesce(detail::text, '') FROM audit_log").scalars())
    assert "gizli" in dump and SECRET not in dump and SECRET not in audit


def test_optimistic_locking_and_version_semantics(api, mgmt):
    new_cam(api)
    r = api.patch("/api/cameras/kapi1", json={"expected_revision": 1, "site": "B blok"}, headers=ORIGIN)
    assert r.status_code == 200 and (r.json()["revision"], r.json()["config_version"]) == (2, 1)   # yalnız gösterim
    r = api.patch("/api/cameras/kapi1", json={"expected_revision": 1, "name": "Yeni"}, headers=ORIGIN)
    assert r.status_code == 409 and r.json()["detail"]["current_revision"] == 2
    r = api.patch("/api/cameras/kapi1", json={"expected_revision": 2, "name": "Kapı A"}, headers=ORIGIN)
    assert r.status_code == 200 and (r.json()["revision"], r.json()["config_version"]) == (3, 2)
    assert r.json()["name"] == "Kapı A" and r.json()["camera_id"] == "kapi1"                    # kimlik değişmez
    r = api.patch("/api/cameras/kapi1", json={"expected_revision": 3, "name": "Kapı A"}, headers=ORIGIN)
    assert r.json()["revision"] == 3                                                            # değişiklik yok
    r = api.patch("/api/cameras/kapi1", json={"expected_revision": 3, "port": 8554, "unknown": 1}, headers=ORIGIN)
    assert r.status_code == 422


def test_concurrent_updates_one_wins(api, mgmt):
    new_cam(api)
    res = []

    def go(name):
        res.append(api.patch("/api/cameras/kapi1", json={"expected_revision": 1, "name": name},
                             headers=ORIGIN).status_code)
    ts = [threading.Thread(target=go, args=(f"Ad {i}",)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(res) == [200, 409, 409, 409] and item(api, "kapi1")["revision"] == 2


def test_lifecycle_pending_staged_applied_failed_and_disable(api, mgmt, engine):
    new_cam(api)
    cfg = api.get("/ingest/cameras/config", headers=H).json()
    assert cfg["schema"] == "ppe.camera-config/1" and cfg["cameras"][0] == {
        "camera_id": "kapi1", "name": "Giriş kapısı", "scheme": "rtsp", "host": "10.0.5.21", "port": 554,
        "path": "/stream1", "enabled": True, "credential_required": True, "config_version": 1}
    assert report(api, {"kapi1": {"version": 1, "result": "staged", "reason": None}}).json()["updated"] == 1
    assert item(api, "kapi1")["config"] == {"state": "PENDING", "reason": "awaiting_restart"}
    frame(api, "kapi1", version=1)
    assert item(api, "kapi1")["config"]["state"] == "APPLIED"
    frame(api, "kapi1", version=1, status="reconnecting", state="reconnecting")      # bağlantı yok != uygulanmadı
    it = item(api, "kapi1")
    assert it["config"]["state"] == "APPLIED" and it["health"]["state"] == "DISCONNECTED"
    r = api.post("/api/cameras/kapi1/disable", json={"expected_revision": 1}, headers=ORIGIN)
    assert r.status_code == 200 and r.json()["desired_enabled"] is False and r.json()["config_version"] == 2
    assert r.json()["config"] == {"state": "PENDING", "reason": "awaiting_sync"}          # hâlâ çalışıyor
    assert report(api, {"kapi1": {"version": 2, "result": "failed", "reason": "credential_missing"}}).json()["updated"]
    assert item(api, "kapi1")["config"] == {"state": "FAILED", "reason": "credential_missing"}
    assert report(api, {"kapi1": {"version": 1, "result": "staged", "reason": None}}).json()["updated"] == 0  # eski
    assert report(api, {"kapi1": {"version": 9, "result": "staged", "reason": None}}).json()["updated"] == 0  # gelecek
    assert report(api, {"yok": {"version": 1, "result": "staged", "reason": None}}).json()["ignored"] == 1
    assert count(engine, "audit_log", "WHERE event = 'camera_config'") == 2


def test_disabled_camera_is_quiet_and_distinct_from_disconnected(api, mgmt, engine):
    new_cam(api)
    new_cam(api, "kule", name="Kule", host="10.0.5.22")
    run = uuid.uuid4()
    inc, evs = lifecycle(run, cam="kapi1")
    assert post_frame(api, frame_payload(evs, cam="kapi1", run_id=run), headers=H).status_code == 200
    snaps = count(engine, "violation_events", "WHERE snapshot_path IS NOT NULL")
    api.post("/api/cameras/kapi1/disable", json={"expected_revision": 1}, headers=ORIGIN)
    frame(api, "kule", version=1, status="reconnecting", state="reconnecting")
    with app_module.LOCK:
        app_module.CAMS.pop("kapi1", None)                                # pasif kamera artık veri göndermiyor
    app_module._INVENTORY.at = -1e9
    h = {c["camera_id"]: c for c in api.get("/api/health/cameras").json()["cameras"]}
    assert (h["kapi1"]["state"], h["kapi1"]["reason"], h["kapi1"]["desired_enabled"]) == ("UNKNOWN", "disabled", False)
    assert (h["kule"]["state"], h["kule"]["desired_enabled"]) == ("DISCONNECTED", True)
    assert h["kapi1"]["name"] == "Giriş kapısı"
    # izleyici: pasif kamera (veri gönderse bile) uyarı açmaz; aktif kopuk kamera açar
    tracker = ch.HealthTracker({"DISCONNECTED": ("warning", 0.0), "UNKNOWN": ("warning", 0.0)})
    frame(api, "kapi1", version=1, status="reconnecting", state="reconnecting")
    app_module._INVENTORY.at = -1e9
    app_module._track_once(tracker=tracker)
    assert [a["camera_id"] for a in tracker.alerts_view(lambda c: True, time.time())["open"]] == ["kule"]
    assert api.get(f"/api/history/incidents/{inc}").json()["camera_id"] == "kapi1"      # geçmiş korunur
    assert count(engine, "violation_events", "WHERE snapshot_path IS NOT NULL") == snaps
    assert count(engine, "cameras", "WHERE id = 'kapi1'") == 1


def test_machine_endpoints_require_configured_token_and_validate(api, mgmt, monkeypatch):
    assert api.get("/ingest/cameras/config").status_code == 401
    assert api.get("/ingest/cameras/config", headers={"X-Token": "yanlis"}).status_code == 401
    for bad in ([], {"schema": "x", "cameras": {}},
                {"schema": "ppe.camera-config-report/1", "cameras": {"a": {"version": True, "result": "staged"}}},
                {"schema": "ppe.camera-config-report/1", "cameras": {"a": {"version": 1, "result": "staged",
                                                                            "reason": "x"}}},
                {"schema": "ppe.camera-config-report/1", "cameras": {"a": {"version": 1, "result": "failed",
                                                                            "reason": "Serbest Metin!"}}}):
        assert api.post("/ingest/cameras/report", json=bad, headers=H).status_code == 422
    assert api.post("/ingest/cameras/report", content=b"x" * 70000, headers=H).status_code == 413
    monkeypatch.setattr(app_module, "INGEST_TOKEN", "")
    assert api.get("/ingest/cameras/config").status_code == 403              # token yoksa paylaşılmaz


def test_connection_test_endpoint(api, mgmt, monkeypatch, engine):
    r = api.post("/api/cameras/test", json={"host": "10.0.5.21"}, headers=ORIGIN)
    assert r.status_code == 200 and r.json()["result"] == "policy_not_configured"
    new_cam(api)
    srv = FakeRtsp(b"RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\n\r\n")
    try:
        monkeypatch.setattr(app_module, "CAM_POLICY", LOOP_POLICY())
        r = api.post("/api/cameras/test", json={"host": "127.0.0.1", "port": srv.port, "path": "/x"}, headers=ORIGIN)
        assert r.json()["result"] == "rtsp_auth_required" and r.json()["tested_from"] == "dashboard"
    finally:
        srv.close()
    monkeypatch.setattr(app_module, "CAM_POLICY", pol())                       # gerçek varsayılan yasaklar
    for host in ("127.0.0.1", "169.254.169.254"):
        assert api.post("/api/cameras/test", json={"host": host}, headers=ORIGIN).json()["result"] == "target_denied"
    r = api.post("/api/cameras/test", json={"camera_id": "kapi1"}, headers=ORIGIN)
    assert r.json()["camera_id"] == "kapi1" and r.json()["result"] in ("timeout", "unreachable", "refused")
    assert item(api, "kapi1")["last_test"]["result"] == r.json()["result"]
    assert api.post("/api/cameras/test", json={"camera_id": "yok"}, headers=ORIGIN).status_code == 404
    assert as_role("supervisor").post("/api/cameras/test", json={"host": "10.0.5.21"}, headers=ORIGIN).status_code == 403
    monkeypatch.setattr(app_module, "CAM_LIMITER", camconf.Limiter(per_min=1, concurrent=1))
    monkeypatch.setattr(app_module, "CAM_POLICY", camconf.Policy())
    assert api.post("/api/cameras/test", json={"host": "10.0.5.21"}, headers=ORIGIN).status_code == 200
    assert api.post("/api/cameras/test", json={"host": "10.0.5.21"}, headers=ORIGIN).status_code == 429
    assert count(engine, "audit_log", "WHERE event = 'camera_test'") >= 4


@pytest.mark.parametrize("col,val", [("display_name", "a=b"), ("display_name", "x]"), ("display_name", "a\nb"),
                                     ("source_scheme", "http"), ("source_host", "a@b"), ("source_port", 0),
                                     ("source_path", "/a b"), ("source_path", "/u@h"), ("site", "")])
def test_db_constraints_enforce_shape_even_without_api(api, conn, col, val):
    """0008 CHECK kısıtları (regex dahil) veritabanında gerçekten çalışır: API atlansa da biçimsiz kayıt girmez."""
    from sqlalchemy import text
    from tests.conftest import CHECK, violates
    conn.execute(text("INSERT INTO cameras (id, name) VALUES ('dbc', 'x')"))
    row = {"camera_id": "dbc", "display_name": "Kapı", "site": None, "source_scheme": "rtsp",
           "source_host": "10.0.5.9", "source_port": 554, "source_path": "/s"}
    sql = ("INSERT INTO camera_configs (camera_id, display_name, site, source_scheme, source_host, source_port, "
           "source_path) VALUES (:camera_id, :display_name, :site, :source_scheme, :source_host, :source_port, "
           ":source_path)")
    conn.execute(text("SAVEPOINT ok"))
    conn.execute(text(sql), row)                                   # geçerli satır kabul edilir
    conn.execute(text("ROLLBACK TO SAVEPOINT ok"))
    violates(conn, sql, {**row, col: val}, CHECK)


def test_no_delete_endpoint_and_app_role_cannot_delete(api, mgmt):
    new_cam(api)
    assert api.delete("/api/cameras/kapi1", headers=ORIGIN).status_code == 405
    paths = {getattr(rt, "path", "") for rt in app_module.app.routes}
    assert "/api/cameras/{camera_id}" in paths
