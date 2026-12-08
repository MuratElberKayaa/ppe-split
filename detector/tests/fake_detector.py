"""FAZ 05 test dublörü: detector.main() sözleşmesini (manifest, kamera health.json, outbox, durdurma isteği, çıkış
kodları) torch/YOLO yüklemeden taklit eder. Kamera 'worker'ları GERÇEK alt süreçlerdir (supervisor'ın ağaç temizliği
gerçekten sınanır). Her başlatma FAKE_PLAN listesindeki sıradaki seçenekleri kullanır (son eleman tekrarlanır).

Seçenekler (sözlük): cams, exit_code (+exit_after), crash_after (+crash_code; os._exit, worker'lar yetim kalır),
hang_main_after, ignore_stop, no_manifest, worker_mode ('ok' | 'stall_after:T' | 'freeze_after:T' | 'disconnect'),
worker_exit_after (+worker_exit_code), fake_worker_pid, mem_mb, outbox (emit, send_timeout, worker_crash_after).
FAZ 05-B "watch": "real" -> ana süreç GERÇEK camwatch.watch'ı (kamera bazlı kurtarma dahil) çalıştırır; işçiler
gerçek sırayla kamera kilidi (camlock: true, sources: {kamera: kaynak}, camlock_wait) -> sağlık -> outbox açar.
Ek: workers: {kamera: [başlatma başına seçenekler]}, worker_mem_mb, crash_on_file, camera_mem_probe_mb.
Güvenlik ağı: her süreç FAKE_MAX_LIFETIME sn sonra kendiliğinden çıkar (test çökse bile süreç sızmaz)."""
import json
import multiprocessing as mp
import os
import sys
import time
import uuid
from pathlib import Path

DET = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DET))
import runstate  # noqa: E402

MAX_LIFE = float(os.getenv("FAKE_MAX_LIFETIME", 60))
T0 = time.monotonic()


def _alive_budget():
    if time.monotonic() - T0 > MAX_LIFE:
        os._exit(99)


def _dash_url(default: str | None = None) -> str:
    """FAKE_DASHBOARD_URL; yoksa gerçek dedektörün okuduğu DASHBOARD_URL (perfbench model yolu FAKE_* siler)."""
    v = os.environ.get("FAKE_DASHBOARD_URL") or os.environ.get("DASHBOARD_URL") or default
    if v is None:
        raise KeyError("FAKE_DASHBOARD_URL")
    return v


def _outbox_dir() -> Path:
    return Path(os.environ["OUTBOX_DIR"]).resolve()


def _incarnation():
    sd = Path(os.environ["FAKE_STATE_DIR"])
    plan = json.loads(os.environ.get("FAKE_PLAN", "[{}]"))
    counter = sd / "incarnation"
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    return plan[min(n, len(plan) - 1)], n, sd


# ---------------------------------------------------------------- worker (kamera süreci)
def worker(cid: str, opts: dict, inc_stop: str):
    stop_file = runstate.stop_file()
    ob_dir = _outbox_dir()
    health = ob_dir / f"{cid}.health.json"
    mode = opts.get("worker_mode", "ok")
    kind, _, arg = mode.partition(":")
    kind = kind.replace("_after", "")
    arg = float(arg) if arg else 0.0
    if opts.get("ignore_stop"):                          # donmuş dedektör: kamera süreçleri de durdurma isteğine uymaz
        stop_file = None
    sender = None
    if opts.get("outbox"):
        import outbox
        ob = outbox.Outbox(outbox.path_for(cid, ob_dir), cid)
        o = opts["outbox"]
        if o.get("emit"):
            run_id = str(uuid.uuid4())
            evs = [{"event_id": str(uuid.uuid4()), "run_id": run_id, "incident_id": str(uuid.uuid4()),
                    "camera_id": cid, "type": "start", "t": i} for i in range(o["emit"])]
            ob.put_events(evs)                           # commit edildi: bundan sonra çökme olay kaybettirmez
            (Path(os.environ["FAKE_STATE_DIR"]) / f"emitted_{cid}.json").write_text(
                json.dumps([e["event_id"] for e in evs]))
        sender = outbox.DurableSender(cid, cid, _dash_url(), "", ob,
                                      timeout=o.get("send_timeout", 1.0), backoff_base=0.05, backoff_max=0.3,
                                      status_path=ob_dir / f"{cid}.status.json", status_every=0.2,
                                      log=lambda m: None)
        sender.start()
    t_start = time.monotonic()
    last_frame = time.monotonic()
    state = "reconnecting" if kind == "disconnect" else "connected"
    while True:
        _alive_budget()
        now = time.monotonic()
        el = now - t_start
        if (stop_file is not None and stop_file.exists()) or Path(inc_stop).exists():
            if sender is not None:
                sender.close(2.0)
            runstate.write_json_atomic(health, _hdoc(cid, "stopped", 0.0, now - last_frame))
            sys.exit(0)
        ex = opts.get("worker_exit_after")
        if ex is not None and el >= ex:
            os._exit(int(opts.get("worker_exit_code", 1)))
        wc = (opts.get("outbox") or {}).get("worker_crash_after")
        if wc is not None and el >= wc:
            os._exit(1)
        if kind == "freeze" and el >= arg:
            time.sleep(0.1)                              # süreç canlı ama sağlık dosyası artık güncellenmiyor
            continue
        if not (kind == "stall" and el >= arg):
            last_frame = now
        runstate.write_json_atomic(health, _hdoc(cid, state, el, now - last_frame))
        time.sleep(0.1)


# ---------------------------------------------------------------- FAZ 05-B: gerçek döngü modu (plan: "watch": "real")
def _worker_opts(cid, opts) -> tuple[dict, int]:
    """Kamera işçisinin kaçıncı başlatılışı olduğu (kamera bazlı yeniden başlatmada artar) ve o başlatmanın seçenekleri:
    opts["workers"][cid] listesi (son eleman tekrarlanır) temel seçeneklerin üzerine yazılır."""
    sd = Path(os.environ["FAKE_STATE_DIR"])
    counter = sd / f"worker_inc_{cid}"
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    plan = (opts.get("workers") or {}).get(cid) or [{}]
    return {**opts, **plan[min(n, len(plan) - 1)]}, n


def worker_real(cid: str, opts: dict, stop):
    """Gerçek stream_worker ile aynı sıra: kamera kilidi -> sağlık dosyası -> outbox -> döngü. Yalnız mp stop
    olayına uyar (gerçek işçi gibi; durdurma dosyasını ana süreç okur)."""
    opts, n = _worker_opts(cid, opts)
    sd = Path(os.environ["FAKE_STATE_DIR"])
    ballast = bytearray(int(opts.get("worker_mem_mb", 0)) * 1024 * 1024)  # noqa: F841 — model belleği yerine
    for i in range(0, len(ballast), 4096):                                # sayfaları gerçekten ayır (RSS'e yansısın)
        ballast[i] = 1
    with open(sd / f"worker_pids_{cid}.txt", "a", encoding="utf-8") as f:
        f.write(f"{n}:{os.getpid()}\n")
    lock = None
    if opts.get("camlock"):
        import camlock
        src = (opts.get("sources") or {}).get(cid, f"rtsp://10.9.9.9/{cid}")
        lock = camlock.acquire_for_worker(cid, src, _dash_url("http://dash.fake"),
                                          wait=float(opts.get("camlock_wait", 1.0)), log=lambda m: None)  # noqa: F841
        (sd / f"lock_ok_{cid}_{os.getpid()}").write_text("x")
    ob_dir = _outbox_dir()
    health = ob_dir / f"{cid}.health.json"
    mode = opts.get("worker_mode", "ok")
    sender = None
    if opts.get("outbox"):
        import outbox
        ob = outbox.Outbox(outbox.path_for(cid, ob_dir), cid)
        o = opts["outbox"]
        if o.get("emit"):
            import base64
            run_id = str(uuid.uuid4())
            snap = base64.b64encode(f"jpeg-{cid}-{run_id}".encode() * 20).decode()
            evs = [{"event_id": str(uuid.uuid4()), "run_id": run_id, "incident_id": str(uuid.uuid4()),
                    "camera_id": cid, "type": "start", "t": i, "snapshot_b64": snap} for i in range(o["emit"])]
            ob.put_events(evs)
            (sd / f"emitted_{cid}_{os.getpid()}.json").write_text(json.dumps(evs))
        sender = outbox.DurableSender(cid, cid, _dash_url(), "", ob,
                                      timeout=o.get("send_timeout", 1.0), backoff_base=0.05, backoff_max=0.3,
                                      status_path=ob_dir / f"{cid}.status.json", status_every=0.2,
                                      log=lambda m: None)
        sender.start()
    if opts.get("perf"):                                        # FAZ 07-A: gerçek telemetri ile sentetik yük
        return _perf_loop(cid, opts, stop, sender, lock, health, sd)
    t_start = last_frame = time.monotonic()
    state = "reconnecting" if mode == "disconnect" else "connected"
    while True:
        _alive_budget()
        now = time.monotonic()
        el = now - t_start
        if stop.is_set():
            if sender is not None:
                sender.close(2.0)
            runstate.write_json_atomic(health, _hdoc(cid, "stopped", 0.0, now - last_frame))
            if lock is not None:
                lock.release()
            sys.exit(0)
        ex = opts.get("worker_exit_after")
        if ex is not None and el >= ex:
            os._exit(int(opts.get("worker_exit_code", 1)))      # çökme: kilitleri OS bırakır
        last_frame = now
        runstate.write_json_atomic(health, _hdoc(cid, state, el, 0.0))
        time.sleep(0.1)


def _perf_loop(cid, opts, stop, sender, lock, health, sd):
    """FAZ 07-A Profil A: model YOK; GERÇEK telemetry.CameraTelemetry (+ varsa gerçek DurableSender) bilinen bir yükle
    beslenir: kaynak 'fps' kare/sn üretir, işçi her 'stride'. kareyi işler, işleme 'infer_ms' sürer (uyku). İşleme
    süresi kare aralığını aşarsa kare atlanmaz (stream_buffer gibi) -> gecikme birikir. Böylece ölçüm kodunun FPS /
    gecikme / yüzdelik çıktısı bilinen doğruya karşı sınanır. Ölçümler origin=synthetic olarak işaretlenir."""
    import random as _random

    import numpy as np
    import telemetry
    p = opts["perf"]
    if p.get("policy") == "fresh":                              # FAZ 07-A.1: gerçek framesource okuyucusu
        return _perf_loop_fresh(cid, opts, stop, sender, lock, sd)
    src_fps, stride = float(p.get("fps", 10)), int(p.get("stride", 1))
    infer_ms, jitter = float(p.get("infer_ms", 10)), float(p.get("jitter_ms", 0))
    events_every = int(p.get("events_every", 0))
    lose_every = int(p.get("lose_every", 0))       # TEST hata enjeksiyonu: üretilip outbox'a hiç yazılmayan olay
    period = stride / src_fps
    rng = _random.Random(p.get("seed", 7))
    nrng = np.random.default_rng(p.get("seed", 7))
    tel = telemetry.CameraTelemetry(cid, device="cpu", sample_resources=True)
    tel.set_output(health)
    tel.start_flusher()
    run_id = str(uuid.uuid4())
    tel.run_started(run_id, loop=1, source_kind="synthetic", fps=src_fps, width=128, height=72, vid_stride=stride)
    tel.set_queue_mode("synthetic_paced", None)
    emitted = open(sd / f"perf_emitted_{cid}_{os.getpid()}.txt", "a", encoding="utf-8")
    t_start = due = time.monotonic()
    idx = 0
    pc = time.perf_counter
    try:
        while True:
            _alive_budget()
            if stop.is_set():
                break
            el = time.monotonic() - t_start
            ex = opts.get("worker_exit_after")
            if ex is not None and el >= ex:
                emitted.close()
                os._exit(int(opts.get("worker_exit_code", 1)))
            due += period
            w0 = pc()
            wait = due - time.monotonic()
            if wait > 0:
                time.sleep(wait)                                # kaynak bir sonraki kareyi henüz üretmedi
            got = pc()
            busy = max(0.0, infer_ms + (rng.uniform(-jitter, jitter) if jitter else 0.0))
            time.sleep(busy / 1e3)                              # 'çıkarım'
            inf_done = pc()
            idx += 1
            t = idx * period
            events = []
            if events_every and idx % events_every == 0:
                events = [{"event_id": str(uuid.uuid4()), "run_id": run_id, "incident_id": str(uuid.uuid4()),
                           "camera_id": cid, "type": "start", "t": round(t, 2), "pid": idx, "missing": ["helmet"]}]
            img = nrng.integers(0, 255, (72, 128, 3), dtype=np.uint8)
            tel.frame(t=t, frame=img, persons=[], statuses={}, stage_ms={}, events=events)
            if events and lose_every and (idx // events_every) % lose_every == 0:
                events = []                                     # sayıldı (telemetri) ama hiç kalıcılaşmadı
            if events and sender is not None:
                sender.submit(None, {}, events)
                for e in events:
                    emitted.write(e["event_id"] + "\n")
                emitted.flush()
            end = pc()
            st = {"source_wait_ms": (got - w0) * 1e3, "inference_ms": (inf_done - got) * 1e3,
                  "frame_ms": (end - w0) * 1e3, "submit_ms": (end - inf_done) * 1e3}
            if events:
                st["event_to_outbox_ms"] = (end - inf_done) * 1e3   # dedektörle aynı: çıkarım bitti -> outbox
            tel.timings_add(st)
    finally:
        if stop.is_set():
            tel.run_ended("interrupted")
            if sender is not None:
                sender.close(2.0)
            if lock is not None:
                lock.release()
            emitted.close()
    sys.exit(0)


class _PacedCap:
    """Gerçek zamanlı sahte canlı kaynak (OpenCV VideoCapture arayüzü): grab() bir sonraki kare zamanına kadar bekler
    (kamera tüketiciyi beklemez — okuyucu geride kalırsa kareler gecikmeden ardışık okunur)."""

    def __init__(self, fps, stop, seed=7):
        import numpy as np
        self.period, self.next, self.stop = 1.0 / fps, time.perf_counter(), stop
        self.rng = np.random.default_rng(seed)

    def grab(self):
        self.next += self.period
        d = self.next - time.perf_counter()
        if d > 0:
            time.sleep(d)
        _alive_budget()
        return not self.stop.is_set()

    def retrieve(self):
        return True, self.rng.integers(0, 255, (72, 128, 3), dtype="uint8")

    def release(self):
        pass


def _perf_loop_fresh(cid, opts, stop, sender, lock, sd):
    """FAZ 07-A.1 Profil A 'fresh': aynı bilinen yük, ama kaynak GERÇEK framesource.LiveFrameReader (sınırlı kuyruk,
    en eskiyi at, yaş kapısı) ile okunur ve telemetri 'fresh' muhasebesini (gerçek kod) doldurur."""
    import random as _random

    import framesource
    import telemetry
    p = opts["perf"]
    src_fps, stride = float(p.get("fps", 10)), int(p.get("stride", 1))
    infer_ms, jitter = float(p.get("infer_ms", 10)), float(p.get("jitter_ms", 0))
    events_every = int(p.get("events_every", 0))
    cfg = framesource.policy_config({"LIVE_FRAME_POLICY": "fresh",
                                     "LIVE_QUEUE_CAPACITY": str(p.get("capacity", 2)),
                                     "LIVE_MAX_FRAME_AGE_SEC": str(p.get("max_age_sec", 1.0))})
    rng = _random.Random(p.get("seed", 7))
    health = _outbox_dir() / f"{cid}.health.json"
    tel = telemetry.CameraTelemetry(cid, device="cpu", sample_resources=True)
    tel.set_output(health)
    tel.start_flusher()
    run_id = str(uuid.uuid4())
    tel.run_started(run_id, loop=1, source_kind="synthetic", fps=src_fps, width=128, height=72, vid_stride=stride)
    tel.set_frame_policy("fresh", "fresh", "synthetic_live_bench", cfg)
    tel.set_queue_mode("fresh_bounded", cfg["capacity"])
    reader = framesource.LiveFrameReader(_PacedCap(src_fps, stop, p.get("seed", 7)), stride=stride,
                                         capacity=cfg["capacity"], max_age_sec=cfg["max_age_sec"], camera_id=cid,
                                         session_id=run_id, instance_id=tel.instance_id,
                                         source_kind="synthetic").start()
    tel.attach_reader(reader)
    emitted = open(sd / f"perf_emitted_{cid}_{os.getpid()}.txt", "a", encoding="utf-8")
    t_start = time.monotonic()
    pc = time.perf_counter
    t_base, idx = None, 0
    try:
        loop_end = pc()
        for pkt in reader.frames(stop):
            _alive_budget()
            ex = opts.get("worker_exit_after")
            if ex is not None and time.monotonic() - t_start >= ex:
                emitted.close()
                os._exit(int(opts.get("worker_exit_code", 1)))
            got = pc()
            busy = max(0.0, infer_ms + (rng.uniform(-jitter, jitter) if jitter else 0.0))
            time.sleep(busy / 1e3)
            inf_done = pc()
            idx += 1
            if t_base is None:
                t_base = pkt.read_mono - stride / src_fps
            t = pkt.read_mono - t_base                           # detector._process ile aynı: host okuma zamanı
            events = []
            if events_every and idx % events_every == 0:
                events = [{"event_id": str(uuid.uuid4()), "run_id": run_id, "incident_id": str(uuid.uuid4()),
                           "camera_id": cid, "type": "start", "t": round(t, 2), "pid": idx, "missing": ["helmet"]}]
            age = tel.fresh_result(read_mono=pkt.read_mono, deq_mono=pkt.deq_mono, done_mono=pc())
            tel.queue_depth(pkt.depth_at_deq)
            tel.frame(t=t, frame=pkt.image, persons=[], statuses={}, stage_ms={}, events=events, lag_sec=age)
            if events and sender is not None:
                sender.submit(None, {}, events)
                for e in events:
                    emitted.write(e["event_id"] + "\n")
                emitted.flush()
            end = pc()
            st = {"source_wait_ms": (got - loop_end) * 1e3, "inference_ms": (inf_done - got) * 1e3,
                  "frame_ms": (end - loop_end) * 1e3, "submit_ms": (end - inf_done) * 1e3}
            if events:
                st["event_to_outbox_ms"] = (end - inf_done) * 1e3
            tel.timings_add(st)
            loop_end = pc()
    finally:
        reader.close(2.0)
        tel.detach_reader()
        if stop.is_set():
            tel.run_ended("interrupted")
            if sender is not None:
                sender.close(2.0)
            if lock is not None:
                lock.release()
            emitted.close()
    sys.exit(0)


def main_real(opts, n, sd):
    import camwatch
    ob_dir = _outbox_dir()
    ob_dir.mkdir(parents=True, exist_ok=True)
    cams = opts.get("cams", ["camA", "camB"])
    ctx = mp.get_context("spawn")
    stop = ctx.Event()

    def spawn(cid):
        p = ctx.Process(target=worker_real, args=(cid, opts, stop), daemon=True)
        p.start()
        return p
    procs = {cid: spawn(cid) for cid in cams}
    writer = runstate.RunStateWriter.from_env(ob_dir)
    files = {cid: {"health_file": str(ob_dir / f"{cid}.health.json"),
                   "status_file": str(ob_dir / f"{cid}.status.json")} for cid in cams}
    recovery = None
    if camwatch.camera_restart_enabled():
        mem = opts.get("camera_mem_probe_mb")                   # bellek kapısı senaryosu: sırayla dönen değerler
        seq = list(mem) if mem else None

        def probe():
            return (seq.pop(0) if len(seq) > 1 else seq[0]) * 1024 * 1024
        recovery = camwatch.CameraRecovery.from_env(mem_probe=probe if seq else None)
    t0 = time.monotonic()

    def sleep(dt):
        _alive_budget()
        el = time.monotonic() - t0
        if opts.get("crash_after") is not None and el >= opts["crash_after"]:
            os._exit(int(opts.get("crash_code", 1)))           # ani ölüm: worker'lar yetim kalır (job temizler)
        trigger = sd / "crash_now"
        if opts.get("crash_on_file") and trigger.exists():      # test tetikler (zamanlamadan bağımsız)
            trigger.unlink()
            os._exit(1)
        time.sleep(dt)
    sys.exit(camwatch.watch(procs, stop, writer, runstate.supervised(), files=files, sleep=sleep, tick=0.1,
                            drain_timeout=2.0, shutdown_timeout=5.0, respawn=spawn if recovery else None,
                            recovery=recovery, log=lambda m: print(m, flush=True)))


def _hdoc(cid, state, state_for, lfa):
    flags = ["camera_disconnected"] if state in ("reconnecting", "disconnected") else []
    if state == "connected" and lfa >= 5:
        flags.append("stalled")
    return {"camera_id": cid, "pid": os.getpid(), "state": state, "state_for_sec": round(state_for, 2),
            "last_frame_age_sec": round(lfa, 2) if state == "connected" else None, "flags": flags,
            "counters": {"reconnect_attempts": 1 if state == "reconnecting" else 0}}


# ---------------------------------------------------------------- ana süreç
def main():
    opts, n, sd = _incarnation()
    (sd / f"env_{n}.json").write_text(json.dumps({"keys": sorted(os.environ), "argv": sys.argv[1:],
                                                  "in_job": _in_job()}))
    ballast = bytearray(int(opts.get("mem_mb", 0)) * 1024 * 1024)       # noqa: F841 — RSS ölçümü için
    if "exit_code" in opts and not opts.get("exit_after"):
        sys.exit(int(opts["exit_code"]))
    if opts.get("watch") == "real":
        return main_real(opts, n, sd)
    ob_dir = _outbox_dir()
    ob_dir.mkdir(parents=True, exist_ok=True)
    inc_stop = str(sd / f"inc_stop_{n}")
    cams = opts.get("cams", ["camA", "camB"])
    ctx = mp.get_context("spawn")                     # gerçek dedektörle aynı topoloji (worker PID'i = os.getpid())
    procs = {cid: ctx.Process(target=worker, args=(cid, opts, inc_stop), daemon=True) for cid in cams}
    for p in procs.values():
        p.start()
    (sd / f"workers_{n}.json").write_text(json.dumps({c: p.pid for c, p in procs.items()}))
    writer = None if opts.get("no_manifest") else runstate.RunStateWriter.from_env(ob_dir)
    stop_file = runstate.stop_file()
    t0 = time.monotonic()

    def write(phase):
        if writer is None:
            return
        ws = {}
        for cid, p in procs.items():
            code = _code(p)
            ws[cid] = {"pid": opts.get("fake_worker_pid") or p.pid, "alive": code is None, "exitcode": code,
                       "health_file": str(ob_dir / f"{cid}.health.json"),
                       "status_file": str(ob_dir / f"{cid}.status.json")}
        writer.write(ws, phase)

    def stop_workers():
        Path(inc_stop).write_text("x")
        for p in procs.values():
            p.join(5)
            if p.is_alive():
                p.terminate()

    while True:
        _alive_budget()
        el = time.monotonic() - t0
        if opts.get("crash_after") is not None and el >= opts["crash_after"]:
            os._exit(int(opts.get("crash_code", 1)))      # ani ölüm: worker'lar yetim kalır
        if opts.get("hang_main_after") is not None and el >= opts["hang_main_after"]:
            while True:                                  # ana döngü dondu (süreç canlı, manifest güncellenmiyor)
                _alive_budget()
                time.sleep(0.2)
        if opts.get("exit_after") is not None and el >= opts["exit_after"]:
            stop_workers()
            sys.exit(int(opts.get("exit_code", 0)))
        if stop_file is not None and stop_file.exists() and not opts.get("ignore_stop"):
            write("stopping")
            stop_workers()
            write("exited")
            sys.exit(0)
        codes = {c: _code(p) for c, p in procs.items()}
        if any(c not in (None, 0) for c in codes.values()):  # supervisor modu fail-fast (detector._watch ile aynı)
            write("stopping")
            stop_workers()
            sys.exit(runstate.EXIT_WORKER_FAILED)
        if all(c == 0 for c in codes.values()):
            sys.exit(0)
        write("running")
        time.sleep(0.1)


def _code(p):
    return None if p.is_alive() else p.exitcode


def _in_job() -> bool:
    if os.name != "nt":
        return False
    import procutil
    return procutil.current_process_in_job()


if __name__ == "__main__":
    main()
