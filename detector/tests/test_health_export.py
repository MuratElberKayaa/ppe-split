"""FAZ 06-A: supervisor sağlık dışa aktarımı (supervisor.health_export, 'ppe.supervisor-health/1') ve dashboard
sözleşmesi. Dashboard tarafının GERÇEK ayrıştırıcısı/değerlendiricisi (dashboard/camhealth.py, yalnız stdlib) dosya
yolundan yüklenir: aynı belgeyi iki taraf da kabul etmeli.

Gerçek süreç testleri sahte dedektörle (YOLO/torch yok): supervisor çalışırken taze + doğru etiketler; kamera çökünce
RESTARTING; supervisor durdurulunca / öldürülünce eski 'healthy' KULLANILMAZ; yeni supervisor örneği eski verisini
devralmaz ve önce doğrulanır; dışa aktarımda PID, yol, kaynak adresi, token yok; dışa aktarım hatası gözetimi bozmaz."""
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

import runstate as rs
import supervisor as sv
from supervisor import Supervisor
from tests.conftest import wait_until
from tests.test_supervisor_process import FAKE, _all_gone, fake_env, make_cfg, running  # noqa: F401

DET = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ppe_dashboard_camhealth", DET.parent / "dashboard" / "camhealth.py")
CH = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CH)

NOW = 1_800_000_000.0
IID, SESS = "a1" * 8, "b2" * 8


def _iso(ts):
    return rs._iso(ts)


def _cam(**over):
    c = {"state": "ok", "severity": "ok", "reason": None, "pid": 6161, "last_frame_age_sec": 0.2,
         "last_inference_at": _iso(NOW), "last_heartbeat_at": _iso(NOW), "last_heartbeat_age_sec": 1.1, "flags": [],
         "reconnects": 0, "health": "healthy", "last_event_delivered_at": NOW - 5,
         "delivery": {"state": "ok", "pending": 0, "oldest_pending_age_sec": None, "dead_letters": 0, "quarantine": 0,
                      "warnings": []},
         "recovery": {"state": "running", "restarts": 1, "next_start_in_sec": None, "memory_blocked": False,
                      "memory": None, "breaker": {"state": "closed", "trips": 0},
                      "last_exit": {"code": 1, "class": "crash", "reason": "exit_1", "at": _iso(NOW - 40),
                                    "uptime_sec": 3.0}}}
    c.update(over)
    return c


def _status(cams=None, sup_state="running", det_state="running", **sup_over):
    return {
        "schema": 2, "updated_at": _iso(NOW),
        "health": {"overall": "healthy", "reason": None, "cameras": {}, "camera_restart": True,
                   "memory_gate": {"blocked": False, "enabled": True, "available_mb": 4000, "required_mb": 2048,
                                   "checked_at": _iso(NOW), "blocked_since": None}},
        "supervisor": {"pid": 4242, "state": sup_state, "reason": None, "started_at": _iso(NOW - 100),
                       "next_start_in_sec": None, "restart_on_hang": True,
                       "policy": {"consecutive_failures": 0, "failures_in_window": 0, "trips": 0, "half_open": False,
                                  "total_failures": 1}, **sup_over},
        "detector": {"state": det_state, "pid": 5151, "started_at": _iso(NOW - 30), "uptime_sec": 30.0, "starts": 2,
                     "restarts": 1, "last_restart_at": _iso(NOW - 30),
                     "last_exit": {"code": 1, "class": "crash", "reason": "exit_1", "at": _iso(NOW - 31),
                                   "uptime_sec": 5.0, "forced": False, "leftover_processes": 0}},
        "application": {"state": "ok", "critical": ["camB:dead"], "degraded": [],
                        "main_loop": {"state": "running", "last_progress_age_sec": 0.4, "last_heartbeat_at": "x"}},
        "cameras": {"camA": _cam()} if cams is None else cams,
        "resources": {"supervisor_rss_mb": 26.0}, "export": {"enabled": True},
        "last_critical": {"at": _iso(NOW - 60), "reason": "camA:dead"},
        "history": [{"at": _iso(NOW), "event": "supervisor_start", "pid": 4242}],
    }


def _export(st, **kw):
    kw.setdefault("now_wall", NOW)
    return sv.health_export(st, instance_id=IID, seq=kw.pop("seq", 1), session=SESS, **kw)


def _keys(v, out=None):
    out = set() if out is None else out
    if isinstance(v, dict):
        for k, x in v.items():
            out.add(k)
            _keys(x, out)
    elif isinstance(v, list):
        for x in v:
            _keys(x, out)
    return out


def _fresh_view(doc, age=0.5):
    """Dashboard'un taze gördüğü belge (gerçek SupervisorFeed ile)."""
    t = [100.0]
    feed = CH.SupervisorFeed("x", clock=lambda: t[0], wall=lambda: NOW)
    feed._read = lambda: json.dumps(doc).encode()
    feed.poll_once()                                     # yeni örnek: doğrulanmamış
    doc2 = {**doc, "seq": doc["seq"] + 1}
    feed._read = lambda: json.dumps(doc2).encode()
    feed.poll_once()
    t[0] += age
    return feed.view()


def _ingest(state="connected", status="running", age=0.5, flags=()):
    return {"mono": 1000.0 - age, "status": status, "health": {"state": state, "flags": list(flags),
                                                               "last_frame_age_sec": 0.1}, "outbox": None}


# ---------------------------------------------------------------- saf sözleşme
def test_export_is_whitelisted_and_accepted_by_dashboard_parser():
    doc = _export(_status())
    parsed = CH.parse_export(json.dumps(doc).encode())          # dashboard kabul ediyor
    assert parsed["instance_id"] == IID and parsed["detector"]["session_id"] == SESS
    assert set(doc) == {"schema", "instance_id", "seq", "generated_at", "interval_sec", "supervisor", "detector",
                        "cameras"}
    keys = _keys(doc)
    for banned in ("pid", "history", "health_file", "status_file", "started_at", "last_inference_at",
                   "last_heartbeat_at", "resources", "critical", "degraded", "memory", "checked_at"):
        assert banned not in keys, banned
    blob = json.dumps(doc)
    assert "4242" not in blob and "5151" not in blob and "6161" not in blob      # hiçbir PID
    cam = doc["cameras"]["camA"]
    assert cam["health"] == "healthy" and cam["restarts"] == 1 and cam["last_exit"]["age_sec"] == 40.0
    assert doc["detector"]["last_restart_age_sec"] == 30.0 and doc["supervisor"]["last_critical"]["age_sec"] == 60.0


def test_output_matches_dashboard_golden_fixture():
    """Sözleşme sabitlemesi: dashboard testleri bu dosyayı kullanır; supervisor çıktısı değişirse iki taraf da kırılır."""
    golden = json.loads((DET.parent / "dashboard" / "tests" / "fixtures" / "supervisor_health_v1.json")
                        .read_text(encoding="utf-8"))
    assert _export(_status(), uptime_sec=120.0, camera_restart_age={"camA": 40.0}) == golden


def test_free_text_bad_ids_and_paths_never_exported():
    cams = {"camA": _cam(reason="rtsp://admin:S3cr3t@10.0.0.5/s1", flags=["no_signal", "C:\\Users\\x", "token=abc"],
                         state="ok"),
            "bad id!": _cam(), "../etc": _cam(), "x" * 41: _cam()}
    st = _status(cams=cams)
    st["supervisor"]["reason"] = "hata: kamera rtsp://u:p@h açılamadı"
    st["last_critical"] = {"at": _iso(NOW), "reason": "C:\\Users\\PC\\secret.txt"}
    doc = _export(st)
    blob = json.dumps(doc)
    assert list(doc["cameras"]) == ["camA"]
    for s in ("S3cr3t", "admin", "rtsp", "Users", "token", "secret", "açılamadı"):
        assert s not in blob, s
    assert doc["cameras"]["camA"]["flags"] == ["no_signal"] and doc["cameras"]["camA"]["reason"] is None
    CH.parse_export(blob.encode())


@pytest.mark.parametrize("sup_state,reason,label,api,cat", [
    ("backoff", "exit_1", "restarting", "RESTARTING", "restart_backoff"),
    ("circuit_open", "exit_1", "restarting", "RESTARTING", "restart_suppressed"),
    ("waiting_memory", "insufficient_memory", "restarting", "RESTARTING", "insufficient_memory"),
    ("fatal", "restart_storm", "fatal", "FATAL", "restart_limit_reached"),
    ("fatal", "config_invalid", "fatal", "FATAL", "configuration"),
    ("stopped", "user_stop", "stopped", "UNKNOWN", "stopped"),
])
def test_detector_down_known_cameras_get_process_label_without_old_camera_data(sup_state, reason, label, api, cat):
    doc = _export(_status(cams={}, sup_state=sup_state, det_state="not_running", reason=reason),
                  known_cameras=["camA", "camB"])
    for cid in ("camA", "camB"):
        c = doc["cameras"][cid]
        assert c["health"] == label and c["state"] == "detector_not_running"
        assert c["heartbeat_age_sec"] is None and c["last_frame_age_sec"] is None    # eski oturum verisi taşınmaz
    r = CH.evaluate_camera("camA", _fresh_view(doc), _ingest(), 1000.0, 20.0)
    assert (r["state"], r["reason"]) == (api, cat)


def test_unknown_or_unverified_labels_never_map_to_healthy():
    for label in ("unknown", "starting", "stopped", "degraded", "restarting", "fatal", "disconnected"):
        doc = _export(_status(cams={"camA": _cam(health=label, state="no_health")}))
        r = CH.evaluate_camera("camA", _fresh_view(doc), _ingest(), 1000.0, 20.0)
        assert r["state"] != "HEALTHY", label


def test_export_write_failure_never_affects_supervision(tmp_path):
    cfg = make_cfg(tmp_path, export_dir=tmp_path / "exp")
    s = Supervisor(cfg)
    cfg.run_dir.mkdir(parents=True)
    s.export_path.mkdir(parents=True)                    # hedef bir klasör: atomik yazım başarısız olur
    s._write_status()
    s._write_status()
    assert s.export_stats == {"written": 0, "failed": 2}
    assert rs.read_json(s.paths["status"])["export"]["failed"] == 1
    s.export_path.rmdir()
    s._write_status()
    assert s.export_stats["written"] == 1
    doc = CH.parse_export(s.export_path.read_bytes())
    assert doc["seq"] == 3 and doc["instance_id"] == s.instance_id      # seq yalnız artar (boşluk kabul)


def test_export_dir_acl_restricted_when_new_or_premade_empty_but_foreign_dirs_untouched(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(sv.procutil, "restrict_dir", lambda p: calls.append(Path(p).name) or True)
    s = Supervisor(make_cfg(tmp_path))                   # varsayılan: <run>/export, run yeni oluşturuldu -> devralır
    s._prepare_export(inherits_acl=True)
    assert calls == [] and s.export_path.parent.is_dir()
    pre = tmp_path / "premade"
    pre.mkdir()                                          # Docker Desktop'ın boş oluşturduğu bind kaynağı
    Supervisor(make_cfg(tmp_path, export_dir=pre))._prepare_export(inherits_acl=False)
    assert calls == ["premade"]
    foreign = tmp_path / "shared"
    foreign.mkdir()
    (foreign / "baska.txt").write_text("x")
    Supervisor(make_cfg(tmp_path, export_dir=foreign))._prepare_export(inherits_acl=False)
    Supervisor(make_cfg(tmp_path, export_dir=tmp_path / "yeni" / "exp"))._prepare_export(inherits_acl=False)
    assert calls == ["premade", "exp"]                   # yabancı içerikli klasöre dokunulmadı; yeni klasör kısıtlandı


def test_export_can_be_disabled(tmp_path):
    s = Supervisor(make_cfg(tmp_path, export_health=False))
    s.cfg.run_dir.mkdir(parents=True)
    s._write_status()
    assert s.export_path is None and not (s.cfg.run_dir / "export").exists()


def test_instance_ids_are_random_per_supervisor(tmp_path):
    a, b = Supervisor(make_cfg(tmp_path)), Supervisor(make_cfg(tmp_path))
    assert a.instance_id != b.instance_id and re.fullmatch(r"[0-9a-f]{16}", a.instance_id)


# ---------------------------------------------------------------- gerçek süreçler
class Dash:
    """Dashboard tarafı: gerçek SupervisorFeed (dosyayı okur) + gerçek değerlendirme. Elle yoklanır."""

    def __init__(self, path, stale_sec=1.0):
        self.feed = CH.SupervisorFeed(path, stale_sec=stale_sec, poll_sec=0.05)

    def poll(self):
        self.feed.poll_once()
        return self.feed.view()

    def wait(self, cond, timeout=15.0):
        return wait_until(lambda: cond(self.poll()), timeout, step=0.05)

    def cam(self, cid, ingest=None):
        v = self.poll()
        return CH.evaluate_camera(cid, v, ingest, time.monotonic(), 20.0), v


def _live_ingest():
    return {"mono": time.monotonic(), "status": "running", "health": {"state": "connected", "flags": [],
                                                                     "last_frame_age_sec": 0.1}}


def _cam_state(v, cid):
    return ((v.get("doc") or {}).get("cameras") or {}).get(cid, {}).get("health")


def test_real_supervisor_fresh_then_stop_makes_data_unusable(tmp_path, fake_env, running):
    r = running(make_cfg(tmp_path))
    d = Dash(r.sup.export_path)
    assert d.wait(lambda v: v["freshness"] == "fresh" and _cam_state(v, "camA") == "healthy"), d.poll()
    res, v = d.cam("camA", _live_ingest())
    assert res["state"] == "HEALTHY" and res["source"] == "supervisor"
    assert res["signal_age_sec"] is not None and res["last_frame_age_sec"] is not None
    assert CH.supervisor_state(v) == ("HEALTHY", None)
    res, _ = d.cam("camA", None)                          # dashboard'a kare gelmiyor: sağlıklı denmez
    assert (res["state"], res["reason"]) == ("DEGRADED", "dashboard_not_receiving")
    raw = r.sup.export_path.read_text(encoding="utf-8")
    assert str(tmp_path) not in raw and str(DET) not in raw and '"pid"' not in raw
    assert str(r.sup.child.pid) not in re.findall(r"\d+", raw)
    assert r.stop() == 0
    d.poll()
    assert d.feed.doc["supervisor"]["state"] == "stopped"
    assert d.wait(lambda v: v["freshness"] == "stale", 5)                  # yazım durdu -> bayat
    res, v = d.cam("camA", _live_ingest())
    assert CH.supervisor_state(v)[0] == "UNKNOWN" and v["doc"] is None
    assert (res["state"], res["reason"]) == ("DEGRADED", "supervisor_unavailable")
    res, _ = d.cam("camA", None)
    assert res["state"] == "UNKNOWN"


def test_new_supervisor_instance_requires_confirmation_and_does_not_inherit(tmp_path, fake_env, running):
    r1 = running(make_cfg(tmp_path))
    d = Dash(r1.sup.export_path)
    assert d.wait(lambda v: v["freshness"] == "fresh" and _cam_state(v, "camA") == "healthy")
    sess1, iid1 = d.feed.doc["detector"]["session_id"], r1.sup.instance_id
    assert r1.stop() == 0
    fake_env({"worker_mode": "disconnect"})
    r2 = running(make_cfg(tmp_path))
    assert wait_until(lambda: (rs.read_json(r2.sup.export_path, retries=5) or {}).get("instance_id")
                      == r2.sup.instance_id, 10)
    v = d.poll()
    assert v["instance_id"] == r2.sup.instance_id != iid1
    assert v["freshness"] == "stale" and not v["confirmed"]              # yeni örnek: henüz doğrulanmadı
    assert d.wait(lambda v: v["freshness"] == "fresh" and _cam_state(v, "camA") == "disconnected", 15), d.poll()
    assert d.feed.doc["detector"]["session_id"] not in (None, sess1)
    res, _ = d.cam("camA", _live_ingest())
    assert (res["state"], res["reason"]) == ("DISCONNECTED", "camera_unreachable")   # eski 'healthy' miras yok
    assert r2.stop() == 0


def test_camera_crash_is_restarting_then_healthy_with_restart_info(tmp_path, fake_env, running, monkeypatch):
    for k, val in {"BACKOFF_BASE_SEC": "1.5", "BACKOFF_MAX_SEC": "1.5", "BACKOFF_JITTER": "0",
                   "BREAKER_FAILURES": "50", "MIN_AVAILABLE_MB": "0", "SYSTEMIC_FAILURES": "0"}.items():
        monkeypatch.setenv(f"CAMERA_RECOVERY_{k}", val)
    monkeypatch.setenv("PPE_CAMERA_LOCK_DIR", str(tmp_path / "camlocks"))
    fake_env({"watch": "real", "cams": ["camA", "camB"], "workers": {"camA": [{"worker_exit_after": 2.0}, {}]}})
    r = running(make_cfg(tmp_path))
    d = Dash(r.sup.export_path)
    seen = []

    def watch(v):
        if v["freshness"] == "fresh":
            seen.append((_cam_state(v, "camA"), _cam_state(v, "camB")))
        return any(a == "restarting" for a, _ in seen) and seen[-1][0] == "healthy"
    assert d.wait(watch, 30), seen
    first_ok = [b for _, b in seen].index("healthy")
    assert all(b == "healthy" for _, b in seen[first_ok:]), seen       # diğer kamera hiç etkilenmedi
    assert "restarting" not in [b for _, b in seen]
    res, _ = d.cam("camA", _live_ingest())
    assert res["state"] == "HEALTHY" and res["restarts"] == 1 and res["last_restart_age_sec"] is not None
    res_r = CH.supervisor_camera_state({"health": "restarting", "state": "restarting", "reason": "exit_1",
                                        "flags": []}, "running")
    assert res_r == ("RESTARTING", "worker_crash")
    assert r.stop() == 0


@pytest.mark.skipif(os.name != "nt", reason="Job Object ağaç sonlandırması (FAZ 05 testiyle aynı kapsam)")
def test_killed_supervisor_last_healthy_file_is_never_shown_healthy(tmp_path, fake_env):
    exp = tmp_path / "exp"
    p = subprocess.Popen([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp_path / "run"),
                          "--export-dir", str(exp), "run", "--python", sys.executable, "--entry", str(FAKE),
                          "--min-available-mb", "0", "--poll-sec", "0.05", "--status-every-sec", "0.2"],
                         cwd=DET, env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        d = Dash(exp / sv.EXPORT_FILE)
        assert d.wait(lambda v: v["freshness"] == "fresh" and _cam_state(v, "camA") == "healthy", 20), d.poll()
        tree = psutil.Process(p.pid).children(recursive=True)
        p.kill()                                                         # temizlik şansı yok: dosya 'healthy' kalır
        p.wait(10)
        assert _all_gone(tree)
        last = json.loads((exp / sv.EXPORT_FILE).read_text(encoding="utf-8"))
        assert last["cameras"]["camA"]["health"] == "healthy"            # dosyada son bilinen: sağlıklı
        assert d.wait(lambda v: v["freshness"] == "stale", 5)
        for ing in (None, _live_ingest()):
            res, v = d.cam("camA", ing)
            assert res["state"] != "HEALTHY" and v["doc"] is None
    finally:
        if p.poll() is None:
            p.kill()


def test_export_has_no_secrets_and_supervisor_never_reads_tokens(tmp_path, fake_env, running, monkeypatch):
    token, cam_pw = "tok-FAZ06A-canary-1a2b3c", "S3cr3tCamPw06"
    monkeypatch.setenv("INGEST_TOKEN", token)
    fake_env({"crash_after": 0.6}, {})
    cfg = make_cfg(tmp_path, args=[f"[camA]Kapı=rtsp://admin:{cam_pw}@10.0.0.5/s?token=xyz"])
    r = running(cfg)
    assert wait_until(lambda: r.sup.starts == 2 and r.sup.last_eval.get("state") == "ok", 15)
    seen = [r.sup.export_path.read_text(encoding="utf-8")]
    assert r.stop() == 0
    seen.append(r.sup.export_path.read_text(encoding="utf-8"))
    for blob in seen:
        for s in (token, cam_pw, "admin:", "10.0.0.5", "rtsp", "xyz", str(tmp_path)):
            assert s not in blob, s
    doc = CH.parse_export(seen[0].encode())
    assert doc["detector"]["restarts"] == 1 and doc["detector"]["last_exit"]["class"] == "crash"
