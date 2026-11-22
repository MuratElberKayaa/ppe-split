"""FAZ 06-A sağlık telemetrisi kaynak ölçümü (gerçek model YOK; sahte dedektör + saf kod). Git dışı çıktı üretmez,
yalnız JSON yazdırır. Üretim dosyalarına, gerçek supervisor'a veya dashboard'a dokunmaz (geçici klasör).

    python tools/reliability/health_probe.py [--seconds 40] [--skip-process]

Ölçer:
  1. Dışa aktarım maliyeti (supervisor tarafı): health_export + JSON + atomik yazım süresi ve boyut, kamera sayısına göre.
  2. Dashboard tarafı: dosyayı okuma + ayrıştırma (poll_once), değerlendirme (build) süresi ve belge belleği.
  3. Gerçek supervisor süreci (sahte dedektör, 2 kamera) dışa aktarım AÇIK / KAPALI: supervisor RSS ve CPU süresi,
     yazım sayısı/hatası; dashboard okumazken (kopukluk) dışa aktarım klasöründe biriken dosya/bayt."""
import argparse
import importlib.util
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DET = ROOT / "detector"
sys.path.insert(0, str(DET))
import runstate  # noqa: E402
import supervisor as sv  # noqa: E402

_spec = importlib.util.spec_from_file_location("camhealth", ROOT / "dashboard" / "camhealth.py")
CH = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CH)


def q(xs):
    xs = sorted(xs)
    return {"p50": round(statistics.median(xs), 4), "p95": round(xs[int(len(xs) * 0.95) - 1], 4),
            "max": round(xs[-1], 4)}


def status_for(n: int) -> dict:
    now = time.time()
    cam = {"state": "ok", "severity": "ok", "reason": None, "pid": 1, "last_frame_age_sec": 0.2,
           "last_heartbeat_age_sec": 1.0, "flags": [], "reconnects": 0, "health": "healthy",
           "delivery": {"state": "ok", "pending": 0, "oldest_pending_age_sec": None, "dead_letters": 0,
                        "quarantine": 0, "warnings": []},
           "recovery": {"state": "running", "restarts": 1, "next_start_in_sec": None, "memory_blocked": False,
                        "breaker": {"state": "closed"},
                        "last_exit": {"class": "crash", "reason": "exit_1", "at": runstate._iso(now - 60)}}}
    return {"health": {"overall": "healthy", "reason": None, "camera_restart": True,
                       "memory_gate": {"blocked": False, "available_mb": 5000, "required_mb": 2048}},
            "supervisor": {"state": "running", "reason": None, "next_start_in_sec": None,
                           "policy": {"trips": 0, "consecutive_failures": 0, "half_open": False}},
            "detector": {"state": "running", "uptime_sec": 100.0, "starts": 1, "restarts": 0, "last_restart_at": None,
                         "last_exit": None},
            "application": {"main_loop": {"state": "running", "last_progress_age_sec": 0.3}},
            "cameras": {f"cam{i:03d}": dict(cam) for i in range(n)}, "last_critical": None}


def pure(tmp: Path) -> dict:
    out = {}
    for n in (4, 16, 64, 256):
        st = status_for(n)
        path = tmp / f"h{n}.json"
        times, size = [], 0
        for seq in range(1, 301):
            t0 = time.perf_counter()
            doc = sv.health_export(st, instance_id="ab" * 8, seq=seq, session="cd" * 8, interval_sec=2.0)
            ok = runstate.write_json_atomic(path, doc)
            times.append((time.perf_counter() - t0) * 1e3)
            assert ok
        size = path.stat().st_size
        feed = CH.SupervisorFeed(path, stale_sec=15)
        polls = []
        for _ in range(300):
            t0 = time.perf_counter()
            feed.poll_once()
            polls.append((time.perf_counter() - t0) * 1e3)
        raw = path.read_bytes()
        tracemalloc.start()
        parsed = CH.parse_export(raw)
        mem = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        # dashboard görünümü: dosyayı iki kez değiştir (doğrulanmış), sonra tüm kameraları değerlendir
        runstate.write_json_atomic(path, {**json.loads(raw), "seq": 10_000})
        feed.poll_once()
        view = feed.view()
        rows = [{"camera_id": cid, "name": cid, "ingest": {"mono": time.monotonic(), "status": "running",
                                                           "health": {"state": "connected", "flags": []}}}
                for cid in parsed["cameras"]]
        builds = []
        for _ in range(100):
            t0 = time.perf_counter()
            body = CH.build(view, rows, now=time.monotonic(), now_wall=time.time(), technical=False,
                            ingest_stale_sec=20)
            builds.append((time.perf_counter() - t0) * 1e3)
        out[n] = {"export_write_ms": q(times), "export_bytes": size, "bytes_per_camera": round(size / n),
                  "dashboard_poll_ms": q(polls), "dashboard_doc_peak_kb": round(mem / 1024, 1),
                  "evaluate_build_ms": q(builds), "freshness": view["freshness"],
                  "api_body_bytes_viewer": len(json.dumps(body))}
    return out


def run_supervisor(tmp: Path, export: bool, seconds: float) -> dict:
    import psutil
    env = dict(os.environ, FAKE_STATE_DIR=str(tmp / "state"), OUTBOX_DIR=str(tmp / "outbox"),
               FAKE_MAX_LIFETIME=str(seconds + 30), FAKE_PLAN=json.dumps([{"cams": ["camA", "camB"]}]),
               DETECTOR_ENV_FILE="none", PPE_CAMERA_LOCK_DIR=str(tmp / "locks"))
    (tmp / "state").mkdir(parents=True, exist_ok=True)
    exp = tmp / "exp"
    p = subprocess.Popen([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp / "run"), "--export-dir",
                          str(exp), "run", "--python", sys.executable, "--entry", str(DET / "tests" / "fake_detector.py"),
                          "--min-available-mb", "0", "--export-health", "1" if export else "0"],
                         cwd=DET, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(8)                                   # ısınma (dedektör + kameralar)
    # Windows venv python.exe bir başlatıcıdır: ölçülecek süreç, komut satırında supervisor.py olan EN ALTTAKİ süreçtir
    sp = psutil.Process(p.pid)
    for c in sp.children(recursive=True):
        try:
            if any("supervisor.py" in x for x in c.cmdline()):
                sp = c
        except psutil.Error:
            pass
    rss, files = [], set()
    cpu0, t0 = sum(sp.cpu_times()[:2]), time.monotonic()
    while time.monotonic() - t0 < seconds:
        rss.append(sp.memory_info().rss / 2**20)
        if exp.exists():
            files |= {f.name for f in exp.iterdir()}
        time.sleep(0.5)
    cpu = sum(sp.cpu_times()[:2]) - cpu0
    st = runstate.read_json(tmp / "run" / "supervisor.status.json", retries=10) or {}
    sizes = [f.stat().st_size for f in exp.iterdir()] if exp.exists() else []
    (tmp / "run" / "supervisor.stop").write_text("x")
    try:
        p.wait(60)
    except subprocess.TimeoutExpired:
        p.kill()
    return {"export": export, "measured_pid_is_launcher": sp.pid == p.pid,
            "supervisor_rss_mb": q(rss), "supervisor_cpu_sec_per_min": round(cpu / seconds * 60, 3),
            "export_stats": st.get("export"), "export_dir_files_seen": sorted(files),
            "export_dir_bytes_end": sum(sizes), "status_every_sec": 2.0}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=40)
    ap.add_argument("--skip-process", action="store_true")
    a = ap.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="ppe-health-probe-") as d:
        tmp = Path(d)
        res = {"pure": pure(tmp / "pure")} if (tmp / "pure").mkdir() is None else {}
        if not a.skip_process:
            res["process"] = [run_supervisor(tmp / f"p{i}", export, a.seconds)
                              for i, export in enumerate((False, True, False, True))]
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
