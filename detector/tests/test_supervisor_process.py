"""FAZ 05 supervisor: GERÇEK alt süreçlerle (sahte dedektör + kamera 'worker' torunları; YOLO/torch yok).
Kapsam: normal başlat/durdur, beklenmedik çıkış ve yeniden başlatma, hızlı ardışık çökme + devre kesici, fatal
kodlar (yapılandırma / eksik model / outbox / ikinci örnek), bellek kapısı, ana döngü ve kamera hattı donması,
kamera kopmasının arıza sayılmaması, kullanıcı durdurması, ağaç temizliği (yetim dahil), ikinci supervisor'ın reddi,
eski oturum durumunun taşınmaması, gizli bilgi sızmaması, başka süreçlere dokunulmaması, tekrarlı yeniden başlatmada
kaynak sızıntısı olmaması."""
import gc
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

import runstate as rs
from supervisor import Config, Supervisor
from tests.conftest import wait_until

DET = Path(__file__).resolve().parents[1]
FAKE = DET / "tests" / "fake_detector.py"


def make_cfg(tmp_path, **kw) -> Config:
    c = Config(detector_dir=DET, python=Path(sys.executable), entry=FAKE, run_dir=tmp_path / "run",
               poll_sec=0.05, status_every_sec=0.1, graceful_timeout_sec=4.0, backoff_base_sec=0.1,
               backoff_max_sec=0.4, backoff_jitter=0.0, stable_sec=60.0, breaker_failures=50,
               breaker_window_sec=60.0, breaker_cooldown_sec=1.0, breaker_max_trips=1,
               resource_backoff_min_sec=0.6, min_available_mb=0, memory_recheck_sec=0.2, startup_grace_sec=1.5,
               manifest_stale_sec=1.5, health_stale_sec=1.5, hang_sec=2.0, camera_down_critical_sec=60.0,
               fatal_reminder_sec=999)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setenv("FAKE_STATE_DIR", str(sd))
    monkeypatch.setenv("OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setenv("FAKE_MAX_LIFETIME", "40")

    def plan(*items):
        monkeypatch.setenv("FAKE_PLAN", json.dumps(list(items)))
    plan({})
    plan.dir = sd
    return plan


class Running:
    """Supervisor'ı ayrı thread'de çalıştırır; test bitince (başarısız olsa bile) durdurulur."""

    def __init__(self, sup: Supervisor):
        self.sup, self.rc, self.lines = sup, None, []
        sup._out = self.lines.append
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        self.rc = self.sup.run()

    def stop(self, timeout=30.0):
        self.sup.request_stop()
        self.t.join(timeout)
        assert not self.t.is_alive(), "supervisor durmadı"
        return self.rc

    def events(self, name=None):
        return [e for e in self.sup.history if name is None or e["event"] == name]


@pytest.fixture
def running():
    started = []

    def start(cfg, **kw):
        r = Running(Supervisor(cfg, **kw))
        started.append(r)
        return r
    yield start
    for r in started:
        if r.t.is_alive():
            r.stop()


def _procs(pids):
    out = []
    for pid in pids:
        try:
            out.append(psutil.Process(pid))
        except psutil.Error:
            pass
    return out


def _tree(r: Running):
    ch = r.sup.child
    return _procs(ch.members()) if ch is not None else []


def _running(p) -> bool:
    try:
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _all_gone(procs, timeout=10.0):
    return wait_until(lambda: not any(_running(p) for p in procs), timeout)


def _status_ok(r):
    st = rs.read_json(r.sup.paths["status"], retries=20) or {}
    return (st.get("application") or {}).get("state") == "ok"


def _app_ok(r):
    return r.sup.last_eval.get("state") == "ok"


# ---------------------------------------------------------------- normal yaşam döngüsü
def test_normal_start_healthy_then_user_stop_without_restart(tmp_path, fake_env, running):
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: _app_ok(r), 15), r.sup.last_eval
    assert wait_until(lambda: len(_tree(r)) >= 3, 5)                     # ana (+venv başlatıcı) + 2 kamera, hepsi job'da
    tree = _tree(r)
    env0 = json.loads((fake_env.dir / "env_0.json").read_text())
    if os.name == "nt":
        assert env0["in_job"] is True                                    # Job Object sahipliği çocukta doğrulandı
    assert wait_until(lambda: _status_ok(r), 5)
    st = rs.read_json(r.sup.paths["status"], retries=20)
    assert st["supervisor"]["state"] == "running" and st["detector"]["pid"] == r.sup.child.pid
    assert set(st["cameras"]) == {"camA", "camB"} and st["application"]["main_loop"]["state"] == "running"
    assert all(c["state"] == "ok" and c["last_inference_at"] for c in st["cameras"].values())
    assert r.stop() == 0
    assert r.sup.starts == 1 and r.sup.restarts == 0 and r.sup.state == "stopped"
    assert r.sup.last_exit["class"] == "stopped" and r.sup.last_exit["forced"] is False
    assert _all_gone(tree)
    assert not r.sup.paths["stop"].exists()
    assert not rs.InstanceLock(r.sup.paths["lock"]).held_by_other()     # kilit bırakıldı


def test_unexpected_exit_is_detected_and_restarted_and_orphans_cleaned(tmp_path, fake_env, running):
    fake_env({"crash_after": 0.6}, {})
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: r.sup.starts >= 1 and len(_tree(r)) >= 3, 10)
    first_tree = _tree(r)
    assert wait_until(lambda: r.sup.starts == 2 and _app_ok(r), 15), r.sup.last_eval
    ex = r.events("detector_exit")[0]
    assert ex["class"] == "crash" and ex["reason"] == "exit_1"
    assert ex["leftover_processes"] >= 1                                 # ana süreç öldü, kamera süreçleri yetim kaldı
    assert _all_gone(first_tree)                                         # ...ve job ile temizlendi
    assert r.events("restart_scheduled") and r.sup.restarts == 1
    st = rs.read_json(r.sup.paths["status"], retries=20)
    assert st["detector"]["restarts"] == 1 and st["detector"]["last_restart_at"]
    assert st["detector"]["last_exit"]["class"] == "crash"
    assert r.stop() == 0


def test_rapid_crashes_open_circuit_then_half_open_then_fatal(tmp_path, fake_env, running):
    fake_env({"crash_after": 0.05})
    r = running(make_cfg(tmp_path, breaker_failures=3, breaker_max_trips=1, breaker_cooldown_sec=1.0))
    assert wait_until(lambda: r.sup.state == "fatal", 30), r.sup.state
    assert r.sup.reason == "restart_storm" and r.sup.starts == 4         # 3 deneme + 1 yarı açık deneme
    assert r.events("circuit_open") and r.events("fatal")
    n = r.sup.starts
    time.sleep(1.5)
    assert r.sup.starts == n and r.sup.child is None                     # sonsuz döngü yok
    st = rs.read_json(r.sup.paths["status"], retries=20)
    assert st["supervisor"]["state"] == "fatal" and st["application"]["state"] == "critical"
    assert st["last_critical"]["reason"].startswith("fatal:")
    assert any("KRİTİK" in ln for ln in r.lines)                         # sessiz değil
    assert r.stop() == 0


@pytest.mark.parametrize("code,reason", [(2, "config_invalid"), (3, "model_unavailable"), (4, "outbox_unavailable"),
                                         (5, "instance_conflict")],
                         ids=["bad_config", "missing_model", "outbox_corrupt", "second_detector"])
def test_fatal_exit_is_not_restarted(tmp_path, fake_env, running, code, reason):
    fake_env({"exit_code": code})
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: r.sup.state == "fatal", 10)
    time.sleep(0.5)
    assert r.sup.starts == 1 and r.sup.reason == reason
    assert rs.read_json(r.sup.paths["status"], retries=20)["application"]["state"] == "critical"
    assert r.stop() == 0


def test_missing_python_interpreter_is_fatal_preflight(tmp_path, fake_env):
    sup = Supervisor(make_cfg(tmp_path, python=tmp_path / "yok" / "python.exe"), out=lambda s: None)
    assert sup.run() == rs.EXIT_CONFIG and sup.state == "fatal" and sup.reason == "python_not_found"
    assert sup.starts == 0


def test_resource_exit_waits_longer_and_memory_gate_blocks_start(tmp_path, fake_env, running):
    fake_env({"exit_code": 6}, {})
    mem = {"n": 0}

    def probe():                                                         # ilk 3 kontrol: bellek yetersiz
        mem["n"] += 1
        return 100 * 1024 * 1024 if mem["n"] <= 3 else 8 * 1024 ** 3
    r = running(make_cfg(tmp_path, min_available_mb=1024), mem_probe=probe)
    assert wait_until(lambda: r.events("memory_wait"), 5)
    assert r.sup.starts == 0 and r.sup.state == "waiting_memory"
    assert wait_until(lambda: r.sup.starts == 2 and _app_ok(r), 20)
    sched = r.events("restart_scheduled")[0]
    assert r.events("detector_exit")[0]["class"] == "resource" and sched["delay_sec"] >= 0.6
    assert r.stop() == 0


# ---------------------------------------------------------------- donma / sağlık
def test_main_loop_hang_is_detected_and_force_restarted(tmp_path, fake_env, running):
    fake_env({"hang_main_after": 0.5}, {})
    r = running(make_cfg(tmp_path, graceful_timeout_sec=1.0))
    assert wait_until(lambda: r.sup.starts == 2 and _app_ok(r), 25), r.sup.last_eval
    hang = r.events("hang_detected")[0]
    assert hang["reason"] == "main_loop_unresponsive"
    ex = r.events("detector_exit")[0]
    assert ex["class"] == "hang" and ex["forced"] is True                # donmuş süreç kapanmadı -> job sonlandırdı
    assert r.stop() == 0


@pytest.mark.parametrize("mode,state", [("stall_after:0.3", "hung"), ("freeze_after:0.3", "unresponsive")])
def test_camera_pipeline_hang_is_detected_and_restarted(tmp_path, fake_env, running, mode, state):
    fake_env({"cams": ["camA"], "worker_mode": mode}, {"cams": ["camA"]})
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: r.sup.starts == 2, 20), r.sup.last_eval
    assert r.events("hang_detected")[0]["reason"] == f"camA:{state}"
    assert r.events("detector_exit")[0]["class"] == "hang"
    assert wait_until(lambda: _app_ok(r), 10)
    assert r.stop() == 0


def test_camera_disconnect_does_not_restart_detector(tmp_path, fake_env, running):
    fake_env({"cams": ["camA"], "worker_mode": "disconnect"})
    r = running(make_cfg(tmp_path))
    time.sleep(5.0)                                                      # hang_sec (2) ve health_stale (1.5) çok üstü
    assert r.sup.starts == 1 and not r.events("hang_detected")
    ev = r.sup.last_eval
    assert ev["cameras"]["camA"]["state"] == "camera_unavailable" and ev["state"] == "degraded"
    assert r.stop() == 0


def test_hang_with_restart_disabled_is_reported_not_restarted(tmp_path, fake_env, running):
    fake_env({"cams": ["camA"], "worker_mode": "stall_after:0.2"})
    r = running(make_cfg(tmp_path, restart_on_hang=False))
    assert wait_until(lambda: r.sup.last_eval.get("state") == "critical", 10)
    time.sleep(1.0)
    assert r.sup.starts == 1
    st = rs.read_json(r.sup.paths["status"], retries=20)
    assert st["application"]["state"] == "critical" and st["cameras"]["camA"]["state"] == "hung"
    assert r.stop() == 0


def test_worker_crash_failfast_restarts_whole_detector(tmp_path, fake_env, running):
    fake_env({"cams": ["camA", "camB"], "worker_exit_after": 0.5}, {})
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: r.sup.starts == 2 and _app_ok(r), 15)
    ex = r.events("detector_exit")[0]
    assert ex["code"] == rs.EXIT_WORKER_FAILED and ex["reason"] == "camera_worker_failed"
    assert r.stop() == 0


# ---------------------------------------------------------------- durdurma ve temizlik
def test_stop_of_unresponsive_detector_kills_whole_tree(tmp_path, fake_env, running):
    fake_env({"ignore_stop": True})
    r = running(make_cfg(tmp_path, graceful_timeout_sec=1.0))
    assert wait_until(lambda: len(_tree(r)) >= 3, 10)
    tree = _tree(r)
    assert r.stop() == 0
    assert r.sup.last_exit["forced"] is True and r.sup.starts == 1      # durdurma yeniden başlatma tetiklemedi
    assert _all_gone(tree)


def test_supervisor_death_kills_detector_tree_no_orphans(tmp_path, fake_env):
    """Supervisor ani ölürse (Görev Yöneticisi, çökme) job kapanır ve OS dedektör ağacını sonlandırır."""
    if os.name != "nt":
        pytest.skip("Job Object davranışı (POSIX'te oturum grubu; macOS'ta ayrıca doğrulanmalı)")
    env = dict(os.environ)
    p = subprocess.Popen([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp_path / "run"), "run",
                          "--python", sys.executable, "--entry", str(FAKE), "--min-available-mb", "0",
                          "--poll-sec", "0.05"], cwd=DET, env=env, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    sp = psutil.Process(p.pid)
    assert wait_until(lambda: len(sp.children(recursive=True)) >= 3, 15)
    tree = sp.children(recursive=True)
    p.kill()                                                             # TerminateProcess: supervisor'a temizlik şansı yok
    p.wait(10)
    assert _all_gone(tree)


def test_cli_run_second_instance_status_and_stop(tmp_path, fake_env):
    run_dir = tmp_path / "run"
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    base = [sys.executable, str(DET / "supervisor.py"), "--run-dir", str(run_dir)]
    run_args = ["run", "--python", sys.executable, "--entry", str(FAKE), "--min-available-mb", "0", "--poll-sec",
                "0.05", "--status-every-sec", "0.1", "--startup-grace-sec", "1.5"]
    secret = "S3cr3tCliPw"

    def cli(*args, timeout=40):
        return subprocess.run(base + list(args), cwd=DET, env=env, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    p = subprocess.Popen(base + run_args + ["--", f"[camA]Kapı=rtsp://admin:{secret}@10.0.0.9/s"], cwd=DET, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace")
    try:
        assert wait_until(lambda: ((rs.read_json(run_dir / "supervisor.status.json", retries=20) or {}).get("application")
                                   or {}).get("state") == "ok", 30)
        second = cli(*run_args)
        assert second.returncode == rs.EXIT_CONFLICT and "başka bir supervisor" in second.stdout
        st = cli("status")
        assert st.returncode == 0 and "Supervisor : running" in st.stdout and "[camA] ok" in st.stdout
        js = json.loads(cli("status", "--json").stdout)
        assert js["supervisor_alive"] is True and js["detector"]["restarts"] == 0
        stop = cli("stop", "--timeout", "40", timeout=60)
        assert stop.returncode == 0 and "Durduruldu" in stop.stdout
        out, _ = p.communicate(timeout=30)
        assert p.returncode == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(10)
    after = cli("status")
    assert "ÇALIŞMIYOR" in after.stdout and "stopped" in after.stdout
    assert cli("stop").stdout.startswith("Supervisor çalışmıyor")
    env0 = json.loads((fake_env.dir / "env_0.json").read_text())
    assert env0["argv"] == [f"[camA]Kapı=rtsp://admin:{secret}@10.0.0.9/s"]   # argüman dedektöre ulaştı
    for text in (out, second.stdout, st.stdout, json.dumps(js), after.stdout,
                 (run_dir / "supervisor.events.jsonl").read_text(encoding="utf-8")):
        assert secret not in text and "admin:" not in text


def test_second_supervisor_same_run_dir_is_refused(tmp_path, fake_env, running):
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: r.sup.child is not None, 10)
    pid = r.sup.child.pid
    lines = []
    second = Supervisor(make_cfg(tmp_path), out=lines.append)
    assert second.run() == rs.EXIT_CONFLICT and second.starts == 0
    assert "başka bir supervisor" in lines[0]
    assert r.sup.child is not None and r.sup.child.pid == pid and r.sup.starts == 1   # ilk örnek etkilenmedi
    assert r.stop() == 0


def test_stale_state_from_previous_session_is_not_trusted(tmp_path, fake_env, running):
    run = tmp_path / "run"
    ob = tmp_path / "outbox"
    run.mkdir()
    ob.mkdir()
    (run / "supervisor.stop").write_text("eski")                         # eski durdurma istekleri
    (run / "detector.stop").write_text("eski")
    rs.write_json_atomic(run / "detector.state.json", {"session": "eski", "detector_pid": 1, "seq": 9, "phase": "running",
                                                       "workers": {"camA": {"pid": os.getpid(), "alive": True,
                                                                            "health_file": str(ob / "camA.health.json")}}})
    rs.write_json_atomic(ob / "camA.health.json", {"camera_id": "camA", "pid": os.getpid(), "state": "connected",
                                                   "last_frame_age_sec": 0.1, "flags": []})
    fake_env({"no_manifest": True})                                      # yeni dedektör hiç manifest yazmıyor
    r = running(make_cfg(tmp_path))
    time.sleep(3.0)
    assert r.sup.child is not None and r.sup.starts == 1                 # eski stop dosyası yeni oturumu durdurmadı
    ev = r.sup.last_eval
    assert ev["state"] == "degraded" and "run_state_missing" in ev["degraded"] and not ev["cameras"]
    assert r.stop() == 0


# ---------------------------------------------------------------- güvenlik
def test_no_secrets_reach_supervisor_outputs_and_env_file_not_loaded(tmp_path, fake_env, running, monkeypatch):
    det_dir = tmp_path / "detdir"
    det_dir.mkdir()
    (det_dir / ".env").write_text("FAZ05_ENV_CANARY=dosyadan-gizli-777\n", encoding="utf-8")
    token, cam_pw = "tok-FAZ05-canary-9f8e7d", "S3cr3tCamPw"
    monkeypatch.setenv("INGEST_TOKEN", token)
    fake_env({"crash_after": 0.4}, {})
    cfg = make_cfg(tmp_path, detector_dir=det_dir, args=[f"[camA]Kapı=rtsp://admin:{cam_pw}@10.0.0.5/s"])
    r = running(cfg)
    assert wait_until(lambda: r.sup.starts == 2 and _app_ok(r), 15)
    assert r.stop() == 0
    env1 = json.loads((fake_env.dir / "env_1.json").read_text())
    assert "FAZ05_ENV_CANARY" not in env1["keys"]                        # supervisor .env okumadı / enjekte etmedi
    assert env1["argv"] == cfg.args                                      # argüman dedektöre aynen gitti
    blob = "".join(p.read_text(encoding="utf-8") for p in (r.sup.paths["status"], r.sup.paths["events"]))
    blob += "\n".join(r.lines) + json.dumps(list(r.sup.history))
    for secret in (token, cam_pw, "dosyadan-gizli-777", "admin:"):
        assert secret not in blob


def test_foreign_processes_are_never_touched(tmp_path, fake_env, running):
    """Başka bir python süreci (başka proje gibi) PID'i manifest'e yazılsa bile supervisor ona dokunmaz."""
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        fake_env({"cams": ["camA"], "fake_worker_pid": foreign.pid, "crash_after": 0.8},
                 {"cams": ["camA"], "fake_worker_pid": foreign.pid, "ignore_stop": True})
        r = running(make_cfg(tmp_path, graceful_timeout_sec=1.0))
        assert wait_until(lambda: r.sup.starts == 2, 15)
        assert r.stop() == 0
        assert r.sup.last_exit["forced"] is True
        assert foreign.poll() is None and psutil.Process(foreign.pid).is_running()
    finally:
        foreign.kill()
        foreign.wait(10)


def test_supervisor_code_never_kills_by_pid():
    """Sonlandırma yalnız job tanıtıcısı (Windows) veya kendi açtığımız oturum grubu (POSIX) ile yapılır."""
    for name in ("supervisor.py", "procutil.py", "runstate.py"):
        src = (DET / name).read_text(encoding="utf-8")
        assert "taskkill" not in src and "os.kill(" not in src and "shell=True" not in src
        assert "TerminateProcess(" not in src.replace("# TerminateProcess(handle)", "")


# ---------------------------------------------------------------- kaynak
def test_repeated_restarts_do_not_leak_handles_threads_or_processes(tmp_path, fake_env, running):
    """Isınma (ilk başlatmalardaki tek seferlik içe aktarmalar) sonrası 12 ek yeniden başlatmada tanıtıcı/thread
    büyümesi olmamalı ve her oturumun tüm süreçleri gitmiş olmalı."""
    fake_env({"cams": ["camA"], "crash_after": 0.15})
    me = psutil.Process()
    t0 = threading.active_count()
    seen = {}                    # pid -> create_time (psutil nesnesi tutulmaz: ölçülen süreçte tanıtıcı biriktirmesin)
    r = running(make_cfg(tmp_path, breaker_failures=1000, backoff_max_sec=0.1))

    def handles():
        gc.collect()
        return me.num_handles() if os.name == "nt" else me.num_fds()

    def until(n):
        def collect():
            ch = r.sup.child
            for pid in (ch.members() if ch is not None else []):
                if pid not in seen:
                    try:
                        seen[pid] = psutil.Process(pid).create_time()
                    except psutil.Error:
                        pass
            return r.sup.starts >= n and r.sup.child is None
        return wait_until(collect, 60, step=0.01)

    def still_running():
        out = []
        for pid, ct in seen.items():
            try:
                if psutil.Process(pid).create_time() == ct:      # aynı süreç (PID yeniden kullanımı değil)
                    out.append(pid)
            except psutil.Error:
                pass
        return out
    assert until(4)
    h_warm = handles()
    assert until(16)
    h_end = handles()
    assert r.stop() == 0
    assert wait_until(lambda: not still_running(), 10) and len(seen) >= 16
    assert threading.active_count() <= t0
    assert h_end - h_warm < 12, (h_warm, h_end)                          # < 1 tanıtıcı / yeniden başlatma
