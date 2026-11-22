"""Makine düzeyi kamera kilidi (FAZ 05-B). torch/cv2 içermez.

Sorun (FAZ 05 raporu §1 m.6, R8): tek örnek kilitleri OUTBOX_DIR'e bağlıydı (OUTBOX_DIR/detector.lock ve kamera
başına <OUTBOX_DIR>/<kamera>.sqlite3 özel kilidi). Farklı OUTBOX_DIR (veya OUTBOX_ENABLED=0) ile çalışan iki dedektör
aynı kamerayı eşzamanlı işleyebiliyordu; olay kimlikleri her süreçte bağımsız üretildiği için sunucu
tekilleştiremez -> mükerrer incident.

Çözüm: kamera İŞÇİ süreci (stream_worker), outbox'ı ve modeli açmadan ÖNCE, OUTBOX_DIR'den bağımsız bir klasörde iki
anahtarı birlikte (hep ya da hiç) kilitler:
  - source    : kaynağın kimlik bilgisi çıkarılmış normalize hâli (fiziksel kamera). Kullanıcı adı, parola ve
                hassas sorgu parametreleri (token, key, ...) anahtara GİRMEZ: aynı kamera farklı parola/token ile
                verilse de aynı anahtar üretilir. Yerel dosya kaynakları fiziksel kamera değildir; bu anahtarı almaz.
  - camera_id : (normalize dashboard adresi, camera_id). Aynı dashboard'a aynı kamera kimliğiyle iki dedektörün olay
                göndermesini engeller (kaynak farklı yazılmış olsa bile).

Kilit = işletim sistemi dosya kilidi (Windows LockFile bayt aralığı / POSIX flock), runstate.InstanceLock ile aynı
mekanizma. Sahiplik ve yaşam döngüsü çekirdektedir: süreç nasıl biterse bitsin (çökme, Görev Yöneticisi, Job Object
sonlandırması) tanıtıcı kapanınca kilit bırakılır. PID, dosya varlığı veya zaman damgası karar için KULLANILMAZ;
bayat kilit dosyası diye bir durum yoktur (boş dosya kalır, kilit yoktur). Kilit dosyaları ASLA silinmez (silmek,
flock'ta aynı ada iki farklı dosya düğümü üzerinden iki sahip yaratabilir); başka sürecin kilidi kaldırılmaz.
<anahtar>.owner.json yalnız bilgi amaçlıdır (PID, kamera kimliği, alınma zamanı): sahibi yazar, operatör mesajında
gösterilir, hiçbir karar ona dayanmaz.

Dosya adları SHA-256 özetidir (kaynak adresi, IP veya kimlik bilgisi dosya adına/içeriğine yazılmaz).

Kapsam (bilinçli sınırlar, bkz. PHASE_05B raporu §3):
  - Varsayılan klasör kullanıcı başınadır (Windows %LOCALAPPDATA%\\PPE-Detector\\camera-locks, POSIX
    $XDG_RUNTIME_DIR veya ~/.cache altında). Aynı makinede aynı OS kullanıcısının tüm dedektörleri (farklı
    OUTBOX_DIR, farklı çalışma kopyası) korunur. Farklı OS kullanıcıları için ortak PPE_CAMERA_LOCK_DIR gerekir
    (NOT_TESTED). Farklı host'lar arasında koruma YOKTUR; ağ dosya sistemi üzerinde kilit güvenilir değildir.
  - Aynı kamera farklı adla (IP yerine DNS adı) veya farklı akış yoluyla (ana/alt akış) verilirse farklı kaynak
    sayılır.

Ortam: PPE_CAMERA_LOCK_DIR (klasör), CAMERA_LOCK_WAIT_SEC (çakışmada yeniden deneme süresi, varsayılan 10 sn: ölen
sürecin kilidini OS'nin bırakması anlık olmayabilir), DETECTOR_CAMERA_LOCK=0 (kapatır; yalnız teşhis)."""
import hashlib
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import protocol
import runstate

KEY_VERSION = "ppe-camlock-v1"
DEFAULT_PORTS = {"rtsp": 554, "rtsps": 322, "http": 80, "https": 443, "rtmp": 1935, "rtmps": 443}
LOOPBACK = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
_YT_ID = re.compile(r"^[A-Za-z0-9_-]{6,20}$")


class CameraLockUnavailable(RuntimeError):
    """Kilit klasörü oluşturulamıyor/kullanılamıyor (mesaj yol veya kimlik bilgisi içermez)."""


# ---------------------------------------------------------------- kimlik
def enabled() -> bool:
    return os.getenv("DETECTOR_CAMERA_LOCK", "1") != "0"


def lock_dir() -> Path:
    v = os.getenv("PPE_CAMERA_LOCK_DIR")
    if v:
        return Path(v)
    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "PPE-Detector" / "camera-locks"
    base = os.getenv("XDG_RUNTIME_DIR")
    return (Path(base) / "ppe-detector" if base else Path.home() / ".cache" / "ppe-detector") / "camera-locks"


def _host_port(p) -> tuple[str, int | None]:
    host = (p.hostname or "").lower()                   # hostname: kullanıcı bilgisi ve port ayrılmış hâli
    if host in LOOPBACK:
        host = "loopback"
    try:
        port = p.port
    except ValueError:
        port = None
    return host, port or DEFAULT_PORTS.get(p.scheme.lower())


def _youtube_id(p) -> str | None:
    host = (p.hostname or "").lower()
    if host.endswith("youtu.be"):
        cand = p.path.strip("/").split("/")[0]
    else:
        q = dict(parse_qsl(p.query))
        cand = q.get("v")
        if not cand:
            m = re.match(r"^/(?:live|shorts|embed)/([^/]+)", p.path)
            cand = m.group(1) if m else None
    return cand if cand and _YT_ID.match(cand) else None


def source_identity(source) -> str | None:
    """Kaynağın kimlik bilgisi içermeyen normalize kimliği; yerel dosya için None. Webcam: indeks. URL: şema +
    küçük harf host (localhost/127.0.0.1/::1 tek) + port (varsayılan port açık yazılır) + yol (sondaki / atılır) +
    hassas olmayan sorgu parametreleri (sıralı). Kullanıcı adı/parola ve SENSITIVE_KEYS parametreleri atılır."""
    s = str(source).strip()
    kind = protocol.source_kind(s)
    if kind == "file":
        return None
    if kind == "webcam":
        return f"webcam:{int(s)}"
    p = urlsplit(s)
    if kind == "youtube":
        vid = _youtube_id(p)
        if vid:
            return f"youtube:{vid}"
    host, port = _host_port(p)
    path = re.sub(r"/+$", "", p.path) or "/"
    q = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
               if k.lower() not in protocol.SENSITIVE_KEYS)
    return f"url:{p.scheme.lower()}://{host}:{port}{path}" + (f"?{urlencode(q)}" if q else "")


def dashboard_identity(url) -> str:
    p = urlsplit(str(url).strip())
    host, port = _host_port(p)
    return f"{p.scheme.lower()}://{host}:{port}{re.sub(r'/+$', '', p.path)}"


def _digest(kind: str, text: str) -> str:
    return hashlib.sha256(f"{KEY_VERSION}|{kind}|{text}".encode("utf-8")).hexdigest()[:32]


def keys(camera_id: str, source, dashboard_url) -> list[tuple[str, str]]:
    """[(tür, dosya adı kökü)] — sabit sırada (tüm süreçler aynı sırayla kilitler; karşılıklı bekleme olmaz)."""
    out = [("camera_id", "cam-" + _digest("camera_id", f"{dashboard_identity(dashboard_url)}|{camera_id}"))]
    sid = source_identity(source)
    if sid is not None:
        out.append(("source", "src-" + _digest("source", sid)))
    return sorted(out, key=lambda kv: kv[1])


def duplicate_sources(entries) -> list[tuple[str, str]]:
    """Aynı dedektör yapılandırmasında aynı fiziksel kaynağa verilen farklı kamera kimlikleri [(ilk, tekrar)]."""
    seen, dups = {}, []
    for cid, _name, src in entries:
        sid = source_identity(src)
        if sid is None:
            continue
        if sid in seen:
            dups.append((seen[sid], cid))
        else:
            seen[sid] = cid
    return dups


# ---------------------------------------------------------------- kilit
class CameraLock:
    def __init__(self, camera_id: str, source, dashboard_url, base: Path | None = None):
        self.camera_id = camera_id
        self.keys = keys(camera_id, source, dashboard_url)
        self.base = Path(base) if base is not None else lock_dir()
        self.held: list = []
        self.conflict: str | None = None              # son başarısız denemede kilitli bulunan anahtar türü
        self._conflict_name: str | None = None

    def _ensure_dir(self) -> None:
        created = not self.base.exists()
        try:
            self.base.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CameraLockUnavailable(f"kamera kilidi klasörü oluşturulamadı ({type(exc).__name__})") from None
        if not self.base.is_dir():
            raise CameraLockUnavailable("kamera kilidi yolu bir klasör değil")
        if created:                                    # outbox ile aynı kural: yalnız kullanıcı (+SYSTEM, Admins)
            import procutil
            procutil.restrict_dir(self.base)

    def try_acquire(self) -> bool:
        """Tüm anahtarlar ya alınır ya hiçbiri (kısmi kilit tutulmaz). Engellemez."""
        if self.held:
            return True
        self._ensure_dir()
        got = []
        for kind, name in self.keys:
            lk = runstate.InstanceLock(self.base / f"{name}.lock")
            try:
                ok = lk.acquire()
            except OSError as exc:
                for g in reversed(got):
                    g.release()
                raise CameraLockUnavailable(f"kamera kilidi açılamadı ({type(exc).__name__})") from None
            if not ok:
                for g in reversed(got):
                    g.release()
                self.conflict, self._conflict_name = kind, name
                return False
            got.append(lk)
        self.held, self.conflict, self._conflict_name = got, None, None
        for kind, name in self.keys:                   # bilgi amaçlı; yazılamazsa kilit yine geçerlidir
            runstate.write_json_atomic(self.base / f"{name}.owner.json",
                                       {"schema": 1, "kind": kind, "camera_id": self.camera_id, "pid": os.getpid(),
                                        "acquired_at": runstate._iso(time.time())})
        return True

    def acquire(self, wait: float = 0.0, step: float = 0.2, clock=time.monotonic, sleep=time.sleep) -> bool:
        end = clock() + max(0.0, wait)
        while True:
            if self.try_acquire():
                return True
            if clock() >= end:
                return False
            sleep(step)

    def owner_info(self) -> dict | None:
        """Çakışan anahtarın sahibi hakkında BİLGİ (eski olabilir; karar için kullanılmaz)."""
        if not self._conflict_name:
            return None
        return runstate.read_json(self.base / f"{self._conflict_name}.owner.json", retries=3)

    def release(self) -> None:
        if not self.held:
            return
        for _kind, name in self.keys:                  # önce kendi bilgi dosyamız (kilit hâlâ bizdeyken)
            try:
                (self.base / f"{name}.owner.json").unlink()
            except OSError:
                pass
        for lk in reversed(self.held):
            lk.release()                               # kilit dosyası silinmez (bkz. modül açıklaması)
        self.held = []


def acquire_for_worker(camera_id: str, source, dashboard_url, *, wait: float | None = None, log=None):
    """Kamera işçi süreci girişinde çağrılır. Döner: tutulan CameraLock (süreç ömrü boyunca), kilit kapalıysa None.
    Çakışma -> SystemExit(EXIT_CONFLICT) 'instance_conflict' (fatal; supervisor yeniden başlatmaz, kamera 'failed').
    Klasör kullanılamıyor -> SystemExit(EXIT_LOCK) (fail-closed: korumasız çalışılmaz). Mesajlarda kaynak yok."""
    log = log or (lambda m: print(m, flush=True))
    if not enabled():
        return None
    wait = float(os.getenv("CAMERA_LOCK_WAIT_SEC", 10)) if wait is None else wait
    lk = CameraLock(camera_id, source, dashboard_url)
    try:
        ok = lk.acquire(wait=wait)
    except CameraLockUnavailable as exc:
        log(f"[{camera_id}] HATA: {exc} — bu kamera BAŞLATILMADI (çift işleme koruması doğrulanamadı).")
        raise SystemExit(runstate.EXIT_LOCK) from None
    if not ok:
        what = "aynı kamera kaynağı" if lk.conflict == "source" else "aynı dashboard + kamera kimliği"
        own = lk.owner_info() or {}
        who = (f" Sahip (bilgi amaçlı): PID {own.get('pid')}, kamera {own.get('camera_id')}, "
               f"{own.get('acquired_at')}'den beri.") if own else ""
        log(f"[{camera_id}] HATA: {what} bu makinede başka bir dedektör sürecinde işleniyor; ikinci işleme reddedildi "
            f"(mükerrer olay önleme).{who}")
        raise SystemExit(runstate.EXIT_CONFLICT)
    return lk


if __name__ == "__main__":       # yalnız testler: kamera kilidini tut. argv: kamera kaynak dashboard [bekleme]
    _lk = CameraLock(sys.argv[1], sys.argv[2], sys.argv[3])
    _ok = _lk.acquire(wait=float(sys.argv[4]) if len(sys.argv) > 4 else 0.0)
    print("locked" if _ok else f"busy:{_lk.conflict}", flush=True)
    sys.stdin.read()
