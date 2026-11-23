"""FAZ 07-A.1 canlı kare tazeliği karşılaştırması (yalnız ölçüm; model/torch/GPU YOK, yalnız 127.0.0.1).

Neyi ölçer: canlı İTME (push) kaynağında, çıkarım kaynak hızına yetişemediğinde işlenen karenin GERÇEK yaşı.
  Kaynak  : ayrı süreçte sahte ağ kamerası (HTTP multipart MJPEG). Her karenin çekim anı (time.perf_counter, Windows'ta
            sistem geneli QueryPerformanceCounter) ve sıra numarası piksellere bloklar hâlinde yazılır. Kamera kendi
            saatine göre kare üretir (tüketiciyi beklemez); gönderim tamponu 'cam_buffer' kare (0 = sınırsız; dolunca
            kamera en eskiyi atar). Böylece yükleyiciye güvenmeden 'çekim -> sonuç' yaşı ölçülür.
  Tüketici: aynı OpenCV/FFmpeg okuma yolu, üç politika:
            ul_fifo   : KURULU Ultralytics LoadStreams kaynağı (buffer=True; üretim varsayılanı BUFFER=1) — sınıf kaynak
                        dosyadan AST ile birebir alınır (torch içe aktarılmaz; tek satır torch.backends ayarı saplanır).
            ul_latest : aynı sınıf buffer=False (mevcut BUFFER=0 seçeneği).
            fresh     : detector/framesource.py (FAZ 07-A.1; sınırlı kuyruk + en eskiyi at + yaş kapısı).
            'Çıkarım' = uyku (bilinen süre). Çoklu kamera profillerinde paylaşılan GPU, tek kilit altında sıralı
            çıkarımla taklit edilir.
Ölçülmeyen: gerçek YOLO/CUDA süresi, gerçek RTSP/kamera tamponu, H.264 kod çözme maliyeti (MJPEG kullanılır).

  python tools/reliability/freshbench.py clockcheck
  python tools/reliability/freshbench.py run --profile slow --policies ul_fifo,ul_latest,fresh --seconds 40
  python tools/reliability/freshbench.py suite --seconds 40

Çıktı: tools/reliability/output/<UTC>_fresh_<profil>/result.json (+ suite.md) — Git dışı.
Çıkış kodu: 0 PASS (ölçüm tamamlandı), 1 FAIL, 3 BLOCKED (RAM), 4 ABORTED (koşu sırasında RAM tabanı)."""
import argparse
import ast
import hashlib
import json
import logging
import math
import multiprocessing as mp
import os
import socket
import sys
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import psutil

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DET = ROOT / "detector"
for p in (str(HERE), str(DET)):
    if p not in sys.path:
        sys.path.insert(0, p)
import framesource  # noqa: E402
import perfstats  # noqa: E402

MiB = 2 ** 20
OUT = Path(os.getenv("REL_OUTPUT", HERE / "output"))
EXIT = {"PASS": 0, "FAIL": 1, "BLOCKED": 3, "ABORTED": 4}
W, H = 640, 360
BLOCK = 10
BOUNDARY = b"ppeframe"
RAM_BASE_MB, RAM_FLOOR_MB = 500, 350

PROFILES = {
    # ad: kamera sayısı, kaynak fps, stride, çıkarım ms (zaman -> ms), paylaşılan gpu, kamera olayları
    "normal": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 20)], "gpu_shared": False},
    "slow": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 60)], "gpu_shared": False},
    "slow_stride2": {"cams": 1, "fps": 25, "stride": 2, "infer": [(0, 100)], "gpu_shared": False},
    "multi2": {"cams": 2, "fps": 25, "stride": 1, "infer": [(0, 30)], "gpu_shared": True},
    "multi4": {"cams": 4, "fps": 25, "stride": 1, "infer": [(0, 20)], "gpu_shared": True},
    "spike": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 20), (10, 150), (20, 20)], "gpu_shared": False},
    "freeze": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 20)], "gpu_shared": False,
               "camera": {"freeze": [15, 18]}},
    # çıkarım 1.5 sn takılır (14.5-14.6 sn'de başlayan kare); kamera 14.6'da donar -> kuyruktaki kareler bayatlar
    "stall_slow": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 20), (14.5, 1500), (14.6, 20)],
                   "gpu_shared": False, "camera": {"freeze": [14.6, 18]}},
    "netburst": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 20)], "gpu_shared": False,
                 "camera": {"hold": [15, 17]}},
    "corrupt": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 20)], "gpu_shared": False,
                "camera": {"corrupt_every": 50}},
    "disconnect": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 20)], "gpu_shared": False,
                   "camera": {"cut": 20}},
    "long": {"cams": 1, "fps": 25, "stride": 1, "infer": [(0, 60)], "gpu_shared": False},
}


# ---------------------------------------------------------------- damga (piksel blokları)
def stamp(img: np.ndarray, cap_us: int, seq: int) -> None:
    """Satır 0: çekim µs (64 bit); satır 1: sıra (32 bit) + denetim (32 bit). Blok 10x10, siyah/beyaz."""
    chk = (cap_us ^ seq ^ 0x5A5A5A5A) & 0xFFFFFFFF
    rows = [(cap_us, 64), ((seq & 0xFFFFFFFF) << 32 | chk, 64)]
    for r, (val, nbits) in enumerate(rows):
        for i in range(nbits):
            bit = (val >> (nbits - 1 - i)) & 1
            img[r * BLOCK:(r + 1) * BLOCK, i * BLOCK:(i + 1) * BLOCK] = 255 if bit else 0


def unstamp(img) -> tuple | None:
    """(cap_us, seq) veya None (bozuk/siyah kare)."""
    if img is None or getattr(img, "ndim", 0) < 2 or img.shape[0] < 2 * BLOCK or img.shape[1] < 64 * BLOCK:
        return None
    g = img if img.ndim == 2 else img[..., 0]
    vals = []
    for r in range(2):
        v = 0
        y = r * BLOCK + BLOCK // 2
        for i in range(64):
            x = i * BLOCK + BLOCK // 2
            v = (v << 1) | int(g[y - 2:y + 3, x - 2:x + 3].mean() > 127)
        vals.append(v)
    cap_us, row1 = vals
    seq, chk = row1 >> 32, row1 & 0xFFFFFFFF
    if (cap_us ^ seq ^ 0x5A5A5A5A) & 0xFFFFFFFF != chk or cap_us == 0:
        return None
    return cap_us, seq


# ---------------------------------------------------------------- sahte ağ kamerası (ayrı süreç)
class _Cam:
    def __init__(self, idx, fps, cam_buffer, events, t0):
        self.idx, self.fps, self.cam_buffer, self.ev, self.t0 = idx, fps, cam_buffer, events or {}, t0
        self.lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(8)
        self.port = self.lsock.getsockname()[1]
        self.clients = []
        self.lock = threading.Lock()
        self.generated = 0
        self.cam_dropped = 0
        self.cut = False
        rng = np.random.default_rng(idx + 1)
        base = rng.integers(60, 200, (H // 8, W // 8, 3), dtype=np.uint8)
        self.base = cv2.resize(base, (W, H), interpolation=cv2.INTER_LINEAR)

    def accept_loop(self):
        while not self.cut:
            try:
                conn, _ = self.lsock.accept()
            except OSError:
                return
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            buf = deque()
            ent = {"conn": conn, "buf": buf, "cv": threading.Condition(), "alive": True}
            threading.Thread(target=self._serve, args=(ent,), daemon=True).start()

    def _serve(self, ent):
        conn = ent["conn"]
        try:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data and len(data) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            conn.settimeout(None)
            conn.sendall(b"HTTP/1.0 200 OK\r\nCache-Control: no-cache\r\nConnection: close\r\n"
                         b"Content-Type: multipart/x-mixed-replace; boundary=" + BOUNDARY + b"\r\n\r\n")
            with self.lock:
                self.clients.append(ent)
            while ent["alive"] and not self.cut:
                if self._hold(time.perf_counter() - self.t0):   # ağ takıldı: gönderim durur, üretim sürer
                    time.sleep(0.005)
                    continue
                with ent["cv"]:
                    while not ent["buf"] and ent["alive"] and not self.cut:
                        ent["cv"].wait(0.2)
                    if not ent["buf"]:
                        continue
                    part = ent["buf"].popleft()
                conn.sendall(part)
        except OSError:
            pass
        finally:
            ent["alive"] = False
            with self.lock:
                if ent in self.clients:
                    self.clients.remove(ent)
            try:
                conn.close()
            except OSError:
                pass

    def _hold(self, el):
        h = self.ev.get("hold")
        return bool(h) and h[0] <= el < h[1]

    def gen_loop(self, stop):
        n = 0
        ce = int(self.ev.get("corrupt_every") or 0)
        while not stop.is_set():
            due = self.t0 + n / self.fps
            d = due - time.perf_counter()
            if d > 0:
                time.sleep(d)
            el = time.perf_counter() - self.t0
            cut = self.ev.get("cut")
            if cut is not None and el >= cut and not self.cut:
                self.cut = True
                try:
                    self.lsock.close()
                except OSError:
                    pass
                with self.lock:
                    for ent in self.clients:
                        ent["alive"] = False
                        try:
                            ent["conn"].shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
            fr = self.ev.get("freeze")
            n += 1
            if self.cut or (fr and fr[0] <= el < fr[1]):
                continue                                 # donmuş/kapalı kamera: kare üretilmez
            img = self.base.copy()
            x = (n * 7) % (W - 40)
            img[200:260, x:x + 40] = (30, 30, 220)        # hareketli blok (gerçekçi JPEG boyutu)
            stamp(img, int(time.perf_counter() * 1e6), n)
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
            jpg = buf.tobytes()
            if ce and n % ce == 0:
                jpg = jpg[:len(jpg) // 3] + bytes(len(jpg) - len(jpg) // 3)   # bozuk JPEG (aynı uzunluk)
            part = (b"--" + BOUNDARY + b"\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
            self.generated += 1
            with self.lock:
                cl = list(self.clients)
            for ent in cl:
                with ent["cv"]:
                    if self.cam_buffer and len(ent["buf"]) >= self.cam_buffer:
                        ent["buf"].popleft()
                        self.cam_dropped += 1
                    ent["buf"].append(part)
                    ent["cv"].notify()


def _camera_proc(conn, cams, fps, cam_buffer, events):
    os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")
    t0 = time.perf_counter() + 0.5
    cs = [_Cam(i, fps, cam_buffer, events, t0) for i in range(cams)]
    stop = threading.Event()
    for c in cs:
        threading.Thread(target=c.accept_loop, daemon=True).start()
        threading.Thread(target=c.gen_loop, args=(stop,), daemon=True).start()
    conn.send({"ports": [c.port for c in cs], "t0": t0})
    while True:
        msg = conn.recv()
        if msg == "stats":
            conn.send({"generated": [c.generated for c in cs], "cam_dropped": [c.cam_dropped for c in cs]})
        elif msg == "stop":
            stop.set()
            conn.send("ok")
            return


# ---------------------------------------------------------------- kurulu Ultralytics LoadStreams (birebir kaynak)
def load_ultralytics_loadstreams():
    """Kurulu ultralytics/data/loaders.py içindeki LoadStreams sınıfını AST ile alır ve torch'suz bir ad alanında
    derler. Sınıf gövdesi DEĞİŞTİRİLMEZ; yalnız __init__'teki `torch.backends.cudnn.benchmark = True` atamasının
    hedefi saplanmış bir nesnedir. Döner: (sınıf, provenance)."""
    import importlib.util
    spec = importlib.util.find_spec("ultralytics")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("ultralytics kurulu değil")
    pkg = Path(list(spec.submodule_search_locations)[0])
    src_path = pkg / "data" / "loaders.py"
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LoadStreams")
    seg = ast.get_source_segment(src, cls)
    version = None
    m = (pkg / "__init__.py").read_text(encoding="utf-8")
    for line in m.splitlines():
        if line.startswith("__version__"):
            version = line.split("=")[1].strip().strip("\"'")
    log = logging.getLogger("ul_loadstreams")
    log.setLevel(logging.ERROR)
    ns = {"__name__": "ul_loadstreams_extracted", "os": os, "time": time, "math": math, "urllib": urllib,
          "np": np, "cv2": cv2, "Thread": threading.Thread, "LOGGER": log,
          "torch": SimpleNamespace(backends=SimpleNamespace(cudnn=SimpleNamespace(benchmark=False))),
          "ops": SimpleNamespace(clean_str=lambda s: s), "IS_COLAB": False, "IS_KAGGLE": False,
          "get_best_youtube_url": lambda s: s, "BOM_UTF8": b"\xef\xbb\xbf", "TextIOWrapper": __import__("io").TextIOWrapper}
    mod = ast.Module(body=[cls], type_ignores=[])
    exec(compile(mod, str(src_path), "exec"), ns)        # noqa: S102 — kurulu paketin kendi kaynağı
    return ns["LoadStreams"], {"ultralytics_version": version, "loaders_py": str(src_path),
                               "loadstreams_sha256": hashlib.sha256(seg.encode()).hexdigest()}


# ---------------------------------------------------------------- tüketici
class Gpu:
    def __init__(self, shared):
        self.lock = threading.Lock() if shared else None

    def run(self, ms):
        if self.lock is None:
            time.sleep(ms / 1e3)
            return
        with self.lock:
            time.sleep(ms / 1e3)


def infer_ms_at(sched, el):
    ms = sched[0][1]
    for t, v in sched:
        if el >= t:
            ms = v
    return ms


def consume(policy, url, prof, gpu, t0, seconds, stop, rec, ul_cls, fresh_cfg):
    """Tek kameranın tüketici döngüsü. rec: sonuç sözlüğü (doldurulur)."""
    stride = prof["stride"]
    ages, timeline, host_ages, seqs = [], [], [], []
    black = processed = 0
    reader = ds = None
    rec.update(policy=policy, ended=None)
    try:
        if policy.startswith("ul_"):
            ds = ul_cls(url, vid_stride=stride, buffer=(policy == "ul_fifo"))
            it = iter(ds)

            def nxt():
                _s, imgs, _ = next(it)
                return imgs[0], None
        else:
            cap = cv2.VideoCapture(url)
            if not cap.isOpened():
                raise ConnectionError("açılamadı")
            reader = framesource.LiveFrameReader(cap, stride=stride, capacity=fresh_cfg["capacity"],
                                                 max_age_sec=fresh_cfg["max_age_sec"], camera_id=rec["cam"],
                                                 source_kind="bench").start()
            gen = reader.frames(stop)

            def nxt():
                pkt = next(gen)
                return pkt.image, pkt
        while not stop.is_set() and time.perf_counter() - t0 < seconds:
            try:
                img, pkt = nxt()
            except StopIteration:
                rec["ended"] = "source_ended"
                break
            el = time.perf_counter() - t0
            gpu.run(infer_ms_at(prof["infer"], el))
            done = time.perf_counter()
            st = unstamp(img)
            processed += 1
            if st is None:
                black += 1                               # siyah/bozuk kare (yükleyicinin ürettiği) — damga yok
                continue
            cap_us, seq = st
            age = done - cap_us / 1e6
            seqs.append(seq)
            if el >= 3.0:                                # ısınma hariç
                ages.append(age * 1e3)
                if pkt is not None:
                    host_ages.append((time.monotonic() - pkt.read_mono) * 1e3)
            timeline.append((round(el, 3), round(age * 1e3, 1)))
    except Exception as exc:                             # noqa: BLE001
        rec["error"] = type(exc).__name__ + ": " + str(exc)[:120]
    finally:
        if reader is not None:
            reader.close(2.0)
            rec["reader"] = reader.stats()
        if ds is not None:
            try:
                ds.close()
            except Exception:                            # noqa: BLE001
                pass
    gaps = [b - a for a, b in zip(seqs, seqs[1:])]
    rec.update(processed=processed, black_or_unstamped=black, age_ms=perfstats.summarize(ages),
               host_age_ms=perfstats.summarize(host_ages) if host_ages else None,
               seq_first=seqs[0] if seqs else None, seq_last=seqs[-1] if seqs else None,
               seq_gap_max=max(gaps) if gaps else None, out_of_order=sum(1 for g in gaps if g <= 0),
               timeline=_bucket(timeline))


def _bucket(tl, width=1.0):
    """Saniye başına en büyük yaş (ms) — grafik/kurtarma süresi için."""
    out = {}
    for el, age in tl:
        k = int(el // width)
        out[k] = max(out.get(k, 0.0), age)
    return [[k, out[k]] for k in sorted(out)]


def recovery_sec(timeline, after, limit_ms):
    """'after' sn'den sonra yaşın kalıcı olarak limit altına indiği ilk saniye - after."""
    pts = [(k, a) for k, a in timeline if k >= after]
    for i, (k, _a) in enumerate(pts):
        if all(a2 <= limit_ms for _k2, a2 in pts[i:]):
            return round(k - after, 1)
    return None


# ---------------------------------------------------------------- koşu
def run_profile(profile, policies, seconds, cam_buffer, out_dir, fresh_cfg=None):
    prof = PROFILES[profile]
    fresh_cfg = fresh_cfg or {"capacity": 2, "max_age_sec": 1.0}
    ul_cls, ul_prov = load_ultralytics_loadstreams()
    results = []
    for pol in policies:
        avail = psutil.virtual_memory().available // MiB
        if avail < RAM_BASE_MB:
            return {"verdict": "BLOCKED", "reason": f"available_ram_{avail}MB<{RAM_BASE_MB}MB", "runs": results}
        parent, child = mp.Pipe()
        cp = mp.get_context("spawn").Process(target=_camera_proc, args=(child, prof["cams"], prof["fps"],
                                                                         cam_buffer, prof.get("camera")),
                                             daemon=True)
        cp.start()
        hello = parent.recv()
        t0 = hello["t0"]
        while time.perf_counter() < t0:
            time.sleep(0.01)
        me = psutil.Process()
        me.cpu_percent(None)
        stop = threading.Event()
        gpu = Gpu(prof["gpu_shared"])
        recs = [{"cam": f"cam{i + 1}"} for i in range(prof["cams"])]
        ths = [threading.Thread(target=consume, args=(pol, f"http://127.0.0.1:{port}/stream.mjpg", prof, gpu,
                                                      t0, seconds, stop, recs[i], ul_cls, fresh_cfg), daemon=True)
               for i, port in enumerate(hello["ports"])]
        cpu, rss, min_avail, aborted = [], [], None, False
        for th in ths:
            th.start()
        end = t0 + seconds
        while time.perf_counter() < end and any(th.is_alive() for th in ths):
            time.sleep(0.5)
            cpu.append(me.cpu_percent(None))
            rss.append(me.memory_info().rss / MiB)
            a = psutil.virtual_memory().available // MiB
            min_avail = a if min_avail is None else min(min_avail, a)
            if a < RAM_FLOOR_MB:
                aborted = True
                break
        stop.set()
        for th in ths:
            th.join(10)
        parent.send("stats")
        cs = parent.recv()
        parent.send("stop")
        parent.recv()
        cp.join(5)
        if cp.is_alive():
            cp.kill()
        for i, r in enumerate(recs):
            r["generated"] = cs["generated"][i]
            r["cam_dropped"] = cs["cam_dropped"][i]
            r["processed_fps"] = round(r.get("processed", 0) / seconds, 2)
            if profile == "spike":
                r["recovery_after_spike_sec"] = recovery_sec(r.get("timeline", []), 20, 500)
        results.append({"policy": pol, "cams": recs, "cpu_percent": perfstats.summarize(cpu, (50, 95)),
                        "rss_mb_max": round(max(rss), 1) if rss else None, "min_available_mb": min_avail,
                        "aborted": aborted})
        if aborted:
            break
    verdict = "ABORTED" if any(r["aborted"] for r in results) else "PASS"
    res = {"verdict": verdict, "profile": profile, "params": {**prof, "seconds": seconds, "cam_buffer": cam_buffer,
                                                               "fresh": fresh_cfg, "frame": [W, H, "mjpeg_q85"]},
           "provenance": {**ul_prov, "opencv": cv2.__version__, "python": sys.version.split()[0],
                          "clock": "time.perf_counter (QPC, system-wide on Windows) for capture->result age"},
           "runs": results}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "result.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    return res


def _clock_child(conn):
    for _ in range(20):
        conn.recv()
        conn.send(time.perf_counter())


def clockcheck() -> dict:
    """Çapraz süreç perf_counter tutarlılığı: ebeveyn önce/sonra okuması arasına çocuğun okuması düşmeli."""
    parent, child = mp.Pipe()
    p = mp.get_context("spawn").Process(target=_clock_child, args=(child,), daemon=True)
    p.start()
    worst, ok = 0.0, True
    for _ in range(20):
        a = time.perf_counter()
        parent.send(1)
        c = parent.recv()
        b = time.perf_counter()
        ok = ok and a <= c <= b
        worst = max(worst, b - a)
    p.join(5)
    return {"consistent": ok, "max_roundtrip_ms": round(worst * 1e3, 3)}


# ---------------------------------------------------------------- FAZ 07-A.2: gerçek PTS'li H.264 kamera + ağ benzetimi
TS_PROFILES = {
    # fps 25; infer = çıkarım ms; net: delay (sabit gecikme sn), hold [a,b] (gönderim durur, sonra topluca),
    # src: drop_every (kaynak kare atar -> PTS boşluğu), itsscale (kaynak saati hızı; 0.99 = %1 yavaş), corrupt_every
    # (her N. TS parçasında 188 bayt sıfır), cut (sn).
    "ts_normal": {"infer": 20, "net": {}, "src": {}},
    "ts_netdelay": {"infer": 20, "net": {"delay": 1.5}, "src": {}},
    "ts_netburst": {"infer": 20, "net": {"hold": [15, 17]}, "src": {}},
    "ts_drop": {"infer": 20, "net": {}, "src": {"drop_every": 10}},
    "ts_skew": {"infer": 20, "net": {}, "src": {"itsscale": 0.99}},
    "ts_corrupt": {"infer": 20, "net": {"corrupt_every": 40}, "src": {}},
    "ts_disconnect": {"infer": 20, "net": {"cut": 20}, "src": {}},
    "ts_slow": {"infer": 60, "net": {}, "src": {}},
}


def _camera_ts_proc(conn, fps, net, src):
    """Kamera: ham kare üretir (çekim anı piksellerde), ffmpeg ile H.264/MPEG-TS'e kodlar (PTS = ffmpeg'in duvar
    saatine göre kare geliş anı; kaynak saat kayması -itsscale ile), çıktıyı TCP istemcilerine ağ benzetimiyle aktarır."""
    import shutil as _sh
    import subprocess as _sp
    ff = _sh.which("ffmpeg")
    t0 = time.perf_counter() + 1.0
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-use_wallclock_as_timestamps", "1"]
    if src.get("itsscale"):
        cmd += ["-itsscale", str(src["itsscale"])]
    cmd += ["-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-i", "pipe:0", "-c:v", "libx264", "-preset",
            "ultrafast", "-tune", "zerolatency", "-crf", "18", "-g", "25", "-pix_fmt", "yuv420p", "-fps_mode",
            "passthrough", "-flush_packets", "1", "-muxdelay", "0", "-f", "mpegts", "pipe:1"]
    proc = _sp.Popen(cmd, stdin=_sp.PIPE, stdout=_sp.PIPE, stderr=_sp.DEVNULL)
    lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(4)
    clients, lock, stop = [], threading.Lock(), threading.Event()
    stats = {"generated": 0, "src_dropped": 0, "corrupted_chunks": 0}
    rng = np.random.default_rng(5)
    base = cv2.resize(rng.integers(60, 200, (45, 80, 3), dtype=np.uint8), (W, H))

    def gen():
        n = 0
        de = int(src.get("drop_every") or 0)
        while not stop.is_set():
            due = t0 + n / fps
            d = due - time.perf_counter()
            if d > 0:
                time.sleep(d)
            n += 1
            if de and n % de == 0:
                stats["src_dropped"] += 1              # kaynak bu kareyi hiç göndermez (PTS boşluğu)
                continue
            img = base.copy()
            x = (n * 7) % (W - 40)
            img[200:260, x:x + 40] = (30, 30, 220)
            stamp(img, int(time.perf_counter() * 1e6), n)
            try:
                proc.stdin.write(img.tobytes())
                proc.stdin.flush()
            except OSError:
                return
            stats["generated"] += 1

    def pump():
        ce, k = int(net.get("corrupt_every") or 0), 0
        while not stop.is_set():
            chunk = proc.stdout.read1(188 * 32) if hasattr(proc.stdout, "read1") else proc.stdout.read(188 * 32)
            if not chunk:
                return
            k += 1
            if ce and k % ce == 0 and len(chunk) >= 376:
                b = bytearray(chunk)
                b[188:376] = bytes(188)                # bir TS paketi sıfırlanır (ağ bozulması)
                chunk = bytes(b)
                stats["corrupted_chunks"] += 1
            now = time.perf_counter()
            with lock:
                for c in clients:
                    c["q"].append((now, chunk))

    def accept():
        while not stop.is_set():
            try:
                s, _ = lsock.accept()
            except OSError:
                return
            c = {"s": s, "q": deque()}
            with lock:
                clients.append(c)
            threading.Thread(target=serve, args=(c,), daemon=True).start()

    def serve(c):
        delay, hold = float(net.get("delay") or 0), net.get("hold")
        try:
            while not stop.is_set():
                el = time.perf_counter() - t0
                if net.get("cut") is not None and el >= net["cut"]:
                    break
                if hold and hold[0] <= el < hold[1]:
                    time.sleep(0.005)
                    continue
                if not c["q"]:
                    time.sleep(0.002)
                    continue
                ts, chunk = c["q"][0]
                if time.perf_counter() < ts + delay:
                    time.sleep(0.002)
                    continue
                c["q"].popleft()
                c["s"].sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                c["s"].shutdown(socket.SHUT_RDWR)
                c["s"].close()
            except OSError:
                pass
            if net.get("cut") is not None:
                try:
                    lsock.close()
                except OSError:
                    pass

    for f in (gen, pump, accept):
        threading.Thread(target=f, daemon=True).start()
    conn.send({"port": lsock.getsockname()[1], "t0": t0})
    while True:
        msg = conn.recv()
        if msg == "stats":
            conn.send(dict(stats))
        elif msg == "stop":
            stop.set()
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.kill()
            except OSError:
                pass
            conn.send("ok")
            return


def run_ts(profile, seconds, out_dir, capacity=2, max_age=1.0):
    """fresh okuyucu + gerçek PTS. Kare başına: gerçek çekim yaşı (piksel damgası), host yaşı (okuyucu), PTS'e göre
    göreli varış gecikmesi tahmini; ve gerçek taşıma gecikmesinin (çekim->host okuma) en iyi duruma göre artışı."""
    prof = TS_PROFILES[profile]
    avail = psutil.virtual_memory().available // MiB
    if avail < RAM_BASE_MB:
        return {"verdict": "BLOCKED", "reason": f"available_ram_{avail}MB<{RAM_BASE_MB}MB", "profile": profile}
    parent, child = mp.Pipe()
    cp = mp.get_context("spawn").Process(target=_camera_ts_proc, args=(child, 25.0, prof["net"], prof["src"]),
                                         daemon=True)
    cp.start()
    hello = parent.recv()
    while time.perf_counter() < hello["t0"]:
        time.sleep(0.01)
    me = psutil.Process()
    cpu0 = sum(me.cpu_times()[:2])
    t_start = time.perf_counter()
    cap = cv2.VideoCapture(f"tcp://127.0.0.1:{hello['port']}")
    rec = {"frames": [], "error": None}
    reader = None
    if not cap.isOpened():
        rec["error"] = "open_failed"
    else:
        reader = framesource.LiveFrameReader(cap, stride=1, capacity=capacity, max_age_sec=max_age, camera_id="cam1",
                                             source_kind="bench_ts", fps=25.0).start()
        stop = threading.Event()
        for pkt in reader.frames(stop):
            el = time.perf_counter() - hello["t0"]
            if time.perf_counter() - t_start > seconds:
                break
            time.sleep(prof["infer"] / 1e3)
            done = time.perf_counter()
            st = unstamp(pkt.image)
            if st is None:
                rec["frames"].append({"el": round(el, 3), "unstamped": True})
                continue
            cap_t = st[0] / 1e6
            rec["frames"].append({"el": round(el, 3), "seq": st[1], "true_age": done - cap_t,
                                  "host_age": done - pkt.read_mono, "true_transport": pkt.read_mono - cap_t,
                                  "est_excess": pkt.arrival_excess, "pts": pkt.src_pts_ms})
        reader.close(3.0)
    cpu_s = sum(me.cpu_times()[:2]) - cpu0
    parent.send("stats")
    cs = parent.recv()
    parent.send("stop")
    parent.recv()
    cp.join(5)
    if cp.is_alive():
        cp.kill()
    fr = [f for f in rec["frames"] if not f.get("unstamped") and f["el"] >= 3.0]
    tt = [f["true_transport"] for f in fr]
    # gerçek taşıma gecikmesinin tabanı: 1. yüzdelik (tek bir aykırı düşük değer tüm 'gerçek ek gecikmeyi' şişirmesin)
    base_tt = perfstats.quantile(sorted(tt), 1) if len(tt) >= 20 else (min(tt) if tt else 0.0)
    errs = [abs(f["est_excess"] - (f["true_transport"] - base_tt)) for f in fr if f["est_excess"] is not None]
    rs = reader.stats() if reader else {}
    res = {"verdict": "PASS" if fr else "FAIL", "profile": profile, "seconds": seconds,
           "params": {**prof, "capacity": capacity, "max_age_sec": max_age, "frame": [W, H, "h264_ts_crf18"]},
           "camera": cs, "reader": rs, "error": rec["error"],
           "processed": len(rec["frames"]), "unstamped": sum(1 for f in rec["frames"] if f.get("unstamped")),
           "true_age_ms": perfstats.summarize([f["true_age"] * 1e3 for f in fr]),
           "host_age_ms": perfstats.summarize([f["host_age"] * 1e3 for f in fr]),
           "true_transport_ms": perfstats.summarize([f["true_transport"] * 1e3 for f in fr]),
           "true_transport_excess_ms": perfstats.summarize([(x - base_tt) * 1e3 for x in tt]),
           "est_excess_ms": perfstats.summarize([f["est_excess"] * 1e3 for f in fr if f["est_excess"] is not None]),
           "est_error_ms": perfstats.summarize([e * 1e3 for e in errs]),
           "frames_with_pts": sum(1 for f in fr if f["est_excess"] is not None), "frames_measured": len(fr),
           "consumer_cpu_sec_per_min": round(cpu_s * 60 / max(1e-6, time.perf_counter() - t_start), 2),
           "timeline": _bucket([(f["el"], f["true_age"] * 1e3) for f in fr])}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "result.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    return res


# ---------------------------------------------------------------- FAZ 07-A.2: kod çözücü davranış yoklaması
def _probe_capture(path) -> list:
    """Dosyayı OpenCV/FFmpeg ile okur; her grab için (grab, retrieve, şekil, POS_MSEC, damga) kaydeder."""
    cap = cv2.VideoCapture(str(path))
    rows = []
    for _ in range(400):
        g = cap.grab()
        if not g:
            rows.append({"grab": False})
            break
        ok, img = cap.retrieve()
        st = unstamp(img) if ok else None
        rows.append({"grab": True, "retrieve": bool(ok), "shape": list(img.shape) if ok and img is not None else None,
                     "pos_msec": round(cap.get(cv2.CAP_PROP_POS_MSEC), 3), "seq": st[1] if st else None})
    cap.release()
    return rows


def decoder_probe(out_dir: Path) -> dict:
    """Bozuk/eksik kare sınıflarının GERÇEK kod çözücüdeki karşılığı (OpenCV 4.10 + FFmpeg). Görüntü içeriği sentetik."""
    import shutil as _sh
    import subprocess as _sp
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(3)
    base = cv2.resize(rng.integers(60, 200, (45, 80, 3), dtype=np.uint8), (W, H))

    def jpg(seq, size=(W, H)):
        img = cv2.resize(base, size).copy()
        stamp(img, 1_000_000 + seq, seq)
        return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()
    parts, plan = [], []
    for seq in range(1, 41):
        kind = {10: "garbage", 15: "truncated_third", 20: "zeroed_tail_2_3", 25: "resolution_1280x720",
                26: "resolution_1280x720"}.get(seq, "repeat" if 30 <= seq <= 35 else "valid")
        if kind == "garbage":
            data = rng.integers(0, 255, 20000, dtype=np.uint8).tobytes()
        elif kind == "truncated_third":
            j = jpg(seq)
            data = j[:len(j) // 3]
        elif kind == "zeroed_tail_2_3":
            j = jpg(seq)
            data = j[:len(j) // 3] + bytes(len(j) - len(j) // 3)
        elif kind.startswith("resolution"):
            data = jpg(seq, (1280, 720))
        elif kind == "repeat":
            data = jpg(30)                               # aynı kare (seq 30) tekrar
        else:
            data = jpg(seq)
        parts.append(data)
        plan.append({"seq": seq, "kind": kind})
    mj = out_dir / "probe.mjpeg"
    mj.write_bytes(b"".join(parts))
    res = {"mjpeg": {"plan": plan, "decoded": _probe_capture(mj)}}
    ff = _sh.which("ffmpeg")
    if ff:                                               # H.264 MPEG-TS: gerçek PTS + bayt bozulması
        raw = b"".join(_raw_stamped(base, s) for s in range(1, 76))
        ts = out_dir / "probe.ts"
        p = _sp.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s",
                     f"{W}x{H}", "-framerate", "25", "-i", "pipe:0", "-c:v", "libx264", "-preset", "ultrafast",
                     "-crf", "18", "-g", "25", "-pix_fmt", "yuv420p", "-f", "mpegts", str(ts)], input=raw,
                    capture_output=True)
        if p.returncode == 0:
            good = ts.read_bytes()
            bad = bytearray(good)
            a = len(bad) // 2
            bad[a:a + 4096] = bytes(4096)                # orta bölgede 4 KB sıfır (ağ/disk bozulması)
            tsb = out_dir / "probe_corrupt.ts"
            tsb.write_bytes(bytes(bad))
            res["h264_ts"] = {"clean": _probe_capture(ts), "corrupt_4kb_mid": _probe_capture(tsb)}
        else:
            res["h264_ts"] = {"error": p.stderr.decode(errors="replace")[-300:]}
    else:
        res["h264_ts"] = {"error": "ffmpeg_not_found"}
    (out_dir / "decoder_probe.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    return res


def _raw_stamped(base, seq):
    img = base.copy()
    x = (seq * 7) % (W - 40)
    img[200:260, x:x + 40] = (30, 30, 220)
    stamp(img, 1_000_000 + seq, seq)
    return img.tobytes()


def _row(r):
    a = r["age_ms"]
    f = lambda v: "—" if v is None else f"{v:.0f}"   # noqa: E731
    return f"{f(a['p50'])} / {f(a['p95'])} / {f(a['p99'])} / {f(a['max'])}"


def suite_md(all_res):
    lines = ["| Profil | cam_buffer | Politika | Kamera | İşlenen fps | Yaş ms p50 / p95 / p99 / max | Kamera düşürdü | "
             "Siyah/damgasız | Okuyucu: aşım / bayat / çözme hatası | CPU % p50 | RSS max MB |", "|" + "---|" * 11]
    for res in all_res:
        for run in res.get("runs", []):
            for c in run["cams"]:
                rd = c.get("reader") or {}
                rdr = (f"{rd.get('queue_overflow')} / {rd.get('stale')} / {rd.get('decode_failures')}" if rd
                       else "gözlenemez")
                lines.append(f"| {res['profile']} | {res['params']['cam_buffer']} | {run['policy']} | {c['cam']} | "
                             f"{c.get('processed_fps')} | {_row(c)} | {c.get('cam_dropped')} | "
                             f"{c.get('black_or_unstamped')} | {rdr} | {run['cpu_percent'].get('p50')} | "
                             f"{run['rss_mb_max']} |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("clockcheck")
    sub.add_parser("decoderprobe")
    t = sub.add_parser("ts")
    t.add_argument("--profiles", default=",".join(TS_PROFILES))
    t.add_argument("--seconds", type=float, default=40)
    r = sub.add_parser("run")
    r.add_argument("--profile", required=True, choices=sorted(PROFILES))
    r.add_argument("--policies", default="ul_fifo,ul_latest,fresh")
    r.add_argument("--seconds", type=float, default=40)
    r.add_argument("--cam-buffer", type=int, default=0)
    r.add_argument("--capacity", type=int, default=2)
    r.add_argument("--max-age", type=float, default=1.0)
    s = sub.add_parser("suite")
    s.add_argument("--seconds", type=float, default=40)
    s.add_argument("--profiles", default="normal,slow,slow_stride2,multi2,multi4,spike,freeze,stall_slow,netburst,"
                                         "corrupt,disconnect")
    a = ap.parse_args(argv)
    if a.cmd == "clockcheck":
        print(json.dumps(clockcheck()))
        return 0
    stamp_ = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    if a.cmd == "ts":
        allr = []
        for prof in a.profiles.split(","):
            r = run_ts(prof, a.seconds, OUT / f"{stamp_}_fresh_ts" / prof)
            allr.append(r)
            f = lambda d, k: "—" if not d or d.get(k) is None else f"{d[k]:.0f}"   # noqa: E731
            print(f"{prof}: {r['verdict']} processed={r.get('processed')} true_age p50/p95/max="
                  f"{f(r.get('true_age_ms'), 'p50')}/{f(r.get('true_age_ms'), 'p95')}/{f(r.get('true_age_ms'), 'max')} "
                  f"host_age p95/max={f(r.get('host_age_ms'), 'p95')}/{f(r.get('host_age_ms'), 'max')} "
                  f"transport_excess max={f(r.get('true_transport_excess_ms'), 'max')} "
                  f"est_excess max={f(r.get('est_excess_ms'), 'max')} est_err p95/max="
                  f"{f(r.get('est_error_ms'), 'p95')}/{f(r.get('est_error_ms'), 'max')} "
                  f"pts={(r.get('reader') or {}).get('pts_quality')} gaps={(r.get('reader') or {}).get('pts_gap_frames')} "
                  f"resets={(r.get('reader') or {}).get('pts_resets')} src_drop={(r.get('camera') or {}).get('src_dropped')} "
                  f"stale={(r.get('reader') or {}).get('stale')} fmt={(r.get('reader') or {}).get('format_changes')} "
                  f"cpu_s/min={r.get('consumer_cpu_sec_per_min')}",
                  flush=True)
            if r["verdict"] == "BLOCKED":
                return EXIT["BLOCKED"]
        return 0
    if a.cmd == "decoderprobe":
        res = decoder_probe(OUT / f"{stamp_}_decoderprobe")
        print(json.dumps(res)[:200])
        return 0
    if a.cmd == "run":
        res = run_profile(a.profile, a.policies.split(","), a.seconds, a.cam_buffer,
                          OUT / f"{stamp_}_fresh_{a.profile}_cb{a.cam_buffer}",
                          {"capacity": a.capacity, "max_age_sec": a.max_age})
        print(suite_md([res]))
        return EXIT.get(res["verdict"], 1)
    all_res = []
    for prof in a.profiles.split(","):
        for cb in ((0, 25) if prof in ("slow", "multi4") else (0,)):
            res = run_profile(prof, ["ul_fifo", "ul_latest", "fresh"], a.seconds, cb,
                              OUT / f"{stamp_}_fresh_suite" / f"{prof}_cb{cb}")
            all_res.append(res)
            print(f"{prof} cb={cb}: {res['verdict']}", flush=True)
            if res["verdict"] != "PASS":
                break
    md = suite_md(all_res)
    (OUT / f"{stamp_}_fresh_suite").mkdir(parents=True, exist_ok=True)
    (OUT / f"{stamp_}_fresh_suite" / "suite.md").write_text(md, encoding="utf-8")
    print(md)
    verdicts = {r["verdict"] for r in all_res}
    return EXIT["ABORTED"] if "ABORTED" in verdicts else EXIT["BLOCKED"] if "BLOCKED" in verdicts else 0


if __name__ == "__main__":
    sys.exit(main())
