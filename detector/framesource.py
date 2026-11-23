"""FAZ 07-A.1 canlı kaynak kare tazeliği ve geri basınç (backpressure). torch/YOLO içermez (testler hafif kalır).

Sorun (FAZ 07-A, kod incelemesi + ölçüm): varsayılan canlı yol Ultralytics LoadStreams(buffer=True) okuyucu
thread'idir. Listesi 30 kareye ulaşınca okuyucu `grab()` çağırmayı BIRAKIR; canlı (itme) kaynakta kareler bu sefer
FFmpeg/soket/kamera tamponlarında birikir. Çıkarım kaynak hızına yetişemezse işlenen kare giderek eskir ve olaylar
gecikmiş görüntüden, işlendiği anın zamanıyla üretilir. `BUFFER=0` (yalnız son kare) gecikmeyi sınırlar ama düşen
kareleri saymaz ve kare-sayısı tabanlı video zamanını (t = idx*stride/fps) gerçek zamandan koparır.

Bu modül YALNIZ açıkça istendiğinde (LIVE_FRAME_POLICY=fresh) ve kaynak türü güvenilir biçimde canlıysa (rtsp,
webcam) kullanılır; dosya, YouTube ve türü belirsiz ağ kaynakları her zaman mevcut yolda (fifo) kalır. Varsayılan
davranış DEĞİŞMEZ.

'fresh' politikası:
  - Okuyucu thread kaynağı hiç bekletmeden okur (soket/FFmpeg tamponunda birikme olmaz).
  - VID_STRIDE okuyucuda uygulanır (bilinçli atlama; 'stride_skips').
  - Kareler sınırlı kuyruğa (LIVE_QUEUE_CAPACITY) girer; doluysa EN ESKİ atılır ('queue_overflow').
  - Tüketici kuyruktan alırken LIVE_MAX_FRAME_AGE_SEC'i aşan kareyi çıkarıma göndermeden atar ('stale').
  - Her karede host monotonic okuma zamanı vardır. Bu, kameranın çekim zamanı DEĞİLDİR (kaynak çekim zaman damgası
    vermez); 'host_read' = karenin kaynaktan okunup çözüldüğü an (bu bilgisayarın saati).

Kare yaşı = (şimdi - host okuma zamanı), monotonic saat: time.perf_counter (Windows'ta QueryPerformanceCounter,
0.1 µs; time.monotonic burada GetTickCount64 ~15.6 ms çözünürlüklüdür). Duvar saati yalnız olayın gözlem anını (occurred_at)
yazmak için okunur; süre hesabında kullanılmaz."""
import os
import threading
import time
from collections import deque

POLICIES = ("fifo", "fresh")
LIVE_KINDS = ("rtsp", "webcam")              # protocol.source_kind: canlı olduğu kesin kaynak türleri
CLOCK_PROVENANCE = "host_monotonic_read"     # cihaz çekim zamanı değil
BP_JOIN_SEC = 1.0                            # ardışık düşmeler arası <= bu süre: geri basınç kesintisiz sayılır
_END = object()


def _num(env, key, default, lo, hi, cast=float):
    raw = (env.get(key) or "").strip()
    try:
        v = cast(raw) if raw else default
    except ValueError:
        return default, f"{key}_invalid"
    if not (lo <= v <= hi):
        return default, f"{key}_out_of_range"
    return v, None


def policy_config(environ=None) -> dict:
    """Ortamdan politika yapılandırması. Geçersiz değer varsayılana döner ve 'warnings' listesine yazılır (sessizce
    agresif moda geçilmez: geçersiz politika adı -> fifo)."""
    env = os.environ if environ is None else environ
    warnings = []
    policy = (env.get("LIVE_FRAME_POLICY") or "fifo").strip().lower()
    if policy not in POLICIES:
        warnings.append("LIVE_FRAME_POLICY_invalid")
        policy = "fifo"
    cap, w1 = _num(env, "LIVE_QUEUE_CAPACITY", 2, 1, 30, int)
    age, w2 = _num(env, "LIVE_MAX_FRAME_AGE_SEC", 1.0, 0.05, 30.0)
    gap, w3 = _num(env, "LIVE_GAP_WARN_SEC", 1.0, 0.05, 60.0)
    warnings += [w for w in (w1, w2, w3) if w]
    return {"policy": policy, "capacity": cap, "max_age_sec": age, "gap_warn_sec": gap, "warnings": warnings}


def effective_policy(cfg: dict, source_kind: str | None, is_file: bool) -> tuple[str, str]:
    """(uygulanan politika, neden). 'fresh' yalnız açıkça istenmiş VE kaynak türü kesin canlı ise."""
    if cfg.get("policy") != "fresh":
        return "fifo", "configured_fifo"
    if is_file or source_kind == "file":
        return "fifo", "file_source_keeps_all_frames"
    if source_kind not in LIVE_KINDS:
        return "fifo", "source_kind_not_certainly_live"
    return "fresh", "live_source"


class FramePacket:
    """Tek karenin taşıyıcısı. read/enq/deq aynı monotonic saatte (varsayılan perf_counter) saniyedir; read_wall
    yalnız gözlem anını (occurred_at) yazmak içindir — farklı saatler birbirinden çıkarılmaz."""
    __slots__ = ("seq", "image", "read_mono", "read_wall", "enq_mono", "deq_mono", "depth_at_deq", "camera_id",
                 "session_id", "instance_id", "source_kind", "src_pts_ms", "arrival_excess")

    def __init__(self, seq, image, read_mono, read_wall, *, camera_id=None, session_id=None, instance_id=None,
                 source_kind=None):
        self.seq, self.image = seq, image
        self.read_mono, self.read_wall = read_mono, read_wall
        self.enq_mono = self.deq_mono = self.depth_at_deq = None
        self.src_pts_ms = self.arrival_excess = None     # FAZ 07-A.2: yalnız geçerli PTS varsa dolu
        self.camera_id, self.session_id, self.instance_id = camera_id, session_id, instance_id
        self.source_kind = source_kind

    def age(self, now: float) -> float:
        return now - self.read_mono

    def meta(self) -> dict:
        """Görüntü içermeyen sözleşme (testler ve tanılama için)."""
        return {"camera_id": self.camera_id, "session_id": self.session_id, "instance_id": self.instance_id,
                "seq": self.seq, "source_kind": self.source_kind, "clock": CLOCK_PROVENANCE,
                "read_mono": self.read_mono, "enq_mono": self.enq_mono, "deq_mono": self.deq_mono,
                "depth_at_deq": self.depth_at_deq, "src_pts_ms": self.src_pts_ms,
                "arrival_excess_sec": self.arrival_excess, "capture_time": None,
                "capture_time_basis": "unknown_no_device_timestamp"}


class FreshFrameQueue:
    """Sınırlı, en-eskiyi-at kuyruk + tüketimde yaş kapısı. Üretici asla bloke olmaz."""

    def __init__(self, capacity: int, max_age_sec: float, clock=time.perf_counter):
        if capacity < 1:
            raise ValueError("capacity >= 1 olmalı")
        self.capacity, self.max_age = int(capacity), float(max_age_sec)
        self.clock = clock
        self._dq: deque = deque()
        self._cond = threading.Condition()
        self._closed = False
        self.counters = {"enqueued": 0, "queue_overflow": 0, "stale": 0, "dequeued": 0}
        self.max_depth = 0
        self.stale_age_max = 0.0
        self._last_drop = None
        self.backpressure_sec = 0.0

    def _drop_mark(self, now):
        if self._last_drop is not None and now - self._last_drop <= BP_JOIN_SEC:
            self.backpressure_sec += now - self._last_drop
        self._last_drop = now

    def put(self, pkt: FramePacket):
        """Döner: atılan (en eski) paket veya None."""
        with self._cond:
            now = self.clock()
            pkt.enq_mono = now
            dropped = None
            if len(self._dq) >= self.capacity:
                dropped = self._dq.popleft()
                self.counters["queue_overflow"] += 1
                self._drop_mark(now)
            self._dq.append(pkt)
            self.counters["enqueued"] += 1
            self.max_depth = max(self.max_depth, len(self._dq))
            self._cond.notify()
            return dropped

    def get(self, timeout: float | None = None):
        """En eski TAZE kare; yaşı sınırı aşanlar atılır (çıkarıma gitmez). Zaman aşımında None, kapanmış ve boşsa
        FreshFrameQueue.END döner."""
        deadline = None if timeout is None else self.clock() + timeout
        with self._cond:
            while True:
                while self._dq:
                    pkt = self._dq.popleft()
                    now = self.clock()
                    age = now - pkt.read_mono
                    if age > self.max_age:
                        self.counters["stale"] += 1
                        self.stale_age_max = max(self.stale_age_max, age)
                        self._drop_mark(now)
                        continue
                    pkt.deq_mono = now
                    pkt.depth_at_deq = len(self._dq)      # alındıktan sonra bekleyen kare sayısı
                    self.counters["dequeued"] += 1
                    return pkt
                if self._closed:
                    return _END
                left = None if deadline is None else deadline - self.clock()
                if left is not None and left <= 0:
                    return None
                self._cond.wait(left)

    def depth(self) -> int:
        with self._cond:
            return len(self._dq)

    def backpressure_active(self, now=None) -> bool:
        with self._cond:
            now = self.clock() if now is None else now
            return self._last_drop is not None and now - self._last_drop <= BP_JOIN_SEC

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    END = _END


CAP_PROP_POS_MSEC = 0                        # cv2.CAP_PROP_POS_MSEC (cv2'yi içe aktarmadan)
PTS_MAX_MS = 1e10                            # ~115 gün; ötesi/negatif/NaN = geçersiz (MJPEG'de OpenCV ~-7.7e15 verir)
PTS_RESET_SLACK_SEC = 2.0                    # PTS, host süresinden bu kadar fazla ilerlerse veya geri giderse: sıfırla
PTS_VALID_STREAK = 10                        # 'source_pts' niteliği için ardışık geçerli PTS sayısı


class SourceClock:
    """FAZ 07-A.2 kaynak medya zaman damgası (PTS, OpenCV CAP_PROP_POS_MSEC) doğrulaması ve GÖRELİ varış gecikmesi.

    PTS kameranın duvar saati DEĞİLDİR: akış başına göreli medya zamanıdır (RTSP'de RTP zaman damgasından türetilir).
    Bu yüzden mutlak çekim->analiz gecikmesi hesaplanamaz (her zaman UNKNOWN). Ölçülebilen tek şey, karelerin
    kaynağın kendi zaman çizelgesine göre host'a ne kadar GEÇ ulaştığının değişimidir:
        d = host_okuma - pts ;  arrival_excess = d - min(d, son window_sec)
    = son pencerede gözlenen en hızlı teslime göre ek gecikme (ağ takılması / kamera tamponu boşalması). Sabit bir ağ
    gecikmesi bu ölçüde GÖRÜNMEZ (alt sınırdır). Kaynak saat kayması pencere başına kayma x pencere kadar hata verir
    (100 ppm x 30 sn = 3 ms; %1 x 30 sn = 0.3 sn). PTS geçersiz/geri gider/host'tan hızlı sıçrarsa baz sıfırlanır.
    Geçerli ardışık PTS akışında PTS boşluğu yukarı akışta kaybolan kare sayısını verir (aksi hâlde gözlenemez)."""

    def __init__(self, fps: float | None, window_sec: float = 30.0):
        self.period = 1.0 / fps if fps and fps > 0 else None
        self.window = float(window_sec)
        self._w: deque = deque()
        self._last = None                        # (host, pts_s)
        self.streak = 0
        self.counters = {"pts_valid": 0, "pts_invalid": 0, "pts_resets": 0, "pts_gap_frames": 0}

    @staticmethod
    def _valid(pts_ms) -> bool:
        return (isinstance(pts_ms, (int, float)) and not isinstance(pts_ms, bool) and pts_ms == pts_ms
                and 0.0 <= pts_ms < PTS_MAX_MS)

    def observe(self, host: float, pts_ms) -> float | None:
        """Döner: arrival_excess (sn, >= 0) veya None (PTS yok/geçersiz)."""
        if not self._valid(pts_ms):
            self.counters["pts_invalid"] += 1
            self.streak = 0
            self._last = None
            self._w.clear()                      # süreklilik bilinmiyor: eski baz kullanılmaz
            return None
        pts = pts_ms / 1000.0
        if self._last is not None:
            dh, dp = host - self._last[0], pts - self._last[1]
            if dp <= 0 or dp > dh + PTS_RESET_SLACK_SEC:     # geri gitti / tekrar / ileri sıçradı: güvenilmez
                self.counters["pts_resets"] += 1
                self._w.clear()
                self.streak = 0
            elif self.period:
                miss = int(round(dp / self.period)) - 1
                if miss > 0:
                    self.counters["pts_gap_frames"] += miss
        self._last = (host, pts)
        self.counters["pts_valid"] += 1
        self.streak += 1
        d = host - pts
        while self._w and host - self._w[0][0] > self.window:
            self._w.popleft()
        while self._w and self._w[-1][1] >= d:   # monoton deque: pencere minimumu O(1)
            self._w.pop()
        self._w.append((host, d))
        return max(0.0, d - self._w[0][1])

    @property
    def quality(self) -> str:
        if self.counters["pts_valid"] == 0:
            return "unavailable"
        return "source_pts" if self.streak >= PTS_VALID_STREAK else "unreliable"


class LiveFrameReader:
    """Canlı kaynağı ayrı thread'de bekletmeden okur ve FreshFrameQueue'ya koyar. `cap` OpenCV VideoCapture benzeri
    (grab/retrieve/release) bir nesnedir; testlerde sahte nesne verilir. Okuma hatası (grab False) = akış bitti
    (çağıran kopma/yeniden bağlanma kararını verir). Ultralytics'in aksine okuma hatasında siyah kare ÜRETİLMEZ."""

    def __init__(self, cap, *, stride: int = 1, capacity: int = 2, max_age_sec: float = 1.0, camera_id=None,
                 session_id=None, instance_id=None, source_kind=None, clock=time.perf_counter, wall=time.time,
                 max_decode_failures: int = 25, name=None, fps: float | None = None,
                 source_window_sec: float = 30.0):
        self.cap = cap
        self.stride = max(1, int(stride))
        self.queue = FreshFrameQueue(capacity, max_age_sec, clock=clock)
        self.clock, self.wall = clock, wall
        self.ids = {"camera_id": camera_id, "session_id": session_id, "instance_id": instance_id,
                    "source_kind": source_kind}
        self.max_decode_failures = max(1, int(max_decode_failures))
        self.counters = {"source_frames_read": 0, "stride_skips": 0, "frames_decoded": 0, "decode_failures": 0,
                         "format_changes": 0}
        self.source = SourceClock(fps, source_window_sec)   # FAZ 07-A.2: PTS doğrulama + göreli varış gecikmesi
        self.shape = None
        self.started_mono = clock()
        self.end_reason = None
        self._running = True
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True, name=name or f"reader-{camera_id}")

    def start(self):
        self._thread.start()
        return self

    def _run(self):
        seq, fails = 0, 0
        try:
            while self._running:
                if not self.cap.grab():                  # FFmpeg: paket okunur ve çözülür
                    self.end_reason = "read_failed"
                    break
                now, wall = self.clock(), self.wall()
                seq += 1
                try:
                    pts_ms = self.cap.get(CAP_PROP_POS_MSEC)
                except Exception:                        # noqa: BLE001 — sahte/eksik kaynak: PTS yok
                    pts_ms = None
                with self._lock:
                    self.counters["source_frames_read"] += 1
                    excess = self.source.observe(now, pts_ms)
                if seq % self.stride:
                    with self._lock:
                        self.counters["stride_skips"] += 1
                    continue
                ok, img = self.cap.retrieve()
                if not ok or img is None:
                    fails += 1
                    with self._lock:
                        self.counters["decode_failures"] += 1
                    if fails >= self.max_decode_failures:
                        self.end_reason = "decode_failed"
                        break
                    continue
                fails = 0
                shape = getattr(img, "shape", None)
                if self.shape is None:
                    self.shape = shape
                elif shape != self.shape:                # çözünürlük/format değişti: karar W/H'si geçersiz
                    with self._lock:
                        self.counters["format_changes"] += 1
                    self.end_reason = "format_changed"   # run biter; yeniden bağlanmada boyut yeniden okunur
                    break
                with self._lock:
                    self.counters["frames_decoded"] += 1
                p = FramePacket(seq, img, now, wall, **self.ids)
                p.src_pts_ms, p.arrival_excess = (pts_ms if excess is not None else None), excess
                self.queue.put(p)
            else:
                self.end_reason = self.end_reason or "stopped"
        except Exception:                                # noqa: BLE001 — okuyucu hatası akış sonu sayılır
            self.end_reason = "reader_error"
        finally:
            self.queue.close()
            try:
                self.cap.release()
            except Exception:                            # noqa: BLE001
                pass

    def frames(self, stop=None, poll: float = 0.25):
        """Taze kareleri verir; okuyucu bitip kuyruk boşalınca biter. stop (threading.Event benzeri) set edilirse
        durur. Kare gelmezken (donmuş akış) beklemeye devam eder; donma telemetri flusher'ı ile görünür."""
        while True:
            if stop is not None and stop.is_set():
                return
            pkt = self.queue.get(timeout=poll)
            if pkt is _END:
                return
            if pkt is not None:
                yield pkt

    def close(self, timeout: float = 5.0):
        self._running = False
        if self._thread.is_alive():
            self._thread.join(timeout)

    def stats(self) -> dict:
        """Bu okuyucunun (tek run) sayaçları. Kopya döner; çağıran toplamları kendisi tutar."""
        with self._lock:
            c = dict(self.counters)
            c.update(self.source.counters, pts_quality=self.source.quality)
        q = self.queue
        with q._cond:
            c.update(queue_overflow=q.counters["queue_overflow"], stale=q.counters["stale"],
                     dequeued=q.counters["dequeued"], queue_depth=len(q._dq), queue_depth_max=q.max_depth,
                     stale_age_max_sec=round(q.stale_age_max, 3), backpressure_sec=round(q.backpressure_sec, 3))
        c["backpressure_active"] = q.backpressure_active()
        return c
