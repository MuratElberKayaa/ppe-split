"""FAZ 05-B uçtan uca, GERÇEK süreçlerle (supervisor + sahte dedektör GERÇEK camwatch.watch/camlock kodunu çalıştırır;
YOLO/torch yok):
  - Tek kamera işçisi çökünce yalnız o kamera yeniden başlar: dedektör ve diğer kamera aynı PID'le kesintisiz
    sağlıklı kalır; yeni işçi supervisor'ın Job Object'indedir.
  - Kamera devre kesicisi -> kamera 'failed' (restart_storm), diğer kamera sürer, dedektör yeniden başlatılmaz.
  - Sistemik hata (iki kamera kısa sürede) -> tüm dedektör yeniden başlatma (FAZ 05 yolu).
  - Kamera bazlı kurtarma kapalı -> FAZ 05 fail-fast aynen.
  - Kamera düzeyi bellek kapısı görünür ve kaldırılmaz.
  - §5 senaryosu: iki dedektör farklı OUTBOX_DIR ile aynı kamerayı (farklı ad + farklı parola) başlatır -> ikincisi
    reddedilir (outbox açılmaz); ilki çöker, OS kilidi bırakır, kamera yeniden başlar, bekleyen olaylar aynı
    kimlik/gövde (snapshot dahil) ile teslim edilir, mükerrer yok; ilki durunca ikincisi kamerayı alabilir."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import runstate as rs
from supervisor import Supervisor
from tests.conftest import wait_until
from tests.test_supervisor_outbox import FakeDashboard
from tests.test_supervisor_process import FAKE, Running, _all_gone, _procs, fake_env, make_cfg, running  # noqa: F401

DET = Path(__file__).resolve().parents[1]


@pytest.fixture
def rec_env(monkeypatch, tmp_path):
    vals = {"BACKOFF_BASE_SEC": "0.3", "BACKOFF_MAX_SEC": "0.6", "BACKOFF_JITTER": "0", "BREAKER_FAILURES": "50",
            "BREAKER_WINDOW_SEC": "60", "BREAKER_COOLDOWN_SEC": "1.0", "BREAKER_MAX_TRIPS": "1",
            "RESOURCE_BACKOFF_MIN_SEC": "0.3", "MIN_AVAILABLE_MB": "0", "MEMORY_RECHECK_SEC": "0.3",
            "SYSTEMIC_FAILURES": "2", "SYSTEMIC_WINDOW_SEC": "5", "STABLE_SEC": "600"}
    for k, v in vals.items():
        monkeypatch.setenv(f"CAMERA_RECOVERY_{k}", v)
    monkeypatch.setenv("PPE_CAMERA_LOCK_DIR", str(tmp_path / "camlocks"))

    def set_(**kw):
        for k, v in kw.items():
            monkeypatch.setenv(f"CAMERA_RECOVERY_{k.upper()}", str(v))
    return set_


def _worker_pids(sd: Path, cid: str) -> list[int]:
    p = sd / f"worker_pids_{cid}.txt"
    return [int(x.split(":")[1]) for x in p.read_text().split()] if p.exists() else []


def _cam(r, cid):
    return (r.sup.last_eval.get("cameras") or {}).get(cid) or {}


class Sampler:
    """Supervisor'ın sağlık değerlendirmesini her turda kaydeder (kesinti var mı?)."""

    def __init__(self, r, cid):
        self.r, self.cid, self.samples, self._stop = r, cid, [], threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while not self._stop.is_set():
            c = _cam(self.r, self.cid)
            self.samples.append((time.monotonic(), c.get("health"), c.get("pid")))
            time.sleep(0.02)

    def stop(self):
        self._stop.set()
        self.t.join(5)
        return self.samples


# ---------------------------------------------------------------- kamera bazlı yeniden başlatma
def test_camera_crash_restarts_only_that_camera_others_uninterrupted(tmp_path, fake_env, running, rec_env):
    fake_env({"watch": "real", "cams": ["camA", "camB"], "workers": {"camA": [{"worker_exit_after": 2.5}, {}]}})
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: _cam(r, "camB").get("health") == "healthy"
                      and _cam(r, "camA").get("health") == "healthy", 15), r.sup.last_eval
    det_pid = r.sup.child.pid
    sb = Sampler(r, "camB")
    assert wait_until(lambda: len(_worker_pids(fake_env.dir, "camA")) == 2, 15)
    t_crash = time.monotonic()
    assert wait_until(lambda: _cam(r, "camA").get("health") == "healthy"
                      and _cam(r, "camA").get("pid") == _worker_pids(fake_env.dir, "camA")[1], 15), r.sup.last_eval
    recovered_sec = time.monotonic() - t_crash
    time.sleep(1.0)
    samples = sb.stop()
    # dedektör ve camB hiç yeniden başlatılmadı, camB her örnekte sağlıklı ve aynı PID
    assert r.sup.starts == 1 and r.sup.child.pid == det_pid and not r.events("detector_exit")
    assert len(_worker_pids(fake_env.dir, "camB")) == 1
    assert {h for _, h, _ in samples} == {"healthy"} and len({p for *_, p in samples}) == 1, samples[:5]
    new_a = _worker_pids(fake_env.dir, "camA")[1]
    if os.name == "nt":
        assert new_a in r.sup.child.members()                           # yeni işçi de Job Object'te (sahiplik)
    st = rs.read_json(r.sup.paths["status"], retries=20)
    a = st["cameras"]["camA"]
    assert a["recovery"]["restarts"] == 1 and a["recovery"]["last_exit"]["class"] == "crash"
    assert a["recovery"]["breaker"]["state"] == "closed" and a["pid"] == new_a
    assert st["health"]["overall"] == "healthy" and st["detector"]["restarts"] == 0
    tree = _procs(r.sup.child.members())
    assert r.stop() == 0
    assert _all_gone(tree)
    assert recovered_sec < 10, recovered_sec
    (tmp_path / "recovered_sec.txt").write_text(f"{recovered_sec:.2f}")


def test_camera_breaker_fails_camera_but_keeps_others_and_detector(tmp_path, fake_env, running, rec_env):
    rec_env(breaker_failures=2, breaker_max_trips=1, breaker_cooldown_sec=1.0, systemic_failures=0)
    fake_env({"watch": "real", "cams": ["camA", "camB"], "workers": {"camA": [{"worker_exit_after": 0.4}]}})
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: _cam(r, "camA").get("state") == "failed", 30), r.sup.last_eval
    n = len(_worker_pids(fake_env.dir, "camA"))
    time.sleep(2.0)
    assert len(_worker_pids(fake_env.dir, "camA")) == n == 3                # 2 çökme + 1 yarı açık deneme, sonra yok
    assert r.sup.starts == 1 and len(_worker_pids(fake_env.dir, "camB")) == 1
    st = rs.read_json(r.sup.paths["status"], retries=20)
    assert st["cameras"]["camA"]["reason"] == "restart_storm" and st["cameras"]["camA"]["health"] == "fatal"
    assert st["cameras"]["camB"]["health"] == "healthy"
    assert st["health"]["overall"] == "degraded" and st["application"]["state"] == "critical"
    assert st["last_critical"]["reason"].startswith("camA:failed")
    assert r.stop() == 0


def test_systemic_camera_failures_escalate_to_whole_detector_restart(tmp_path, fake_env, running, rec_env):
    fake_env({"watch": "real", "cams": ["camA", "camB"],
              "workers": {"camA": [{"worker_exit_after": 1.0}, {}], "camB": [{"worker_exit_after": 1.3}, {}]}})
    r = running(make_cfg(tmp_path))
    assert wait_until(lambda: r.sup.starts == 2 and _cam(r, "camB").get("health") == "healthy", 20), r.sup.last_eval
    ex = r.events("detector_exit")[0]
    assert ex["code"] == rs.EXIT_WORKER_FAILED and ex["class"] == "crash"
    assert r.stop() == 0


def test_camera_restart_disabled_keeps_failfast(tmp_path, fake_env, running, rec_env):
    fake_env({"watch": "real", "cams": ["camA", "camB"], "workers": {"camA": [{"worker_exit_after": 1.0}, {}]}})
    r = running(make_cfg(tmp_path, camera_restart=False))
    assert wait_until(lambda: r.sup.starts == 2 and _cam(r, "camA").get("health") == "healthy", 20)
    assert r.events("detector_exit")[0]["reason"] == "camera_worker_failed"
    assert len(_worker_pids(fake_env.dir, "camB")) == 2                     # camB de yeniden başladı (eski davranış)
    assert r.stop() == 0


def test_camera_memory_gate_is_visible_and_not_bypassed(tmp_path, fake_env, running, rec_env):
    rec_env(min_available_mb=1000, memory_recheck_sec=0.4)
    fake_env({"watch": "real", "cams": ["camA", "camB"], "camera_mem_probe_mb": [100, 100, 100, 8000],
              "workers": {"camA": [{"worker_exit_after": 1.5, "worker_exit_code": rs.EXIT_RESOURCE}, {}]}})
    r = running(make_cfg(tmp_path))
    seen = []
    assert wait_until(lambda: seen.append((_cam(r, "camA").get("recovery") or {}).get("memory_blocked")) or
                      any(seen), 20, step=0.02), r.sup.last_eval
    assert len(_worker_pids(fake_env.dir, "camA")) == 1                     # kapı kapalıyken başlatılmadı
    blocked = rs.read_json(r.sup.paths["status"], retries=20)
    assert wait_until(lambda: _cam(r, "camA").get("health") == "healthy" and
                      len(_worker_pids(fake_env.dir, "camA")) == 2, 20)
    assert r.sup.starts == 1
    if blocked["cameras"]["camA"].get("recovery", {}).get("memory_blocked"):
        mem = blocked["cameras"]["camA"]["recovery"]["memory"]
        assert mem["required_mb"] == 1000 and mem["available_mb"] == 100
    assert r.stop() == 0


# ---------------------------------------------------------------- §5: iki dedektör, aynı kamera, outbox bütünlüğü
def _cli_env(tmp_path, name, plan, dash_url, lock_dir):
    sd, ob = tmp_path / f"state_{name}", tmp_path / f"outbox_{name}"
    sd.mkdir(exist_ok=True)
    env = dict(os.environ, FAKE_STATE_DIR=str(sd), OUTBOX_DIR=str(ob), FAKE_PLAN=json.dumps(plan),
               FAKE_DASHBOARD_URL=dash_url, PPE_CAMERA_LOCK_DIR=str(lock_dir), FAKE_MAX_LIFETIME="90",
               PYTHONIOENCODING="utf-8")
    return env, sd, ob


def _cli(run_dir, *args, env, timeout=60):
    return subprocess.run([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(run_dir), *args], cwd=DET,
                          env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


CLI_RUN = ["run", "--python", sys.executable, "--entry", str(FAKE), "--min-available-mb", "0", "--poll-sec", "0.05",
           "--status-every-sec", "0.1", "--startup-grace-sec", "1.5", "--graceful-timeout-sec", "4"]


def test_two_detectors_same_camera_different_outbox_no_loss_no_duplicates(tmp_path, monkeypatch, rec_env):
    dash = FakeDashboard()
    lock_dir = tmp_path / "camlocks"
    pw1, pw2 = "Kam3raSifre1", "Bask4Sifre2"
    try:
        # ---- dedektör 1 (supervisor S1, ob1): camA = rtsp://admin:pw1@10.0.0.7/s1 + camB; camA 25 olay üretir
        plan1 = [{"watch": "real", "cams": ["camA", "camB"], "camlock": True, "crash_on_file": True,
                  "sources": {"camA": f"rtsp://admin:{pw1}@10.0.0.7/s1", "camB": "rtsp://10.0.0.8/s2"},
                  "workers": {"camA": [{"outbox": {"emit": 25, "send_timeout": 0.5}},
                                       {"outbox": {"send_timeout": 0.5}}]}}]
        env1, sd1, ob1 = _cli_env(tmp_path, "d1", plan1, dash.url, lock_dir)
        for k in ("FAKE_STATE_DIR", "OUTBOX_DIR", "FAKE_PLAN", "FAKE_DASHBOARD_URL", "FAKE_MAX_LIFETIME"):
            monkeypatch.setenv(k, env1[k])
        r1 = Running(Supervisor(make_cfg(tmp_path, run_dir=tmp_path / "run1")))
        try:
            assert wait_until(lambda: list(sd1.glob("emitted_camA_*.json")) and dash.requests >= 1, 20)
            emitted = {e["event_id"]: e for e in json.loads(next(sd1.glob("emitted_camA_*.json")).read_text())}
            # dashboard kapalı (503): kamera hattı çalışıyor ama teslim geri çekilmede -> doğru etiket 'degraded'
            assert wait_until(lambda: _cam(r1, "camA").get("state") == "ok"
                              and _cam(r1, "camA").get("health") == "degraded", 15), _cam(r1, "camA")
            assert "delivery_backoff" in _cam(r1, "camA")["flags"]
            det1, a1 = r1.sup.child.pid, _worker_pids(sd1, "camA")

            # ---- 1-2. dedektör 2 (S2, ob2): AYNI kamera, farklı ad + farklı parola + açık port -> reddedilir
            plan2 = [{"watch": "real", "cams": ["kapi1"], "camlock": True, "camlock_wait": 0.5,
                      "sources": {"kapi1": f"rtsp://viewer:{pw2}@10.0.0.7:554/s1/"}}]
            env2, sd2, ob2 = _cli_env(tmp_path, "d2", plan2, dash.url, lock_dir)
            p2 = subprocess.Popen([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp_path / "run2"),
                                   *CLI_RUN], cwd=DET, env=env2, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", errors="replace")
            try:
                assert wait_until(lambda: ((rs.read_json(tmp_path / "run2" / "supervisor.status.json", retries=20)
                                            or {}).get("supervisor") or {}).get("state") == "fatal", 30)
                st2 = rs.read_json(tmp_path / "run2" / "supervisor.status.json", retries=20)
                assert st2["supervisor"]["reason"] == "instance_conflict" and st2["health"]["overall"] == "fatal"
                assert not (ob2 / "kapi1.sqlite3").exists() and not (ob2 / "kapi1.health.json").exists()
                assert r1.sup.child.pid == det1 and _worker_pids(sd1, "camA") == a1   # 1. dedektör etkilenmedi
                assert _cam(r1, "camA").get("state") == "ok" and _cam(r1, "camB").get("health") == "healthy"

                # ---- 3-4. dedektör 1 beklenmedik biçimde çöker; OS kilitleri bırakır; supervisor yeniden başlatır
                (sd1 / "crash_now").write_text("x")
                assert wait_until(lambda: r1.sup.starts == 2 and len(_worker_pids(sd1, "camA")) == 2, 20)
                new_a = _worker_pids(sd1, "camA")[1]
                assert wait_until(lambda: (sd1 / f"lock_ok_camA_{new_a}").exists(), 15)   # 5. kamera yeniden başladı
                # ---- 6-8. bekleyen olaylar korunur, aynı kimlik + gövde (snapshot) ile teslim, mükerrer yok
                with dash.lock:
                    dash.mode = "ok"
                assert wait_until(lambda: len(dash.stored) == 25, 30), len(dash.stored)
                assert wait_until(lambda: (_cam(r1, "camA").get("delivery") or {}).get("pending") == 0, 20)
                assert set(dash.stored) == set(emitted)
                for eid, ev in dash.stored.items():
                    assert ev == emitted[eid]                                # snapshot_b64 dahil gövde birebir
                assert set(dash.received) <= set(emitted)
                # ---- 1. dedektör durur -> 2. dedektör aynı kamerayı artık alabilir (meşru devir)
                assert r1.stop() == 0
                assert _cli(tmp_path / "run2", "stop", env=env2).returncode == 0
                p2.communicate(timeout=30)
            finally:
                if p2.poll() is None:
                    p2.kill()
                    p2.wait(10)
            p3 = subprocess.Popen([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp_path / "run2"),
                                   *CLI_RUN], cwd=DET, env=env2, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", errors="replace")
            try:
                assert wait_until(lambda: (rs.read_json(tmp_path / "run2" / "supervisor.status.json", retries=20)
                                           or {}).get("health", {}).get("overall") == "healthy", 30)
                st = _cli(tmp_path / "run2", "status", env=env2)
                assert "[kapi1] ok" in st.stdout and "HEALTHY" in st.stdout
                assert _cli(tmp_path / "run2", "stop", env=env2).returncode == 0
                out3, _ = p3.communicate(timeout=30)
            finally:
                if p3.poll() is None:
                    p3.kill()
                    p3.wait(10)
            assert len(dash.stored) == 25                                    # 2. dedektör mükerrer üretmedi
        finally:
            if r1.t.is_alive():
                r1.stop()
        # ---- gizli bilgi: kilit klasörü, durum ve olay dosyaları
        blob = " ".join(p.name for p in lock_dir.iterdir())
        blob += " ".join(p.read_text(encoding="utf-8", errors="replace") for p in lock_dir.glob("*.json"))
        for rd in (tmp_path / "run1", tmp_path / "run2"):
            for name in ("supervisor.status.json", "supervisor.events.jsonl"):
                blob += (rd / name).read_text(encoding="utf-8")
        blob += out3 + st.stdout
        for secret in (pw1, pw2, "admin:", "viewer:", "10.0.0.7"):
            assert secret not in blob
    finally:
        dash.close()
