"""PPE dedektörü: bilgisayarda doğrudan çalışır, BİRDEN FAZLA kaynağı eş zamanlı işler.
Her kaynak için ayrı SÜREÇ (process) + ayrı YOLO/ByteTrack örneği. Süreç kullanılır çünkü Apple GPU (mps)
ve bazı GPU sürücüleri aynı süreçte çok thread ile çökebilir (segmentation fault).
Etiketli kare ve olaylar Docker'daki dashboard'a HTTP ile gönderilir."""
import os
from pathlib import Path


def _load_env():
    """detector/.env varsa oku (terminalde verilen değişkenler önceliklidir). FAZ 01: dosya seçimi detector_env.env_file()
    ile tek yerden yapılır; DETECTOR_ENV_FILE verilmediğinde davranış öncekiyle aynıdır (detector/.env).
    Testler DETECTOR_ENV_FILE=none verir: üretim token'ı, kamera adresleri vb. test sürecine yüklenmez."""
    import detector_env                          # torch/cv2 içermez; ayrıştırma kuralları aynı ("değer" -> değer)
    for k, v in detector_env.read_env_file().items():
        os.environ.setdefault(k, v)


_load_env()
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")   # desteklenmeyen işlemler CPU'ya düşsün
os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")           # OpenCV/FFmpeg gürültüsünü kıs
os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")
# FAZ 9 gizlilik: Ultralytics anonim kullanım analitiği (Google Analytics) ve çevrimiçi otomatik paket kurulumu
# kapalı. Ultralytics bu değişkeni içe aktarılırken okur; açmak için detector/.env içine YOLO_OFFLINE=0 yazın.
os.environ.setdefault("YOLO_OFFLINE", "1")
# FAZ 10-A: ağ akışında okuma zaman aşımı (donmuş/kopmuş kamera ~30 sn yerine bu sürede algılanır ve yeniden
# bağlanılır). Kullanıcı OPENCV_FFMPEG_CAPTURE_OPTIONS verdiyse ona dokunulmaz; 0 = kapalı (OpenCV varsayılanı).
STREAM_READ_TIMEOUT_SEC = float(os.getenv("STREAM_READ_TIMEOUT_SEC", 10))
if STREAM_READ_TIMEOUT_SEC > 0:
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", f"rw_timeout;{int(STREAM_READ_TIMEOUT_SEC * 1e6)}")

import base64
import logging
import multiprocessing as mp
import re
import sys
import time
from collections import Counter

import cv2
import torch
from ultralytics import YOLO

import camconfig
import camlock
import camwatch
import detector_env
import framesource
import outbox as outbox_mod
import ppe_core as core
import protocol
import runstate
import telemetry

MODEL_PATH = os.getenv("MODEL_PATH", "models/best.pt")
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "http://localhost:8000").rstrip("/")
INGEST_TOKEN = os.getenv("INGEST_TOKEN", "")


def _auto_device():
    if torch.cuda.is_available():
        return "0"                                   # NVIDIA
    if torch.backends.mps.is_available():
        return "mps"                                 # Apple Silicon GPU
    return "cpu"


DEVICE = os.getenv("DEVICE") or _auto_device()
IMGSZ = int(os.getenv("IMGSZ", 960))
CONF = float(os.getenv("CONF", 0.25))
TRACKER = os.getenv("TRACKER", "bytetrack.yaml")
LOOP = os.getenv("LOOP", "1") == "1"
VID_STRIDE = int(os.getenv("VID_STRIDE", 1))       # her N. kareyi işle
JPEG_QUALITY = int(os.getenv("JPEG_QUALITY", 80))
STREAM_WIDTH = int(os.getenv("STREAM_WIDTH", 960))
BUFFER = os.getenv("BUFFER", "1") == "1"            # canlı akışta kareleri sırayla kuyruğa al (donmayı önler)
# FAZ 07-A.1: canlı kaynak kare politikası. Varsayılan 'fifo' = önceki davranış (Ultralytics LoadStreams, BUFFER).
# 'fresh' yalnız açıkça verilirse VE kaynak türü kesin canlıysa (rtsp/webcam) uygulanır; bkz. framesource.py.
LIVE_CFG = framesource.policy_config()
SEND_TIMEOUT = float(os.getenv("SEND_TIMEOUT", 5))      # dashboard HTTP isteği zaman aşımı (sn)
EVENT_QUEUE_MAX = int(os.getenv("EVENT_QUEUE_MAX", 2000))  # kamera başına bellekteki en fazla bekleyen olay
DRAIN_TIMEOUT = float(os.getenv("DRAIN_TIMEOUT", 10))   # kapanışta kuyruğu boşaltmak için en fazla bekleme (sn)
# FAZ 7 kalıcı outbox (detector/outbox.py). Kapasite dolunca yalnız 'ongoing' seyreltilir; start/end/rapor için
# OUTBOX_MAX_* değerlerinin %25 üzerine kadar yedek alan vardır, o da dolarsa görünür hata (bellek yedeği).
OUTBOX_ENABLED = os.getenv("OUTBOX_ENABLED", "1") == "1"
OUTBOX_MAX_BYTES = int(os.getenv("OUTBOX_MAX_BYTES", 512 * 1024 * 1024))
OUTBOX_MAX_ITEMS = int(os.getenv("OUTBOX_MAX_ITEMS", 100_000))
OUTBOX_HIGH_WATERMARK = float(os.getenv("OUTBOX_HIGH_WATERMARK", 0.8))
OUTBOX_RETRY_BACKOFF_MAX = float(os.getenv("OUTBOX_RETRY_BACKOFF_MAX", 30))
# FAZ 10-A yeniden bağlanma: üstel geri çekilme (+-%20 sapma); sağlıklı run (>= RECONNECT_HEALTHY_SEC ve kare var)
# sonrası sayaç sıfırlanır. Bekleme sırasında dashboard'a OFFLINE_FRAME_SEC'de bir "bağlantı yok" karesi gider.
RECONNECT_BASE_SEC = float(os.getenv("RECONNECT_BASE_SEC", 2))
RECONNECT_MAX_SEC = float(os.getenv("RECONNECT_MAX_SEC", 60))
RECONNECT_HEALTHY_SEC = float(os.getenv("RECONNECT_HEALTHY_SEC", 30))
OFFLINE_FRAME_SEC = float(os.getenv("OFFLINE_FRAME_SEC", 5))

GREEN, RED, GRAY = (0, 200, 0), (0, 0, 255), (160, 160, 160)


# ---------------------------------------------------------------- kaynak listesi
def parse_sources():
    """Öncelik: komut satırı > .env (VIDEO_SOURCES + YOUTUBE_n/SOURCE_n) > sources.txt > videos/ klasörü > VIDEO_SOURCE.
    Kamera kimliği: '[kimlik]Etiket=kaynak' öneki (sabit) > CAMERA_ID_MODE=source (kaynaktan türetilir) >
    'cam<sıra>' (eski davranış; sıra değişirse kimlik kayar, açılışta uyarılır). Bkz. protocol.camera_entries.
    FAZ 06-C: komut satırı yoksa ve CAMERA_CONFIG_FILE tanımlıysa dashboard'da yönetilen kameralar (camconfig.py sync
    ile yazılmış dosya + detector/.env CAMERA_CRED_<kimlik>) mevcut kaynaklara EKLENİR; o durumda videos/ yedeği
    kullanılmaz. Dosya sorunu camconfig.ConfigError'dır (main: kod 2, fatal). Tanımlı değilse davranış aynıdır."""
    raw = sys.argv[1:]
    cfg = None if raw else camconfig.config_path()
    if not raw:
        raw = camconfig.env_source_items(os.environ)   # VIDEO_SOURCES + YOUTUBE_n/SOURCE_n (geçiş aracıyla AYNI)
    if not raw:
        f = Path(__file__).with_name("sources.txt")
        if f.exists():
            raw = [l.strip() for l in f.read_text(encoding="utf-8").splitlines()
                   if l.strip() and not l.strip().startswith("#")]
    if cfg is not None:
        managed, versions = camconfig.load_sources(cfg)
        left = camconfig.env_credential_ids()
        if left and camconfig.credential_source() == "store":   # FAZ 06-D: kullanılmaz; yalnız temizlik hatırlatması
            print(f"UYARI: .env'de {len(left)} düz metin kamera kimlik bilgisi duruyor; güvenli depo modunda "
                  f"KULLANILMIYOR. Temizlemek için: python camconfig.py clean-env-credentials", flush=True)
    else:
        managed, versions = [], {}
        camconfig.publish_store_cameras([])
    if not raw and cfg is None:                   # videos/ klasöründeki tüm videolar
        vd = Path(__file__).with_name("videos")
        exts = {".mp4", ".avi", ".mov", ".mkv", ".m4v", ".webm"}
        if vd.is_dir():
            raw = [str(f) for f in sorted(vd.iterdir())
                   if f.suffix.lower() in exts and not f.name.startswith(".")]
    if not raw and cfg is None:
        raw = [os.getenv("VIDEO_SOURCE", "videos/video.mp4")]
    entries, warnings = protocol.camera_entries(raw + managed, os.getenv("CAMERA_ID_MODE", "index").strip().lower())
    if not sys.argv[1:]:
        # FAZ 06-D.1: STORE_CREDENTIAL_CAMERAS'taki (VIDEO_SOURCES/SOURCE_n) kameraların kaydı açılışta doğrulanır (yoksa
        # ConfigError -> kod 2); adresleri kimlik bilgisizdir, kamera süreci kendi kaydını worker_source ile okur.
        camconfig.add_store_cameras(camconfig.legacy_store_cameras(entries))
    embedded = sum(1 for _c, _n, src in entries if camconfig.embedded_secret(src))
    if embedded and camconfig.credential_source() == "store":
        print(f"UYARI: {embedded} kaynak adresinde hâlâ gömülü kimlik bilgisi var (bu kaynaklar güvenli depoyu "
              "kullanmıyor). Taşımak için: python camconfig.py migrate-credentials", flush=True)
    camconfig.publish_versions(versions)          # kamera süreçleri kare meta'sına config_version ekler
    camconfig.scrub_env_credentials()             # FAZ 06-D: kamera süreçleri düz metin parolayı ortamda devralmaz
    for w in warnings:
        print(f"UYARI: {w}", flush=True)
    return entries


# Gönderici (kamera başına, kimlikli olaylar, FIFO + retry): protocol.Sender


# ---------------------------------------------------------------- çizim / yardımcılar
def draw(frame, persons, statuses, helmet_map, vest_map):
    """Yalnız gösterim (karar değil). FAZ 10-A.7: canlı kare tüm rollere aynı JPEG olarak gider; model türevli
    baret/yelek oranı (%) piksel olarak yazılmaz (admin dışı rol göremez; sunucuda pikselden silinemez). Oranlar
    admin'e yalnız rol filtreli JSON ile gider. Kutu, iz ID ve UYGUN/IHLAL/ANALIZ durumu çizilmeye devam eder."""
    for pid, box, _ in persons:
        status = statuses.get(int(pid), ("ANALIZ", 0, 0))[0]
        color = {"UYGUN": GREEN, "IHLAL": RED}.get(status, GRAY)
        x1, y1, x2, y2 = map(int, box)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
        cv2.putText(frame, f"ID{int(pid)} {status}", (x1, max(14, y1 - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)
        for m in (helmet_map, vest_map):
            if pid in m:
                bx = list(map(int, m[pid]))
                cv2.rectangle(frame, (bx[0], bx[1]), (bx[2], bx[3]), color, 1)
    return frame


def encode(frame):
    h, w = frame.shape[:2]
    if w > STREAM_WIDTH:
        frame = cv2.resize(frame, (STREAM_WIDTH, int(h * STREAM_WIDTH / w)))
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    return buf.tobytes() if ok else None


def attach_snapshot(ev, frame):
    """'start' olaylarına kişi kırpıntısını base64 olarak ekle; dashboard kaydeder."""
    x1, y1, x2, y2 = ev["box"]
    pad = 20
    crop = frame[max(0, y1 - pad):y2 + pad, max(0, x1 - pad):x2 + pad]
    if crop.size:
        ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if ok:
            ev["snapshot_b64"] = base64.b64encode(buf.tobytes()).decode()


# ---------------------------------------------------------------- YouTube desteği
def _is_youtube(u):
    return "youtube.com/" in u or "youtu.be/" in u


def resolve_source(source):
    """YouTube sayfa adresini yt-dlp ile gerçek akış adresine (m3u8/mp4) çevirir. Diğerlerini olduğu gibi döner.
    Akış adresleri birkaç saat sonra geçersizleşir; her yeniden bağlanmada yeniden çözülür."""
    if not _is_youtube(source):
        return source
    try:
        import yt_dlp
    except ImportError:
        raise RuntimeError("YouTube için önce şunu kur: pip install yt-dlp")
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20,
            "format": os.getenv("YT_FORMAT", "bv*[height<=720][vcodec^=avc1]/bv*[height<=720]/b[height<=720]/bv*/b")}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(source, download=False)
    url = info.get("url")
    if not url:                                   # seçilen format birleştirmeliyse görüntü parçasını al
        for f in (info.get("requested_formats") or []) + list(reversed(info.get("formats") or [])):
            if f.get("url") and f.get("vcodec") not in (None, "none"):
                url = f["url"]
                break
    if not url:
        raise RuntimeError("YouTube akış adresi alınamadı (yayın özel/kapalı olabilir)")
    return url


# ---------------------------------------------------------------- tek kaynağın işlenmesi
def run_once(model, cid, name, source, sender, loop_no, stop=None):
    """Tek run: kaynağı açar ve sonuna kadar işler. Her çağrı YENİ bir run_id üretir (tekrar oynatma ve yeniden
    bağlanma = yeni run). Kaynak açıldıktan sonra run nasıl biterse bitsin rapor finally içinde Sender kuyruğuna
    girer; kaynak hiç açılamazsa run başlamamış sayılır ve rapor gönderilmez.

    Bitiş sınıflandırması (FAZ 10-A; rapordaki run_status + end_reason):
      finished     / eof                      : dosya (veya sonu bilinen ağ videosu) normal bitti
      interrupted  / user_stop                : kullanıcı/servis durdurdu (Ctrl+C, stop olayı)
      disconnected / source_lost              : canlı akış beklenmedik biçimde bitti (kopma, okuma zaman aşımı)
      disconnected / source_lost_after_stall  : akış önce dondu / sinyal kaybetti, sonra bitti
      error        / exception                : dedektör veya kaynak hatası (istisna)
    Döner: {"status", "end_reason", "frames"} (stream_worker geri çekilme kararı için)."""
    run_id = protocol.new_id()
    shown, kind = protocol.redact_source(source), protocol.source_kind(source)
    if _is_youtube(source):
        print(f"[{cid}] YouTube adresi çözülüyor (10-20 sn sürebilir)…", flush=True)
    real = resolve_source(source)
    if real != source:
        print(f"[{cid}] Akış adresi alındı, bağlanılıyor…", flush=True)
    src = int(real) if real.isdigit() else real
    cap = cv2.VideoCapture(src)
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    if not fps or fps != fps or fps > 120:           # bazı RTSP kaynakları saçma fps döndürür
        fps = 25.0
    W, H = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    n_frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0    # canlı akışta 0/-1; ağ üzerinden dosyada > 0
    cap.release()
    tel = telemetry.for_camera(cid, device=DEVICE)
    if W == 0:
        tel.open_failed("source_open_failed")
        raise RuntimeError(f"Kaynak açılamadı (OpenCV akışı açamadı): {shown}")
    print(f"[{cid}] Açıldı: {W}x{H} @ {fps:.0f} fps, model çalışıyor…", flush=True)

    started_at = protocol.utc_now_iso()
    is_file = isinstance(src, str) and os.path.isfile(src)
    meta = {"source": shown, "source_kind": kind, "run_id": run_id, "fps": round(fps, 1), "width": W, "height": H,
            "status": "running", "error": None, "loop": loop_no, "proc_fps": 0.0}
    if camconfig.version_for(cid) is not None:   # FAZ 06-C: uygulanan yönetilen yapılandırma sürümü (yalnız bilgi)
        meta["config_version"] = camconfig.version_for(cid)

    model.predictor = None                       # tracker durumunu sıfırla
    monitor = core.PPEMonitor()
    tracker = protocol.IncidentTracker()         # incident durumu run'a özel
    extra = {"stream_buffer": True} if (BUFFER and not is_file) else {}   # canlı akış/kamera: kare kaybını önle
    run_status, end_reason, error, progress = "error", "exception", None, {"t": 0.0, "frames": 0}
    tel.run_started(run_id, loop=loop_no, source_kind=kind, fps=fps, width=W, height=H, vid_stride=VID_STRIDE)
    # FAZ 07-A.1: politika yalnız açıkça 'fresh' istenmişse ve kaynak kesin canlıysa değişir (aksi hâlde önceki yol)
    policy, why = framesource.effective_policy(LIVE_CFG, kind, is_file)
    tel.set_frame_policy(LIVE_CFG["policy"], policy, why, LIVE_CFG)
    if LIVE_CFG["policy"] == "fresh" and policy != "fresh" and loop_no == 1:
        print(f"[{cid}] BİLGİ: LIVE_FRAME_POLICY=fresh bu kaynakta uygulanmadı ({why}); sıralı işleme sürüyor.",
              flush=True)
    # FAZ 07-A: kaynak -> çıkarım kuyruğu (Ultralytics LoadStreams 30 karelik tampon; dosyada kuyruk yok)
    if policy == "fresh":
        tel.set_queue_mode("fresh_bounded", LIVE_CFG["capacity"])
    else:
        tel.set_queue_mode("file_sync" if is_file else "stream_buffer" if extra else "latest_only",
                           None if is_file else 30 if extra else 1)
    reader = None
    try:
        if policy == "fresh":
            reader = open_live_reader(src, cid, run_id, tel.instance_id, kind, fps=fps)
            tel.attach_reader(reader)
            results = fresh_track(model, reader, stop)
        else:
            results = model.track(source=src, stream=True, persist=True, tracker=TRACKER,
                                  conf=CONF, imgsz=IMGSZ, device=DEVICE, vid_stride=VID_STRIDE,
                                  verbose=False, **extra)
        _process(model, cid, results, fps, W, H, is_file, meta, monitor, tracker, sender, run_id, stop, progress,
                 tel)
        run_status, end_reason = classify_end(stop is not None and stop.is_set(), is_file, n_frames,
                                              progress["frames"] * VID_STRIDE, tel.run_disturbed())
        if reader is not None and reader.end_reason == "format_changed":
            # FAZ 07-A.2: dashboard end_reason sözlüğü sabittir (yeni değer 4xx ile raporu düşürür): run
            # 'disconnected/source_lost' biter, neden telemetride (format_changes) ve logda görünür.
            print(f"[{cid}] UYARI: kaynak çözünürlüğü/biçimi değişti; run sonlandırıldı, yeniden bağlanılacak.",
                  flush=True)
    except KeyboardInterrupt:
        run_status, end_reason = "interrupted", "user_stop"
        raise
    except Exception as exc:
        error = protocol.redact_text(exc)[:300]
        raise
    finally:
        t = progress["t"]
        if reader is not None:                   # okuyucu durur; sayaçları süreç örneği toplamına eklenir
            reader.close()
            tel.detach_reader()
        tel.run_ended(run_status, error)
        tracker.close_all("run_end", t)          # açık kalan incident'lar: sahte end üretilmez, raporda listelenir
        report = [{"pid": int(pid), "first": round(s["first"], 1), "last": round(s["last"], 1),
                   "n": s["n"], "helmet": round(100 * s["h"] / s["n"]),
                   "vest": round(100 * s["v"] / s["n"]), "violation": s["ever_violation"]}
                  for pid, s in sorted(monitor.stats.items()) if s["n"] > 0]
        legacy = "running" if (LOOP and run_status != "interrupted") else run_status   # dashboard kamera durumu
        sender.submit_report({"cam": cid, "name": name, "report": report, "status": legacy,
                              "run_id": run_id, "camera_id": cid, "run_status": run_status, "loop": loop_no,
                              "source_kind": kind, "started_at": started_at, "finished_at": protocol.utc_now_iso(),
                              "video_time_sec": round(t, 1), "error": error, "end_reason": end_reason,
                              "unclosed_incidents": tracker.unclosed,
                              "unclosed_overflow": tracker.unclosed_overflow, "orphan_events": tracker.orphans})
    return {"status": run_status, "end_reason": end_reason, "frames": progress["frames"]}


def open_live_reader(src, cid, run_id, instance_id, kind, opener=None, fps=None):
    """FAZ 07-A.1 'fresh': kaynağı kendi okuyucu thread'imizle açar (Ultralytics LoadStreams kullanılmaz)."""
    cap = (opener or cv2.VideoCapture)(src)
    if not cap.isOpened():
        try:
            cap.release()
        except Exception:                        # noqa: BLE001
            pass
        raise ConnectionError("canlı kaynak açılamadı")
    return framesource.LiveFrameReader(cap, stride=VID_STRIDE, capacity=LIVE_CFG["capacity"],
                                       max_age_sec=LIVE_CFG["max_age_sec"], camera_id=cid, session_id=run_id,
                                       instance_id=instance_id, source_kind=kind, fps=fps).start()


def fresh_track(model, reader, stop=None):
    """Taze kareleri tek tek YOLO + ByteTrack'e verir. persist=True: takip durumu kareler arasında korunur (Ultralytics
    numpy girdide tek takipçi yuvası kullanır; akış modundaki ile aynı ByteTrack sınıfı ve ayarları). Döner: (r, pkt)."""
    for pkt in reader.frames(stop):
        res = model.track(source=pkt.image, persist=True, tracker=TRACKER, conf=CONF, imgsz=IMGSZ, device=DEVICE,
                          verbose=False)
        yield res[0], pkt


def classify_end(stopped: bool, is_file: bool, n_frames: float, frames_read: int, disturbed: bool) -> tuple:
    """Hatasız biten run'ın sonucu. Canlı akışın 'bitmesi' normal değildir: Ultralytics kopmada hata fırlatmadan
    akışı sonlandırır; bu yüzden dosya olmayan ve sonu bilinmeyen kaynakta bitiş = bağlantı kaybı."""
    if stopped:
        return "interrupted", "user_stop"
    if is_file or (n_frames > 0 and frames_read >= n_frames * 0.98):
        return "finished", "eof"
    return "disconnected", "source_lost_after_stall" if disturbed else "source_lost"


def reconnect_delay(failures: int, rng=None) -> float:
    """Üstel geri çekilme: RECONNECT_BASE_SEC * 2^(n-1), en fazla RECONNECT_MAX_SEC, +-%20 sapma."""
    import random
    base = min(RECONNECT_MAX_SEC, RECONNECT_BASE_SEC * 2 ** max(0, failures - 1))
    return round(base * (rng or random).uniform(0.8, 1.2), 2)


def offline_frame(name: str, reason: str):
    """Bağlantı yokken dashboard karosu için açıkça etiketli yer tutucu (gerçek görüntü değil)."""
    import numpy as np
    img = np.full((360, 640, 3), 40, np.uint8)
    cv2.putText(img, "KAMERA BAGLANTISI YOK", (60, 170), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (0, 0, 255), 3)
    cv2.putText(img, f"{reason} - yeniden baglaniliyor", (60, 215), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (220, 220, 220), 1)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return buf.tobytes() if ok else None


def _send_offline(cid, name, source, sender, tel, reason):
    meta = {"source": protocol.redact_source(source), "source_kind": protocol.source_kind(source),
            "status": "reconnecting", "error": reason, "proc_fps": 0.0, "health": tel.compact()}
    if camconfig.version_for(cid) is not None:
        meta["config_version"] = camconfig.version_for(cid)
    sender.submit(offline_frame(name, reason), {"meta": meta, "summary": None, "people": [], "camera_id": cid})


def _process(model, cid, results, fps, W, H, is_file, meta, monitor, tracker, sender, run_id, stop, progress,
             tel=None):
    """Kare döngüsü (YOLO + ByteTrack + PPEMonitor). Karar mantığı değişmedi; olaylar burada kimlik kazanır.
    FAZ 9: aşama süreleri ve kapsam telemetry'ye yazılır (yalnız ölçüm; kararları etkilemez).
    FAZ 07-A.1: results öğesi (r, FramePacket) ise ('fresh' politikası) karar saati t = karenin host OKUMA zamanı
    (run başına göre, monotonic). Kare atıldığında kare sayısından türetilen zaman (idx*stride/fps) gerçek zamanın
    gerisine düşer ve PPEMonitor pencerelerini (WINDOW_SEC, STALE_SEC, REALERT_SEC) gerçek zamanda uzatır; okuma
    zamanı ise kanıtı gerçek zamanda yaşlandırır. Olayın occurred_at'i işlenme anı değil gözlem (okuma) anıdır.
    Sıralı (fifo/dosya) yolda t ve occurred_at öncekiyle aynıdır."""
    wall0, tick, n_tick = time.time(), time.time(), 0
    tel = tel or telemetry.for_camera(cid, device=DEVICE)
    stage = {}
    pc = time.perf_counter
    loop_end = pc()
    t_base = None
    for idx, item in enumerate(results, start=1):
        r, pkt = item if isinstance(item, tuple) else (item, None)
        got = pc()
        if stop is not None and stop.is_set():
            return
        if pkt is None:
            t = idx * VID_STRIDE / fps
        else:
            if t_base is None:                   # ilk kare t = stride/fps (sıralı yolla aynı başlangıç)
                t_base = pkt.read_mono - VID_STRIDE / fps
            # FAZ 07-A.2: savunma — karar saati asla geri gitmez (dashboard raporda last < first'i 422 ile reddeder;
            # perf_counter monotonic olduğu için normalde etkisizdir)
            t = max(pkt.read_mono - t_base, progress["t"])
        progress["t"] = t
        progress["frames"] = idx
        frame = r.orig_img.copy()
        persons, helmets, vests = [], [], []
        b = r.boxes
        has = b is not None and len(b)
        if has:
            cls = b.cls.cpu().numpy().astype(int)
            xyxy = b.xyxy.cpu().numpy()
            conf = b.conf.cpu().numpy()
            ids = b.id.cpu().numpy().astype(int) if b.id is not None else None
            helmets = list(xyxy[cls == core.CLASS_HELMET])
            vests = list(xyxy[cls == core.CLASS_VEST])
            if ids is not None:
                pm = cls == core.CLASS_PERSON
                persons = list(zip(ids[pm], xyxy[pm], conf[pm]))

        if idx % 60 == 1:
            seen = Counter(model.names[int(c)] for c in cls) if has else {}
            print(f"[{cid}] [dbg] kare {idx} t={t:.1f}s sınıflar={dict(seen)} "
                  f"takip_id={'var' if (has and b.id is not None) else 'YOK'} "
                  f"kişi={len(persons)}", flush=True)

        telemetry.install_tracker_timer(model, stage)     # ilk kareden sonra: ByteTrack süresi (bir sonraki kare)
        s0 = pc()
        helmet_map = core.match_items(persons, helmets, core.head_region)
        vest_map = core.match_items(persons, vests, core.torso_region)
        s1 = pc()
        statuses, raw_events = monitor.update(t, (W, H), persons, helmet_map, vest_map)
        s2 = pc()

        events = []
        for e in raw_events:                     # kimlikler olay doğduğu anda verilir; retry'da değişmez
            try:
                e = protocol.enrich_event(e, run_id=run_id, camera_id=cid, tracker=tracker,
                                          observed_at=None if pkt is None else pkt.read_wall)
            except protocol.ProtocolError as exc:
                print(f"[{cid}] HATA: olay sözleşme dışı, gönderilmedi: {exc}", flush=True)
                continue
            if e["type"] == "start":
                attach_snapshot(e, frame)
            print(f"[{cid}] [{e['t']:6.1f}s] {e['type'].upper():7} ID {e['pid']} {e['missing']}", flush=True)
            events.append(e)
        tracker.sweep(monitor.state.keys(), t)   # PPEMonitor'ün unuttuğu (STALE) kişiler: end ÜRETİLMEZ

        vals = list(statuses.values())
        people = [{"pid": int(pid), "status": st, "helmet": round(h * 100), "vest": round(v * 100)}
                  for pid, (st, h, v) in sorted(statuses.items())]
        summary = {"t": round(t, 1), "people": len(persons),
                   "ok": sum(s[0] == "UYGUN" for s in vals),
                   "viol": sum(s[0] == "IHLAL" for s in vals),
                   "analyzing": sum(s[0] == "ANALIZ" for s in vals),
                   "raw_helmets": len(helmets), "raw_vests": len(vests)}

        if pkt is None and r.orig_img is not None and r.orig_img.shape[:2] != (H, W):
            tel.format_change(r.orig_img.shape[:2])          # FAZ 07-A.2: yalnız sayılır (sıralı yol değişmedi)
        sp = getattr(r, "speed", None) or {}
        stage_ms = {"wait_ms": (got - loop_end) * 1e3, "preprocess_ms": sp.get("preprocess"),
                    "inference_ms": sp.get("inference"), "postprocess_ms": sp.get("postprocess"),
                    "bytetrack_ms": stage.pop("bytetrack_ms", None),
                    "match_ms": (s1 - s0) * 1e3, "monitor_ms": (s2 - s1) * 1e3,
                    "decision_ms": (s2 - s0) * 1e3}
        # FAZ 07-A (yalnız ölçüm): üreteç bekleme süresinden model aşamaları çıkarılınca kalan = kaynak beklemesi.
        # Dosyada ≈ kod çözme (+ stride ile atlanan karelerin grab'i); canlı akışta okuyucu kuyruğunu bekleme.
        parts = [stage_ms[k] for k in ("preprocess_ms", "inference_ms", "postprocess_ms", "bytetrack_ms")]
        if all(isinstance(p, (int, float)) for p in parts):
            stage_ms["source_wait_ms"] = max(0.0, stage_ms["wait_ms"] - sum(parts))
        if pkt is None:
            tel.queue_depth(telemetry.loader_queue_depth(model))
            age = None
        else:                                    # FAZ 07-A.1: okuma -> karar bitti (aynı saat: okuyucunun)
            tel.queue_depth(pkt.depth_at_deq)
            age = tel.fresh_result(read_mono=pkt.read_mono, deq_mono=pkt.deq_mono, done_mono=pc(),
                                   arrival_excess=pkt.arrival_excess)
        tel.frame(t=t, frame=r.orig_img, persons=persons, statuses=statuses, stage_ms={}, events=events, lag_sec=age)

        s3 = pc()
        jpg = encode(draw(frame, persons, statuses, helmet_map, vest_map))
        stage_ms["render_ms"] = (pc() - s3) * 1e3

        n_tick += 1
        now = time.time()
        if now - tick >= 1.0:
            meta["proc_fps"] = round(n_tick / (now - tick), 1)
            meta["health"] = tel.compact()          # saniyede bir: dashboard kapsam/sağlık göstergesi
            tick, n_tick = now, 0

        # jpg None olsa da (kodlama hatası) olaylar kuyruğa girer
        s4 = pc()
        sender.submit(jpg, {"meta": dict(meta), "summary": summary, "people": people,
                            "run_id": run_id, "camera_id": cid}, events)
        end = pc()
        stage_ms["submit_ms"] = (end - s4) * 1e3
        stage_ms["frame_ms"] = (end - loop_end) * 1e3   # kare döngüsü: çözme+YOLO+takip+karar+çizim+kuyruk
        if events:                                   # FAZ 07-A: kare üreteçten çıktı -> olaylar outbox'a yazıldı
            stage_ms["event_to_outbox_ms"] = (end - got) * 1e3
        tel.timings_add(stage_ms)

        if is_file:                              # dosyayı gerçek zamanlı hızda oynat
            ahead = wall0 + t - time.time()
            if ahead > 0:
                time.sleep(ahead)
        loop_end = pc()


def stream_worker(cid, name, source, delay, stop):
    if stop.wait(delay):                         # modeller aynı anda yüklenmesin
        return
    if os.getenv("VERBOSE", "0") != "1":         # "Waiting for stream" gibi zararsız uyarıları gizle
        logging.getLogger("ultralytics").setLevel(logging.ERROR)
    # FAZ 05-B: makine düzeyi kamera kilidi — outbox, sağlık dosyası ve model AÇILMADAN önce. Kilit bu süreç
    # yaşadıkça tutulur (yetim kalsa bile); süreç nasıl biterse bitsin OS bırakır. Çakışma -> kod 5 (fatal).
    cam_lock = camlock.acquire_for_worker(cid, source, DASHBOARD_URL)
    try:
        _stream_worker_locked(cid, name, source, stop)
    finally:                                     # gönderici kapandıktan SONRA (iç finally) bırakılır
        if cam_lock is not None:
            cam_lock.release()


def _stream_worker_locked(cid, name, source, stop):
    tel = telemetry.for_camera(cid, device=DEVICE)
    tel.set_output(outbox_mod.path_for(cid).with_suffix(".health.json"))   # gizli bilgi/görüntü içermez
    tel.start_flusher()                          # kare gelmese de (donmuş akış) sağlık dosyası güncellenir
    # FAZ 06-D: store modunda bu kameranın kimlik bilgisi YALNIZ bu süreçte, outbox/model açılmadan okunur. Okunamazsa
    # kamera başlamaz (kod 2: supervisor/camwatch yeniden başlatmaz, diğer kameralar sürer); anonim bağlanma denenmez.
    try:
        source = camconfig.worker_source(cid, source)
    except camconfig.ConfigError as exc:
        tel.open_failed("credential_unavailable")
        print(f"[{cid}] HATA: kamera kimlik bilgisi kullanılamıyor ({exc.code}); bu kamera başlatılmadı. "
              f"Bkz. python camconfig.py credential-status", flush=True)
        raise SystemExit(runstate.EXIT_CONFIG) from None
    sender = _make_sender(cid, name)
    if sender is None:                           # outbox kilitli/bozuk: bu kamera başlatılmaz (diğerleri sürer)
        tel.open_failed("outbox_unavailable")
        # FAZ 05: çıkış kodu nedeni taşır (supervisor bunu yeniden başlatılamaz 'fatal' sayar; önceden 0'dı)
        raise SystemExit(_SENDER_FAILURES.get(cid, runstate.EXIT_OUTBOX))
    sender.start()
    try:
        try:
            model = YOLO(MODEL_PATH)             # her süreç kendi modelini yükler (takip durumu ayrı kalır)
        except Exception as exc:                 # noqa: BLE001
            print(f"[{cid}] Model yüklenemedi: {exc}", flush=True)
            # FAZ 05: model yok/bozuk = fatal (sonsuz yeniden başlatma yok); bellek yetersizliği = resource
            raise SystemExit(runstate.model_error_code(MODEL_PATH, exc)) from None
        loop_no, failures = 0, 0
        while not stop.is_set():
            loop_no += 1
            t_run = time.monotonic()
            try:
                out = run_once(model, cid, name, source, sender, loop_no, stop) or {}
                reason = out.get("end_reason", "eof")
            except Exception as exc:             # noqa: BLE001
                print(f"[{cid}] HATA: {protocol.redact_text(exc)}", flush=True)
                out, reason = {"status": "error", "frames": 0}, "source_unavailable"
            if stop.is_set():
                break
            if out.get("status") == "finished":
                if not LOOP:                     # LOOP yalnız dosya tekrarını yönetir; canlı kaynak hep yeniden bağlanır
                    break
                if out.get("frames", 0) > 0:
                    failures = 0
                    continue                     # dosya döngüsü: hemen yeniden oynat
                reason = "no_frames"             # kare vermeyen kaynak: hızlı döngüye girme
            healthy = out.get("frames", 0) > 0 and time.monotonic() - t_run >= RECONNECT_HEALTHY_SEC
            failures = 1 if healthy else failures + 1
            wait = reconnect_delay(failures)
            tel.reconnecting()
            print(f"[{cid}] kaynak kullanılamıyor ({reason}); {wait:.1f} sn sonra yeniden bağlanılacak "
                  f"(deneme {failures})", flush=True)
            end = time.monotonic() + wait
            while not stop.is_set():
                _send_offline(cid, name, source, sender, tel, reason)   # operatör "izlenemiyor" görsün
                left = end - time.monotonic()
                if left <= 0 or stop.wait(min(OFFLINE_FRAME_SEC, left)):
                    break
    except KeyboardInterrupt:
        pass
    finally:                                     # bekleyen olay/raporları sınırlı süre boşalt
        sender.close(DRAIN_TIMEOUT)
        st = sender.snapshot_stats()
        if OUTBOX_ENABLED:
            print(f"[{cid}] gönderici kapandı: {st['events_sent']} olay, {st['reports_sent']} rapor iletildi; "
                  f"outbox'ta bekleyen {st['pending_count']}, ölü {st['dead_letter_count']}, karantina "
                  f"{st['quarantine_count']}, atılan ongoing {st['evicted_ongoing'] + st['dropped_ongoing_full']}",
                  flush=True)
        else:
            print(f"[{cid}] gönderici kapandı: {st.get('events_sent', 0)} olay, {st.get('reports_sent', 0)} rapor "
                  f"iletildi; düşürülen {st.get('dropped_permanent', 0) + st.get('dropped_queue_full', 0)}, "
                  f"atılan ongoing {st.get('evicted_ongoing', 0)}", flush=True)


_SENDER_FAILURES = {}        # FAZ 05: kamera -> outbox açılamadığında süreç çıkış kodu (çakışma / bozuk)


def _make_sender(cid, name):
    """Varsayılan: kalıcı outbox (FAZ 7). OUTBOX_ENABLED=0 -> eski bellek içi Sender (olaylar çökmede kaybolur)."""
    if not OUTBOX_ENABLED:
        return protocol.Sender(cid, name, DASHBOARD_URL, INGEST_TOKEN, timeout=SEND_TIMEOUT, queue_max=EVENT_QUEUE_MAX)
    try:
        ob = outbox_mod.Outbox(outbox_mod.path_for(cid), cid, max_bytes=OUTBOX_MAX_BYTES, max_items=OUTBOX_MAX_ITEMS,
                               high_watermark=OUTBOX_HIGH_WATERMARK)
    except outbox_mod.OutboxError as exc:
        _SENDER_FAILURES[cid] = (runstate.EXIT_CONFLICT if isinstance(exc, outbox_mod.OutboxLocked)
                                 else runstate.EXIT_OUTBOX)
        print(f"[{cid}] HATA: outbox açılamadı — bu kamera BAŞLATILMADI. {exc}. Dosyayı silmeyin; "
              f"docs/OUTBOX.md 'Kurtarma' adımlarını izleyin.", flush=True)
        return None
    m = ob.metrics()
    if m["pending_count"] or m["dead_letter_count"] or m["quarantine_count"]:
        print(f"[{cid}] outbox kurtarma: {m['pending_count']} bekleyen mesaj (en eski {m['oldest_pending_age_sec']} sn) "
              f"aynı kimliklerle gönderilecek; ölü {m['dead_letter_count']}, karantina {m['quarantine_count']}.",
              flush=True)
    return outbox_mod.DurableSender(cid, name, DASHBOARD_URL, INGEST_TOKEN, ob, timeout=SEND_TIMEOUT,
                                    backoff_max=OUTBOX_RETRY_BACKOFF_MAX, token_provider=detector_env.env_token,
                                    status_path=outbox_mod.path_for(cid).with_suffix(".status.json"))


def main():
    try:
        sources = parse_sources()
    except protocol.ProtocolError as exc:
        print(f"HATA: kaynak yapılandırması geçersiz: {protocol.redact_text(exc)}", flush=True)
        sys.exit(2)
    except camconfig.ConfigError as exc:         # FAZ 06-C: yönetilen kamera dosyası / kimlik bilgisi (fatal, döngü yok)
        print(f"HATA: kamera yapılandırma dosyası kullanılamıyor ({exc.code}"
              + (f", kamera {exc.camera_id}" if exc.camera_id else "") + "); dedektör başlatılmadı. "
              "Bkz. python camconfig.py status", flush=True)
        sys.exit(2)
    print(f"Model: {MODEL_PATH} | Cihaz: {DEVICE} | Dashboard: {protocol.redact_source(DASHBOARD_URL)} | "
          f"Kaynak sayısı: {len(sources)}", flush=True)
    for cid, name, src in sources:
        print(f"  {cid}: {name}  <-  {protocol.redact_source(src)}", flush=True)
    dups = camlock.duplicate_sources(sources) if camlock.enabled() else []
    if dups:                                     # FAZ 05-B: aynı fiziksel kaynak iki kimlikle = mükerrer incident
        print("HATA: kaynak yapılandırması geçersiz: aynı kamera kaynağı birden fazla kimlikle verilmiş ("
              + ", ".join(f"{a} = {b}" for a, b in dups) + "); her kamerayı bir kez tanımlayın.", flush=True)
        return runstate.EXIT_CONFIG
    if not runstate.wait_for_job():              # FAZ 05: yalnız supervisor altında (Windows Job Object ataması)
        print("UYARI: supervisor Job Object ataması doğrulanamadı; devam ediliyor.", flush=True)
    lock = _instance_lock()
    if lock is None:
        print(f"HATA: bu outbox klasörünü kullanan başka bir dedektör zaten çalışıyor "
              f"({outbox_mod.default_dir()}); ikinci örnek başlatılmadı.", flush=True)
        return runstate.EXIT_CONFLICT

    try:
        ctx = mp.get_context("spawn")
        stop = ctx.Event()                       # kontrollü kapanış: süreçler run'ı 'interrupted' bitirip boşaltır
        stagger = float(os.getenv("START_DELAY", 2.0))   # GPU/model yükleri aynı anda başlamasın
        by_id = {cid: (name, src) for cid, name, src in sources}

        def spawn(cid, delay=0.0):
            p = ctx.Process(target=stream_worker, args=(cid, by_id[cid][0], by_id[cid][1], delay, stop), daemon=True)
            p.start()
            return p
        procs = {cid: spawn(cid, i * stagger) for i, (cid, _name, _src) in enumerate(sources)}
        state = runstate.RunStateWriter.from_env(outbox_mod.default_dir().resolve())
        recovery = None
        if camwatch.camera_restart_enabled():    # FAZ 05-B: yalnız supervisor altında ve açıkça istendiğinde
            import procutil
            recovery = camwatch.CameraRecovery.from_env(mem_probe=procutil.available_memory_bytes)
        return _watch(procs, stop, state, runstate.supervised(), respawn=spawn if recovery else None,
                      recovery=recovery)
    finally:
        if lock is not True:
            lock.release()


def _instance_lock():
    """FAZ 05: aynı OUTBOX_DIR'i kullanan ikinci dedektör ana süreci reddedilir. Farklı OUTBOX_DIR ile aynı kameranın
    çift işlenmesini bu kilit DEĞİL, işçi süreçteki makine düzeyi kamera kilidi engeller (FAZ 05-B, camlock.py).
    DETECTOR_INSTANCE_LOCK=0 kapatır.
    Döner: tutulan kilit, kapalıysa True, başka süreç tutuyorsa None."""
    if os.getenv("DETECTOR_INSTANCE_LOCK", "1") == "0":
        return True
    d = outbox_mod.default_dir()
    if not d.exists():                           # Outbox() ile aynı kural: yeni klasör yalnız kullanıcıya açık
        d.mkdir(parents=True, exist_ok=True)
        outbox_mod.restrict_dir(d)
    lock = runstate.InstanceLock(d / "detector.lock")
    return lock if lock.acquire() else None


def _worker_files(cid) -> dict:
    p = outbox_mod.path_for(cid).resolve()
    return {"health_file": str(p.with_suffix(".health.json")), "status_file": str(p.with_suffix(".status.json"))}


def _watch(procs, stop, state=None, supervised=False, sleep=time.sleep, respawn=None, recovery=None,
           clock=time.monotonic) -> int:
    """Ana süreç döngüsü — uygulama camwatch.watch'ta (torch'suz; test dublörü de aynı kodu çalıştırır).
    Doğrudan çalıştırmada (supervisor yok) davranış öncekiyle aynıdır: biten kamera süreci loglanır, diğerleri sürer;
    Ctrl+C kontrollü kapanış. Supervisor altında (FAZ 05): manifest (kalp atışı), durdurma isteği (Ctrl+C ile aynı
    yol), fatal nedenli kamera çıkışında diğerleri sürer. Kamera çökmesinde: recovery verilmişse (FAZ 05-B,
    PPE_CAMERA_RESTART=1) yalnız o kamera yeniden başlatılır; verilmemişse fail-fast (tüm dedektör).
    Döner: süreç çıkış kodu (runstate.EXIT_*; kullanıcı/supervisor durdurması 0)."""
    files = {cid: _worker_files(cid) for cid in procs} if state is not None else {}
    return camwatch.watch(procs, stop, state, supervised, files=files, sleep=sleep, clock=clock,
                          drain_timeout=DRAIN_TIMEOUT, shutdown_timeout=DRAIN_TIMEOUT + SEND_TIMEOUT + 5,
                          respawn=respawn, recovery=recovery)


if __name__ == "__main__":
    sys.exit(main())