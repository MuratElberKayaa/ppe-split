"""FAZ 05-B.2 kamera bazlı kurtarma: ana döngü (camwatch.watch, detector._watch aracılığıyla) ve CameraRecovery
politikası. Sahte süreçler + sahte saat (1 tur = 1 sn); gerçek süreç, model veya GPU gerekmez.
Kapsam: yalnız çöken kamera yeniden başlar, diğerleri durdurulmaz/yeniden başlatılmaz; kamera devre kesicisi ve
restart_storm (sonsuz döngü yok); fatal kodlar yeniden başlatılmaz; sistemik hata -> eski fail-fast; bellek kapısı;
durdurma isteği bekleyen yeniden başlatmayı iptal eder; manifest kamera başına kurtarma bilgisi taşır; kurtarma
kapalıyken FAZ 05 fail-fast aynen sürer; stream_worker kamera kilidi çakışmasında outbox/model açmaz."""
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import camlock as cl
import camwatch as cw
import detector as d
import runstate as rs
from tests.test_detector_supervised import FakeProc, _stream_worker

MiB = 1024 * 1024


def _cfg(**kw):
    c = cw.RecoveryConfig(backoff_base_sec=2, backoff_max_sec=8, backoff_jitter=0.0, stable_sec=1000,
                          breaker_failures=3, breaker_window_sec=100, breaker_cooldown_sec=10, breaker_max_trips=1,
                          resource_backoff_min_sec=5, min_available_mb=0, memory_recheck_sec=3,
                          systemic_failures=2, systemic_window_sec=20)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class World:
    """Sahte saat + süreç fabrikası. plan[cid] = her başlatmada (die_at_relative, code) listesi; None = yaşar."""

    def __init__(self, plan, stop):
        self.plan, self.stop, self.t = plan, stop, 0
        self.spawned = {cid: 0 for cid in plan}
        self.pid = 100

    def make(self, cid):
        n = self.spawned[cid]
        self.spawned[cid] += 1
        seq = self.plan[cid]
        spec = seq[min(n, len(seq) - 1)]
        self.pid += 1
        die_at, code = (None, 0) if spec is None else (self.t + spec[0], spec[1])
        return FakeProc(self.pid, self.stop, die_at=die_at, code=code)


def run(plan, *, cfg=None, mem=None, state=None, on_tick=None, max_ticks=200, supervised=True, recovery=True):
    stop = threading.Event()
    w = World(plan, stop)
    procs = {cid: w.make(cid) for cid in plan}
    rec = cw.CameraRecovery(cfg or _cfg(), mem_probe=mem) if recovery else None
    lines = []

    def sleep(_):
        w.t += 1
        if on_tick:
            on_tick(w.t, procs, rec)
        for p in procs.values():
            p.tick(w.t)
        if w.t > max_ticks:
            raise AssertionError("watch bitmedi")
    rc = cw.watch(procs, stop, state, supervised, sleep=sleep, clock=lambda: float(w.t), drain_timeout=0.01,
                  shutdown_timeout=0.01, respawn=w.make if recovery else None, recovery=rec, log=lines.append)
    return rc, w, procs, rec, lines


def _stop_at(n, stop_file):
    def f(t, procs, rec):
        if t == n:
            stop_file.write_text("x")
    return f


@pytest.fixture
def sup(tmp_path, monkeypatch):
    stop_file = tmp_path / "detector.stop"
    monkeypatch.setenv("PPE_STOP_FILE", str(stop_file))
    monkeypatch.setenv("PPE_SUPERVISOR_SESSION", "s")
    return rs.RunStateWriter(tmp_path / "state.json", "s"), stop_file


# ---------------------------------------------------------------- yalnız çöken kamera
def test_only_crashed_camera_is_restarted_others_untouched(sup):
    writer, stop_file = sup
    seen = {}

    def on_tick(t, procs, rec):
        if t == 6:
            seen["mid"] = rs.read_json(writer.path)
        if t == 12:
            stop_file.write_text("x")
    rc, w, procs, rec, lines = run({"camA": [(2, 1), None], "camB": [None]}, state=writer, on_tick=on_tick)
    assert rc == 0                                                       # sonunda kullanıcı durdurması
    assert w.spawned == {"camA": 2, "camB": 1}                           # camB hiç yeniden başlatılmadı
    assert procs["camB"].pid == 102 and not procs["camB"].terminated
    assert rec.cams["camA"]["restarts"] == 1 and rec.cams["camA"]["state"] == "running"
    assert rec.cams["camA"]["last_exit"]["class"] == "crash"
    mid = seen["mid"]["workers"]
    assert mid["camB"]["alive"] is True and mid["camB"]["restarts"] == 0 and mid["camB"]["state"] == "running"
    assert mid["camA"]["breaker"]["state"] == "closed"
    assert any("YALNIZ bu kamera 2.0 sn sonra" in ln for ln in lines)
    assert any("kamera süreci yeniden başlatıldı" in ln for ln in lines)
    assert not any("dedektör yeniden başlatılacak" in ln for ln in lines)


def test_manifest_during_backoff_shows_restarting_camera(sup):
    writer, stop_file = sup
    seen = []

    def on_tick(t, procs, rec):
        if t == 3:                                                        # camA t=2'de öldü, backoff 2 sn
            seen.append(rs.read_json(writer.path))
        if t == 8:
            stop_file.write_text("x")
    run({"camA": [(2, 1), None], "camB": [None]}, state=writer, on_tick=on_tick)
    a = seen[0]["workers"]["camA"]
    assert a["alive"] is False and a["state"] == "backoff" and a["next_start_in_sec"] is not None
    assert seen[0]["camera_restart"] is True and seen[0]["phase"] == "running"


# ---------------------------------------------------------------- devre kesici
def test_repeated_crashes_trip_camera_breaker_then_fail_without_infinite_loop(sup):
    writer, stop_file = sup
    rc, w, procs, rec, lines = run({"camA": [(1, 1)], "camB": [None]}, state=writer,
                                   cfg=_cfg(systemic_failures=0), on_tick=_stop_at(80, stop_file))
    a = rec.cams["camA"]
    # 3 çökme -> açılma (1) -> cooldown -> yarı açık deneme çöker -> açılma 2 > max 1 -> failed
    assert a["state"] == "failed" and a["reason"] == "restart_storm"
    assert w.spawned["camA"] == 4 and w.spawned["camB"] == 1             # sınırlı: 3 + 1 yarı açık deneme
    assert any("kamera devre kesicisi" in ln for ln in lines) and any("restart_storm" in ln for ln in lines)
    assert rc == 0 and not procs["camB"].terminated


def test_failed_camera_stays_failed_until_detector_exits(sup):
    writer, _ = sup
    rc, w, procs, rec, _ = run({"camA": [(1, 1)]}, cfg=_cfg(systemic_failures=0), state=writer)
    assert rec.cams["camA"]["state"] == "failed" and w.spawned["camA"] == 4
    assert rc == rs.EXIT_WORKER_FAILED                                   # tek kamera kalmadı -> supervisor politikası


@pytest.mark.parametrize("code", [rs.EXIT_CONFIG, rs.EXIT_MODEL, rs.EXIT_OUTBOX, rs.EXIT_CONFLICT, rs.EXIT_LOCK])
def test_fatal_camera_exit_is_not_restarted(sup, code):
    writer, stop_file = sup
    rc, w, procs, rec, _ = run({"camA": [(1, code)], "camB": [None]}, state=writer, on_tick=_stop_at(10, stop_file))
    assert w.spawned["camA"] == 1 and rec.cams["camA"]["state"] == "failed"
    assert rc == 0 and not procs["camB"].terminated


def test_normal_camera_end_is_not_restarted(sup):
    writer, _ = sup
    rc, w, _, rec, _ = run({"camA": [(1, 0)], "camB": [(3, 0)]}, state=writer)
    assert rc == 0 and w.spawned == {"camA": 1, "camB": 1} and rec.cams["camA"]["state"] == "ended"


def test_stable_camera_resets_its_breaker(sup):
    writer, stop_file = sup
    # her başlatma 12 sn yaşar (stable_sec=10): çökmeler pencere sayacını büyütmez, devre hiç açılmaz
    rc, w, _, rec, _ = run({"camA": [(12, 1)], "camB": [None]}, cfg=_cfg(stable_sec=10), state=writer,
                           on_tick=_stop_at(90, stop_file))
    assert w.spawned["camA"] >= 5 and rec.cams["camA"]["policy"].trips == 0
    assert rec.cams["camA"]["state"] in ("running", "backoff")


# ---------------------------------------------------------------- sistemik hata -> eski yol
def test_two_cameras_crashing_close_together_escalates_to_whole_detector_restart(sup):
    writer, _ = sup
    rc, w, procs, rec, lines = run({"camA": [(2, 1), None], "camB": [(3, 0xC0000005)], "camC": [None]},
                                   state=writer)
    assert rc == rs.EXIT_WORKER_FAILED
    assert procs["camC"].exitcode == 0 and not procs["camC"].terminated  # diğer kamera kontrollü durduruldu
    assert any("systemic:2_cameras" in ln for ln in lines)


def test_systemic_memory_failure_escalates_as_resource(sup):
    writer, _ = sup
    rc, *_ = run({"camA": [(2, 6)], "camB": [(2, 0xC0000017)]}, state=writer)
    assert rc == rs.EXIT_RESOURCE


# ---------------------------------------------------------------- bellek kapısı
def test_memory_gate_blocks_camera_restart_until_memory_is_available(sup):
    writer, stop_file = sup
    mem = {"n": 0, "seen": []}

    def probe():
        mem["n"] += 1
        return 200 * MiB if mem["n"] <= 2 else 4000 * MiB

    def on_tick(t, procs, rec):
        m = rs.read_json(writer.path)
        if m and m["workers"]["camA"].get("memory_blocked"):
            mem["seen"].append(m["workers"]["camA"])
        if t == 30:
            stop_file.write_text("x")
    rc, w, _, rec, lines = run({"camA": [(1, 6), None], "camB": [None]}, cfg=_cfg(min_available_mb=1000),
                               mem=probe, state=writer, on_tick=on_tick)
    assert w.spawned["camA"] == 2 and mem["n"] == 3                      # 2 kez engellendi, 3.'de başladı
    blocked = mem["seen"][0]
    assert blocked["state"] == "waiting_memory" and blocked["memory"]["required_mb"] == 1000
    assert blocked["memory"]["available_mb"] == 200
    assert rec.cams["camA"]["last_exit"]["class"] == "resource"
    assert sum("kullanılabilir bellek" in ln for ln in lines) == 1        # tek uyarı (log seli yok)


def test_resource_exit_waits_at_least_resource_floor():
    rec = cw.CameraRecovery(_cfg(resource_backoff_min_sec=60))
    rec.track("camA", 0.0)
    dec = rec.on_exit("camA", rs.EXIT_RESOURCE, 1.0)
    assert dec["action"] == "restart" and dec["delay"] >= 60 and rec.due(30.0) == [] and rec.due(61.0) == ["camA"]


def test_spawn_failure_counts_as_failure_and_is_retried_under_policy(sup):
    writer, stop_file = sup
    stop = threading.Event()
    w = World({"camA": [(1, 1), None], "camB": [None]}, stop)
    procs = {c: w.make(c) for c in ("camA", "camB")}
    calls = {"n": 0}

    def respawn(cid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("spawn başarısız")
        return w.make(cid)

    def sleep(_):
        w.t += 1
        if w.t == 20:
            stop_file.write_text("x")
        for p in procs.values():
            p.tick(w.t)
    rec = cw.CameraRecovery(_cfg())
    lines = []
    rc = cw.watch(procs, stop, writer, True, sleep=sleep, clock=lambda: float(w.t), drain_timeout=0.01,
                  shutdown_timeout=0.01, respawn=respawn, recovery=rec, log=lines.append)
    assert rc == 0 and calls["n"] == 2 and rec.cams["camA"]["restarts"] == 1
    assert rec.cams["camA"]["policy"].total_failures == 2                  # çökme + başlatılamama
    assert any("başlatılamadı (OSError)" in ln for ln in lines) and "spawn başarısız" not in " ".join(lines)


# ---------------------------------------------------------------- durdurma ve eski davranış
def test_stop_request_during_backoff_cancels_restart(sup):
    writer, stop_file = sup
    rc, w, *_ = run({"camA": [(1, 1), None], "camB": [None]}, cfg=_cfg(backoff_base_sec=50), state=writer,
                    on_tick=_stop_at(4, stop_file))
    assert rc == 0 and w.spawned["camA"] == 1


def test_recovery_disabled_keeps_faz05_failfast(sup):
    writer, _ = sup
    rc, w, procs, rec, lines = run({"camA": [(2, 1)], "camB": [None]}, state=writer, recovery=False)
    assert rc == rs.EXIT_WORKER_FAILED and rec is None and w.spawned == {"camA": 1, "camB": 1}
    assert any("dedektör yeniden başlatılacak" in ln for ln in lines)


def test_unsupervised_run_never_restarts(tmp_path, monkeypatch):
    monkeypatch.delenv("PPE_SUPERVISOR_SESSION", raising=False)
    monkeypatch.delenv("PPE_STOP_FILE", raising=False)
    rc, w, *_ = run({"camA": [(2, 1)], "camB": [(5, 0)]}, supervised=False, recovery=False)
    assert rc == rs.EXIT_WORKER_FAILED and w.spawned == {"camA": 1, "camB": 1}


def test_camera_restart_enabled_only_under_supervisor_and_flag(monkeypatch):
    monkeypatch.delenv("PPE_SUPERVISOR_SESSION", raising=False)
    monkeypatch.setenv("PPE_CAMERA_RESTART", "1")
    assert not cw.camera_restart_enabled()
    monkeypatch.setenv("PPE_SUPERVISOR_SESSION", "s")
    assert cw.camera_restart_enabled()
    monkeypatch.setenv("PPE_CAMERA_RESTART", "0")
    assert not cw.camera_restart_enabled()


def test_recovery_config_from_env():
    c = cw.RecoveryConfig.from_env({"CAMERA_RECOVERY_BREAKER_FAILURES": "7", "CAMERA_RECOVERY_MIN_AVAILABLE_MB": "900"})
    assert c.breaker_failures == 7 and c.min_available_mb == 900.0 and c.backoff_base_sec == 10.0
    d0 = cw.RecoveryConfig()
    # tek kamera yeniden başlatması sıcak döngü değil; en kötü durumda sınırlı sayıda başlatma
    assert d0.backoff_base_sec >= 5 and d0.breaker_max_trips >= 1 and d0.min_available_mb > 0


def test_detector_watch_wrapper_passes_recovery(sup, monkeypatch):
    monkeypatch.setattr(d, "DRAIN_TIMEOUT", 0.01)
    monkeypatch.setattr(d, "SEND_TIMEOUT", 0.01)
    monkeypatch.setenv("OUTBOX_DIR", str(Path(sup[0].path).parent / "ob"))
    writer, stop_file = sup
    stop = threading.Event()
    w = World({"camA": [(1, 1), None], "camB": [None]}, stop)
    procs = {c: w.make(c) for c in ("camA", "camB")}

    def sleep(_):
        w.t += 1
        if w.t == 8:
            stop_file.write_text("x")
        for p in procs.values():
            p.tick(w.t)
    rc = d._watch(procs, stop, writer, True, sleep=sleep, respawn=w.make,
                  recovery=cw.CameraRecovery(_cfg()), clock=lambda: float(w.t))
    assert rc == 0 and w.spawned == {"camA": 2, "camB": 1}
    m = rs.read_json(writer.path)
    assert m["workers"]["camA"]["health_file"].endswith("camA.health.json") and m["workers"]["camA"]["restarts"] == 1


# ---------------------------------------------------------------- dedektör girişi: kamera kilidi
def test_stream_worker_refuses_camera_held_by_another_detector_before_outbox_or_model(tmp_path, monkeypatch):
    monkeypatch.setenv("PPE_CAMERA_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("CAMERA_LOCK_WAIT_SEC", "0.2")
    holder = subprocess.Popen([sys.executable, str(Path(cl.__file__)), "camX", "videos/a.mp4", d.DASHBOARD_URL],
                              cwd=Path(cl.__file__).parent, env=dict(__import__("os").environ),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        opened = []
        monkeypatch.setattr(d, "YOLO", lambda p: opened.append("model"))
        monkeypatch.setattr(d.telemetry.CameraTelemetry, "set_output", lambda self, p: opened.append("health"))
        monkeypatch.setattr(d, "_make_sender", lambda cid, name: opened.append("outbox"))
        with pytest.raises(SystemExit) as ex:
            d.stream_worker("camX", "Kule", "videos/a.mp4", 0, threading.Event())
        assert ex.value.code == rs.EXIT_CONFLICT and opened == []
    finally:
        holder.stdin.close()
        holder.wait(10)
        holder.stdout.close()
    # sahip çıktı -> aynı kamera artık açılır ve süreç içi çıkışta kilit bırakılır
    assert _stream_worker(monkeypatch, yolo=lambda p: (_ for _ in ()).throw(FileNotFoundError("x"))) == rs.EXIT_MODEL
    lk = cl.CameraLock("camX", "videos/a.mp4", d.DASHBOARD_URL)
    assert lk.try_acquire()
    lk.release()


def test_main_rejects_same_physical_camera_twice_without_starting_workers(monkeypatch):
    monkeypatch.setattr(d, "parse_sources", lambda: [("camA", "A", "rtsp://u:p@10.0.0.7/s"),
                                                     ("camB", "B", "rtsp://10.0.0.7:554/s")])
    monkeypatch.setattr(d.mp, "get_context", lambda *_: pytest.fail("kamera süreci başlatılmamalıydı"))
    assert d.main() == rs.EXIT_CONFIG
