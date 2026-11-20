"""FAZ 05 sağlık modeli: süreç canlılığı ile uygulama/kamera sağlığı ayrı; yalnız bu oturumun dosyaları kabul edilir;
kamera kopması, hareketsizlik veya olay olmaması dedektör arızası sayılmaz; doğrulanamayan durum asla 'ok' değildir.
Saat değerleri elle verilir (gerçek bekleme yok)."""
import os
import time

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
