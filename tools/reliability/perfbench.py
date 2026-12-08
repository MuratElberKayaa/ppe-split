"""FAZ 07-A tekrarlanabilir performans benchmark'ı (yalnız ölçüm; üretim .env/outbox/DB'ye dokunmaz).

Profiller
  preflight  kaynak güvenliği: kullanılabilir RAM, disk, Python süreç sayısı, WSL2 VM belleği, GPU varlığı ->
             PASS | BLOCKED (FAIL-CLOSED: ölçülemeyen bellek = BLOCKED). Başka süreçlere dokunmaz.
  fake       Profil A: GERÇEK supervisor + GERÇEK camwatch/telemetri/outbox/DurableSender; model YOK. Sahte işçi bilinen
             bir kare hızı ve 'çıkarım' süresiyle çalışır -> ölçüm araçlarının doğruluğu ve süreç gözlemlenebilirliği.
             Senaryolar: steady | worker_restart | detector_crash | supervisor_restart | overload.
             Model kapasitesini KANITLAMAZ (origin=synthetic).
  decode     Profil B1: izinli yerel videoların (V1..V3) yalnız OpenCV kod çözme maliyeti (çevrimdışı throughput;
             gerçek zamanlı gecikme DEĞİL). Model yüklenmez.
  model      Profil B2 (FAZ 07-B): gerçek YOLO + CUDA ile ÇEVRİMDIŞI video (OFFLINE CUDA BENCHMARK; gerçek RTSP değil).
             Varsayılan: yalnız ön kontrol + plan (çalıştırmaz). '--execute' (kullanıcı onayı) + ön kontrol PASS ise
             supervisor altında gerçek detector.py; yalnız yerel V1/V2, yerel sahte ingest, geçici outbox/kilit,
             DETECTOR_ENV_FILE=none, kamera/kimlik ortam anahtarları temizlenir. IMGSZ/VID_STRIDE AÇIKÇA verilir.
             Durdurma: RAM tabanı, GPU cihaz belleği sınırı, süre, Ctrl+C. Otomatik tekrar deneme yok.
  rtsp       Profil C: gerçek RTSP kamera erişimi yok -> BLOCKED (plan: PHASE_07B_CUDA_BENCHMARK_PLAN.md).

  python tools/reliability/perfbench.py preflight --profile fake --cams 4
  python tools/reliability/perfbench.py fake --cams 2 --seconds 40 --scenario steady
  python tools/reliability/perfbench.py decode --videos V1,V2,V3
  python tools/reliability/perfbench.py model --cams 1                       (yalnız plan)
  python tools/reliability/perfbench.py model --cams 1 --seconds 630 --execute
  python tools/reliability/perfbench.py rtsp

Çıktı: tools/reliability/output/<UTC>_perf_<profil>/ (result.json, samples.jsonl, summary.md) — Git dışı.
Çıkış kodu: 0 PASS, 1 FAIL, 3 BLOCKED, 4 ABORTED (çalışma sırasında bellek tabanı aşıldı)."""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DET = ROOT / "detector"
for p in (str(HERE), str(DET)):
    if p not in sys.path:
        sys.path.insert(0, p)
import perfmon  # noqa: E402
import perfstats  # noqa: E402

MiB = 2 ** 20
OUT = Path(os.getenv("REL_OUTPUT", HERE / "output"))
VIDEOS = {"V1": DET / "videos" / "16533594_1920_1080_25fps.mp4",
          "V2": DET / "videos" / "5434223-hd_1920_1080_24fps.mp4",
          "V3": DET / "videos" / "8965526-uhd_2160_3840_25fps.mp4"}
MODEL = DET / "models" / "best.pt"
EXIT = {"PASS": 0, "FAIL": 1, "BLOCKED": 3, "ABORTED": 4}

# Kaynak gereksinimi (MB). Gerçek model: FAZ 9 ölçümü kamera süreci başına 1.0-1.6 GB RSS; FAZ 02-B 4 kamerada ~6.4 GB.
# Sahte işçi: telemetri + numpy + outbox ~60 MB (bu fazda ölçülür ve rapora yazılır).
REQUIREMENTS = {
    "fake": {"base_mb": 400, "per_camera_mb": 80, "floor_mb": 400, "disk_mb": 1024},
    "decode": {"base_mb": 800, "per_camera_mb": 0, "floor_mb": 400, "disk_mb": 512},
    "model": {"base_mb": 1024, "per_camera_mb": 1600, "floor_mb": 1024, "disk_mb": 2048},
}


# ---------------------------------------------------------------- ön kontrol
def preflight(profile: str, cams: int, out_dir: Path, *, mem_probe=None, disk_probe=None, python_count=None,
              wsl=None, gpu=None) -> dict:
    """FAIL-CLOSED kaynak kontrolü. Hiçbir süreç durdurulmaz/değiştirilmez; yalnız sistem toplamları, Python süreç
    SAYISI (ad) ve 'vmmem*' belleği okunur."""
    req = REQUIREMENTS[profile]
    need = req["base_mb"] + req["per_camera_mb"] * max(1, cams)
    mem_probe = mem_probe or (lambda: psutil.virtual_memory().available)
    disk_probe = disk_probe or (lambda p: shutil.disk_usage(p).free)
    checks = []
    try:
        avail = mem_probe()
    except Exception:                                      # noqa: BLE001
        avail = None
    checks.append({"check": "ram_available", "required_mb": need,
                   "value_mb": round(avail / MiB) if avail is not None else None,
                   "ok": avail is not None and avail >= need * MiB,
                   "note": None if avail is not None else "ölçülemedi -> BLOCKED (fail-closed)"})
    probe_dir = out_dir if out_dir.exists() else out_dir.parent
    while not probe_dir.exists() and probe_dir != probe_dir.parent:
        probe_dir = probe_dir.parent
    try:
        free = disk_probe(probe_dir)
    except OSError:
        free = None
    checks.append({"check": "disk_free", "required_mb": req["disk_mb"],
                   "value_mb": round(free / MiB) if free is not None else None,
                   "ok": free is not None and free >= req["disk_mb"] * MiB})
    if python_count is None:
        python_count = sum(1 for p in psutil.process_iter(["name"])
                           if (p.info.get("name") or "").lower().startswith("python"))
    checks.append({"check": "python_processes", "value": python_count, "ok": True,
                   "note": "bilgi: başka Python süreçleri (ad sayımı); hiçbiri durdurulmaz"})
    wsl = wsl if wsl is not None else perfmon.wsl_vm_snapshot()
    checks.append({"check": "wsl2_vm_working_set", "value_mb": wsl.get("working_set_mb"), "ok": True,
                   "note": "bilgi: Docker Desktop/WSL2 VM'si (host görünümü); durdurulmaz"})
    gpu = gpu if gpu is not None else perfmon.gpu_snapshot()
    checks.append({"check": "gpu", "status": gpu.get("status"), "reason": gpu.get("reason"),
                   "names": [g["name"] for g in gpu.get("gpus", [])], "ok": True,
                   "note": "bilgi: GPU benchmark bu fazda başlatılmaz"})
    blocked = [c["check"] for c in checks if not c["ok"]]
    return {"profile": profile, "cameras": cams, "decision": "BLOCKED" if blocked else "PASS", "blocked_by": blocked,
            "checks": checks, "abort_floor_mb": req["floor_mb"],
            "exit_conditions": [f"kullanılabilir RAM < {req['floor_mb']} MB -> ABORTED (koşu durdurulur)",
                                "süre dolunca kontrollü durdurma (supervisor stop)", "Ctrl+C -> kontrollü durdurma"]}


class RamGuard(threading.Thread):
    """Koşu boyunca kullanılabilir RAM tabanın altına inerse 'tripped' olur (koşu durdurulur, sonuç ABORTED)."""

    def __init__(self, floor_mb: int, probe=None, every: float = 1.0):
        super().__init__(daemon=True, name="ramguard")
        self.floor, self.every = floor_mb * MiB, every
        self.probe = probe or (lambda: psutil.virtual_memory().available)
        self.tripped = threading.Event()
        self.min_seen = None
        self._halt = threading.Event()

    def run(self):
        while not self._halt.is_set():
            try:
                a = self.probe()
            except Exception:                              # noqa: BLE001
                a = None
            if a is None or a < self.floor:
                self.tripped.set()
            if a is not None:
                self.min_seen = a if self.min_seen is None else min(self.min_seen, a)
            self._halt.wait(self.every)

    def stop(self):
        self._halt.set()


# ---------------------------------------------------------------- sahte dashboard (yalnız yerel)
class Sink:
    """127.0.0.1 üzerinde /ingest/* kabul eden sayaç. Gövde saklanmaz; yalnız event_id kümeleri ve sayılar.
    `outage` kuruluyken (dashboard kesintisi benzetimi) her istek gövdesi okunur ve 503 döner, hiçbir şey sayılmaz."""

    def __init__(self):
        self.lock = threading.Lock()
        self.events, self.dupes, self.reports, self.frames, self.bad = set(), 0, 0, 0, 0
        self.outage, self.rejected, self.rejected_events = threading.Event(), 0, set()
        self.by_cam_type = {}                              # (camera_id, tür) -> {event_id}: üretim sayacıyla karşılaştırma
        sink = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"           # bağlantı yeniden kullanılır (requests.Session gibi)
            disable_nagle_algorithm = True           # Nagle + gecikmeli ACK yapay ~40-200 ms eklemesin

            def log_message(self, *a):                     # noqa: D401
                pass

            def do_POST(self):                             # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                if sink.outage.is_set():
                    ids = []
                    if self.path == "/ingest/events":
                        try:
                            ids = [e.get("event_id") for e in json.loads(body.decode("utf-8")).get("events") or []]
                        except (ValueError, AttributeError):
                            pass
                    with sink.lock:
                        sink.rejected += 1
                        sink.rejected_events.update(i for i in ids if i)
                    self.send_response(503)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                if self.path == "/ingest/events":
                    try:
                        evs = json.loads(body.decode("utf-8")).get("events") or []
                        with sink.lock:
                            for e in evs:
                                eid = e.get("event_id")
                                if eid in sink.events:
                                    sink.dupes += 1
                                sink.events.add(eid)
                                sink.by_cam_type.setdefault((e.get("camera_id"), e.get("type")), set()).add(eid)
                    except (ValueError, AttributeError):
                        with sink.lock:
                            sink.bad += 1
                elif self.path == "/ingest/report":
                    with sink.lock:
                        sink.reports += 1
                elif self.path == "/ingest/frame":
                    with sink.lock:
                        sink.frames += 1
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):   # senaryo gereği öldürülen işçinin bağlantısı
                if isinstance(sys.exc_info()[1], (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
                    with sink.lock:
                        sink.resets += 1
                    return
                super().handle_error(request, client_address)

        self.resets = 0
        self.httpd = Server(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="sink")

    def start(self):
        self.t.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# ---------------------------------------------------------------- Profil A
def _supervisor_interp(launcher_pid: int, timeout: float = 15.0) -> int:
    """Windows venv python.exe başlatıcıdır: ölçülecek kök, supervisor.py çalıştıran yorumlayıcıdır."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            lp = psutil.Process(launcher_pid)
            if "supervisor.py" in " ".join(lp.cmdline()) and not lp.children():
                pass
            for c in lp.children():
                if "supervisor.py" in " ".join(c.cmdline()):
                    return c.pid
        except psutil.Error:
            pass
        time.sleep(0.1)
    return launcher_pid


def _start_supervisor(tmp: Path, env: dict, extra: list) -> subprocess.Popen:
    cmd = [sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp / "run"), "run", "--python",
           sys.executable, "--entry", str(DET / "tests" / "fake_detector.py"), "--min-available-mb", "0",
           "--poll-sec", "0.2", "--status-every-sec", "1", *extra]
    return subprocess.Popen(cmd, cwd=DET, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _stop_supervisor(tmp: Path, env: dict, p: subprocess.Popen) -> None:
    subprocess.run([sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp / "run"), "stop", "--timeout",
                    "60"], cwd=DET, env=env, capture_output=True, timeout=90)
    try:
        p.wait(30)
    except subprocess.TimeoutExpired:
        p.kill()


def fake_plan(cams: list, seconds: float, *, fps: float, stride: int, infer_ms: float, jitter_ms: float,
              events_every: int, scenario: str, policy: str = "fifo", capacity: int = 2,
              max_age_sec: float = 1.0, lose_every: int = 0) -> dict:
    base = {"watch": "real", "cams": cams, "camlock": True,
            "perf": {"fps": fps, "stride": stride, "infer_ms": infer_ms, "jitter_ms": jitter_ms,
                     "events_every": events_every, "policy": policy, "capacity": capacity,
                     "max_age_sec": max_age_sec, "lose_every": lose_every},
            "outbox": {"send_timeout": 1.0}}
    if scenario == "worker_restart":
        base["workers"] = {cams[0]: [{"worker_exit_after": round(seconds / 3, 1)}, {}]}
    if scenario == "detector_crash":
        base["crash_on_file"] = True
    return base


def expected_fps(fps: float, stride: int, infer_ms: float) -> float:
    """İşlenebilecek en yüksek hız: kaynak hızı / stride ile 1000 / işlem süresinin küçüğü."""
    need = fps / stride
    cap = 1000.0 / infer_ms if infer_ms > 0 else need
    return round(min(need, cap), 3)


def run_fake(a, out: Path) -> dict:
    cams = [f"cam{i + 1}" for i in range(a.cams)]
    res = {"profile": "A", "scenario": a.scenario, "cameras": cams, "seconds": a.seconds,
           "synthetic": {"source_fps": a.fps, "stride": a.stride, "infer_ms": a.infer_ms, "jitter_ms": a.jitter_ms,
                         "events_every": a.events_every, "policy": a.policy, "capacity": a.capacity,
                         "max_age_sec": a.max_age},
           "claim": "ölçüm araçlarının doğruluğu ve süreç gözlemlenebilirliği; model kapasitesi DEĞİL"}
    pf = preflight("fake", a.cams, out)
    res["preflight"] = pf
    if pf["decision"] != "PASS":
        res["verdict"] = "BLOCKED"
        return res
    from evaluation.isolation import assert_env_isolated
    tmp = Path(tempfile.mkdtemp(prefix="perfA-", dir=str(out)))
    (tmp / "state").mkdir()
    sink = Sink().start()
    plan = fake_plan(cams, a.seconds, fps=a.fps, stride=a.stride, infer_ms=a.infer_ms, jitter_ms=a.jitter_ms,
                     events_every=a.events_every, scenario=a.scenario, policy=a.policy, capacity=a.capacity,
                     max_age_sec=a.max_age)
    env = dict(os.environ)
    env.update(DETECTOR_ENV_FILE="none", OUTBOX_DIR=str(tmp / "outbox"), FAKE_STATE_DIR=str(tmp / "state"),
               FAKE_PLAN=json.dumps([plan]), FAKE_MAX_LIFETIME=str(int(a.seconds + 180)),
               FAKE_DASHBOARD_URL=sink.url, HEALTH_EVERY="1", PPE_PERF_ORIGIN="synthetic",
               PPE_BENCH_PROFILE=f"A-{a.scenario}-{a.policy}", PPE_CAMERA_LOCK_DIR=str(tmp / "camlocks"),
               PYTHONIOENCODING="utf-8", CAMERA_RECOVERY_BACKOFF_BASE_SEC="0.5", CAMERA_RECOVERY_BACKOFF_MAX_SEC="1",
               CAMERA_RECOVERY_BACKOFF_JITTER="0", CAMERA_RECOVERY_MIN_AVAILABLE_MB="0")
    assert_env_isolated(env, context="perfbench")
    extra = ["--startup-grace-sec", "20", "--backoff-base-sec", "1", "--backoff-max-sec", "2", "--backoff-jitter", "0"]
    if a.scenario == "worker_restart":
        extra += ["--camera-restart", "1"]
    guard = RamGuard(pf["abort_floor_mb"])
    guard.start()
    p = _start_supervisor(tmp, env, extra)
    sup = _supervisor_interp(p.pid)
    col = perfmon.Collector(out, root_pid=sup, outbox_dir=tmp / "outbox", interval=a.interval,
                            prov=perfmon.provenance(profile=f"A-{a.scenario}", cameras=cams))
    col.start()
    t0 = time.monotonic()
    events_log = []
    aborted = False
    try:
        mid_done = False
        while time.monotonic() - t0 < a.seconds:
            if guard.tripped.is_set():
                aborted = True
                break
            el = time.monotonic() - t0
            if not mid_done and el >= a.seconds / 2:
                mid_done = True
                if a.scenario == "detector_crash":
                    (tmp / "state" / "crash_now").write_text("x")
                    events_log.append({"at_sec": round(el, 1), "action": "detector_main_crash"})
                elif a.scenario == "supervisor_restart":
                    old = sup
                    try:
                        psutil.Process(sup).kill()         # yalnız bu koşunun kendi supervisor'ı
                    except psutil.Error:
                        pass
                    p.wait(30)
                    time.sleep(1.0)
                    p = _start_supervisor(tmp, env, extra)
                    sup = _supervisor_interp(p.pid)
                    col.set_root(sup)
                    events_log.append({"at_sec": round(el, 1), "action": "supervisor_killed_and_restarted",
                                       "old_root_changed": old != sup})
            time.sleep(0.2)
    finally:
        _stop_supervisor(tmp, env, p)
        time.sleep(a.interval * 1.5)                      # son durum dosyaları toplayıcıya yansısın
        col.stop({"aborted": aborted})
        guard.stop()
        sink.stop()
    rows, bad = perfmon.read_jsonl(out / "samples.jsonl")
    summ = perfmon.summarize(rows, warmup_sec=a.warmup)
    emitted = set()
    for f in (tmp / "state").glob("perf_emitted_*.txt"):
        emitted |= {x.strip() for x in f.read_text(encoding="utf-8").splitlines() if x.strip()}
    missing = emitted - sink.events
    res.update(run_id=col.run_id, corrupt_lines=bad, scenario_actions=events_log, summary=summ,
               ram_min_during_run_mb=round(guard.min_seen / MiB) if guard.min_seen else None,
               delivery={"emitted": len(emitted), "received_unique": len(sink.events), "missing": len(missing),
                         "duplicates_received": sink.dupes, "reports": sink.reports, "bad_bodies": sink.bad,
                         "client_connection_resets": sink.resets,
                         "note": "en az bir kez teslim: tekrar (duplicate) sözleşmeye uygundur, dashboard event_id ile "
                                 "ayıklar; eksik (missing) olmamalıdır"})
    res["checks"] = fake_checks(res, a)
    if aborted:
        res["verdict"] = "ABORTED"
    else:
        res["verdict"] = "PASS" if all(c["ok"] for c in res["checks"]) else "FAIL"
    shutil.rmtree(tmp, ignore_errors=True)                 # sentetik outbox/kilit dosyaları; sonuçlar out/ altında
    return res


def fake_checks(res: dict, a) -> list:
    exp = expected_fps(a.fps, a.stride, a.infer_ms)
    cams = res["summary"].get("cameras") or {}
    checks = []
    for cid in res["cameras"]:
        c = cams.get(cid) or {}
        inst = c.get("by_instance") or {}
        longest = max(inst.values(), key=lambda v: v["connected_samples"], default=None)
        fps = ((longest or {}).get("fps_window") or {}).get("p50")
        tol = 0.05 if a.scenario != "overload" else 0.15
        ok_fps = fps is not None and abs(fps - exp) <= tol * exp
        checks.append({"check": f"{cid}_fps_vs_ground_truth", "expected": exp, "measured_p50": fps,
                       "tolerance": tol, "ok": ok_fps})
        inf = (((longest or {}).get("latency_ms_last_window") or {}).get("inference_ms") or {}).get("p50")
        checks.append({"check": f"{cid}_inference_p50_vs_ground_truth", "expected_ms": a.infer_ms,
                       "measured_p50_ms": inf, "ok": inf is not None and abs(inf - a.infer_ms) <= max(3.0, 0.15 * a.infer_ms)})
        origins = {v.get("origin") for v in inst.values()}
        checks.append({"check": f"{cid}_marked_synthetic", "origins": sorted(o or "none" for o in origins),
                       "ok": origins == {"synthetic"}})
        if a.scenario in ("worker_restart", "detector_crash", "supervisor_restart") and (
                a.scenario != "worker_restart" or cid == res["cameras"][0]):
            checks.append({"check": f"{cid}_restart_separate_series", "instances": c.get("instances"),
                           "ok": (c.get("instances") or 0) >= 2})
        bad_delta = [k for v in inst.values() for k, d in (v.get("frames_delta") or {}).items() if d is None]
        checks.append({"check": f"{cid}_counters_monotonic_within_instance", "unmeasurable": bad_delta[:5],
                       "ok": not bad_delta})
        flags_seen = (longest or {}).get("flags_seen") or []
        if a.scenario == "overload" and a.policy == "fifo":
            lag = ((longest or {}).get("lag_sec") or {})
            checks.append({"check": f"{cid}_overload_lag_grows_and_flagged", "lag_last": lag.get("last"),
                           "flags": flags_seen,
                           "ok": (lag.get("last") or 0) > 1.0 and "lagging" in flags_seen})
        if a.policy == "fresh":                            # FAZ 07-A.1
            checks += fresh_checks(cid, longest or {}, a)
    if a.scenario == "worker_restart" and len(res["cameras"]) > 1:
        others = [cams.get(cid, {}).get("instances") for cid in res["cameras"][1:]]
        checks.append({"check": "other_cameras_not_restarted", "instances": others, "ok": all(i == 1 for i in others)})
    d = res["delivery"]
    if a.events_every:
        checks.append({"check": "outbox_no_missing_events", "emitted": d["emitted"], "missing": d["missing"],
                       "ok": d["emitted"] > 0 and d["missing"] == 0})
    checks.append({"check": "samples_not_corrupt", "corrupt_lines": res["corrupt_lines"], "ok": res["corrupt_lines"] == 0})
    cs = res["summary"].get("collector_self") or {}
    checks.append({"check": "collector_bounded", "writer": cs.get("writer_last"),
                   "ok": (cs.get("writer_last") or {}).get("dropped", 0) == 0})
    return checks


def fresh_checks(cid: str, inst: dict, a) -> list:
    """FAZ 07-A.1 'fresh' politikası: muhasebe dengesi, yaş sınırı, doğru bayraklar (yanlış HEALTHY yok)."""
    acc, fr = inst.get("accounting_last") or {}, inst.get("freshness_last") or {}
    flags = inst.get("flags_seen") or []
    out = []
    ret, sub, ov, st = (acc.get(k) for k in ("frames_retrieved", "submitted_to_inference", "queue_overflow_drops",
                                              "stale_drops"))
    bal = None if None in (ret, sub, ov, st) else ret - (sub + ov + st)
    out.append({"check": f"{cid}_fresh_accounting_balanced", "retrieved": ret, "submitted": sub, "overflow": ov,
                "stale": st, "residual_queue_or_inflight": bal,
                "ok": bal is not None and 0 <= bal <= (a.capacity + 2)})
    out.append({"check": f"{cid}_fresh_upstream_drops_not_claimed", "upstream_drops": acc.get("upstream_drops"),
                "ok": acc.get("upstream_drops") is None})
    ar = (fr.get("age_at_result_sec") or {})
    lim = a.max_age + a.infer_ms / 1e3 + 0.1
    out.append({"check": f"{cid}_fresh_age_bounded", "age_p99_sec": ar.get("p99"), "age_max_sec": ar.get("max"),
                "limit_sec": round(lim, 3), "ok": ar.get("max") is not None and ar["max"] <= lim})
    overloaded = a.infer_ms > 1000.0 * a.stride / a.fps
    if a.scenario == "overload" or overloaded:
        out.append({"check": f"{cid}_fresh_overload_flagged_not_healthy", "flags": flags,
                    "drops": ov, "ok": "frames_dropped" in flags and (ov or 0) > 0})
    else:
        out.append({"check": f"{cid}_fresh_normal_no_drop_flag", "flags": flags,
                    "ok": "frames_dropped" not in flags and "stale_frames" not in flags})
    out.append({"check": f"{cid}_fresh_lag_basis_measured", "basis": (inst.get("lag_sec") or {}).get("basis"),
                "ok": (inst.get("lag_sec") or {}).get("basis") == "host_frame_age"})
    return out


# ---------------------------------------------------------------- Profil B1: yalnız kod çözme
def decode_video(path: Path, *, stride: int = 1, max_seconds: float = 0.0) -> dict:
    import cv2
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return {"error": "open_failed"}
    fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
    w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    codec = int(cap.get(cv2.CAP_PROP_FOURCC) or 0)
    fourcc = "".join(chr((codec >> 8 * i) & 0xFF) for i in range(4)) if codec else None
    me = psutil.Process()
    cpu0 = me.cpu_times()
    per = perfstats.Window(100_000)
    t_start = time.perf_counter()
    got = 0
    pc = time.perf_counter
    while True:
        t0 = pc()
        ok = True
        for _ in range(stride - 1):                       # Ultralytics ile aynı: atlananlar yalnız grab
            ok = cap.grab()
            if not ok:
                break
        if ok:
            ok = cap.grab()
        if ok:
            ok, _img = cap.retrieve()
        if not ok:
            break
        per.add((pc() - t0) * 1e3)
        got += 1
        if max_seconds and pc() - t_start >= max_seconds:
            break
    wall = pc() - t_start
    cpu1 = me.cpu_times()
    cap.release()
    cpu = (cpu1.user - cpu0.user) + (cpu1.system - cpu0.system)
    return {"width": w, "height": h, "nominal_fps": round(fps, 3), "frame_count": n,
            "duration_sec": round(n / fps, 2) if fps else None, "fourcc": fourcc, "stride": stride,
            "frames_retrieved": got, "wall_sec": round(wall, 3),
            "offline_throughput_fps": round(got / wall, 2) if wall else None,
            "per_retrieved_frame_ms": per.summary(), "cpu_sec": round(cpu, 2),
            "cpu_cores_avg": round(cpu / wall, 2) if wall else None,
            "realtime_factor": round((got * stride / fps) / wall, 2) if fps and wall else None}


def run_decode(a, out: Path) -> dict:
    names = [v.strip() for v in a.videos.split(",") if v.strip()]
    res = {"profile": "B1-decode", "claim": "çevrimdışı kod çözme throughput'u; gerçek zamanlı kaynak gecikmesi veya "
                                             "uçtan uca alarm gecikmesi DEĞİL"}
    pf = preflight("decode", 1, out)
    res["preflight"] = pf
    if pf["decision"] != "PASS":
        res["verdict"] = "BLOCKED"
        return res
    guard = RamGuard(pf["abort_floor_mb"])
    guard.start()
    import cv2
    res["opencv"] = cv2.__version__
    res["opencv_threads"] = cv2.getNumThreads()
    vids = {}
    try:
        for name in names:
            path = VIDEOS.get(name)
            if path is None:
                vids[name] = {"error": "not_in_allowed_list"}
                continue
            if not path.is_file():
                vids[name] = {"error": "missing"}
                continue
            v = {"file": path.name, "bytes": path.stat().st_size, "sha256": perfmon.file_sha256(path), "runs": {}}
            for stride in a.strides:
                if guard.tripped.is_set():
                    break
                v["runs"][f"stride{stride}"] = decode_video(path, stride=stride, max_seconds=a.max_seconds)
            vids[name] = v
    finally:
        guard.stop()
    res["videos"] = vids
    res["ram_min_during_run_mb"] = round(guard.min_seen / MiB) if guard.min_seen else None
    res["provenance"] = perfmon.provenance(profile="B1-decode")
    if guard.tripped.is_set():
        res["verdict"] = "ABORTED"
    else:
        res["verdict"] = "PASS" if vids and all("error" not in v for v in vids.values()) else "FAIL"
    return res


# ---------------------------------------------------------------- Profil B2 / C
# Kamera / kimlik / dashboard / DB yapılandırması taşıyan ortam anahtarları: gerçek koşuda alt sürece ASLA geçmez
# (yalnız perfbench'in verdiği yerel videolar ve yerel sahte ingest kullanılır).
SCRUB_EXACT = {"VIDEO_SOURCES", "VIDEO_SOURCE", "CAMERA_CONFIG_FILE", "STORE_CREDENTIAL_CAMERAS",
               "CAMERA_CREDENTIAL_SOURCE", "PPE_CAMERA_STORE_CREDENTIALS", "PPE_CAMERA_CONFIG_VERSIONS",
               "DASHBOARD_URL", "INGEST_TOKEN", "DATABASE_URL", "PGPASSWORD", "PGHOST", "PGUSER", "PGDATABASE",
               "LIVE_FRAME_POLICY", "LIVE_QUEUE_CAPACITY", "LIVE_MAX_FRAME_AGE_SEC", "LIVE_GAP_WARN_SEC"}
SCRUB_PREFIX = ("SOURCE_", "YOUTUBE_", "CAMERA_CRED_", "FAKE_")
GPU_LIMIT_MB = 3600                       # 4 GB kartta kritik seviye (plan §6); aşılırsa koşu durur


MODEL_VIDEOS = ("V1", "V2")


def model_sources(cams: int, videos=MODEL_VIDEOS) -> list:
    """camN -> verilen videolar dönüşümlü (varsayılan V1/V2; 3. ve 4. kamera aynı videoları TEKRAR kullanır).
    V1 hiç ihlal olayı üretmez: olay/replay ölçülecekse tek kamerada V2 seçilmelidir (--videos V2)."""
    bad = [v for v in videos if v not in MODEL_VIDEOS]
    if bad or not videos:
        raise ValueError(f"model videoları yalnız {MODEL_VIDEOS}: {bad or 'boş'}")
    vids = [VIDEOS[v] for v in videos]
    return [f"[cam{i + 1}]cam{i + 1}={vids[i % len(vids)]}" for i in range(cams)]


def _videos(a) -> tuple:
    v = getattr(a, "videos", None) or MODEL_VIDEOS
    return tuple(x.strip() for x in v.split(",")) if isinstance(v, str) else tuple(v)


def model_env(base: dict, tmp: Path, sink_url: str, a) -> dict:
    """Gerçek dedektör ortamı. Üretim .env okunmaz; kamera/kimlik/DB anahtarları silinir; ayarlar AÇIKÇA yazılır."""
    env = {k: v for k, v in base.items()
           if k.upper() not in SCRUB_EXACT and not k.upper().startswith(SCRUB_PREFIX)}
    env.update(DETECTOR_ENV_FILE="none", VIDEO_SOURCES=",".join(model_sources(a.cams, _videos(a))), DASHBOARD_URL=sink_url,
               INGEST_TOKEN="perfbench-local-sink", OUTBOX_DIR=str(tmp / "outbox"),
               PPE_CAMERA_LOCK_DIR=str(tmp / "camlocks"), DETECTOR_INSTANCE_LOCK="0",
               MODEL_PATH=str(MODEL), DEVICE=str(a.device), IMGSZ=str(int(a.imgsz)), CONF="0.25",
               TRACKER="bytetrack.yaml", VID_STRIDE=str(int(a.stride)), STREAM_WIDTH=str(int(a.stream_width)),
               JPEG_QUALITY="80", BUFFER="1", LOOP="1", LIVE_FRAME_POLICY="fifo", HEALTH_EVERY="1",
               PPE_PERF_ORIGIN="benchmark", PPE_BENCH_PROFILE=f"B2-offline-cuda-{a.cams}cam-imgsz{int(a.imgsz)}",
               PYTHONIOENCODING="utf-8", CAMERA_RECOVERY_MIN_AVAILABLE_MB=str(REQUIREMENTS["model"]["floor_mb"]))
    env.update(getattr(a, "extra_env", None) or {})        # yalnız testler (sahte dedektör planı)
    return env


def _gpu_used_mb():
    return next((g.get("mem_used_mb") for g in perfmon.gpu_snapshot().get("gpus", [])), None)


class GpuGuard(threading.Thread):
    """Cihaz geneli GPU belleği sınırı aşarsa 'tripped'. Ölçülemeyen değer koşuyu durdurmaz (RAM koruması asıldır)
    ama sayılır; en yüksek değer rapora yazılır."""

    def __init__(self, limit_mb: int, probe=None, every: float = 2.0):
        super().__init__(daemon=True, name="gpuguard")
        self.limit, self.every = limit_mb, every
        self.probe = probe or _gpu_used_mb
        self.tripped = threading.Event()
        self.max_seen, self.unmeasured = None, 0
        self._halt = threading.Event()

    def run(self):
        while not self._halt.is_set():
            try:
                v = self.probe()
            except Exception:                              # noqa: BLE001
                v = None
            if v is None:
                self.unmeasured += 1
            else:
                self.max_seen = v if self.max_seen is None else max(self.max_seen, v)
                if v > self.limit:
                    self.tripped.set()
            self._halt.wait(self.every)

    def stop(self):
        self._halt.set()


def pending_events_snapshot(outbox_dir: Path) -> set | None:
    """Eski süreç öldükten sonra outbox'taki 'pending' olay kimlikleri. Canlı dosya açılmaz (dedektör SQLite'ı özel
    kilitle tutar; yeni süreçle yarışmamak için): ana dosya + WAL geçici klasöre kopyalanır, kopya okunur.
    Okunamazsa None (kanıt yok sayılır, uydurulmaz)."""
    if not outbox_dir.is_dir():
        return None
    found, ok = set(), False
    with tempfile.TemporaryDirectory(prefix="obsnap-") as td:
        for f in sorted(outbox_dir.glob("*.sqlite3")):
            try:
                for src in (f, f.with_name(f.name + "-wal")):
                    if src.exists():
                        shutil.copy2(src, Path(td) / src.name)
                db = sqlite3.connect(str(Path(td) / f.name), timeout=1)
                try:
                    found |= {r[0] for r in db.execute(
                        "SELECT msg_id FROM outbox WHERE kind = 'event' AND state = 'pending'")}
                    ok = True
                finally:
                    db.close()
            except (OSError, sqlite3.Error):
                continue
    return found if ok else None


def outbox_audit(outbox_dir: Path) -> dict:
    """Koşu sonunda geçici outbox'taki satır durumları (salt okunur). Teslim edilenler saklama süresi sonunda silinir;
    bu yüzden 'kalan' satırlar denetlenir: bekleyen/ölü/karantina 0 olmalı."""
    states, files, event_ids, by_cam_type = {}, 0, set(), {}
    for f in (sorted(outbox_dir.rglob("*")) if outbox_dir.is_dir() else []):
        if not f.is_file() or f.name.endswith(("-wal", "-shm", "-journal")):
            continue
        try:
            db = sqlite3.connect(f"file:{f.as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                rows = db.execute("SELECT state, kind, msg_id, event_type, body FROM outbox").fetchall()
            finally:
                db.close()
        except sqlite3.Error:
            continue
        files += 1
        for st, kind, mid, etype, body in rows:
            states[st] = states.get(st, 0) + 1
            if kind == "event":
                event_ids.add(mid)
                try:
                    cid = json.loads(body).get("camera_id")
                except (TypeError, ValueError, AttributeError):
                    cid = None
                by_cam_type.setdefault((cid, etype), set()).add(mid)
    return {"files": files, "states": states, "event_ids": event_ids, "by_cam_type": by_cam_type}


EVENT_COUNT_TYPES = ("start", "end")                      # kritik türler; 'ongoing' outbox dolunca bilinçli atılabilir


def event_count_eval(summ: dict, received: dict, remaining: dict) -> list:
    """Dedektörün ÜRETTİĞİ olay sayısı (telemetri sayacı, outbox'a yazılmadan önce artar) ile sahte ingest'e ulaşan
    ya da koşu sonunda outbox'ta duran olay kimliklerini kamera+tür bazında karşılaştırır. Outbox'a HİÇ yazılmadan
    kaybolan olay (outbox denetiminin göremediği tek kayıp) üretilen > hesaplanan farkı olarak görünür.

    Sayaçlar health dosyasından örneklenir: sert öldürülen sürecin son ~HEALTH_EVERY + örnek aralığı saniyesinde ürettiği
    olaylar sayaca yansımamış olabilir. Bu yüzden kontrol ALT SINIRDIR (üretilen <= hesaplanan); fazlalık bilgi amaçlıdır."""
    out = []
    for cid, cam in sorted(((summ or {}).get("cameras") or {}).items()):
        insts = dict((cam or {}).get("by_instance") or {})
        # telemetri başlamadan alınan örnekler ('unknown' örnek, hiç bağlı değil) sayaç taşımaz: olay üretemezler.
        # Bağlı örneği olup sayacı hiç okunamayan süreç ise ölçülemez kalır (aşağıda None -> kontrol geçmez).
        idle = [k for k, v in insts.items() if not any(isinstance(x, (int, float)) for x in
                                                         ((v or {}).get("events_produced_last") or {}).values())
                and not (v or {}).get("connected_samples")]
        for k in idle:
            insts.pop(k)
        row = {"check": f"{cid}_events_produced_vs_delivered", "instances": len(insts),
               "ignored_instances_without_counters": len(idle), "by_type": {}}
        ok = bool(insts)
        for typ in EVENT_COUNT_TYPES + ("ongoing",):
            vals = [((v or {}).get("events_produced_last") or {}).get(typ) for v in insts.values()]
            produced = sum(vals) if vals and all(isinstance(x, (int, float)) for x in vals) else None
            acc = (received.get((cid, typ)) or set()) | (remaining.get((cid, typ)) or set())
            rec = len(received.get((cid, typ)) or ())
            missing = None if produced is None else max(0, int(produced) - len(acc))
            row["by_type"][typ] = {"produced": produced, "received_unique": rec,
                                   "outbox_only": len(acc) - rec, "missing_lower_bound": missing,
                                   "extra_over_counter": None if produced is None else max(0, len(acc) - int(produced))}
            if typ in EVENT_COUNT_TYPES:
                ok = ok and missing == 0
        row["ok"] = ok
        row["basis"] = "telemetry_counter_vs_sink_and_outbox_ids"
        out.append(row)
    return out


def model_checks(res: dict, a) -> list:
    exp = round(a.fps / a.stride, 3)
    cams = (res.get("summary") or {}).get("cameras") or {}
    checks = []
    lim = {1: (0.5, 40.0, 80.0), 2: (0.5, 45.0, 80.0)}.get(len(res["cameras"]), (1.0, 60.0, 120.0))  # plan S1-S3
    for cid in res["cameras"]:
        inst = ((cams.get(cid) or {}).get("by_instance") or {})
        longest = max(inst.values(), key=lambda v: v.get("connected_samples") or 0, default=None) or {}
        fps = (longest.get("fps_window") or {}).get("p50")
        # beklenen FPS kameranın KENDİ kaynağından (V2 23.98 fps -> 11.99); telemetri yoksa CLI varsayımı (--fps/stride)
        cexp = longest.get("expected_fps") or exp
        checks.append({"check": f"{cid}_fps_p50", "value": fps, "expected": cexp, "min": round(0.98 * cexp, 3),
                       "expected_basis": "telemetry" if longest.get("expected_fps") else "cli_fps",
                       "ok": fps is not None and fps >= 0.98 * cexp})
        lag = (longest.get("lag_sec") or {}).get("p95")
        checks.append({"check": f"{cid}_lag_p95_sec", "value": lag, "max": lim[0], "ok": lag is not None and lag <= lim[0]})
        lat = longest.get("latency_ms_last_window") or {}
        run = longest.get("latency_ms_run") or {}
        for name, mx in (("inference_ms", lim[1]), ("frame_ms", lim[2])):
            r = run.get(name) or {}
            if (r.get("n") or 0) >= perfstats.MIN_SAMPLES[95]:
                # tüm koşu (ısınma sonrası) histogramı: "p95 <= mx" <=> mx'i aşan oran <= %5 (mx kova sınırı: kesin)
                share = perfstats.hist_share_above(r["counts"], mx)
                checks.append({"check": f"{cid}_{name}_p95", "value": r.get("p95_le"), "value_kind": "bucket_upper_bound",
                               "share_above": share, "max": mx, "basis": "run_histogram",
                               "ok": share is not None and share <= 0.05})
            else:                                          # eski telemetri (histogram yok): yalnız SON pencere
                v = (lat.get(name) or {}).get("p95")
                checks.append({"check": f"{cid}_{name}_p95", "value": v, "max": mx, "basis": "last_window",
                               "ok": v is not None and v <= mx})
        # S9 (plan §4): tüm koşu p99 — yalnız histogram varsa ve >= 100 örnekle (yoksa kontrol üretilmez)
        for name, mx, p, frac in (("inference_ms", 100.0, 99, 0.01), ("frame_ms", 250.0, 99, 0.01),
                                  ("event_to_outbox_ms", 30.0, 95, 0.05)):
            r = run.get(name) or {}
            if (r.get("n") or 0) >= perfstats.MIN_SAMPLES[p]:
                share = perfstats.hist_share_above(r["counts"], mx)
                checks.append({"check": f"{cid}_{name}_p{p}_run", "value": r.get(f"p{p}_le"),
                               "value_kind": "bucket_upper_bound", "n": r["n"],
                               "share_above": share, "max": mx, "basis": "run_histogram",
                               "ok": share is not None and share <= frac})
    d = res["delivery"]
    checks.append({"check": "outbox_no_pending_dead_quarantined", "states": d["outbox_states"],
                   "ok": all(d["outbox_states"].get(k, 0) == 0 for k in ("pending", "dead", "quarantined"))})
    checks.append({"check": "outbox_events_received", "missing": d["missing"], "ok": d["missing"] == 0})
    checks.append({"check": "sink_bodies_valid", "bad": d["bad_bodies"], "ok": d["bad_bodies"] == 0})
    checks.append({"check": "gpu_below_limit", "max_mb": res["gpu"]["max_device_mem_mb"], "limit_mb": a.gpu_limit_mb,
                   "ok": not res["gpu"]["tripped"]})
    checks.append({"check": "no_leftover_processes", "leftover": res["leftover_processes"],
                   "ok": res["leftover_processes"] == 0})
    return checks


LONGRUN_LIMITS = {"worker_uss_mb_per_h": 20.0, "handles_per_h": 10.0, "vram_mb_per_h": 10.0, "lag_sec_per_h": 0.05,
                  "collector_rss_mb": 100.0, "collector_rss_mb_per_h": 5.0}   # plan S7 (toplayıcı "sabit" = ≤ 5 MB/sa)


def _series_slope(pts: list, min_window: float = perfmon.SLOPE_MIN_WINDOW_SEC):
    """(t, y) noktaları; pencere < min_window ise eğim hesaplanmaz (None)."""
    pts = [(t, y) for t, y in pts if y is not None]
    if len(pts) < 3 or pts[-1][0] - pts[0][0] < min_window:
        return None
    return perfmon._slope_per_hour([t for t, _ in pts], [y for _, y in pts])


def longrun_eval(rows: list, settle_sec: float = 3600.0, lim: dict = LONGRUN_LIMITS) -> list:
    """S7: eğimler yalnız oturma süresinden (ilk saat) SONRA hesaplanır. İşçi USS eğimi süreç kimliği başına (yeniden
    başlayan işçi ayrı seri), lag eğimi kamera örneği başına; karar USS ile (Windows çalışma kümesini kırpabilir)."""
    samples = [r for r in rows if r.get("type") == "sample"]
    if not samples:
        return [{"check": "longrun_samples", "value": 0, "ok": False}]
    t0 = samples[0]["mono"]
    late = [r for r in samples if r["mono"] - t0 >= settle_sec]
    win = round(late[-1]["mono"] - late[0]["mono"], 1) if late else 0.0
    checks = [{"check": "longrun_window_after_settle_sec", "value": win, "settle_sec": settle_sec,
               "min": perfmon.SLOPE_MIN_WINDOW_SEC, "ok": win >= perfmon.SLOPE_MIN_WINDOW_SEC}]
    t = lambda r: r["mono"] - t0                                  # noqa: E731
    workers, lags, instances = {}, {}, {}
    for r in late:
        for p in (r.get("tree") or {}).get("processes") or []:
            if p.get("role") == "camera_worker":
                workers.setdefault(p["id"], []).append((t(r), p.get("uss_mb")))
        for cid, c in (r.get("cameras") or {}).items():
            if not isinstance(c, dict):
                continue
            key = (cid, c.get("instance_id"))
            if c.get("state") == "connected":
                lags.setdefault(key, []).append((t(r), (c.get("lag_sec") or {}).get("current")))
    for r in samples:
        for cid, c in (r.get("cameras") or {}).items():
            if isinstance(c, dict) and c.get("instance_id"):
                instances.setdefault(cid, set()).add(c["instance_id"])
    ws = {pid: _series_slope(pts) for pid, pts in workers.items()}
    wv = [v for v in ws.values() if v is not None]
    checks.append({"check": "worker_uss_slope_mb_per_h", "value": max(wv) if wv else None, "per_worker": ws,
                   "max": lim["worker_uss_mb_per_h"], "ok": bool(wv) and max(wv) <= lim["worker_uss_mb_per_h"]})
    hs = _series_slope([(t(r), ((r.get("tree") or {}).get("totals") or {}).get("handles")) for r in late])
    checks.append({"check": "handles_slope_per_h", "value": hs, "max": lim["handles_per_h"],
                   "ok": hs is not None and hs <= lim["handles_per_h"]})
    gpu = lambda r: next(iter(((r.get("gpu") or {}).get("gpus") or [{}])), {}).get("mem_used_mb")  # noqa: E731
    vs = _series_slope([(t(r), gpu(r)) for r in late])
    checks.append({"check": "vram_slope_mb_per_h", "value": vs, "max": lim["vram_mb_per_h"],
                   "scope": "device_wide", "ok": vs is not None and vs <= lim["vram_mb_per_h"]})
    ls = {f"{cid}/{iid}": _series_slope(pts) for (cid, iid), pts in lags.items()}
    lv = [v for v in ls.values() if v is not None]
    checks.append({"check": "lag_slope_sec_per_h", "value": max(lv) if lv else None, "per_camera": ls,
                   "max": lim["lag_sec_per_h"], "ok": bool(lv) and max(lv) <= lim["lag_sec_per_h"]})
    rss = [(t(r), (r.get("self") or {}).get("rss_mb")) for r in samples]
    rmax = max((y for _, y in rss if y is not None), default=None)
    rs_ = _series_slope([(x, y) for x, y in rss if x >= settle_sec])
    checks.append({"check": "collector_rss", "max_mb": rmax, "slope_mb_per_h": rs_, "limit_mb": lim["collector_rss_mb"],
                   "max_slope": lim["collector_rss_mb_per_h"],
                   "ok": rmax is not None and rmax < lim["collector_rss_mb"] and rs_ is not None
                   and abs(rs_) <= lim["collector_rss_mb_per_h"]})
    checks.append({"check": "no_worker_restarts", "instances": {c: len(v) for c, v in instances.items()},
                   "ok": bool(instances) and all(len(v) == 1 for v in instances.values())})
    return checks


def read_samples(out: Path) -> tuple[list, int]:
    """Döndürülmüş dosyalar dahil (samples.jsonl.2 -> .1 -> samples.jsonl, en eskiden yeniye)."""
    rows, bad = [], 0
    base = out / "samples.jsonl"
    for p in [base.with_name(f"{base.name}.{i}") for i in (2, 1)] + [base]:
        r, b = perfmon.read_jsonl(p)
        rows += r
        bad += b
    return rows, bad


def _keep_awake(on: bool) -> None:
    """Windows: koşu süresince boşta uykuyu engelle (kapak kapatma/güç düğmesi engellenmez)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except (OSError, AttributeError):
        pass


def _tree_roles(sup: int) -> dict:
    """Yalnız BU koşunun supervisor ağacındaki süreçler (sahiplik: sup'un torunu olmak). Rol -> pid listesi."""
    out = {}
    try:
        kids = psutil.Process(sup).children(recursive=True)
    except psutil.Error:
        return out
    for c in kids:
        try:
            out.setdefault(perfmon.classify(c.cmdline()), []).append(c.pid)
        except psutil.Error:
            pass
    return out


def restart_eval(rs: dict, base_gpu, tol_mb: float = 50.0) -> list:
    """Kamera işçisi yeniden başlatma kanıtları. GPU yalnız cihaz geneli NVIDIA ölçümü + süreç çıkışı birlikte
    değerlendirilir (Python referansı / empty_cache kanıt sayılmaz)."""
    tl = rs.get("gpu_timeline") or []
    k = rs.get("killed_at_sec")
    pre = rs.get("gpu_before_kill_mb")
    after_kill = [m for t, m in tl if k is not None and k < t <= k + 10 and m is not None]
    late = [m for t, m in tl if k is not None and t >= k + 45 and m is not None]
    released_to = min(after_kill) if after_kill else None
    steady_after = max(late) if late else None
    return [
        {"check": "worker_killed_owned", "pid": rs.get("killed_pid"), "ok": rs.get("killed_pid") is not None},
        {"check": "killed_process_exited", "ok": bool(rs.get("killed_exited"))},
        {"check": "worker_restarted_within_30s", "value_sec": rs.get("restart_sec"), "max": 30,
         "ok": rs.get("restart_sec") is not None and rs["restart_sec"] <= 30},
        {"check": "detector_main_not_restarted", "before": rs.get("main_before"), "after": rs.get("main_after"),
         "ok": bool(rs.get("main_before")) and rs.get("main_before") == rs.get("main_after")},
        {"check": "gpu_released_after_kill", "pre_kill_mb": pre, "min_10s_after_kill_mb": released_to,
         "run_base_mb": base_gpu,
         "ok": None not in (released_to, base_gpu) and released_to <= base_gpu + tol_mb},
        {"check": "gpu_no_growth_after_restart", "pre_kill_mb": pre, "max_after_45s_mb": steady_after,
         "tolerance_mb": tol_mb, "ok": None not in (pre, steady_after) and steady_after <= pre + tol_mb},
    ]


def crash_eval(rs: dict, base_gpu, tol_mb: float = 50.0, recover_max_sec: float = 60.0) -> list:
    """S5: dedektör ana süreci (a) veya supervisor (b) çökmesi. Eski ağacın tamamen kapanması, kurtarma süresi ve
    cihaz geneli GPU belleğinin süreç çıkışından sonra tabana dönmesi birlikte değerlendirilir."""
    tl = rs.get("gpu_timeline") or []
    k = rs.get("killed_at_sec")
    pre = rs.get("gpu_before_kill_mb")
    after_kill = [m for t, m in tl if k is not None and k < t <= k + 10 and m is not None]
    late = [m for t, m in tl if k is not None and t >= k + 60 and m is not None]
    released_to = min(after_kill) if after_kill else None
    steady_after = max(late) if late else None
    sc = rs.get("scenario")
    checks = [
        {"check": "target_killed_owned", "role": rs.get("target_role"), "pid": rs.get("killed_pid"),
         "ok": rs.get("killed_pid") is not None},
        {"check": "old_tree_gone_within_10s", "old_pids": len(rs.get("old_pids") or []),
         "alive_after_10s": rs.get("old_alive_after_10s"), "ok": rs.get("old_alive_after_10s") == 0},
        {"check": f"recovered_within_{int(recover_max_sec)}s", "value_sec": rs.get("restart_sec"),
         "max": recover_max_sec, "ok": rs.get("restart_sec") is not None and rs["restart_sec"] <= recover_max_sec},
        {"check": "gpu_released_after_kill", "pre_kill_mb": pre, "min_10s_after_kill_mb": released_to,
         "run_base_mb": base_gpu,
         "ok": None not in (released_to, base_gpu) and released_to <= base_gpu + tol_mb},
        {"check": "gpu_no_growth_after_restart", "pre_kill_mb": pre, "max_after_60s_mb": steady_after,
         "tolerance_mb": tol_mb, "ok": None not in (pre, steady_after) and steady_after <= pre + tol_mb},
    ]
    if sc == "detector_crash":
        checks.append({"check": "supervisor_unchanged", "before": rs.get("sup_before"), "after": rs.get("sup_after"),
                       "ok": rs.get("sup_before") is not None and rs.get("sup_before") == rs.get("sup_after")})
        checks.append({"check": "detector_main_replaced", "before": rs.get("main_before"),
                       "after": rs.get("main_after"),
                       "ok": bool(rs.get("main_after")) and not set(rs["main_after"]) & set(rs.get("main_before") or [])})
    if sc == "supervisor_restart":
        checks.append({"check": "new_supervisor_started", "before": rs.get("sup_before"), "after": rs.get("sup_after"),
                       "ok": rs.get("sup_after") is not None and rs.get("sup_after") != rs.get("sup_before")})
    return checks


def replay_info(rs: dict, sink, summ: dict) -> dict:
    """S4/S5 replay kanıtı: öldürme anında outbox'ta 'pending' duran olay kimlikleri, koşu sonunda sahte ingest'e
    ulaşmış olmalı. Yeni süreç örneğinin 'replayed' sayacı ve delivery_replay_ms telemetriden (bilgi + kontrol)."""
    pend = set(rs.get("pending_events_at_kill") or [])
    by_inst, per_cam = {}, {}
    for cid, cam in ((summ or {}).get("cameras") or {}).items():
        for iid, inst in (cam.get("by_instance") or {}).items():
            dl = inst.get("delivery_last") or {}
            by_inst[f"{cid}/{iid}"] = {"replayed": dl.get("replayed"),
                                       "delivery_replay_ms": (dl.get("latency_ms") or {}).get("delivery_replay_ms")}
            # teslim durumu kamera başına TEK dosyadan okunur: örnekler aynı sayacı görebilir -> kamera başına en büyük
            per_cam[cid] = max(per_cam.get(cid, 0), dl.get("replayed") or 0)
    return {"outage_started_at_sec": rs.get("outage_started_at_sec"), "killed_at_sec": rs.get("killed_at_sec"),
            "outage_ended_at_sec": rs.get("outage_ended_at_sec"), "old_alive_at_outage_end": rs.get("old_alive_at_outage_end"),
            "pending_events_at_kill": len(pend), "not_delivered": len(pend - sink.events),
            "sink_rejected_requests": sink.rejected, "by_instance": by_inst,
            "rejected_events_at_kill": len(rs.get("rejected_events_at_kill") or []),
            "outbox_snapshot_read": rs.get("outbox_snapshot_read"),
            "replayed_total": sum(per_cam.values()),
            "basis": "pending_events_at_kill = eski süreç öldükten sonra outbox kopyasındaki 'pending' olaylar "
                     "∪ kesintide 503 alan olay kimlikleri"}


def replay_eval(info: dict) -> list:
    n = info.get("pending_events_at_kill") or 0
    return [
        {"check": "replay_pending_events_at_kill", "value": n, "ok": n > 0,
         "note": "0 ise replay sınanmadı (kesintide olay üretilmedi: V2 seçin / kesinti süresini uzatın)"},
        {"check": "replay_old_process_gone_before_outage_end", "value": info.get("old_alive_at_outage_end"),
         "ok": info.get("old_alive_at_outage_end") == 0},
        {"check": "replay_events_delivered", "pending_at_kill": n, "not_delivered": info.get("not_delivered"),
         "ok": n > 0 and info.get("not_delivered") == 0},
        {"check": "replay_counted_by_new_instance", "value": info.get("replayed_total"),
         "ok": (info.get("replayed_total") or 0) > 0},
    ]


def _alive(pids) -> int:
    n = 0
    for pid in pids:
        try:
            pr = psutil.Process(pid)
            if pr.is_running() and pr.status() != psutil.STATUS_ZOMBIE:
                n += 1
        except psutil.Error:
            pass
    return n


def _leftovers(pids: set) -> int:
    n = 0
    for pid in pids:
        try:
            if psutil.Process(pid).is_running():
                n += 1
        except psutil.Error:
            pass
    return n


DETECTOR_MODULES = ("torch", "ultralytics")


def interpreter_missing_modules(python: str, modules=DETECTOR_MODULES) -> list:
    """Supervisor dedektörü bu yorumlayıcıyla başlatır; modül eksikse dedektör 0.5 sn'de çöker ve koşu boşa gider
    (2026-12-08: sistem python'ı ile S2 böyle FAIL oldu). Yalnız import edilebilirlik denetlenir (model yüklenmez)."""
    code = "import importlib.util,sys;print(','.join(m for m in sys.argv[1:] if importlib.util.find_spec(m) is None))"
    try:
        r = subprocess.run([python, "-c", code, *modules], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return list(modules)
    if r.returncode != 0:
        return list(modules)
    return [m for m in r.stdout.strip().split(",") if m]


def run_model(a, out: Path) -> dict:
    cams = [f"cam{i + 1}" for i in range(a.cams)]
    pf = preflight("model", a.cams, out)
    model = {"file": MODEL.name, "sha256": perfmon.file_sha256(MODEL) if MODEL.is_file() else None}
    settings = {"device": str(getattr(a, "device", "0")), "imgsz": int(getattr(a, "imgsz", 640)), "conf": 0.25,
                "tracker": "bytetrack.yaml", "vid_stride": int(getattr(a, "stride", 2)),
                "stream_width": int(getattr(a, "stream_width", 640)), "buffer": 1, "live_frame_policy": "fifo",
                "imgsz_explicit": True, "videos": list(_videos(a)),
                "outage_before_sec": float(getattr(a, "outage_before", 0) or 0)}
    res = {"profile": "B2-model-offline", "label": "OFFLINE CUDA BENCHMARK", "cameras": cams,
           "seconds": getattr(a, "seconds", None), "preflight": pf, "model": model, "settings": settings,
           "sources": {c: Path(src.split("=", 1)[1]).name for c, src in zip(cams, model_sources(a.cams, _videos(a)))},
           "claim": "çevrimdışı dosya kaynağı; gerçek RTSP performansı DEĞİL; uçtan uca çekim->alarm gecikmesi ölçülmez",
           "plan": "PHASE_07B_CUDA_BENCHMARK_PLAN.md"}
    if pf["decision"] != "PASS":
        res.update(verdict="BLOCKED", reason="insufficient_resources")
        return res
    if not getattr(a, "execute", False):
        res.update(verdict="BLOCKED", reason="not_executed (--execute verilmedi: kullanıcı onayı gerekir)")
        return res
    if not getattr(a, "entry", None):                      # gerçek dedektör: yorumlayıcıda torch/ultralytics şart
        missing = interpreter_missing_modules(sys.executable)
        res["interpreter"] = {"python": sys.executable, "missing_modules": missing}
        if missing:
            res.update(verdict="BLOCKED", reason="interpreter_missing_modules (dedektör venv python'ı ile çalıştırın)")
            return res
    from evaluation.isolation import assert_env_isolated
    tmp = Path(tempfile.mkdtemp(prefix="perfB2-", dir=str(out)))
    sink = Sink().start()
    env = model_env(dict(os.environ), tmp, sink.url, a)
    assert_env_isolated(env, context="perfbench model")
    cmd = [sys.executable, str(DET / "supervisor.py"), "--run-dir", str(tmp / "run"), "run", "--python",
           sys.executable, "--min-available-mb", str(getattr(a, "supervisor_min_mb", REQUIREMENTS["model"]["floor_mb"])),
           "--poll-sec", "0.5",
           "--status-every-sec", "1", "--startup-grace-sec", "120", "--camera-restart", "1"]
    if getattr(a, "entry", None):
        cmd += ["--entry", str(a.entry)]                    # yalnız testler (sahte dedektör)
    guard = RamGuard(pf["abort_floor_mb"])
    gguard = GpuGuard(a.gpu_limit_mb, probe=getattr(a, "gpu_probe", None), every=2.0)
    gpu_before = _gpu_used_mb()
    guard.start()
    gguard.start()
    if not getattr(a, "entry", None):
        _keep_awake(True)
    t_start = time.monotonic()
    p = subprocess.Popen(cmd, cwd=DET, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sup = _supervisor_interp(p.pid)
    col = perfmon.Collector(out, root_pid=sup, outbox_dir=tmp / "outbox", interval=a.interval,
                            prov=perfmon.provenance(profile=env["PPE_BENCH_PROFILE"], cameras=cams, model_path=MODEL,
                                                    extra={"settings": settings, "label": res["label"]}))
    col.start()
    seen, stop_reason = {sup}, "duration"
    scenario = getattr(a, "scenario", "steady")
    kill_at = getattr(a, "kill_at", None) or a.seconds / 2
    rs = ({"scenario": scenario, "gpu_timeline": []}
          if scenario in ("worker_restart", "detector_crash", "supervisor_restart") else None)
    probe = getattr(a, "gpu_probe", None) or _gpu_used_mb
    outage_before = float(getattr(a, "outage_before", 0) or 0) if rs is not None else 0.0
    last_gpu = -1.0
    try:
        while time.monotonic() - t_start < a.seconds:
            el = time.monotonic() - t_start
            if rs is not None:
                if el - last_gpu >= 1.0:
                    last_gpu = el
                    rs["gpu_timeline"].append((round(el, 1), probe()))
                if (outage_before and "outage_started_at_sec" not in rs and "killed_at_sec" not in rs
                        and el >= kill_at - outage_before):
                    sink.outage.set()                      # dashboard kesintisi: olaylar outbox'ta 'pending' birikir
                    rs["outage_started_at_sec"] = round(el, 1)
                if "killed_at_sec" not in rs and el >= kill_at:
                    if sink.outage.is_set():
                        # öldürmeden hemen önce: eski sürecin kesintide gönderip 503 aldığı olaylar = outbox'ta
                        # 'pending' (teslim edilmemiş) olaylar. Outbox canlıyken okunamaz (SQLite özel kilit).
                        with sink.lock:
                            rs["rejected_events_at_kill"] = sorted(sink.rejected_events)
                    roles = _tree_roles(sup)
                    workers, mains = roles.get("camera_worker", []), roles.get("detector_main", [])
                    rs.update(killed_at_sec=round(el, 1), main_before=sorted(mains),
                              gpu_before_kill_mb=rs["gpu_timeline"][-1][1] if rs["gpu_timeline"] else None,
                              killed_pid=None)
                    rs["sup_before"], rs["workers_before"] = sup, sorted(workers)
                    if scenario == "worker_restart":
                        targets, role = workers[:1], "camera_worker"
                    elif scenario == "detector_crash":
                        deep = []                          # venv başlatıcısı + yorumlayıcı: en derindeki öldürülür
                        for m in mains:
                            try:
                                if not any(perfmon.classify(c.cmdline()) == "detector_main"
                                           for c in psutil.Process(m).children()):
                                    deep.append(m)
                            except psutil.Error:
                                pass
                        targets, role = deep[:1], "detector_main"
                    else:
                        targets, role = [sup], "supervisor"
                    rs["target_role"] = role
                    rs["old_pids"] = sorted(set(workers) | set(mains) | ({sup} if role == "supervisor" else set()))
                    for t in targets:
                        try:
                            victim = psutil.Process(t)
                            owned = t == sup or sup in [x.pid for x in victim.parents()]   # sahiplik
                            if not owned:
                                continue
                            victim.kill()
                        except psutil.Error:
                            continue
                        rs["killed_pid"] = t
                        try:
                            victim.wait(10)
                            rs["killed_exited"] = True
                        except psutil.TimeoutExpired:
                            rs["killed_exited"] = False
                    if role == "supervisor" and rs.get("killed_pid"):
                        try:
                            p.wait(30)
                        except subprocess.TimeoutExpired:
                            pass
                        t_old = time.monotonic()
                        while _alive(rs["old_pids"]) and time.monotonic() - t_old < 10:
                            time.sleep(0.2)
                        rs["old_alive_after_10s"] = _alive(rs["old_pids"])
                        p = subprocess.Popen(cmd, cwd=DET, env=env, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)
                        sup = _supervisor_interp(p.pid)
                        col.set_root(sup)
                        seen.add(sup)
                        rs["sup_after"] = sup
                    elif role != "supervisor" and rs.get("killed_pid"):
                        rs["old_check_at"] = el + 10
                    if sink.outage.is_set():
                        # eski süreçler ölmeden kesinti bitmez: bekleyen olayları YENİ süreç teslim etmeli (replay)
                        doomed = ([rs.get("killed_pid")] if role == "camera_worker"
                                  else list(rs.get("workers_before") or []) + [rs.get("killed_pid")])
                        t_old = time.monotonic()
                        while _alive([x for x in doomed if x]) and time.monotonic() - t_old < 10:
                            time.sleep(0.2)
                        # 503 alan gövdeler yalnız kuyruk başını gösterir (başta rapor varsa olay görünmez): tam küme
                        # eski süreç öldükten sonra outbox kopyasından okunur
                        snap = pending_events_snapshot(tmp / "outbox")
                        rs["outbox_snapshot_read"] = snap is not None
                        rs["pending_events_at_kill"] = sorted(set(rs.get("rejected_events_at_kill") or [])
                                                              | (snap or set()))
                        sink.outage.clear()
                        rs["outage_ended_at_sec"] = round(time.monotonic() - t_start, 1)
                        rs["old_alive_at_outage_end"] = _alive([x for x in doomed if x])
                elif rs.get("killed_pid") and rs.get("restart_sec") is None:
                    new = [w for w in _tree_roles(sup).get("camera_worker", [])
                           if w not in (rs.get("workers_before") or [])]
                    if new:
                        rs["restart_sec"] = round(el - rs["killed_at_sec"], 1)
                        rs["new_pid"] = new[0]
                if (rs.get("old_check_at") and el >= rs["old_check_at"] and "old_alive_after_10s" not in rs
                        and rs.get("target_role") == "detector_main"):
                    rs["old_alive_after_10s"] = _alive([x for x in rs["old_pids"]
                                                        if x not in _tree_roles(sup).get("detector_main", [])])
            if guard.tripped.is_set():
                stop_reason = "ram_floor"
                break
            if gguard.tripped.is_set():
                stop_reason = "gpu_limit"
                break
            if p.poll() is not None:
                stop_reason = "supervisor_exited"
                break
            if (out / "STOP").exists():                     # ayrık (arka plan) koşuyu kontrollü durdurma
                stop_reason = "user_stop"
                break
            try:
                seen |= {c.pid for c in psutil.Process(sup).children(recursive=True)}
            except psutil.Error:
                pass
            time.sleep(0.5)
        if rs is not None:
            rs["main_after"] = sorted(_tree_roles(sup).get("detector_main", []))
            rs.setdefault("sup_after", sup)
    except KeyboardInterrupt:
        stop_reason = "user_interrupt"
    finally:
        _stop_supervisor(tmp, env, p)
        time.sleep(a.interval * 1.5)
        col.stop({"aborted": stop_reason != "duration", "stop_reason": stop_reason})
        guard.stop()
        gguard.stop()
        sink.stop()
        _keep_awake(False)
    left = _leftovers(seen)
    after = {}
    for label, wait in (("10s", 10.0), ("30s", 20.0)):    # süreç çıkışı + NVIDIA cihaz belleği birlikte
        time.sleep(wait * getattr(a, "after_scale", 1.0))
        after[label] = _gpu_used_mb()
    rows, bad = read_samples(out)
    summ = perfmon.summarize(rows, warmup_sec=a.warmup)
    ob = outbox_audit(tmp / "outbox")
    missing = ob["event_ids"] - sink.events
    res.update(run_id=col.run_id, corrupt_lines=bad, summary=summ, stop_reason=stop_reason,
               leftover_processes=left, process_tree_seen=len(seen),
               ram_min_during_run_mb=round(guard.min_seen / MiB) if guard.min_seen else None,
               gpu={"before_mb": gpu_before, "max_device_mem_mb": gguard.max_seen, "after_stop_mb": after,
                    "tripped": gguard.tripped.is_set(), "unmeasured_samples": gguard.unmeasured,
                    "scope": "device_wide (WDDM: süreç başına genelde N/A)"},
               delivery={"received_unique": len(sink.events), "duplicates_received": sink.dupes,
                         "reports": sink.reports, "frames": sink.frames, "bad_bodies": sink.bad,
                         "outbox_files": ob["files"], "outbox_states": ob["states"],
                         "outbox_events_remaining": len(ob["event_ids"]), "missing": len(missing),
                         "note": "teslim edilen satırlar saklama süresi sonunda silinir; eksik = outbox'ta kalan olay "
                                 "kimliklerinden sahte ingest'e ulaşmayanlar"})
    res["checks"] = model_checks(res, a)
    with sink.lock:
        received = {k: set(v) for k, v in sink.by_cam_type.items()}
    res["checks"] += event_count_eval(summ, received, ob["by_cam_type"])
    if rs is not None:
        res["restart"] = rs
        res["checks"] += (restart_eval(rs, gpu_before) if scenario == "worker_restart"
                          else crash_eval(rs, gpu_before))
    if rs is not None and rs.get("outage_started_at_sec") is not None:
        res["replay"] = replay_info(rs, sink, summ)
        res["checks"] += replay_eval(res["replay"])
    if scenario == "longrun":
        res["longrun"] = {"settle_sec": getattr(a, "settle", 3600.0), "limits": LONGRUN_LIMITS}
        res["checks"] += longrun_eval(rows, settle_sec=getattr(a, "settle", 3600.0))
    del rows                                               # uzun koşuda örnekler büyük: bellekte tutulmaz
    if stop_reason in ("ram_floor", "gpu_limit"):
        res["verdict"] = "ABORTED"
    elif stop_reason == "user_stop":
        res["verdict"] = "STOPPED"
    elif stop_reason != "duration":
        res["verdict"] = "FAIL"
    else:
        res["verdict"] = "PASS" if all(c["ok"] for c in res["checks"]) else "FAIL"
    shutil.rmtree(tmp, ignore_errors=True)                 # geçici outbox/kilit; sonuçlar out/ altında
    return res


def run_rtsp(a, out: Path) -> dict:
    return {"profile": "C-rtsp", "verdict": "BLOCKED", "reason": "no_rtsp_camera_available",
            "note": "YouTube/HTTP akışı gerçek RTSP kamera ile eşdeğer kabul edilmez; plan PHASE_07B_CUDA_BENCHMARK_PLAN.md"}


# ---------------------------------------------------------------- rapor
def markdown(res: dict) -> str:
    L = [f"# FAZ 07-A perf — {res.get('profile')} {res.get('scenario') or ''}".rstrip(), "",
         f"- Sonuç: **{res.get('verdict')}**", f"- run_id: `{res.get('run_id')}`"]
    if res.get("claim"):
        L.append(f"- Kapsam: {res['claim']}")
    for c in res.get("checks", []):
        L.append(f"- [{'x' if c['ok'] else ' '}] {c['check']}: "
                 + ", ".join(f"{k}={v}" for k, v in c.items() if k not in ("check", "ok")))
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pf = sub.add_parser("preflight")
    pf.add_argument("--profile", choices=sorted(REQUIREMENTS), default="fake")
    pf.add_argument("--cams", type=int, default=1)
    f = sub.add_parser("fake")
    f.add_argument("--cams", type=int, default=1)
    f.add_argument("--seconds", type=float, default=40)
    f.add_argument("--scenario", choices=("steady", "worker_restart", "detector_crash", "supervisor_restart",
                                          "overload"), default="steady")
    f.add_argument("--fps", type=float, default=25.0)
    f.add_argument("--stride", type=int, default=2)
    f.add_argument("--infer-ms", type=float, default=20.0)
    f.add_argument("--jitter-ms", type=float, default=5.0)
    f.add_argument("--events-every", type=int, default=25)
    f.add_argument("--interval", type=float, default=2.0)
    f.add_argument("--warmup", type=float, default=8.0)
    f.add_argument("--policy", choices=("fifo", "fresh"), default="fifo")     # FAZ 07-A.1
    f.add_argument("--capacity", type=int, default=2)
    f.add_argument("--max-age", type=float, default=1.0)
    d = sub.add_parser("decode")
    d.add_argument("--videos", default="V1,V2,V3")
    d.add_argument("--strides", type=lambda s: [int(x) for x in s.split(",")], default=[1, 2])
    d.add_argument("--max-seconds", type=float, default=0.0)
    m = sub.add_parser("model")
    m.add_argument("--cams", type=int, choices=(1, 2, 4), default=1)
    m.add_argument("--seconds", type=float, default=630)          # 30 sn ısınma + 10 dk
    m.add_argument("--warmup", type=float, default=30)
    m.add_argument("--imgsz", type=int, default=640)              # kod varsayılanı 960: burada AÇIKÇA 640
    m.add_argument("--stride", type=int, default=2)
    m.add_argument("--stream-width", type=int, default=640)       # FAZ 9 ile eşdeğer
    m.add_argument("--device", default="0")
    m.add_argument("--fps", type=float, default=25.0)             # V1 kaynak FPS (beklenen = fps/stride)
    m.add_argument("--interval", type=float, default=2.0)
    m.add_argument("--gpu-limit-mb", type=int, default=GPU_LIMIT_MB)
    m.add_argument("--execute", action="store_true", help="gerçek modeli çalıştır (kullanıcı onayı)")
    m.add_argument("--scenario", choices=("steady", "worker_restart", "detector_crash", "supervisor_restart",
                                          "longrun"), default="steady")
    m.add_argument("--kill-at", type=float, default=None, help="worker_restart: işçinin öldürüleceği sn (varsayılan yarı)")
    m.add_argument("--settle", type=float, default=3600.0, help="longrun: eğimden önce dışlanan oturma süresi (sn)")
    m.add_argument("--videos", default="V1,V2", help="kameralara dönüşümlü videolar (V1 olay üretmez; replay için V2)")
    m.add_argument("--outage-before", type=float, default=0.0,
                   help="öldürme senaryolarında: öldürmeden bu kadar sn önce sahte ingest 503 döner, öldürmeden sonra "
                        "düzelir -> bekleyen olayların yeni süreçle teslimi (replay) denetlenir")
    sub.add_parser("rtsp")
    a = ap.parse_args(argv)
    if a.cmd == "preflight":
        r = preflight(a.profile, a.cams, OUT)
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return EXIT[r["decision"]]
    tag = {"fake": f"perfA_{getattr(a, 'scenario', '')}_{getattr(a, 'cams', '')}cam_{getattr(a, 'policy', '')}", "decode": "perfB1_decode",
           "model": f"perfB2_model_{getattr(a, 'scenario', '')}_{getattr(a, 'cams', '')}cam", "rtsp": "perfC_rtsp"}[a.cmd]
    out = OUT / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{tag}"
    out.mkdir(parents=True, exist_ok=True)
    fn = {"fake": run_fake, "decode": run_decode, "model": run_model, "rtsp": run_rtsp}[a.cmd]
    res = fn(a, out)
    res["output_dir"] = str(out)
    (out / "result.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out / "summary.md").write_text(markdown(res), encoding="utf-8")
    print(json.dumps({"verdict": res["verdict"], "output": str(out),
                      "failed": [c["check"] for c in res.get("checks", []) if not c["ok"]]}, ensure_ascii=False))
    return EXIT.get(res["verdict"], 1)


if __name__ == "__main__":
    sys.exit(main())
