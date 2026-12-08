"""FAZ 9 operasyonel gözlem — dedektör tarafı. Karar mantığını DEĞİŞTİRMEZ; yalnız ölçer ve raporlar.

Kamera (süreç) başına tek CameraTelemetry: süreç çalışma süresi, kamera bağlantı durumu, işlenen/kaynak FPS, kare
işleme süresi p50/p95/p99, kaynak zaman çizelgesine göre gecikme (lag), YOLO/ByteTrack/PPEMonitor süreleri,
CPU/RAM/GPU, sinyal kaybı (tek renk kare) ve donmuş görüntü işaretleri, ANALİZ KAPSAMI (güvenilirlik kapısı).

Gizlilik/kardinalite: kaynak adresi, token, görüntü içeriği, event_id/incident_id YOK. Track kimlikleri yalnız
süreç içi sayımda kullanılır; dışarı yalnız sayılar çıkar. Bellek sınırlı (kayan pencere + kapanan track'ler sayaca
dönüşür). Maliyet: kare başına birkaç sayaç güncellemesi + 64x36 küçültülmüş griden sinyal/donma denetimi; kaynak
örnekleme ve dosya yazımı HEALTH_EVERY saniyede bir.

Track sayısı benzersiz kişi sayısı DEĞİLDİR (ByteTrack aynı kişiye yeni kimlik verebilir; FAZ 8 parçalanma bulgusu).
ANALIZ durumu uygun (COMPLIANT) sayılmaz; burada 'değerlendirilemeyen' olarak ayrı raporlanır."""
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path

import perfstats
import ppe_core as core

GATE_REASONS = ("low_conf", "too_small", "edge")     # ppe_core.PPEMonitor güvenilirlik kapısının üç koşulu
# FAZ 07-A performans ölçümü (yalnız ölçüm): kayan pencerede işlenen FPS, kare muhasebesi, kuyruk derinliği,
# yeterli örnek şartlı yüzdelikler. Ölçüm kaynağı (origin) üretim verisinin test verisiyle karışmaması içindir.
PERF_SCHEMA = "ppe.camera-perf/1"
PERF_FPS_WINDOW_SEC = float(os.getenv("PERF_FPS_WINDOW_SEC", 10))
PERF_ORIGINS = ("production", "benchmark", "synthetic")
_PROFILE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,40}$")


def perf_origin(environ=None) -> tuple[str, str | None]:
    """(origin, profile): PPE_PERF_ORIGIN (production|benchmark|synthetic; tanımsız/geçersiz -> production) ve
    PPE_BENCH_PROFILE (sabit sözlük kodu; aksi None). Benchmark profili verilmişse origin en az 'benchmark' olur."""
    env = os.environ if environ is None else environ
    origin = (env.get("PPE_PERF_ORIGIN") or "").strip().lower()
    profile = (env.get("PPE_BENCH_PROFILE") or "").strip()
    profile = profile if _PROFILE_RE.match(profile) else None
    if origin not in PERF_ORIGINS:
        origin = "benchmark" if profile else "production"
    return origin, profile


def loader_queue_depth(model) -> int | None:
    """Ultralytics LoadStreams kuyruğundaki bekleyen kare sayısı (canlı akış). Dosya kaynağında kuyruk yoktur -> None.
    Yalnız okuma (list uzunluğu); okuyucu thread'ine dokunulmaz."""
    ds = getattr(getattr(model, "predictor", None), "dataset", None)
    imgs = getattr(ds, "imgs", None)
    if isinstance(imgs, list) and imgs and isinstance(imgs[0], list):
        return len(imgs[0])
    return None
HEALTH_EVERY = float(os.getenv("HEALTH_EVERY", 5))   # kaynak örnekleme + health.json yazma aralığı (sn)
LATENCY_WINDOW = int(os.getenv("HEALTH_WINDOW", 600))   # yüzdelikler için son N kare
LAG_WARN_SEC = float(os.getenv("LAG_WARN_SEC", 2.0))     # kaynak zaman çizelgesinin bu kadar gerisinde: uyarı
FREEZE_WARN_SEC = float(os.getenv("FREEZE_WARN_SEC", 10.0))   # bu kadar süre birebir aynı kare: donmuş olabilir
LONG_UNEVALUATED_SEC = float(os.getenv("LONG_UNEVALUATED_SEC", 10.0))   # bu kadar süredir karar alamayan kişi
STALL_WARN_SEC = float(os.getenv("STALL_WARN_SEC", 5.0))      # bağlıyken bu kadar süre hiç kare gelmedi: 'stalled'
NO_SIGNAL_STD = 2.0                                  # küçültülmüş griden std < 2: tek renk kare (sinyal yok)
# FAZ 07-A.1 (yalnız LIVE_FRAME_POLICY=fresh kaynaklarda): son FRESH_WINDOW_SEC içinde yük kaynaklı atılan kare oranı
# (kuyruk taşması + bayat) >= DROP_WARN_RATIO ise 'frames_dropped'; bayat kare atıldıysa veya sonuç yaşı sınırı aştıysa
# 'stale_frames'. Eşikler test ortamı başlangıç değerleridir (üretim standardı değil; rapor §9).
FRESH_WINDOW_SEC = float(os.getenv("FRESH_WINDOW_SEC", 10.0))
DROP_WARN_RATIO = float(os.getenv("DROP_WARN_RATIO", 0.10))
FRESHNESS_SCHEMA = "ppe.frame-freshness/1"


def gate_reasons(box, conf, frame_wh) -> tuple:
    """PPEMonitor.update içindeki 'reliable' koşulunun tersinin nedenleri (aynı sabitler, aynı karşılaştırmalar).
    Boş demet = kişi bu karede değerlendirmeye alınır. tests/test_telemetry.py eşdeğerliği PPEMonitor ile doğrular."""
    W, H = frame_wh
    x1, y1, x2, y2 = box
    out = []
    if not conf >= core.PERSON_CONF_MIN:
        out.append("low_conf")
    if not (y2 - y1) >= core.MIN_PERSON_H_PX:
        out.append("too_small")
    if not (x1 > core.EDGE_MARGIN_PX and y1 > core.EDGE_MARGIN_PX
            and x2 < W - core.EDGE_MARGIN_PX and y2 < H - core.EDGE_MARGIN_PX):
        out.append("edge")
    return tuple(out)


def percentiles(values, ps=(50, 95, 99)) -> dict:
    """Doğrusal enterpolasyonlu yüzdelikler (numpy 'linear' ile aynı). Boş -> None değerler (uydurma yok)."""
    xs = sorted(v for v in values if v is not None)
    out = {}
    for p in ps:
        if not xs:
            out[f"p{p}"] = None
            continue
        k = (len(xs) - 1) * p / 100
        f = int(k)
        c = min(f + 1, len(xs) - 1)
        out[f"p{p}"] = round(xs[f] + (xs[c] - xs[f]) * (k - f), 3)
    out["max"] = round(xs[-1], 3) if xs else None
    out["n"] = len(xs)
    return out


def install_tracker_timer(model, sink: dict) -> None:
    """ByteTrack süresini ölçmek için predictor.trackers[*].update sarılır. Argümanlar/dönüş değeri aynen geçer
    (takip kararı değişmez; FAZ 8 eşdeğerlik testi aynı sarmalayıcıyla 60/60 kare özdeş)."""
    pred = getattr(model, "predictor", None)
    for trk in getattr(pred, "trackers", None) or []:
        if getattr(trk.update, "_ppe_timed", False):
            continue
        orig = trk.update

        def timed(*a, _orig=orig, **kw):
            s = time.perf_counter()
            try:
                return _orig(*a, **kw)
            finally:
                sink["bytetrack_ms"] = (time.perf_counter() - s) * 1e3
        timed._ppe_timed = True
        trk.update = timed


class _Resources:
    """Süreç CPU/RAM/tanıtıcı/thread + GPU (torch ayrılan bellek, NVML kullanım). Bağımlılık yoksa alan None."""

    def __init__(self, device: str | None):
        self.proc = None
        try:
            import psutil
            self.proc = psutil.Process()
            self.proc.cpu_percent(None)
        except Exception:                                  # noqa: BLE001
            pass
        self.gpu_index = int(device) if isinstance(device, str) and device.isdigit() else None
        self.nvml = None
        if self.gpu_index is not None:
            try:
                import pynvml
                pynvml.nvmlInit()
                self.nvml = (pynvml, pynvml.nvmlDeviceGetHandleByIndex(self.gpu_index))
            except Exception:                              # noqa: BLE001
                self.nvml = None

    def sample(self) -> dict:
        out = {"cpu_percent": None, "rss_mb": None, "threads": None, "handles": None,
               "gpu_util_percent": None, "gpu_mem_used_mb": None, "gpu_mem_total_mb": None,
               "torch_allocated_mb": None, "torch_reserved_mb": None}
        if self.proc is not None:
            try:
                with self.proc.oneshot():
                    out["cpu_percent"] = round(self.proc.cpu_percent(None), 1)
                    out["rss_mb"] = round(self.proc.memory_info().rss / 2**20, 1)
                    out["threads"] = self.proc.num_threads()
                    out["handles"] = (self.proc.num_handles() if hasattr(self.proc, "num_handles")
                                      else self.proc.num_fds())
            except Exception:                              # noqa: BLE001
                pass
        # FAZ 07-A: GPU ölçülemiyorsa değer None kalır ve nedeni ayrı yazılır (0 gösterilmez)
        out["gpu_status"] = "not_cuda_device" if self.gpu_index is None else "nvml_unavailable"
        if self.nvml is not None:
            nv, h = self.nvml
            try:
                out["gpu_util_percent"] = nv.nvmlDeviceGetUtilizationRates(h).gpu
                mem = nv.nvmlDeviceGetMemoryInfo(h)
                out["gpu_mem_used_mb"] = round(mem.used / 2**20, 1)
                out["gpu_mem_total_mb"] = round(mem.total / 2**20, 1)
                out["gpu_status"] = "ok"
            except Exception:                              # noqa: BLE001
                out["gpu_status"] = "nvml_error"
        if self.gpu_index is not None:
            try:
                import torch
                if torch.cuda.is_available():
                    out["torch_allocated_mb"] = round(torch.cuda.memory_allocated(self.gpu_index) / 2**20, 1)
                    out["torch_reserved_mb"] = round(torch.cuda.memory_reserved(self.gpu_index) / 2**20, 1)
            except Exception:                              # noqa: BLE001
                pass
        return out


class CameraTelemetry:
    """Tek kameranın ölçümleri. Üretici (run_once) thread'inden güncellenir; snapshot() başka thread'den okunabilir."""
    STAGES = ("frame_ms", "wait_ms", "preprocess_ms", "inference_ms", "postprocess_ms", "bytetrack_ms", "match_ms",
              "monitor_ms", "render_ms", "submit_ms", "source_wait_ms", "decision_ms", "event_to_outbox_ms")
    HIST_STAGES = ("frame_ms", "inference_ms", "preprocess_ms", "event_to_outbox_ms")
    ACC_KEYS = ("source_frames_read", "stride_skips", "frames_decoded", "decode_failures", "queue_overflow", "stale",
                "dequeued", "format_changes", "pts_valid", "pts_invalid", "pts_resets", "pts_gap_frames")

    def __init__(self, camera_id: str, *, device: str | None = None, window: int = LATENCY_WINDOW,
                 clock=time.monotonic, wall=time.time, sample_resources: bool = True, environ=None):
        self.camera_id = camera_id
        self.clock, self.wall = clock, wall
        self.lock = threading.Lock()
        self.started_mono = clock()
        self.started_at = wall()
        # FAZ 07-A: süreç örneği kimliği. Kamera süreci yeniden başlarsa sayaçlar sıfırdan başlar ve kimlik değişir;
        # toplayıcılar eski süreç ölçümlerini yenisiyle BİRLEŞTİRMEZ (seri anahtarı = kamera + instance_id).
        self.instance_id = secrets.token_hex(6)
        self.origin, self.profile = perf_origin(environ)
        self.window = window
        self.fps_window = perfstats.RateWindow(PERF_FPS_WINDOW_SEC)
        self.frames = {"processed": 0, "source_consumed_est": 0, "skipped_stride": 0}
        self.queue = {"mode": None, "capacity": None, "depth": deque(maxlen=window), "max": 0}
        self.last_frame_wall = None
        self.timings = {k: deque(maxlen=window) for k in self.STAGES}
        # FAZ 07-B: süreç ömrü boyunca birikimli (pencere DEĞİL) — tüm koşu p95/p99 ve eşik aşım oranı için
        self.hist = {k: perfstats.LatencyHistogram() for k in self.HIST_STAGES}
        self.lag = deque(maxlen=window)
        self.startup = deque(maxlen=100)                   # run başlangıcı -> ilk kare (kaynak açma + model hazırlığı)
        self.state, self.state_since, self.last_error = "starting", clock(), None
        self.run = {"run_id": None, "loop": 0, "source_kind": None, "source_fps": None, "width": None, "height": None,
                    "vid_stride": None, "started_mono": None, "first_mono": None, "first_t": None,
                    "startup_sec": None, "frames": 0, "t": 0.0, "max_gap_sec": 0.0, "no_signal": 0}
        self.counters = {"frames_processed": 0, "runs_started": 0, "runs_finished": 0, "runs_failed": 0,
                         "source_open_failures": 0, "reconnect_attempts": 0, "no_signal_frames": 0,
                         "events_start": 0, "events_end": 0, "events_ongoing": 0}
        self.cov = {"track_frames": 0, "track_frames_unevaluated": 0,
                    "unevaluated_by_reason": {r: 0 for r in GATE_REASONS},
                    "track_frames_analyzing": 0, "tracks_closed": 0, "tracks_closed_never_evaluated": 0,
                    "never_evaluated_sec": deque(maxlen=1000), "never_evaluated_reason": {r: 0 for r in
                                                                                          GATE_REASONS + ("warmup",)}}
        self.tracks = {}                                   # pid -> {first, last, frames, gated, decided, reasons}
        self.current = {"visible": 0, "decided": 0, "analyzing": 0, "analyzing_by_reason": {}, "stale_decision": 0}
        self.proc_fps, self._fps_tick, self._fps_n = 0.0, clock(), 0
        self.signal = {"no_signal": False, "frozen_sec": 0.0}
        self._last_sig, self._same_since = None, None
        self.resources = _Resources(device) if sample_resources else None
        self.res_last = {}
        self.out_path: Path | None = None
        self._written = 0.0
        self.last_frame_mono = None
        self._write_lock = threading.Lock()
        self._flusher = None
        # FAZ 07-A.1 kare tazeliği (yalnız 'fresh' politikalı canlı kaynakta dolu). Sayaçlar bu süreç örneğine aittir;
        # run bitince okuyucu sayaçları 'acc_total'a eklenir (yeniden bağlanmada toplam sürer, yeniden başlatmada sıfır).
        self.fresh = {"requested": None, "effective": None, "reason": None, "max_age_sec": None, "gap_warn_sec": None,
                      "capacity": None}
        self.reader = None
        self.acc_total = {k: 0 for k in self.ACC_KEYS}
        self.acc_bp_sec = 0.0
        self.age_result = deque(maxlen=window)          # çekim(host okuma) -> sonuç (çıkarım+karar bitti), sn
        self.age_dequeue = deque(maxlen=window)         # host okuma -> kuyruktan alınma, sn
        self.fresh_counts = {"late_results": 0, "discontinuities": 0}
        self.fresh_max_gap = 0.0
        self.last_fresh_read = None
        self.last_valid_wall = None
        self.acc_samples = deque(maxlen=4096)           # (mono, çözülen, yük düşmesi, bayat) — pencere oranı için
        # FAZ 07-A.2 kaynak zamanlaması: geçerli PTS varsa göreli varış gecikmesi (mutlak çekim gecikmesi DEĞİL)
        self.arrival = deque(maxlen=window)
        self.arrival_current = None
        self.pts_quality = None
        self.fmt = {"changes": 0, "last": None}

    # ------------------------------------------------ yaşam döngüsü
    def set_output(self, path) -> None:
        self.out_path = Path(path) if path else None

    def start_flusher(self) -> None:
        """Sağlık dosyasını kare döngüsünden BAĞIMSIZ yazar: kaynak okuması bloke olsa (donmuş akış) bile dosya
        güncel kalır ve 'stalled' işareti görünür."""
        if self._flusher is not None or self.out_path is None:
            return

        def loop():
            while True:
                time.sleep(HEALTH_EVERY)
                self.flush(force=True)
        self._flusher = threading.Thread(target=loop, daemon=True, name=f"health-{self.camera_id}")
        self._flusher.start()

    def _set_state(self, state, error=None):
        if state != self.state:
            self.state, self.state_since = state, self.clock()
        if error is not None:
            self.last_error = str(error)[:200]

    def run_started(self, run_id, *, loop, source_kind, fps, width, height, vid_stride):
        with self.lock:
            self._close_tracks()
            self.run = {"run_id": str(run_id), "loop": loop, "source_kind": source_kind, "source_fps": round(fps, 2),
                        "width": width, "height": height, "vid_stride": vid_stride, "started_mono": self.clock(),
                        "first_mono": None, "first_t": None, "startup_sec": None, "frames": 0, "t": 0.0,
                        "max_gap_sec": 0.0, "no_signal": 0}
            self.counters["runs_started"] += 1
            self._last_sig, self._same_since = None, None
            self.last_frame_mono = None                    # önceki run'ın son karesi yeni run'da 'stalled' sayılmasın
            self.fps_window.reset()                        # yeni run: kaynak açma süresi FPS'i düşürmesin
            self._set_state("connected")

    def set_queue_mode(self, mode: str | None, capacity: int | None = None) -> None:
        """Kaynak ile çıkarım arasındaki kuyruk: 'stream_buffer' (FIFO, dolunca okuyucu bekler; kare düşmez, gecikme
        birikir), 'latest_only' (yalnız son kare; eski kareler düşer), 'file_sync' (kuyruk yok; çözme döngüde)."""
        with self.lock:
            self.queue["mode"], self.queue["capacity"] = mode, capacity

    # ------------------------------------------------ FAZ 07-A.1 kare tazeliği
    def set_frame_policy(self, requested: str, effective: str, reason: str, cfg: dict | None = None) -> None:
        """Run başında: istenen ve uygulanan politika (fifo | fresh) + neden (sabit sözlük)."""
        cfg = cfg or {}
        with self.lock:
            self.fresh.update(requested=requested, effective=effective, reason=reason,
                              max_age_sec=cfg.get("max_age_sec") if effective == "fresh" else None,
                              gap_warn_sec=cfg.get("gap_warn_sec") if effective == "fresh" else None,
                              capacity=cfg.get("capacity") if effective == "fresh" else None)
            self.last_fresh_read = None                 # yeni run: kareler arası boşluk run'lar arasında hesaplanmaz

    def attach_reader(self, reader) -> None:
        """'fresh' run'ının okuyucusu (stats() sağlar). Sayaçları snapshot'ta canlı okunur."""
        with self.lock:
            self.reader = reader

    def detach_reader(self) -> None:
        """Run sonu: okuyucu sayaçları süreç örneği toplamına eklenir (aynı instance_id içinde; çift sayım yok)."""
        with self.lock:
            r, self.reader = self.reader, None
            if r is None:
                return
            st = r.stats()
            for k in self.ACC_KEYS:
                self.acc_total[k] += int(st.get(k) or 0)
            self.acc_bp_sec += float(st.get("backpressure_sec") or 0.0)
            self.pts_quality = st.get("pts_quality") or self.pts_quality

    def _acc_now(self) -> dict:
        """Kilit altında: toplam + canlı run sayaçları."""
        out = dict(self.acc_total)
        bp, active, depth = self.acc_bp_sec, False, None
        if self.reader is not None:
            st = self.reader.stats()
            for k in self.ACC_KEYS:
                out[k] += int(st.get(k) or 0)
            bp += float(st.get("backpressure_sec") or 0.0)
            active, depth = bool(st.get("backpressure_active")), st.get("queue_depth")
        out["backpressure_sec"], out["backpressure_active"], out["queue_depth_now"] = round(bp, 3), active, depth
        out["pts_quality"] = (st.get("pts_quality") if self.reader is not None else None) or self.pts_quality
        return out

    def _acc_sample(self, now) -> None:
        a = self._acc_now()
        self.acc_samples.append((now, a["frames_decoded"], a["queue_overflow"] + a["stale"], a["stale"]))

    def format_change(self, shape) -> None:
        """FAZ 07-A.2 sıralı yol: karenin boyutu açılıştaki boyuttan farklı (yalnız sayılır; her yeni boyut bir kez)."""
        with self.lock:
            shape = tuple(shape) if shape is not None else None
            if shape != self.fmt["last"]:
                self.fmt["changes"] += 1
                self.fmt["last"] = shape

    def fresh_result(self, *, read_mono: float, deq_mono: float | None, done_mono: float,
                     arrival_excess: float | None = None) -> float:
        """Taze kare işlendi (çıkarım + karar bitti). Üç zaman da OKUYUCUNUN saatindendir (framesource: perf_counter);
        telemetrinin kendi saatiyle karıştırılmaz. Döner: sonuç anındaki kare yaşı (sn)."""
        with self.lock:
            age = max(0.0, done_mono - read_mono)
            self.age_result.append(age)
            if deq_mono is not None:
                self.age_dequeue.append(max(0.0, deq_mono - read_mono))
            mx = self.fresh.get("max_age_sec")
            if mx is not None and age > mx:
                self.fresh_counts["late_results"] += 1
            gw = self.fresh.get("gap_warn_sec")
            if self.last_fresh_read is not None:
                gap = read_mono - self.last_fresh_read
                self.fresh_max_gap = max(self.fresh_max_gap, gap)
                if gw is not None and gap > gw:
                    self.fresh_counts["discontinuities"] += 1
            self.last_fresh_read = read_mono
            self.last_valid_wall = self.wall() - age     # gözlem anı (host okuma) — duvar saati yalnız gösterim için
            self.arrival_current = arrival_excess        # None = PTS yok/geçersiz (0 DEĞİL)
            if arrival_excess is not None:
                self.arrival.append(float(arrival_excess))
            self._acc_sample(self.clock())               # pencere oranı telemetri saatinde (ayrı seri)
        return age

    def _window_drop(self, now) -> dict:
        """Kilit altında: son FRESH_WINDOW_SEC içindeki yük kaynaklı düşme oranı ve bayat kare artışı."""
        self._acc_sample(now)
        s = [x for x in self.acc_samples if now - x[0] <= FRESH_WINDOW_SEC]
        if len(s) < 2 or s[-1][0] - s[0][0] < 1.0:
            return {"ratio": None, "stale_in_window": None, "window_sec": FRESH_WINDOW_SEC}
        dec, drop, stale = s[-1][1] - s[0][1], s[-1][2] - s[0][2], s[-1][3] - s[0][3]
        return {"ratio": round(drop / dec, 4) if dec > 0 else None, "stale_in_window": stale,
                "window_sec": round(s[-1][0] - s[0][0], 1)}

    def queue_depth(self, depth: int | None) -> None:
        if depth is None:
            return
        with self.lock:
            self.queue["depth"].append(int(depth))
            self.queue["max"] = max(self.queue["max"], int(depth))

    def run_disturbed(self) -> bool:
        """Bu run'da akış dondu (kareler arası >= STALL_WARN_SEC) veya sinyal kaybı (>= 3 tek renk kare) görüldü mü.
        Ultralytics okuma hatasında kendisi TEK bir siyah kare üretir; bu tek kare donma/sinyal kaybı sayılmaz."""
        with self.lock:
            return self.run["no_signal"] >= 3 or self.run["max_gap_sec"] >= STALL_WARN_SEC

    def run_ended(self, status: str, error=None):
        with self.lock:
            self._close_tracks()
            self.counters["runs_finished" if status in ("finished", "interrupted") else "runs_failed"] += 1
            if status == "disconnected":
                self.counters["source_lost"] = self.counters.get("source_lost", 0) + 1
            self._set_state({"finished": "ended", "interrupted": "stopped"}.get(status, "disconnected"), error)
            self.current = {"visible": 0, "decided": 0, "analyzing": 0, "analyzing_by_reason": {}, "stale_decision": 0}
        self.flush(force=True)

    def open_failed(self, error):
        with self.lock:
            self.counters["source_open_failures"] += 1
            self._set_state("disconnected", error)
        self.flush(force=True)

    def reconnecting(self):
        with self.lock:
            self.counters["reconnect_attempts"] += 1
            self._set_state("reconnecting")

    # ------------------------------------------------ kare
    def frame(self, *, t, frame, persons, statuses, stage_ms: dict, events=(), lag_sec=None):
        """Bir karenin ölçümleri. persons: [(pid, box, conf)], statuses: PPEMonitor.update çıktısı.
        lag_sec: FAZ 07-A.1 'fresh' politikasında ölçülen kare yaşı (host okuma -> sonuç); verilmezse zaman çizelgesi
        farkı (07-A tanımı) kullanılır."""
        now = self.clock()
        sig = _signal(frame)
        W, H = self.run["width"] or 0, self.run["height"] or 0
        if frame is not None and getattr(frame, "shape", None) is not None:
            H, W = frame.shape[:2]
        with self.lock:
            if self.run["first_mono"] is not None and self.last_frame_mono is not None:
                self.run["max_gap_sec"] = max(self.run["max_gap_sec"], round(now - self.last_frame_mono, 2))
            self.last_frame_mono = now
            self.last_frame_wall = self.wall()
            self.fps_window.mark(now)
            stride = self.run.get("vid_stride") or 1
            self.frames["processed"] += 1
            self.frames["source_consumed_est"] += stride   # okuyucu kare başına 'stride' kaynak karesi tüketir
            self.frames["skipped_stride"] += stride - 1    # bilinçli atlama (VID_STRIDE); yük kaynaklı DEĞİL
            self.counters["frames_processed"] += 1
            self.run["frames"] += 1
            self.run["t"] = t
            for k, v in stage_ms.items():
                if k in self.timings and v is not None:
                    self.timings[k].append(float(v))
                    if k in self.hist:
                        self.hist[k].add(v)
            if self.run["first_mono"] is None:          # ilk kare: başlangıç süresi ayrı ölçülür
                self.run["first_mono"], self.run["first_t"] = now, t
                if self.run["started_mono"] is not None:
                    self.run["startup_sec"] = round(now - self.run["started_mono"], 3)
                    self.startup.append(self.run["startup_sec"])
            # gecikme: ilk kareden bu yana geçen gerçek süre - işlenen kaynak süresi (birikme; başlangıç hariç)
            self.lag.append(float(lag_sec) if lag_sec is not None
                            else (now - self.run["first_mono"]) - (t - self.run["first_t"]))
            self._fps_n += 1
            if now - self._fps_tick >= 1.0:
                self.proc_fps = round(self._fps_n / (now - self._fps_tick), 2)
                self._fps_tick, self._fps_n = now, 0
            for e in events:
                key = f"events_{e.get('type')}"
                if key in self.counters:
                    self.counters[key] += 1
            # sinyal / donma
            if sig is not None:
                std, digest = sig
                self.signal["no_signal"] = std < NO_SIGNAL_STD
                if self.signal["no_signal"]:
                    self.counters["no_signal_frames"] += 1
                    self.run["no_signal"] += 1
                if digest == self._last_sig:
                    self._same_since = self._same_since or now
                else:
                    self._same_since = None
                self._last_sig = digest
                self.signal["frozen_sec"] = round(now - self._same_since, 1) if self._same_since else 0.0
            # kapsam
            cur = {"visible": 0, "decided": 0, "analyzing": 0, "analyzing_by_reason": {}, "stale_decision": 0}
            for pid, box, conf in persons:
                pid = int(pid)
                reasons = gate_reasons(box, conf, (W, H))
                st = statuses.get(pid, ("ANALIZ", 0, 0))[0]
                decided = st != "ANALIZ"
                tr = self.tracks.get(pid)
                if tr is None:
                    tr = self.tracks[pid] = {"first": t, "last": t, "frames": 0, "gated": 0, "decided": False,
                                             "reasons": {}}
                tr["last"], tr["frames"] = t, tr["frames"] + 1
                tr["decided"] = tr["decided"] or decided
                self.cov["track_frames"] += 1
                cur["visible"] += 1
                if reasons:
                    tr["gated"] += 1
                    self.cov["track_frames_unevaluated"] += 1
                    for r in reasons:
                        self.cov["unevaluated_by_reason"][r] += 1
                        tr["reasons"][r] = tr["reasons"].get(r, 0) + 1
                if decided:
                    cur["decided"] += 1
                    if reasons:
                        cur["stale_decision"] += 1         # karar önceki güvenilir karelerden; şu an ölçülemiyor
                else:
                    cur["analyzing"] += 1
                    self.cov["track_frames_analyzing"] += 1
                    why = reasons[0] if reasons else "warmup"
                    cur["analyzing_by_reason"][why] = cur["analyzing_by_reason"].get(why, 0) + 1
            self.current = cur
            # PPEMonitor STALE_SEC sonra kişiyi unutur; burada da kapanmış say (bellek sınırlı kalır)
            for pid in [p for p, tr in self.tracks.items() if t - tr["last"] > core.STALE_SEC]:
                self._close_track(pid)
        if self._flusher is None:
            self.flush()

    def timings_add(self, stage_ms: dict) -> None:
        with self.lock:
            for k, v in stage_ms.items():
                if k in self.timings and v is not None:
                    self.timings[k].append(float(v))
                    if k in self.hist:
                        self.hist[k].add(v)

    def _close_track(self, pid):
        tr = self.tracks.pop(pid)
        self.cov["tracks_closed"] += 1
        if not tr["decided"]:
            self.cov["tracks_closed_never_evaluated"] += 1
            self.cov["never_evaluated_sec"].append(round(tr["last"] - tr["first"], 2))
            why = max(tr["reasons"], key=tr["reasons"].get) if tr["reasons"] else "warmup"
            self.cov["never_evaluated_reason"][why] += 1

    def _close_tracks(self):
        for pid in list(self.tracks):
            self._close_track(pid)

    # ------------------------------------------------ çıktı
    def snapshot(self, resources: bool = True) -> dict:
        now = self.clock()
        if resources and self.resources is not None and (not self.res_last or now - self._written >= HEALTH_EVERY):
            self.res_last = self.resources.sample()
        with self.lock:
            lag = list(self.lag)
            cov = self.cov
            open_never = sum(1 for tr in self.tracks.values() if not tr["decided"])
            open_ages = [tr["last"] - tr["first"] for tr in self.tracks.values() if not tr["decided"]]
            open_long = sum(1 for a in open_ages if a >= LONG_UNEVALUATED_SEC)
            out = {
                "camera_id": self.camera_id,
                "pid": os.getpid(),                        # FAZ 05: supervisor bu dosyayı yalnız bu süreçle eşler
                "updated_at": _iso(self.wall()),
                "process_uptime_sec": round(now - self.started_mono, 1),
                "state": self.state, "state_for_sec": round(now - self.state_since, 1),
                "last_error": self.last_error,
                "run": {k: v for k, v in self.run.items() if k not in ("started_mono", "first_mono", "first_t")},
                "startup_sec": percentiles(self.startup, (50, 95)),
                "proc_fps": self.proc_fps,
                "last_frame_age_sec": round(now - self.last_frame_mono, 2) if self.last_frame_mono else None,
                "lag_sec": {"current": round(lag[-1], 3) if lag else None, **percentiles(lag, (50, 95))},
                "timings_ms": {k: percentiles(v) for k, v in self.timings.items()},
                "signal": dict(self.signal),
                "counters": dict(self.counters),
                "coverage": {
                    "track_frames": cov["track_frames"],
                    "track_frames_unevaluated": cov["track_frames_unevaluated"],
                    "unevaluated_by_reason": dict(cov["unevaluated_by_reason"]),
                    "track_frames_analyzing": cov["track_frames_analyzing"],
                    "tracks_seen": cov["tracks_closed"] + len(self.tracks),
                    "tracks_closed": cov["tracks_closed"],
                    "tracks_closed_never_evaluated": cov["tracks_closed_never_evaluated"],
                    "tracks_open_not_yet_evaluated": open_never,
                    "open_unevaluated_long": open_long,
                    "open_unevaluated_max_sec": round(max(open_ages), 1) if open_ages else 0.0,
                    "never_evaluated_reason": dict(cov["never_evaluated_reason"]),
                    "never_evaluated_duration_sec": percentiles(cov["never_evaluated_sec"], (50, 95)),
                    "current": dict(self.current),
                    "note": "track sayısı benzersiz kişi sayısı değildir; ANALIZ uygun sayılmaz",
                },
                "resources": dict(self.res_last),
                "perf": self._perf(now),
            }
        out["flags"] = health_flags(out)
        return out

    def _perf(self, now: float) -> dict:
        """FAZ 07-A ölçüm sözleşmesi (kilit altında çağrılır). Değerler 'measured' (doğrudan ölçüm), 'estimated'
        (varsayıma dayalı türetme; dayanağı 'basis' alanında) veya None (ölçülemez — sıfır gösterilmez)."""
        run = self.run
        stride = run.get("vid_stride") or 1
        src_fps = run.get("source_fps")
        kind = run.get("source_kind")
        fw = self.fps_window.rate(now)
        expected = round(src_fps / stride, 3) if src_fps else None
        lag = list(self.lag)
        q = self.queue
        timings = {k: perfstats.summarize(v) for k, v in self.timings.items()}
        fresh_on = self.fresh.get("effective") == "fresh"
        acc = self._acc_now() if fresh_on else None
        frames = {"processed": self.frames["processed"],
                  "source_consumed_est": self.frames["source_consumed_est"],
                  "skipped_stride": self.frames["skipped_stride"],
                  "dropped_load": 0 if kind == "file" else None,
                  "dropped_load_basis": ("file_loader_never_drops" if kind == "file" else
                                         "not_observable_in_loader" if kind else None),
                  "no_signal_frames": self.counters["no_signal_frames"],
                  "source_lost": self.counters.get("source_lost", 0),
                  "reconnect_attempts": self.counters["reconnect_attempts"],
                  "source_open_failures": self.counters["source_open_failures"]}
        if fresh_on:                                    # FAZ 07-A.1: okuyucu sayar (tahmin değil, ölçüm)
            frames.update(source_consumed_est=acc["source_frames_read"], skipped_stride=acc["stride_skips"],
                          dropped_load=acc["queue_overflow"] + acc["stale"], dropped_load_basis="fresh_queue_counted")
        return {
            "schema": PERF_SCHEMA, "instance_id": self.instance_id, "origin": self.origin, "profile": self.profile,
            "clock": "monotonic",
            "process_started_at": _iso(self.started_at),
            "last_frame_at": _iso(self.last_frame_wall) if self.last_frame_wall else None,
            "fps": {"processed_window": fw["rate"], "window_sec": fw["window_sec"],
                    "frames_in_window": fw["events_in_window"], "processed_1s": self.proc_fps,
                    "source_nominal": src_fps, "vid_stride": stride, "expected_processed": expected,
                    # okuyucunun tükettiği kaynak karesi hızı = işlenen x stride. Dosyada kesin; canlı akışta yükleyici
                    # kare düşürmüyorsa (stream_buffer) geçerli, 'latest_only' modunda alt sınırdır.
                    "input_consumed_est": round(fw["rate"] * stride, 3) if fw["rate"] is not None else None,
                    "basis": "processed_frames_in_window"},
            "frames": frames,
            "queue": {"mode": q["mode"], "capacity": q["capacity"],
                      "depth": perfstats.summarize(q["depth"], (50, 95)), "depth_max": q["max"],
                      "depth_last": q["depth"][-1] if q["depth"] else None},
            "latency_ms": timings,
            "latency_hist_ms": {"edges_ms": list(perfstats.HIST_EDGES_MS),
                                **{k: h.to_dict() for k, h in self.hist.items()}},
            "lag_sec": {"current": round(lag[-1], 3) if lag else None, **perfstats.summarize(lag, (50, 95, 99)),
                        "basis": ("host_frame_age" if fresh_on else "file_timeline" if kind == "file"
                                  else "synthetic_timeline" if kind == "synthetic"
                                  else "nominal_fps_assumed" if kind else None)},
            "accounting": self._accounting(kind, acc),
            "freshness": self._freshness(now, fresh_on),
            "sampling": {"method": "sliding_window", "window_frames": self.window,
                         "fps_window_sec": PERF_FPS_WINDOW_SEC, "note": perfstats.SAMPLING_NOTE},
        }

    def _accounting(self, kind, acc) -> dict:
        """FAZ 07-A.1 kare muhasebesi (kilit altında). Gözlenemeyen sayaç None + neden; 0 uydurulmaz."""
        processed = self.frames["processed"]
        if acc is not None:
            return {"basis": "fresh_reader_counted",
                    "source_frames_observed": acc["source_frames_read"], "frames_decoded": acc["source_frames_read"],
                    "frames_retrieved": acc["frames_decoded"], "stride_skips": acc["stride_skips"],
                    "queue_overflow_drops": acc["queue_overflow"], "stale_drops": acc["stale"],
                    "submitted_to_inference": acc["dequeued"], "processed_ok": processed,
                    "decode_failures": acc["decode_failures"],
                    "format_changes": acc["format_changes"],
                    # FAZ 07-A.2: geçerli PTS varsa PTS boşlukları yukarı akış kaybının ALT sınırıdır
                    "upstream_drops": acc["pts_gap_frames"] if acc.get("pts_quality") == "source_pts" else None,
                    "upstream_drops_basis": ("source_pts_gaps_lower_bound" if acc.get("pts_quality") == "source_pts"
                                             else "not_observable_ffmpeg_socket_camera"),
                    "queue_depth_now": acc["queue_depth_now"], "backpressure_sec": acc["backpressure_sec"],
                    "backpressure_active": acc["backpressure_active"]}
        unobs = None if kind != "file" else 0
        return {"basis": "file_loader_sync" if kind == "file" else "ultralytics_loader_not_observable" if kind
                else None,
                "source_frames_observed": self.frames["source_consumed_est"] if kind == "file" else None,
                "frames_decoded": self.frames["source_consumed_est"] if kind == "file" else None,
                "frames_retrieved": processed if kind == "file" else None,
                "stride_skips": self.frames["skipped_stride"] if kind == "file" else None,
                "queue_overflow_drops": unobs, "stale_drops": unobs, "submitted_to_inference": processed,
                "processed_ok": processed, "decode_failures": None, "format_changes": self.fmt["changes"],
                "upstream_drops": unobs, "upstream_drops_basis": "file_never_drops" if kind == "file"
                else "not_observable_in_loader" if kind else None,
                "queue_depth_now": None, "backpressure_sec": None, "backpressure_active": None}

    def _freshness(self, now, fresh_on) -> dict:
        """FAZ 07-A.1 kare tazeliği sözleşmesi (kilit altında). Saat: host monotonic; cihaz çekim zamanı DEĞİL."""
        f = self.fresh
        out = {"schema": FRESHNESS_SCHEMA, "requested": f["requested"], "effective": f["effective"],
               "reason": f["reason"], "clock": "host_monotonic_read",
               "note": "kare yaşı = host okuma -> sonuç; kamera/ağ tamponundaki süre dahil DEĞİL",
               "max_age_sec": f["max_age_sec"], "queue_capacity": f["capacity"], "gap_warn_sec": f["gap_warn_sec"],
               "age_at_result_sec": None, "age_at_dequeue_sec": None, "current_age_sec": None,
               "last_valid_analysis_at": None, "late_results": None, "discontinuities": None, "max_gap_sec": None,
               "window": None,
               # FAZ 07-A.2: hiçbir desteklenen kaynak cihaz çekim zaman damgası vermez -> mutlak gecikme bilinmez
               "capture_latency": "unknown", "capture_latency_basis": "no_device_capture_timestamp",
               "source_timing": {"pts_quality": None, "arrival_excess_sec": None, "current_arrival_excess_sec": None,
                                 "pts_resets": None, "pts_gap_frames": None,
                                 "note": "göreli varış gecikmesi: kaynak PTS'ine göre son 30 sn'deki en hızlı teslimden "
                                         "fazlası; sabit ağ gecikmesi görünmez"}}
        if not fresh_on:
            return out
        acc = self._acc_now()
        out["source_timing"].update(pts_quality=acc.get("pts_quality") or "unavailable",
                                    arrival_excess_sec=perfstats.summarize(self.arrival),
                                    current_arrival_excess_sec=None if self.arrival_current is None
                                    else round(self.arrival_current, 3),
                                    pts_resets=acc["pts_resets"], pts_gap_frames=acc["pts_gap_frames"])
        ar = list(self.age_result)
        out.update(age_at_result_sec=perfstats.summarize(ar), age_at_dequeue_sec=perfstats.summarize(
            self.age_dequeue), current_age_sec=round(ar[-1], 3) if ar else None,
            last_valid_analysis_at=_iso(self.last_valid_wall) if self.last_valid_wall else None,
            late_results=self.fresh_counts["late_results"], discontinuities=self.fresh_counts["discontinuities"],
            max_gap_sec=round(self.fresh_max_gap, 3), window=self._window_drop(now))
        return out

    def compact(self) -> dict:
        """Dashboard'a kare meta'sıyla giden küçük özet (yalnız sayılar ve sabit sözlük değerleri)."""
        s = self.snapshot(resources=False)
        t = s["timings_ms"]
        cur = s["coverage"]["current"]
        return {"state": s["state"], "uptime_sec": s["process_uptime_sec"], "proc_fps": s["proc_fps"],
                "source_fps": s["run"]["source_fps"], "vid_stride": s["run"]["vid_stride"],
                "lag_sec": s["lag_sec"]["current"], "last_frame_age_sec": s["last_frame_age_sec"], "frame_ms_p95": t["frame_ms"]["p95"],
                "inference_ms_p95": t["inference_ms"]["p95"], "flags": s["flags"],
                "coverage": {"visible": cur["visible"], "decided": cur["decided"], "analyzing": cur["analyzing"],
                             "analyzing_by_reason": cur["analyzing_by_reason"],
                             "stale_decision": cur["stale_decision"],
                             "track_frames": s["coverage"]["track_frames"],
                             "track_frames_unevaluated": s["coverage"]["track_frames_unevaluated"],
                             "track_frames_analyzing": s["coverage"]["track_frames_analyzing"],
                             "unevaluated_by_reason": s["coverage"]["unevaluated_by_reason"],
                             "tracks_closed_never_evaluated": s["coverage"]["tracks_closed_never_evaluated"],
                             "never_evaluated_max_sec": s["coverage"]["never_evaluated_duration_sec"]["max"],
                             "open_unevaluated_long": s["coverage"]["open_unevaluated_long"],
                             "open_unevaluated_max_sec": s["coverage"]["open_unevaluated_max_sec"],
                             "tracks_seen": s["coverage"]["tracks_seen"]},
                "reconnects": s["counters"]["reconnect_attempts"],
                # FAZ 07-A: dashboard performans satırı (yalnız sayılar ve sabit sözlük değerleri)
                "fps_window": s["perf"]["fps"]["processed_window"],
                "expected_fps": s["perf"]["fps"]["expected_processed"],
                "lag_basis": s["perf"]["lag_sec"]["basis"], "origin": s["perf"]["origin"],
                # FAZ 07-A.1 kare tazeliği (yalnız sayılar + sabit sözlük; 'fresh' değilse yaş/oran None)
                **_compact_fresh(s["perf"], s["run"].get("source_kind"))}

    def flush(self, force: bool = False) -> None:
        if self.out_path is None:
            return
        now = self.clock()
        if not force and now - self._written < HEALTH_EVERY:
            return
        data = self.snapshot()
        self._written = now
        with self._write_lock:                             # kare thread'i ve sağlık thread'i aynı dosyaya yazar
            try:
                tmp = Path(str(self.out_path) + ".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, self.out_path)
            except OSError:
                pass


def health_flags(s: dict) -> list:
    """Operatöre görünür sağlık işaretleri (sabit sözlük). 'İhlal yok' ile 'kamera izlenemiyor' ayrı tutulur."""
    flags = []
    if s["state"] in ("disconnected", "reconnecting"):
        flags.append("camera_disconnected")
    age = s.get("last_frame_age_sec")
    if s["state"] == "connected" and age is not None and age >= STALL_WARN_SEC:
        flags.append("stalled")                            # kaynak bağlı görünüyor ama kare gelmiyor
    if s["signal"]["no_signal"]:
        flags.append("no_signal")
    if s["signal"]["frozen_sec"] >= FREEZE_WARN_SEC:
        flags.append("frozen")
    lag = s["lag_sec"]["current"]
    if lag is not None and lag >= LAG_WARN_SEC:
        flags.append("lagging")
    if s["coverage"]["current"]["analyzing"]:
        flags.append("unevaluated_persons")
    if s["coverage"].get("open_unevaluated_long"):
        flags.append("unevaluated_long")                   # >= LONG_UNEVALUATED_SEC karar alamayan kişi var
    fr = (s.get("perf") or {}).get("freshness") or {}
    if fr.get("effective") == "fresh" and s["state"] == "connected":
        win = fr.get("window") or {}
        cur, mx = fr.get("current_age_sec"), fr.get("max_age_sec")
        arr = (fr.get("source_timing") or {}).get("current_arrival_excess_sec")
        if ((win.get("stale_in_window") or 0) > 0 or (cur is not None and mx is not None and cur > mx)
                or (arr is not None and mx is not None and cur is not None and cur + arr > mx)):
            flags.append("stale_frames")                   # eski kare atıldı / sonuç yaşı sınırı aştı
        if win.get("ratio") is not None and win["ratio"] >= DROP_WARN_RATIO:
            flags.append("frames_dropped")                 # analiz kapasitesi kaynak hızının altında
    return flags


def _compact_fresh(perf: dict, kind) -> dict:
    fr = perf.get("freshness") or {}
    pol = "fresh" if fr.get("effective") == "fresh" else "file" if kind == "file" else "fifo" if kind else None
    if pol != "fresh":
        # FAZ 07-A.2: sıralı canlı kuyrukta ölçülebilen tek şey kuyrukta bekleyen kare -> birikmenin ALT sınırı
        backlog = None
        q, fps = perf.get("queue") or {}, perf.get("fps") or {}
        depth = q.get("depth_last") if q.get("mode") == "stream_buffer" else None
        if pol == "fifo" and isinstance(depth, (int, float)) and fps.get("source_nominal"):
            backlog = round(depth * (fps.get("vid_stride") or 1) / fps["source_nominal"], 3)
        return {"frame_policy": pol, "frame_age_sec": None, "frame_age_p95_sec": None, "drop_ratio": None,
                "stale_drops": None, "arrival_delay_sec": None, "source_timestamp": None,
                "queue_backlog_min_sec": backlog}
    ar = fr.get("age_at_result_sec") or {}
    st = fr.get("source_timing") or {}
    return {"frame_policy": pol, "frame_age_sec": fr.get("current_age_sec"), "frame_age_p95_sec": ar.get("p95"),
            "drop_ratio": (fr.get("window") or {}).get("ratio"),
            "stale_drops": (perf.get("accounting") or {}).get("stale_drops"),
            "arrival_delay_sec": st.get("current_arrival_excess_sec"),
            "source_timestamp": "pts" if st.get("pts_quality") == "source_pts" else "none",
            "queue_backlog_min_sec": None}


def _signal(frame):
    """(seyrek örneklenmiş piksellerin std'si, bayt özeti) — tek renk kare ve birebir tekrar eden kare için.
    Dilimleme (kopya yok, ~64x36 nokta) kullanılır; 1080p karede ~0.05 ms."""
    if frame is None or getattr(frame, "ndim", 0) < 2 or frame.size == 0:
        return None
    try:
        h, w = frame.shape[:2]
        small = frame[::max(1, h // 36), ::max(1, w // 64)]
        return float(small.std()), hash(small.tobytes())
    except Exception:                                      # noqa: BLE001
        return None


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


_REGISTRY: dict = {}
_REG_LOCK = threading.Lock()


def for_camera(camera_id: str, **kw) -> CameraTelemetry:
    """Süreç içi tekil örnek (kamera başına bir süreç; yeniden bağlanmada aynı sayaçlar sürer)."""
    with _REG_LOCK:
        tel = _REGISTRY.get(camera_id)
        if tel is None:
            tel = _REGISTRY[camera_id] = CameraTelemetry(camera_id, **kw)
        return tel
