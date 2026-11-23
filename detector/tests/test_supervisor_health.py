"""FAZ 05 sağlık modeli: süreç canlılığı ile uygulama/kamera sağlığı ayrı; yalnız bu oturumun dosyaları kabul edilir;
kamera kopması, hareketsizlik veya olay olmaması dedektör arızası sayılmaz; doğrulanamayan durum asla 'ok' değildir.
Saat değerleri elle verilir (gerçek bekleme yok)."""
import os
import time

import pytest

import runstate as rs
from supervisor import Config, HealthMonitor

PID_MAIN, PID_A, PID_B = 1111, 2222, 3333


def _cfg(**kw):
    c = Config(startup_grace_sec=10, manifest_stale_sec=30, health_stale_sec=40, hang_sec=100,
               camera_down_critical_sec=200)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class Env:
    def __init__(self, tmp_path, cfg=None, session="s1", cams=("camA",)):
        self.dir, self.session, self.cams = tmp_path, session, cams
        self.state = tmp_path / "detector.state.json"
        self.hm = HealthMonitor(cfg or _cfg(), session, started_mono=0.0, started_wall=time.time() - 5,
                                state_file=self.state, member_check=lambda pid: pid == PID_MAIN)
        self.seq = 0

    def manifest(self, session=None, pid=PID_MAIN, phase="running", alive=True, exitcode=None, worker_pid=PID_A):
        self.seq += 1
        ws = {c: {"pid": worker_pid if c == "camA" else PID_B, "alive": alive, "exitcode": exitcode,
                  "health_file": str(self.dir / f"{c}.health.json"), "status_file": str(self.dir / f"{c}.status.json")}
              for c in self.cams}
        rs.write_json_atomic(self.state, {"session": session or self.session, "detector_pid": pid, "phase": phase,
                                          "seq": self.seq, "updated_at": "2026-11-21T00:00:00Z", "workers": ws})

    def health(self, cid="camA", pid=PID_A, state="connected", lfa=0.1, state_for=50.0, flags=(), bump=0):
        p = self.dir / f"{cid}.health.json"
        rs.write_json_atomic(p, {"camera_id": cid, "pid": pid, "state": state, "state_for_sec": state_for,
                                 "last_frame_age_sec": lfa, "flags": list(flags),
                                 "counters": {"reconnect_attempts": 3}, "bump": bump})
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 1_000_000))   # aynı ms içinde yazımı ayırt et

    def status(self, cid="camA", state="ok", warnings=(), sent=0, mtime=None):
        p = self.dir / f"{cid}.status.json"
        rs.write_json_atomic(p, {"camera_id": cid, "state": state, "warnings": list(warnings), "events_sent": sent,
                                 "pending_count": 2, "oldest_pending_age_sec": 1.0, "dead_letter_count": 0,
                                 "quarantine_count": 0})
        if mtime is not None:
            os.utime(p, (mtime, mtime))

    def ev(self, now):
        self.hm.poll(now, time.time())
        return self.hm.evaluate(now, time.time())


def test_healthy_camera_is_ok(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health()
    r = e.ev(20.0)
    assert r["state"] == "ok" and r["action"] is None
    assert r["cameras"]["camA"]["state"] == "ok" and r["main_loop"]["state"] == "running"
    assert r["cameras"]["camA"]["last_inference_at"] is not None


def test_nothing_verified_is_never_ok(tmp_path):
    e = Env(tmp_path)
    assert e.ev(1.0)["state"] == "starting"                # grace içinde: başlıyor
    r = e.ev(20.0)                                         # grace sonrası manifest yok
    assert r["state"] == "degraded" and "run_state_missing" in r["degraded"] and r["action"] is None


def test_previous_session_manifest_and_foreign_health_are_ignored(tmp_path):
    e = Env(tmp_path)
    e.manifest(session="old-session")                      # eski oturum dosyası
    e.health()
    assert e.ev(20.0)["state"] == "degraded"               # kabul edilmedi -> ok değil
    e.manifest(pid=9999)                                   # doğru oturum ama job üyesi olmayan süreç yazmış
    assert e.ev(21.0)["state"] == "degraded"
    e.manifest()
    e.health(pid=4444)                                     # health başka sürece ait (eski worker)
    r = e.ev(22.0)
    assert r["cameras"]["camA"]["state"] == "no_health" and r["state"] == "degraded"


def test_status_file_from_before_session_is_ignored(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health()
    e.status(state="paused_auth", mtime=time.time() - 3600)
    assert e.ev(20.0)["cameras"]["camA"]["delivery"] == {"state": "unknown"}


def test_no_events_and_no_motion_is_not_a_failure(tmp_path):
    """Kamera görüntü veriyor ama uzun süredir olay yok: tamamen normal."""
    e = Env(tmp_path)
    e.manifest()
    for i, now in enumerate((20.0, 500.0, 5000.0)):
        e.manifest()
        e.health(bump=i, state_for=now)
        r = e.ev(now)
        assert r["state"] == "ok" and r["action"] is None


def test_connected_but_no_frames_for_hang_sec_is_hung_and_restarts(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health(lfa=20.0, flags=("stalled",))
    r = e.ev(20.0)
    assert r["cameras"]["camA"]["state"] == "stalled" and r["state"] == "degraded" and r["action"] is None
    e.manifest()
    e.health(lfa=150.0, flags=("stalled",), bump=1)
    r = e.ev(21.0)
    assert r["cameras"]["camA"]["state"] == "hung" and r["state"] == "critical" and r["action"] == "camA:hung"


def test_restart_on_hang_disabled_still_reports_critical(tmp_path):
    e = Env(tmp_path, cfg=_cfg(restart_on_hang=False))
    e.manifest()
    e.health(lfa=150.0)
    r = e.ev(20.0)
    assert r["state"] == "critical" and r["action"] is None and r["detected"] == "camA:hung"


def test_camera_disconnect_is_camera_problem_not_detector_failure(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health(state="reconnecting", lfa=None, state_for=60.0, flags=("camera_disconnected",))
    r = e.ev(20.0)
    cam = r["cameras"]["camA"]
    assert cam["state"] == "camera_unavailable" and cam["severity"] == "degraded" and r["action"] is None
    e.manifest()
    e.health(state="reconnecting", lfa=None, state_for=500.0, bump=1)
    r = e.ev(21.0)
    assert r["cameras"]["camA"]["severity"] == "critical" and r["action"] is None   # uzun kopma: kritik, ama restart yok


def test_signal_problems_degrade_without_restart(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health(flags=("frozen", "no_signal", "unevaluated_persons"))
    r = e.ev(20.0)
    cam = r["cameras"]["camA"]
    assert cam["state"] == "ok" and cam["severity"] == "degraded" and set(cam["flags"]) == {"frozen", "no_signal"}
    assert r["action"] is None


def test_stale_health_file_means_unresponsive_worker(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health()
    assert e.ev(20.0)["state"] == "ok"
    e.manifest()
    r = e.ev(65.0)                                         # sağlık dosyası 45 sn değişmedi (eşik 40)
    assert r["cameras"]["camA"]["state"] == "unresponsive" and r["action"] == "camA:unresponsive"


def test_stale_main_manifest_is_unresponsive_unless_stopping(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health()
    e.ev(20.0)
    e.health(bump=1)
    r = e.ev(55.0)                                         # manifest 35 sn ilerlemedi (eşik 30)
    assert r["main_loop"]["state"] == "unresponsive" and r["action"] == "main_loop_unresponsive"
    e.manifest(phase="stopping")
    e.health(bump=2)
    r = e.ev(56.0)
    e.health(bump=3)
    r = e.ev(120.0)                                        # kapanış sırasında manifest durması normal
    assert r["main_loop"]["state"] == "stopping" and r["action"] is None


def test_suspend_rearm_prevents_false_hang(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health()
    e.ev(20.0)
    e.hm.rearm(10_000.0)                                   # makine uyudu: 3 saat geçti
    r = e.ev(10_001.0)
    assert r["action"] is None and r["main_loop"]["state"] == "running"


def test_worker_exit_classification(tmp_path):
    e = Env(tmp_path)
    e.manifest(alive=False, exitcode=4)
    r = e.ev(20.0)
    assert r["cameras"]["camA"]["state"] == "failed" and r["cameras"]["camA"]["reason"] == "outbox_unavailable"
    assert r["state"] == "critical" and r["action"] is None    # yeniden başlatma onarmaz
    e.manifest(alive=False, exitcode=0)
    assert e.ev(21.0)["cameras"]["camA"]["state"] == "ended"


def test_delivery_problems_are_visible_but_never_restart(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health()
    e.status(state="paused_auth", warnings=("delivery_paused",))
    r = e.ev(20.0)
    cam = r["cameras"]["camA"]
    assert cam["delivery"]["state"] == "paused_auth" and "delivery_paused_auth" in cam["flags"]
    assert cam["severity"] == "degraded" and r["action"] is None


def test_last_event_delivery_time_tracks_counter_changes(tmp_path):
    e = Env(tmp_path)
    e.manifest()
    e.health()
    e.status(sent=3)
    assert e.ev(20.0)["cameras"]["camA"]["last_event_delivered_at"] is None
    e.status(sent=5, mtime=time.time() + 1)
    assert e.ev(21.0)["cameras"]["camA"]["last_event_delivered_at"] is not None


# ---------------------------------------------------------------- FAZ 05-B: kamera bazlı kurtarma ve sağlık etiketleri
from supervisor import (DISCONNECTED, FATAL, H_DEGRADED, HEALTHY, RESTARTING, STARTING, STOPPED, UNKNOWN,  # noqa: E402
                        camera_health, overall_health)

PID_A2 = 4444


def _manifest_rec(e, cam_state, alive, worker_pid, exitcode=None, restarts=0, reason=None):
    """camA için kamera bazlı kurtarma bilgisi taşıyan manifest (camwatch.watch biçimi)."""
    e.seq += 1
    w = {"camA": {"pid": worker_pid, "alive": alive, "exitcode": exitcode, "state": cam_state, "reason": reason,
                  "restarts": restarts, "last_exit": {"code": 1, "class": "crash", "reason": "exit_1"} if restarts or
                  not alive else None, "next_start_in_sec": None if alive else 3.0,
                  "breaker": {"state": "open" if cam_state == "circuit_open" else "closed"},
                  "memory_blocked": cam_state == "waiting_memory", "memory": None,
                  "health_file": str(e.dir / "camA.health.json"), "status_file": str(e.dir / "camA.status.json")}}
    rs.write_json_atomic(e.state, {"session": e.session, "detector_pid": PID_MAIN, "phase": "running", "seq": e.seq,
                                   "updated_at": "2026-11-21T00:00:00Z", "workers": w, "camera_restart": True})


def test_respawned_worker_does_not_inherit_previous_worker_heartbeat(tmp_path):
    e = Env(tmp_path)
    _manifest_rec(e, "running", True, PID_A)
    e.health(pid=PID_A)
    r = e.ev(20.0)
    assert r["cameras"]["camA"]["health"] == HEALTHY and r["cameras"]["camA"]["last_heartbeat_at"]
    _manifest_rec(e, "backoff", False, PID_A, exitcode=1, reason="exit_1")         # işçi öldü, kamera bekliyor
    r = e.ev(21.0)
    c = r["cameras"]["camA"]
    assert c["state"] == "restarting" and c["health"] == RESTARTING and c["severity"] == "degraded"
    assert r["action"] is None                                                       # tüm dedektör yeniden başlatılmaz
    _manifest_rec(e, "running", True, PID_A2, restarts=1)                           # yeni işçi, yeni PID
    r = e.ev(23.0)                                     # eski işçinin taze görünen health.json'u (PID_A) KABUL EDİLMEZ
    c = r["cameras"]["camA"]
    assert c["state"] == "starting" and c["health"] == STARTING and c["last_heartbeat_at"] is None
    assert c["recovery"]["restarts"] == 1
    r = e.ev(40.0)                                     # kamera başlangıç toleransı (10 sn) bitti, yeni işçi hâlâ sessiz
    assert r["cameras"]["camA"]["state"] == "no_health" and r["cameras"]["camA"]["health"] == UNKNOWN
    e.health(pid=PID_A2, bump=1)
    r = e.ev(41.0)
    assert r["cameras"]["camA"]["health"] == HEALTHY and r["state"] == "ok"


def test_status_written_by_previous_worker_is_not_reused_after_respawn(tmp_path):
    e = Env(tmp_path)
    _manifest_rec(e, "running", True, PID_A)
    e.health(pid=PID_A)
    e.status(state="backoff", mtime=time.time())
    assert e.ev(20.0)["cameras"]["camA"]["delivery"]["state"] == "backoff"
    e.status(state="backoff", mtime=time.time() - 30)                               # eski işçinin son yazımı
    _manifest_rec(e, "running", True, PID_A2, restarts=1)
    e.health(pid=PID_A2, bump=2)
    assert e.ev(21.0)["cameras"]["camA"]["delivery"]["state"] == "unknown"
    e.status(state="ok", mtime=time.time() + 1)                                     # yeni işçinin yazımı
    assert e.ev(22.0)["cameras"]["camA"]["delivery"]["state"] == "ok"


def test_camera_circuit_open_and_failed_are_critical_but_never_restart_detector(tmp_path):
    e = Env(tmp_path)
    _manifest_rec(e, "circuit_open", False, PID_A, exitcode=1, restarts=3)
    r = e.ev(20.0)
    assert r["cameras"]["camA"]["health"] == RESTARTING and r["cameras"]["camA"]["severity"] == "critical"
    assert r["state"] == "critical" and r["action"] is None
    _manifest_rec(e, "failed", False, PID_A, exitcode=1, restarts=3, reason="restart_storm")
    r = e.ev(21.0)
    assert r["cameras"]["camA"]["state"] == "failed" and r["cameras"]["camA"]["health"] == FATAL
    assert r["cameras"]["camA"]["reason"] == "restart_storm" and r["action"] is None


def test_memory_blocked_camera_is_visible(tmp_path):
    e = Env(tmp_path)
    _manifest_rec(e, "waiting_memory", False, PID_A, exitcode=6, restarts=0)
    c = e.ev(20.0)["cameras"]["camA"]
    assert c["health"] == RESTARTING and c["recovery"]["memory_blocked"] is True and c["reason"] == "waiting_memory"


@pytest.mark.parametrize("cam,label", [
    ({"state": "ok", "severity": "ok"}, HEALTHY),
    ({"state": "ok", "severity": "degraded"}, H_DEGRADED),
    ({"state": "stalled", "severity": "degraded"}, H_DEGRADED),
    ({"state": "camera_unavailable", "severity": "critical"}, DISCONNECTED),
    ({"state": "starting"}, STARTING), ({"state": "waiting_first_frame"}, STARTING),
    ({"state": "restarting"}, RESTARTING), ({"state": "dead"}, RESTARTING),
    ({"state": "hung"}, RESTARTING), ({"state": "unresponsive"}, RESTARTING),
    ({"state": "failed"}, FATAL), ({"state": "ended"}, STOPPED), ({"state": "stopped"}, STOPPED),
    ({"state": "no_health"}, UNKNOWN), ({"state": "unknown"}, UNKNOWN), ({}, UNKNOWN),
])
def test_camera_health_label_semantics(cam, label):
    assert camera_health(cam) == label


def test_hang_without_auto_restart_is_degraded_not_restarting():
    assert camera_health({"state": "hung"}, restart_on_hang=False) == H_DEGRADED


def _ev(*labels, ml="running"):
    return {"main_loop": {"state": ml}, "cameras": {f"c{i}": {"health": x} for i, x in enumerate(labels)}}


@pytest.mark.parametrize("sup,ev,label", [
    ("fatal", None, FATAL), ("circuit_open", None, RESTARTING), ("backoff", None, RESTARTING),
    ("waiting_memory", None, RESTARTING), ("restarting", _ev(HEALTHY), RESTARTING), ("stopped", None, STOPPED),
    ("completed", None, STOPPED), ("starting", None, STARTING),
    ("running", _ev(HEALTHY, HEALTHY), HEALTHY),
    ("running", _ev(HEALTHY, RESTARTING), H_DEGRADED),                   # bir kamera toparlanıyor, diğeri sağlıklı
    ("running", _ev(HEALTHY, FATAL), H_DEGRADED),
    ("running", _ev(DISCONNECTED, DISCONNECTED), DISCONNECTED),
    ("running", _ev(FATAL, FATAL), FATAL),
    ("running", _ev(STARTING, STARTING), STARTING),
    ("running", _ev(HEALTHY, UNKNOWN), H_DEGRADED),
    ("running", _ev(ml="unknown"), UNKNOWN),                              # doğrulanamayan durum asla healthy değil
    ("running", _ev(HEALTHY, ml="unresponsive"), RESTARTING),
    ("running", _ev(), UNKNOWN),
])
def test_overall_health_semantics(sup, ev, label):
    assert overall_health(sup, ev)[0] == label


def test_overall_health_transitions_through_camera_restart(tmp_path):
    """Geçiş: healthy -> degraded (bir kamera restarting) -> healthy; dedektör düzeyinde hiç 'restarting' olmaz."""
    e = Env(tmp_path, cams=("camA", "camB"))
    seq = []
    e.manifest()
    e.health("camA")
    e.health("camB", pid=PID_B)
    seq.append(overall_health("running", e.ev(20.0))[0])
    _manifest_rec(e, "backoff", False, PID_A, exitcode=1)                # camB manifest'ten düştü: ayrı yaz
    m = rs.read_json(e.state)
    m["workers"]["camB"] = {"pid": PID_B, "alive": True, "exitcode": None,
                            "health_file": str(tmp_path / "camB.health.json"),
                            "status_file": str(tmp_path / "camB.status.json")}
    rs.write_json_atomic(e.state, m)
    e.health("camB", pid=PID_B, bump=1)
    seq.append(overall_health("running", e.ev(21.0))[0])
    m["workers"]["camA"].update(pid=PID_A2, alive=True, exitcode=None, state="running", restarts=1)
    m["seq"] += 1
    rs.write_json_atomic(e.state, m)
    e.health("camA", pid=PID_A2, bump=2)
    e.health("camB", pid=PID_B, bump=3)
    seq.append(overall_health("running", e.ev(22.0))[0])
    assert seq == [HEALTHY, H_DEGRADED, HEALTHY]


def test_fresh_policy_flags_make_connected_camera_degraded_not_healthy(tmp_path):
    """FAZ 07-A.1: bağlı kamerada eski kare atıldı / yük nedeniyle kare atılıyor -> 'healthy' DEĞİL (degraded)."""
    from supervisor import H_DEGRADED, camera_health
    for flags in (("stale_frames",), ("frames_dropped",), ("stale_frames", "frames_dropped")):
        e = Env(tmp_path)
        e.manifest()
        e.health(flags=flags + ("unevaluated_persons",))
        cam = e.ev(20.0)["cameras"]["camA"]
        assert cam["state"] == "ok" and cam["severity"] == "degraded" and set(cam["flags"]) == set(flags)
        assert camera_health(cam) == H_DEGRADED
