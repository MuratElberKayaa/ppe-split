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
  model      Profil B2: gerçek YOLO ile çevrimdışı video — bu fazda YALNIZ ön kontrol: RAM yetersizse BLOCKED; yeterli
             olsa bile çalıştırılmaz (FAZ 07-B, kullanıcı onayı). Komut planı yazılır.
  rtsp       Profil C: gerçek RTSP kamera erişimi yok -> BLOCKED (plan: PHASE_07B_CUDA_BENCHMARK_PLAN.md).

  python tools/reliability/perfbench.py preflight --profile fake --cams 4
  python tools/reliability/perfbench.py fake --cams 2 --seconds 40 --scenario steady
  python tools/reliability/perfbench.py decode --videos V1,V2,V3
  python tools/reliability/perfbench.py model --cams 1
  python tools/reliability/perfbench.py rtsp

Çıktı: tools/reliability/output/<UTC>_perf_<profil>/ (result.json, samples.jsonl, summary.md) — Git dışı.
Çıkış kodu: 0 PASS, 1 FAIL, 3 BLOCKED, 4 ABORTED (çalışma sırasında bellek tabanı aşıldı)."""
import argparse
import hashlib
import json
import os
import shutil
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
    """127.0.0.1 üzerinde /ingest/* kabul eden sayaç. Gövde saklanmaz; yalnız event_id kümeleri ve sayılar."""

    def __init__(self):
        self.lock = threading.Lock()
        self.events, self.dupes, self.reports, self.frames, self.bad = set(), 0, 0, 0, 0
        sink = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"           # bağlantı yeniden kullanılır (requests.Session gibi)
            disable_nagle_algorithm = True           # Nagle + gecikmeli ACK yapay ~40-200 ms eklemesin

            def log_message(self, *a):                     # noqa: D401
                pass

            def do_POST(self):                             # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                if self.path == "/ingest/events":
                    try:
                        evs = json.loads(body.decode("utf-8")).get("events") or []
                        with sink.lock:
                            for e in evs:
                                eid = e.get("event_id")
                                if eid in sink.events:
                                    sink.dupes += 1
                                sink.events.add(eid)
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
              max_age_sec: float = 1.0) -> dict:
    base = {"watch": "real", "cams": cams, "camlock": True,
            "perf": {"fps": fps, "stride": stride, "infer_ms": infer_ms, "jitter_ms": jitter_ms,
                     "events_every": events_every, "policy": policy, "capacity": capacity,
                     "max_age_sec": max_age_sec},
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
def run_model(a, out: Path) -> dict:
    pf = preflight("model", a.cams, out)
    model = {"file": MODEL.name, "sha256": perfmon.file_sha256(MODEL) if MODEL.is_file() else None}
    res = {"profile": "B2-model-offline", "cameras": a.cams, "preflight": pf, "model": model,
           "verdict": "BLOCKED",
           "reason": ("insufficient_resources" if pf["decision"] != "PASS"
                      else "not_executed_in_faz07a (FAZ 07-B, kullanıcı onayı gerekir)"),
           "planned": {"detector": "detector.py (gerçek best.pt + ByteTrack + PPEMonitor; kod değişmez)",
                       "sources": "V1/V2 (izinli yerel video) gerçek zaman hızında", "sink": "yerel sahte ingest",
                       "collector": "perfmon.py --root-pid <supervisor>", "plan": "PHASE_07B_CUDA_BENCHMARK_PLAN.md"}}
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
    m.add_argument("--cams", type=int, default=1)
    sub.add_parser("rtsp")
    a = ap.parse_args(argv)
    if a.cmd == "preflight":
        r = preflight(a.profile, a.cams, OUT)
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return EXIT[r["decision"]]
    tag = {"fake": f"perfA_{getattr(a, 'scenario', '')}_{getattr(a, 'cams', '')}cam_{getattr(a, 'policy', '')}", "decode": "perfB1_decode",
           "model": "perfB2_model", "rtsp": "perfC_rtsp"}[a.cmd]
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
