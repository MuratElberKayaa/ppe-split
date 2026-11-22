"""Dedektör <-> supervisor sözleşmesi (FAZ 05). torch/cv2/requests içermez; hem detector.py hem supervisor.py kullanır.

İçerik:
  - Çıkış kodları ve sınıflandırma: supervisor bir çıkışın yeniden başlatılabilir (crash/resource) mi, operatör
    gerektiren (fatal: yapılandırma, model, outbox, ikinci örnek) mi olduğunu bu tablodan okur.
  - Çalışma durumu dosyası (manifest): supervisor altında detector.main() ~1 sn'de bir yazar (seq artar). Yalnız
    kamera kimlikleri, PID'ler, çıkış kodları ve sağlık dosyası yolları vardır: kaynak adresi, token, görüntü YOK.
  - Durdurma isteği dosyası: supervisor kontrollü kapanışı konsol sinyali olmadan ister (Ctrl+C yolu ile aynı).
  - Tek örnek kilidi: işletim sistemi dosya kilidi (Windows msvcrt / POSIX flock). Süreç ölünce OS kilidi bırakır;
    bayat kilit dosyası diye bir durum yoktur. Kilit dosyası içerik taşımaz.

Ortam değişkenleri (yalnız supervisor verir; doğrudan `python detector.py` çalıştırmada hiçbiri yoktur ve eski davranış
aynen sürer):
  PPE_SUPERVISOR_SESSION  rastgele oturum kimliği (manifest bu oturuma bağlanır; eski oturum dosyası kabul edilmez)
  PPE_RUN_STATE_FILE      manifest yolu
  PPE_STOP_FILE           durdurma isteği dosyası
  PPE_SUPERVISOR_JOB      "1": Windows'ta süreç supervisor'ın Job Object'ine alınana kadar alt süreç açma
  PPE_CAMERA_RESTART      "1": FAZ 05-B kamera bazlı kurtarma (camwatch.py); "0"/yok: FAZ 05 fail-fast"""
import json
import os
import random
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

SCHEMA = 1

# ---------------------------------------------------------------- çıkış kodları
EXIT_OK = 0
EXIT_CRASH = 1            # Python yakalanmamış istisna (yorumlayıcı varsayılanı)
EXIT_CONFIG = 2           # kaynak yapılandırması geçersiz (detector.main, FAZ 01'den beri)
EXIT_MODEL = 3            # model dosyası yok / yüklenemedi
EXIT_OUTBOX = 4           # outbox bozuk / açılamıyor (docs/OUTBOX.md kurtarma prosedürü)
EXIT_CONFLICT = 5         # aynı outbox/kamera başka bir dedektör örneğinde (ikinci örnek)
EXIT_RESOURCE = 6         # bellek yetersiz
EXIT_WORKER_FAILED = 7    # supervisor modu: bir kamera süreci çöktü, diğerleri kontrollü durduruldu
EXIT_LOCK = 8             # FAZ 05-B: makine düzeyi kamera kilidi klasörü kullanılamıyor (fail-closed)

FATAL_CODES = {EXIT_CONFIG: "config_invalid", EXIT_MODEL: "model_unavailable", EXIT_OUTBOX: "outbox_unavailable",
               EXIT_CONFLICT: "instance_conflict", EXIT_LOCK: "camera_lock_unavailable"}
# Windows NTSTATUS (Popen.returncode işaretsiz 32 bit gelir). Bellek tükenmesi 'resource', diğerleri 'crash'.
NT_RESOURCE = {0xC0000017: "nt_no_memory", 0xC000012D: "nt_commitment_limit"}
NT_CRASH = {0xC0000005: "nt_access_violation", 0xC0000409: "nt_stack_buffer_overrun", 0xC00000FD: "nt_stack_overflow",
            0xC0000374: "nt_heap_corruption", 0xC000001D: "nt_illegal_instruction", 0xC000013A: "nt_control_c_exit",
            0x40010004: "nt_debugger_terminated"}


def classify_exit(code) -> tuple[str, str]:
    """('ok' | 'fatal' | 'resource' | 'crash', neden). Bilinmeyen kod güvenli tarafta 'crash' sayılır (yeniden
    başlatılabilir, ama devre kesici sonsuz döngüyü yine durdurur)."""
    if code is None:
        return "crash", "unknown"
    if code == EXIT_OK:
        return "ok", "exit_0"
    if code in FATAL_CODES:
        return "fatal", FATAL_CODES[code]
    if code == EXIT_RESOURCE:
        return "resource", "out_of_memory"
    if code == EXIT_WORKER_FAILED:
        return "crash", "camera_worker_failed"
    u = code & 0xFFFFFFFF
    if u in NT_RESOURCE:
        return "resource", NT_RESOURCE[u]
    if u in NT_CRASH:
        return "crash", NT_CRASH[u]
    if code < 0:
        return "crash", f"signal_{-code}"
    return "crash", f"exit_{code}"


def aggregate_exit(worker_codes: dict, failfast: int | None = None) -> int:
    """Ana sürecin çıkış kodu (kullanıcı durdurması hariç; o her zaman 0). Öncelik: supervisor fail-fast kodu >
    fatal kodlar (çakışma > outbox > model > yapılandırma) > bellek > diğer çökme > 0."""
    if failfast is not None:
        return failfast
    codes = [c for c in worker_codes.values() if c is not None]
    for c in (EXIT_CONFLICT, EXIT_LOCK, EXIT_OUTBOX, EXIT_MODEL, EXIT_CONFIG, EXIT_RESOURCE):
        if c in codes:
            return c
    if any(c != 0 for c in codes):
        return EXIT_WORKER_FAILED
    return EXIT_OK


def model_error_code(model_path: str, exc: BaseException) -> int:
    """Model yükleme hatası: bellek yetersizliği geçicidir (resource), dosya yok/bozuk kalıcıdır (fatal)."""
    text = str(exc).lower()
    if isinstance(exc, MemoryError) or "out of memory" in text or "not enough memory" in text:
        return EXIT_RESOURCE
    return EXIT_MODEL


# ---------------------------------------------------------------- yeniden başlatma politikası
@dataclass
class Decision:
    action: str            # restart | open | fatal
    delay: float | None
    reason: str


class RestartPolicy:
    """Saf karar mantığı (saat dışarıdan verilir; testte sahte saat). Başarısızlık türleri: crash, resource, hang
    (yeniden başlatılabilir) ve fatal (asla otomatik yeniden başlatılmaz). FAZ 05: supervisor (tüm dedektör);
    FAZ 05-B: aynı sınıf kamera başına da kullanılır (camwatch.CameraRecovery). cfg yalnız şu alanları taşımalıdır:
    backoff_base_sec, backoff_max_sec, backoff_factor, backoff_jitter, stable_sec, breaker_failures,
    breaker_window_sec, breaker_cooldown_sec, breaker_max_trips, resource_backoff_min_sec."""

    def __init__(self, cfg, rng=None):
        self.cfg, self.rng = cfg, rng or random.Random()
        self.recent: deque = deque()
        self.consecutive = self.trips = self.total_failures = 0
        self.half_open = False

    def mark_stable(self) -> None:
        self.recent.clear()
        self.consecutive = self.trips = 0
        self.half_open = False

    def backoff(self, n: int) -> float:
        c = self.cfg
        base = min(c.backoff_max_sec, c.backoff_base_sec * c.backoff_factor ** max(0, n - 1))
        return round(base * self.rng.uniform(1 - c.backoff_jitter, 1 + c.backoff_jitter), 2)

    def on_failure(self, now: float, kind: str, uptime: float, reason: str) -> Decision:
        c = self.cfg
        if kind == "fatal":
            return Decision("fatal", None, reason)
        if uptime >= c.stable_sec:                      # uzun ve sağlıklı çalışmış oturum: geçmiş temizlenir
            self.mark_stable()
        self.total_failures += 1
        self.consecutive += 1
        self.recent.append(now)
        while self.recent and now - self.recent[0] > c.breaker_window_sec:
            self.recent.popleft()
        if self.half_open or len(self.recent) >= c.breaker_failures:
            self.trips += 1
            self.recent.clear()
            if self.trips > c.breaker_max_trips:
                return Decision("fatal", None, "restart_storm")
            self.half_open = True                       # cooldown sonrası tek deneme; çökerse hemen yeniden açılır
            return Decision("open", c.breaker_cooldown_sec, reason)
        delay = self.backoff(self.consecutive)
        if kind == "resource":
            delay = max(delay, c.resource_backoff_min_sec)
        return Decision("restart", delay, reason)

    def snapshot(self) -> dict:
        return {"consecutive_failures": self.consecutive, "failures_in_window": len(self.recent),
                "trips": self.trips, "half_open": self.half_open, "total_failures": self.total_failures}


# ---------------------------------------------------------------- ortam
def supervised() -> bool:
    return bool(os.getenv("PPE_SUPERVISOR_SESSION"))


def session_id() -> str | None:
    return os.getenv("PPE_SUPERVISOR_SESSION") or None


def stop_file() -> Path | None:
    v = os.getenv("PPE_STOP_FILE")
    return Path(v) if v else None


def stop_requested(path: Path | None = None) -> bool:
    path = path if path is not None else stop_file()
    return path is not None and path.exists()


def wait_for_job(timeout: float = 10.0) -> bool:
    """Windows + supervisor: Job Object ataması tamamlanmadan alt süreç açılmasın (atama yarışını kapatır).
    Diğer durumlarda hemen True. Süre dolarsa False (çağıran uyarı yazar ve devam eder)."""
    if os.name != "nt" or os.getenv("PPE_SUPERVISOR_JOB") != "1":
        return True
    import procutil
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if procutil.current_process_in_job():
            return True
        time.sleep(0.01)
    return procutil.current_process_in_job()


# ---------------------------------------------------------------- dosya yardımcıları
def write_json_atomic(path: Path, data: dict, retries: int = 3) -> bool:
    """tmp + os.replace. Windows'ta okuyucu dosyayı o anda açık tutuyorsa replace PermissionError verebilir:
    birkaç kez denenir, olmazsa bu tur atlanır (bir sonraki yazım tazeler). Başarısızlık sessizdir ama sayılır."""
    tmp = Path(str(path) + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=1)
    for i in range(retries):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(0.02 * (i + 1))
    return False


def read_json(path: Path | None, retries: int = 1) -> dict | None:
    """Okunamayan/yarım/bozuk dosya None (çağıran 'bilinmiyor' sayar; asla 'sağlıklı' saymaz). Windows'ta yazar
    os.replace yaparken okuma anlık paylaşım ihlali verebilir: retries > 1 ile kısa aralıklarla yeniden denenir."""
    if path is None:
        return None
    for i in range(max(1, retries)):
        try:
            data = json.loads(Path(path).read_bytes().decode("utf-8"))
            return data if isinstance(data, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError, UnicodeDecodeError):
            if i + 1 < retries:
                time.sleep(0.02 * (i + 1))
    return None


def file_stamp(path: Path | None):
    """(mtime_ns, size) veya None. Tazelik saat karşılaştırmasıyla değil, DEĞİŞİMİN gözlenmesiyle ölçülür
    (sistem saati ileri/geri alınsa da yanlış 'bayat' kararı çıkmaz)."""
    if path is None:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


class RunStateWriter:
    """detector.main() manifest'i. seq her yazımda artar; supervisor ilerlemeyi seq değişiminden okur."""

    def __init__(self, path: Path, session: str | None, *, outbox_dir: Path | None = None):
        self.path, self.session, self.outbox_dir = Path(path), session, outbox_dir
        self.seq, self.failures = 0, 0
        self.started_at = _iso(time.time())
        self.lock = threading.Lock()

    @classmethod
    def from_env(cls, outbox_dir: Path | None = None):
        p = os.getenv("PPE_RUN_STATE_FILE")
        return cls(Path(p), session_id(), outbox_dir=outbox_dir) if p else None

    def write(self, workers: dict, phase: str, **extra) -> None:
        with self.lock:
            self.seq += 1
            data = {"schema": SCHEMA, "session": self.session, "detector_pid": os.getpid(), "phase": phase,
                    "seq": self.seq, "started_at": self.started_at, "updated_at": _iso(time.time()),
                    "outbox_dir": str(self.outbox_dir) if self.outbox_dir else None, "workers": workers, **extra}
            if not write_json_atomic(self.path, data):
                self.failures += 1


# ---------------------------------------------------------------- tek örnek kilidi
class InstanceLock:
    """İşletim sistemi düzeyinde özel kilit. acquire() False -> başka bir süreç tutuyor. Kilit dosyası boş kalır
    (Windows bayt aralığı kilidi okumayı da engellediği için bilgi ayrı dosyada tutulur)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.f = None

    def acquire(self) -> bool:
        if self.f is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+b")                     # noqa: SIM115 — süreç ömrü boyunca açık kalır
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self.f = f
        return True

    def release(self) -> None:
        if self.f is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.f.close()
        self.f = None

    def held_by_other(self) -> bool:
        """Salt gözlem: kilit şu an başka bir süreçte mi (alınabiliyorsa hemen bırakılır)."""
        if self.f is not None:
            return False
        if not self.acquire():
            return True
        self.release()
        return False


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


if __name__ == "__main__":                           # yalnız testler: kilidi tut (ikinci örnek senaryosu)
    lk = InstanceLock(Path(sys.argv[1]))
    print("locked" if lk.acquire() else "busy", flush=True)
    sys.stdin.read()
