"""FAZ 06-A: kamera ve süreç gözetimi (supervisor) sağlık görünürlüğü — dashboard tarafı.

Yalnız standart kütüphane (FastAPI/DB yok): dedektör tarafı sözleşme testi bu modülü doğrudan içe aktarır.

Veri kaynakları (yeni servis, kuyruk veya tablo YOK):
  1. Supervisor dışa aktarımı 'ppe.supervisor-health/1' (detector/supervisor.py health_export): Windows host'taki
     supervisor durum yazdıkça <run>/export/supervisor.health.json dosyasını atomik yeniler; dashboard container'ı bu
     klasörü SALT OKUNUR bağlar (docker-compose.observability.yml) ve SUPERVISOR_HEALTH_FILE ile okur. Ağ, token veya
     yazma yetkisi gerekmez; supervisor dashboard'a bağımlı değildir.
  2. Mevcut /ingest/frame meta'sı (FAZ 9, INGEST_TOKEN ile kimlikli): kamera işçisinin saniyede bir gönderdiği sağlık
     özeti (state/flags/last_frame_age_sec) + dashboard'un kareyi ALDIĞI an (sunucu monotonic saati).
  3. cameras tablosu (yalnız kimlik/ad/son görülme): hiç veri gelmeyen kamera listeden kaybolmasın diye.

Tazelik (saat kayması güvenli): dosyadaki zaman damgasına güvenilmez. Dashboard, (instance_id, seq) çiftinin
İLERLEDİĞİNİ kendi monotonic saatiyle gözler; son gözlenen ilerlemeden bu yana stale_sec geçtiyse veri bayattır ve
KULLANILMAZ (eski 'healthy' taşınmaz). Yeni bir instance_id ilk görüldüğünde (dashboard yeniden başladı, supervisor
yeniden başladı veya ESKİ BİR DOSYA geri konuldu) seq bir kez daha ilerleyene kadar doğrulanmamış sayılır; aynı örnekte
seq'in gerilemesi (tekrar/geri yükleme) reddedilir. generated_at yalnız saat farkı göstergesidir; fark
max_skew_sec'i aşarsa veri güvenilmez sayılır (fail-closed).

Hatalı veri FAIL-CLOSED: şema/sürüm/tür/sözlük dışı tek alan bile tüm belgeyi geçersiz kılar (durum UNKNOWN). Yarım
okunmuş dosya (Windows'ta os.replace anı; ölçümde okumaların ~%3'ü) geçici hata sayılır: durumu değiştirmez, yalnız
sayılır. Belge en çok MAX_BYTES, en çok MAX_CAMERAS kamera; yalnız SON belge bellekte tutulur.

API durumları: HEALTHY, DEGRADED, DISCONNECTED, RESTARTING, FATAL, UNKNOWN. Kurallar:
  - Süreç çalışıyor diye HEALTHY denmez: HEALTHY yalnız kare işlendiği doğrulanmış, bağlı, sinyal/teslim sorunu
    olmayan kamera içindir (supervisor etiketi 'healthy' + dashboard'a kare ulaşıyor; veya yalnız ingest modunda taze
    kare + 'connected' + bayraksız sağlık özeti).
  - Olay (ihlal) olmaması hiçbir kuralda kullanılmaz.
  - Bağlantı kaybı (DISCONNECTED) ile analiz bozulması (DEGRADED: donma, sinyal yok, gecikme, teslim) ayrıdır.
  - Kaynaklar yalnız KÖTÜLEŞTİRİR: supervisor 'healthy' derken taze ingest bağlantı kaybı/sorun bildiriyorsa sorun
    gösterilir; tersi (ingest iyi, supervisor sorun) hiçbir zaman iyileştirmez.
  - Supervisor yapılandırılmış ama bilgisi alınamıyorsa ingest'e göre sağlıklı kamera DEGRADED
    (supervisor_unavailable) gösterilir: otomatik kurtarmanın çalıştığı doğrulanamaz.
  - Bilinmeyen hiçbir şey HEALTHY'ye eşlenmez.

FAZ 06-B: HealthTracker — durum geçişleri (kamera başına sınırlı geçmiş) ve panel içi uyarılar (bekleme süreli kurallar,
epizot başına tek uyarı, bilgi kaybı çözüm sayılmaz, süreç düzeyi sorun tek supervisor uyarısı). Bkz. sınıf açıklaması."""
import calendar
import json
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone

STATES = ("HEALTHY", "DEGRADED", "DISCONNECTED", "RESTARTING", "FATAL", "UNKNOWN")
# Liste sırası: önce müdahale gerektirenler.
ORDER = {"FATAL": 0, "DISCONNECTED": 1, "DEGRADED": 2, "RESTARTING": 3, "UNKNOWN": 4, "HEALTHY": 5}
SCHEMA = "ppe.supervisor-health/1"
MAX_BYTES = 512 * 1024
MAX_CAMERAS = 256
CAMERA_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
CODE = re.compile(r"^[A-Za-z0-9_:,.\-]{1,80}$")
HEX = re.compile(r"^[0-9a-f]{8,64}$")
LABELS = ("healthy", "degraded", "disconnected", "restarting", "fatal", "unknown", "starting", "stopped")
SUP_STATES = ("starting", "running", "backoff", "circuit_open", "waiting_memory", "restarting", "fatal", "stopping",
              "stopped", "completed", "unknown")
DET_STATES = ("running", "not_running", "stopped", "unknown")
SEVERITIES = ("ok", "info", "degraded", "critical")
BREAKER = ("closed", "open", "half_open")
SIGNAL_FLAGS = ("no_signal", "frozen", "stalled", "stale_frames", "lagging", "frames_dropped")   # öncelik sırası
# Fatal neden kodu -> kategori (detector/runstate.FATAL_CODES, RestartPolicy, supervisor preflight)
FATAL_REASONS = {"restart_storm": "restart_limit_reached", "config_invalid": "configuration",
                 "python_not_found": "configuration", "entry_not_found": "configuration",
                 "spawn_failed": "start_failed", "model_unavailable": "model_unavailable",
                 "outbox_unavailable": "outbox_unavailable", "instance_conflict": "instance_conflict",
                 "camera_lock_unavailable": "camera_lock_unavailable", "all_cameras_failed": "restart_limit_reached"}
# API'nin döndürebileceği neden kategorileri (arayüz bunları Türkçe metne çevirir; ham kod yalnız admin'e).
CATEGORIES = ("camera_unreachable", "no_signal", "frozen", "stalled", "lagging", "stale_frames", "frames_dropped",
              "analysis_hung", "delivery",
              "dashboard_not_receiving", "supervisor_unavailable", "worker_crash", "restart_backoff",
              "restart_suppressed", "insufficient_memory", "restart_limit_reached", "configuration", "start_failed",
              "model_unavailable", "outbox_unavailable", "instance_conflict", "camera_lock_unavailable", "starting",
              "stopped", "analysis_ended", "no_recent_data", "no_data", "health_not_reported", "invalid_telemetry",
              "clock_skew", "not_configured", "disabled", "other")


class InvalidTelemetry(ValueError):
    """Şema/sözleşme ihlali: belge tamamen reddedilir. code yalnız sabit sözlüktendir (içerik loglanmaz)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class TransientRead(ValueError):
    """Yarım/bozuk JSON: yazım anında okunmuş olabilir; durumu değiştirmez."""


# ---------------------------------------------------------------- doğrulama
def _obj(v, where):
    if not isinstance(v, dict):
        raise InvalidTelemetry(f"{where}:object")
    return v


def _num(v, where, lo=0.0, hi=1e9, optional=True):
    if v is None and optional:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not lo <= v <= hi:
        raise InvalidTelemetry(f"{where}:number")
    return float(v)


def _int(v, where, hi=10**9, optional=True):
    if v is None and optional:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= hi:
        raise InvalidTelemetry(f"{where}:int")
    return v


def _code(v, where, optional=True):
    if v is None and optional:
        return None
    if not isinstance(v, str) or not CODE.match(v):
        raise InvalidTelemetry(f"{where}:code")
    return v


def _enum(v, allowed, where):
    if v not in allowed:
        raise InvalidTelemetry(f"{where}:enum")
    return v


def _bool(v, where):
    if not isinstance(v, bool):
        raise InvalidTelemetry(f"{where}:bool")
    return v


def _codes(v, where):
    if not isinstance(v, list) or len(v) > 16:
        raise InvalidTelemetry(f"{where}:list")
    return [_code(x, where, optional=False) for x in v]


def _exit(v, where):
    if v is None:
        return None
    e = _obj(v, where)
    return {"class": _code(e.get("class"), where), "reason": _code(e.get("reason"), where),
            "age_sec": _num(e.get("age_sec"), where), "forced": _bool(e.get("forced", False), where)}


def _ts(v):
    if not isinstance(v, str):
        raise InvalidTelemetry("generated_at:str")
    try:
        return float(calendar.timegm(time.strptime(v, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        raise InvalidTelemetry("generated_at:format") from None


def _camera(cid, c):
    w = f"cameras.{cid}" if CAMERA_ID.match(str(cid)) else "cameras"
    if not isinstance(cid, str) or not CAMERA_ID.match(cid):
        raise InvalidTelemetry("cameras:id")
    c = _obj(c, w)
    d = c.get("delivery")
    if d is not None:
        d = _obj(d, w)
        d = {"state": _code(d.get("state"), w), "pending": _int(d.get("pending"), w),
             "oldest_pending_age_sec": _num(d.get("oldest_pending_age_sec"), w),
             "dead_letters": _int(d.get("dead_letters"), w), "quarantine": _int(d.get("quarantine"), w),
             "warnings": _codes(d.get("warnings", []), w)}
    return {"health": _enum(c.get("health"), LABELS, w), "state": _code(c.get("state"), w),
            "reason": _code(c.get("reason"), w),
            "severity": None if c.get("severity") is None else _enum(c.get("severity"), SEVERITIES, w),
            "flags": _codes(c.get("flags", []), w),
            "heartbeat_age_sec": _num(c.get("heartbeat_age_sec"), w),
            "last_frame_age_sec": _num(c.get("last_frame_age_sec"), w),
            "reconnects": _int(c.get("reconnects"), w), "restarts": _int(c.get("restarts"), w),
            "last_restart_age_sec": _num(c.get("last_restart_age_sec"), w),
            "last_exit": _exit(c.get("last_exit"), w),
            "breaker": None if c.get("breaker") is None else _enum(c.get("breaker"), BREAKER, w),
            "next_start_in_sec": _num(c.get("next_start_in_sec"), w),
            "memory_blocked": _bool(c.get("memory_blocked", False), w), "delivery": d}


def parse_export(raw: bytes) -> dict:
    """Ham dosya -> normalize belge. Geçersizse InvalidTelemetry (tüm belge reddedilir); yarım JSON -> TransientRead."""
    if len(raw) > MAX_BYTES:
        raise InvalidTelemetry("too_large")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise TransientRead() from None
    doc = _obj(doc, "root")
    if doc.get("schema") != SCHEMA:
        raise InvalidTelemetry("schema")
    iid = doc.get("instance_id")
    if not isinstance(iid, str) or not HEX.match(iid):
        raise InvalidTelemetry("instance_id")
    seq = _int(doc.get("seq"), "seq", hi=2**53, optional=False)
    s, det = _obj(doc.get("supervisor"), "supervisor"), _obj(doc.get("detector"), "detector")
    br = _obj(s.get("breaker"), "supervisor.breaker")
    mg, lc = s.get("memory_gate"), s.get("last_critical")
    ml = _obj(det.get("main_loop"), "detector.main_loop")
    sess = det.get("session_id")
    if sess is not None and (not isinstance(sess, str) or not HEX.match(sess)):
        raise InvalidTelemetry("detector.session_id")
    cams_raw = _obj(doc.get("cameras"), "cameras")
    if len(cams_raw) > MAX_CAMERAS:
        raise InvalidTelemetry("cameras:too_many")
    return {
        "instance_id": iid, "seq": seq, "generated_ts": _ts(doc.get("generated_at")),
        "interval_sec": _num(doc.get("interval_sec"), "interval_sec", hi=3600),
        "supervisor": {
            "state": _enum(s.get("state"), SUP_STATES, "supervisor.state"),
            "reason": _code(s.get("reason"), "supervisor.reason"),
            "health": _enum(s.get("health"), LABELS, "supervisor.health"),
            "health_reason": _code(s.get("health_reason"), "supervisor.health_reason"),
            "uptime_sec": _num(s.get("uptime_sec"), "supervisor.uptime_sec"),
            "breaker": {"state": _enum(br.get("state"), BREAKER, "supervisor.breaker"),
                        "trips": _int(br.get("trips"), "supervisor.breaker"),
                        "consecutive_failures": _int(br.get("consecutive_failures"), "supervisor.breaker")},
            "next_start_in_sec": _num(s.get("next_start_in_sec"), "supervisor.next_start_in_sec"),
            "memory_gate": None if mg is None else {
                "blocked": _bool(_obj(mg, "supervisor.memory_gate").get("blocked"), "supervisor.memory_gate"),
                "available_mb": _int(mg.get("available_mb"), "supervisor.memory_gate"),
                "required_mb": _int(mg.get("required_mb"), "supervisor.memory_gate")},
            "last_critical": None if lc is None else {
                "reason": _code(_obj(lc, "supervisor.last_critical").get("reason"), "supervisor.last_critical"),
                "age_sec": _num(lc.get("age_sec"), "supervisor.last_critical")},
            "camera_restart": _bool(s.get("camera_restart", False), "supervisor.camera_restart")},
        "detector": {
            "session_id": sess, "state": _enum(det.get("state"), DET_STATES, "detector.state"),
            "uptime_sec": _num(det.get("uptime_sec"), "detector.uptime_sec"),
            "starts": _int(det.get("starts"), "detector.starts"),
            "restarts": _int(det.get("restarts"), "detector.restarts"),
            "last_restart_age_sec": _num(det.get("last_restart_age_sec"), "detector.last_restart_age_sec"),
            "last_exit": _exit(det.get("last_exit"), "detector.last_exit"),
            "main_loop": {"state": _code(ml.get("state"), "detector.main_loop"),
                          "heartbeat_age_sec": _num(ml.get("heartbeat_age_sec"), "detector.main_loop")}},
        "cameras": {cid: _camera(cid, c) for cid, c in cams_raw.items()},
    }


# ---------------------------------------------------------------- dosya izleyici
class SupervisorFeed:
    """Supervisor dışa aktarım dosyasını arka planda (poll_sec) okur; yalnız son geçerli belgeyi tutar.
    Tazelik = son gözlenen seq ilerlemesinden bu yana geçen süre (dashboard monotonic saati). İstek yolunda dosya
    OKUNMAZ (yalnız bellekteki görünüm): istek seyrek gelse bile 'şimdi değişti' yanılgısı oluşmaz."""

    def __init__(self, path=None, *, stale_sec: float = 15.0, max_skew_sec: float = 300.0, poll_sec: float = 1.0,
                 clock=time.monotonic, wall=time.time, on_invalid=None):
        self.path = str(path) if path else None
        self.stale_sec, self.max_skew_sec, self.poll_sec = stale_sec, max_skew_sec, poll_sec
        self.clock, self.wall, self.on_invalid = clock, wall, on_invalid
        self.lock = threading.Lock()
        self.instance = self.seq = self.doc = self.observed = self.skew = self.invalid_reason = None
        self.confirmed = False
        self.camera_ids: tuple = ()                    # son geçerli belgedeki kimlikler (yalnız listeleme için)
        self.status = "missing"
        self.stats = {"polls": 0, "read_errors": 0, "changes": 0, "invalid": 0, "replays": 0, "missing": 0,
                      "last_poll_ms": None, "max_poll_ms": 0.0, "doc_bytes": 0}
        self._stop = threading.Event()
        self._thread = None

    @property
    def enabled(self) -> bool:
        return self.path is not None

    # ------------------------------------------------ okuma
    def _read(self):
        try:
            with open(self.path, "rb") as f:
                return f.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return None

    def poll_once(self) -> None:
        if not self.enabled:
            return
        t0 = time.perf_counter()
        try:
            raw = self._read()
            doc = None if raw is None else parse_export(raw)
            err = None
        except (OSError, TransientRead):
            raw, doc, err = b"", None, "transient"
        except InvalidTelemetry as exc:
            raw, doc, err = raw, None, exc.code
        now = self.clock()
        with self.lock:
            st = self.stats
            st["polls"] += 1
            st["last_poll_ms"] = round((time.perf_counter() - t0) * 1e3, 3)
            st["max_poll_ms"] = max(st["max_poll_ms"], st["last_poll_ms"])
            if err == "transient":
                st["read_errors"] += 1                  # durum değişmez; değişim gözlenmediği için tazelik düşer
                return
            if raw is None:
                st["missing"] += 1
                self.status, self.doc, self.confirmed = "missing", None, False
                return
            st["doc_bytes"] = len(raw)
            if err is not None:
                self._invalid(err)
                return
            if doc["instance_id"] != self.instance:
                # yeni örnek (veya geri konmuş eski dosya): bir sonraki seq ilerlemesine kadar doğrulanmamış
                self.instance, self.seq, self.doc = doc["instance_id"], doc["seq"], doc
                self.confirmed, self.observed, self.skew = False, None, None
                self.status, self.invalid_reason = "ok", None
                self.camera_ids = tuple(doc["cameras"])
                return
            if doc["seq"] > self.seq:
                self.seq, self.doc, self.observed, self.confirmed = doc["seq"], doc, now, True
                self.status, self.invalid_reason = "ok", None
                self.skew = round(self.wall() - doc["generated_ts"], 1)
                self.camera_ids = tuple(doc["cameras"])
                st["changes"] += 1
            elif doc["seq"] < self.seq:
                st["replays"] += 1
                self._invalid("seq_regressed")

    def _invalid(self, code: str) -> None:
        self.stats["invalid"] += 1
        self.status, self.invalid_reason, self.doc, self.confirmed = "invalid", code, None, False
        if self.on_invalid is not None:
            try:
                self.on_invalid(code)
            except Exception:                            # noqa: BLE001 — log hatası izlemeyi durdurmaz
                pass

    # ------------------------------------------------ arka plan
    def start(self) -> None:
        if not self.enabled or (self._thread is not None and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="supervisor-health", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:                            # noqa: BLE001 — izleyici ölmesin
                pass
            self._stop.wait(self.poll_sec)

    # ------------------------------------------------ görünüm
    def stale_limit(self, doc=None) -> float:
        iv = (doc or {}).get("interval_sec") or 0.0
        return max(self.stale_sec, min(120.0, 5 * iv))

    def view(self) -> dict:
        now = self.clock()
        with self.lock:
            base = {"freshness": "disabled", "reason": "not_configured", "age_sec": None, "doc": None,
                    "last_known": None, "skew_sec": self.skew, "instance_id": self.instance, "seq": self.seq,
                    "confirmed": self.confirmed, "invalid_reason": self.invalid_reason,
                    "stale_limit_sec": self.stale_limit(self.doc), "camera_ids": self.camera_ids,
                    "stats": dict(self.stats)}
            if not self.enabled:
                return base
            age = round(now - self.observed, 1) if self.observed is not None else None
            base["age_sec"] = age
            if self.doc is not None:
                s = self.doc["supervisor"]
                base["last_known"] = {"state": s["state"], "health": s["health"]}
            if self.status == "missing":
                return {**base, "freshness": "missing", "reason": "supervisor_unavailable"}
            if self.status == "invalid":
                return {**base, "freshness": "invalid", "reason": "invalid_telemetry"}
            if not self.confirmed or age is None:
                return {**base, "freshness": "stale", "reason": "supervisor_unavailable"}
            if self.max_skew_sec > 0 and self.skew is not None and abs(self.skew) > self.max_skew_sec:
                return {**base, "freshness": "invalid", "reason": "clock_skew"}
            if age > self.stale_limit(self.doc):
                return {**base, "freshness": "stale", "reason": "supervisor_unavailable"}
            return {**base, "freshness": "fresh", "reason": None, "doc": self.doc}


# ---------------------------------------------------------------- değerlendirme (saf)
def _add(a, b):
    return None if a is None else round(a + (b or 0.0), 1)


def _left(a, b):
    return None if a is None else round(max(0.0, a - (b or 0.0)), 1)


def _min(*xs):
    xs = [x for x in xs if x is not None]
    return min(xs) if xs else None


def supervisor_state(view: dict) -> tuple:
    """Süreç gözetimi düzeyi (kameralardan bağımsız; kapsamlı kullanıcıya başka kameraların toplamı sızmaz)."""
    if view["freshness"] != "fresh":
        return "UNKNOWN", view["reason"]
    d = view["doc"]
    s, det = d["supervisor"], d["detector"]
    st, why = s["state"], s["reason"]
    if st == "fatal":
        return "FATAL", FATAL_REASONS.get(why, "other")
    if st == "circuit_open":
        return "RESTARTING", "restart_suppressed"
    if st == "waiting_memory":
        return "RESTARTING", "insufficient_memory"
    if st in ("backoff", "restarting"):
        return "RESTARTING", "analysis_hung" if (why or "").startswith("hang:") else "restart_backoff"
    if st == "starting":
        return "RESTARTING", "starting"
    if st in ("stopping", "stopped", "completed"):
        return "UNKNOWN", "stopped"
    if st == "running":
        ml = det["main_loop"]["state"]
        if det["state"] != "running" or ml == "starting":
            return "RESTARTING", "starting"
        if ml == "running":
            return "HEALTHY", None
        if ml == "unresponsive":
            return "RESTARTING", "analysis_hung"
        if ml == "stopping":
            return "UNKNOWN", "stopped"
        return "UNKNOWN", "health_not_reported"
    return "UNKNOWN", "other"


def supervisor_camera_state(c: dict, sup_state: str) -> tuple:
    """Supervisor kamera etiketi + ayrıntı -> (API durumu, kategori). Kural kaynağı: supervisor.camera_health."""
    label, st, why, flags = c["health"], c["state"], c["reason"], c["flags"]
    if label == "healthy":
        return "HEALTHY", None
    if label == "disconnected":
        return "DISCONNECTED", "camera_unreachable"
    if label == "degraded":
        if st == "stalled":
            return "DEGRADED", "stalled"
        if st in ("hung", "unresponsive"):
            return "DEGRADED", "analysis_hung"
        for f in SIGNAL_FLAGS:
            if f in flags:
                return "DEGRADED", f
        if any(f.startswith("delivery_") for f in flags):
            return "DEGRADED", "delivery"
        return "DEGRADED", "other"
    if label == "restarting":
        if st == "detector_not_running":
            return "RESTARTING", {"circuit_open": "restart_suppressed",
                                  "waiting_memory": "insufficient_memory"}.get(sup_state, "restart_backoff")
        if st in ("hung", "unresponsive"):
            return "RESTARTING", "analysis_hung"
        if why == "circuit_open":
            return "RESTARTING", "restart_suppressed"
        if why == "waiting_memory":
            return "RESTARTING", "insufficient_memory"
        return "RESTARTING", "worker_crash"
    if label == "starting":
        return "RESTARTING", "starting"
    if label == "fatal":
        return "FATAL", FATAL_REASONS.get(why, "other")
    if label == "stopped":
        return "UNKNOWN", "stopped"
    return "UNKNOWN", "health_not_reported"


def ingest_state(ing: dict | None, now: float, stale_sec: float) -> dict | None:
    """Yalnız /ingest/frame verisi (dashboard'un kareyi aldığı an + dedektörün sağlık özeti)."""
    if not ing or ing.get("mono") is None:
        return None
    age = round(max(0.0, now - ing["mono"]), 1)
    h = ing.get("health") if isinstance(ing.get("health"), dict) else {}
    status, hst = ing.get("status"), h.get("state")
    flags = [f for f in (h.get("flags") or []) if isinstance(f, str)]
    lfa = h.get("last_frame_age_sec")
    out = {"age": age, "frame_age": _add(lfa, age) if isinstance(lfa, (int, float)) else None, "freshness": "fresh"}
    if age > stale_sec:
        return {**out, "freshness": "stale", "state": "UNKNOWN", "reason": "no_recent_data"}
    if status == "reconnecting" or hst in ("reconnecting", "disconnected"):
        return {**out, "state": "DISCONNECTED", "reason": "camera_unreachable"}
    if hst == "starting" or status == "starting":
        return {**out, "state": "RESTARTING", "reason": "starting"}
    if hst in ("ended", "stopped") or (status is not None and status != "running"):
        return {**out, "state": "UNKNOWN", "reason": "analysis_ended"}
    if hst == "connected":
        for f in SIGNAL_FLAGS:
            if f in flags:
                return {**out, "state": "DEGRADED", "reason": f}
        ob = ing.get("outbox") if isinstance(ing.get("outbox"), dict) else {}
        if ob.get("state") not in (None, "ok") or ob.get("warnings"):
            return {**out, "state": "DEGRADED", "reason": "delivery"}
        return {**out, "state": "HEALTHY", "reason": None}
    return {**out, "state": "UNKNOWN", "reason": "health_not_reported"}


PERF_LAG_QUALITY = {"file_timeline": "measured", "synthetic_timeline": "measured", "nominal_fps_assumed": "estimated"}
PERF_ORIGINS = ("production", "benchmark", "synthetic")


def _pnum(v):
    return round(float(v), 2) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v \
        and abs(v) < 1e6 else None


def performance(ingest: dict | None, ing: dict | None) -> dict:
    """FAZ 07-A analiz hızı satırı (yalnız /ingest/frame sağlık özetinden; dashboard monotonic saatiyle yaş).
    quality: measured (güncel, analiz sürüyor) | stale (son bilinen değer, güncel veri yok) | unavailable (ölçüm yok
    veya kamera görüntü işlemiyor — değerler None, 0 gösterilmez). lag_quality: measured (dosya zaman çizelgesi) |
    estimated (canlı akışta nominal FPS varsayımı; gerçek çekim zamanı bilinmez) — uçtan uca alarm gecikmesi DEĞİLDİR.
    origin: production | benchmark | synthetic (test ölçümü üretim ölçümü gibi gösterilmez)."""
    out = {"quality": "unavailable", "reason": "no_data", "processed_fps": None, "expected_fps": None,
           "fps_basis": None, "lag_sec": None, "lag_quality": None, "measured_age_sec": None, "origin": None}
    if ing is None:
        return out
    h = ingest.get("health") if isinstance(ingest.get("health"), dict) else {}
    origin = h.get("origin") if h.get("origin") in PERF_ORIGINS else None
    fps, basis = _pnum(h.get("fps_window")), "window"
    if fps is None:                                          # eski dedektör: yalnız 1 sn'lik anlık değer
        fps, basis = _pnum(ingest.get("proc_fps")), "instant_1s"
    lag = _pnum(h.get("lag_sec"))
    out.update(measured_age_sec=ing["age"], origin=origin, expected_fps=_pnum(h.get("expected_fps")))
    if ing["freshness"] == "stale":
        out.update(quality="stale", reason="no_recent_data", processed_fps=fps, fps_basis=basis if fps is not None
                   else None, lag_sec=lag, lag_quality=PERF_LAG_QUALITY.get(h.get("lag_basis")) if lag is not None
                   else None)
        return out
    if h.get("state") != "connected":
        out.update(reason="not_processing", expected_fps=None)
        return out
    if fps is None:
        out.update(reason="not_reported")
        return out
    out.update(quality="measured", reason=None, processed_fps=fps, fps_basis=basis, lag_sec=lag,
               lag_quality=PERF_LAG_QUALITY.get(h.get("lag_basis"), "estimated") if lag is not None else None)
    return out


FRAME_POLICIES = ("fresh", "fifo", "file")


def frame_freshness(ingest: dict | None, ing: dict | None) -> dict:
    """FAZ 07-A.1 kare tazeliği satırı (yalnız /ingest/frame sağlık özetinden).
    quality: measured ('fresh' politikası; dedektör host okuma -> sonuç yaşını ölçer) | stale (son bilinen değer, güncel
    veri yok) | not_observable (sıralı 'fifo' canlı kuyruk: kare yaşı ölçülemez, yalnız tahmini birikme vardır) |
    not_applicable (dosya kaynağı) | unavailable (veri yok / görüntü işlenmiyor — 0 gösterilmez).
    last_analysis_age_sec: son işlenen karenin yaşı (dashboard saati + dedektör bildirimi). Kare yaşı kameranın çekim
    anına göre DEĞİLDİR (kamera/ağ tamponu dahil değil)."""
    # FAZ 07-A.2: capture_latency her zaman 'unknown' — desteklenen hiçbir kaynak cihaz çekim zaman damgası vermez.
    # arrival_*: geçerli kaynak PTS'i varsa ağ/kamera kaynaklı EK gecikme (son 30 sn'deki en hızlı teslime göre);
    # sabit gecikmeyi göstermez. queue_backlog_min_sec: sıralı kuyrukta bekleyen kare -> birikmenin alt sınırı.
    out = {"quality": "unavailable", "policy": None, "frame_age_sec": None, "frame_age_p95_sec": None,
           "drop_ratio": None, "stale_drops": None, "last_analysis_age_sec": None, "measured_age_sec": None,
           "capture_latency": "unknown", "arrival_delay_sec": None, "arrival_quality": "unavailable",
           "queue_backlog_min_sec": None}
    if ing is None:
        return out
    h = ingest.get("health") if isinstance(ingest.get("health"), dict) else {}
    pol = h.get("frame_policy") if h.get("frame_policy") in FRAME_POLICIES else None
    out.update(policy=pol, measured_age_sec=ing["age"], last_analysis_age_sec=ing.get("frame_age"))
    if h.get("state") != "connected" and ing["freshness"] != "stale":
        return out
    if pol == "fifo":
        out.update(quality="not_observable", queue_backlog_min_sec=_pnum(h.get("queue_backlog_min_sec")))
        return out
    if pol == "file":
        out["quality"] = "not_applicable"
        return out
    if pol != "fresh":
        return out
    sd = h.get("stale_drops")
    out.update(quality="stale" if ing["freshness"] == "stale" else "measured",
               frame_age_sec=_pnum(h.get("frame_age_sec")), frame_age_p95_sec=_pnum(h.get("frame_age_p95_sec")),
               drop_ratio=_pnum(h.get("drop_ratio")),
               stale_drops=sd if isinstance(sd, int) and not isinstance(sd, bool) and sd >= 0 else None)
    if h.get("source_timestamp") == "pts" and _pnum(h.get("arrival_delay_sec")) is not None:
        out.update(arrival_delay_sec=_pnum(h.get("arrival_delay_sec")), arrival_quality="source_pts_relative")
    return out


ANALYSIS_FLAGS = ("no_signal", "frozen", "stalled", "stale_frames", "lagging", "frames_dropped")


def evidence(ingest: dict | None, ing: dict | None, perf: dict, ff: dict) -> dict:
    """FAZ 07-A.2 kanıt ayrımı (genel durumdan bağımsız, yalnız bilgi): bağlantı / analiz / host kare tazeliği /
    gerçek çekim->analiz gecikmesi. Ölçülemeyen alan 'unknown' kalır; hiçbiri başarı varsayılmaz."""
    out = {"connection": "unknown", "analysis": "unknown", "host_freshness": ff.get("quality", "unavailable"),
           "capture_latency": "unknown", "telemetry_age_sec": ing["age"] if ing else None}
    if ing is None or ing["freshness"] == "stale":
        return out
    h = ingest.get("health") if isinstance(ingest.get("health"), dict) else {}
    flags = [f for f in (h.get("flags") or []) if isinstance(f, str)]
    if ing["state"] == "DISCONNECTED":
        out["connection"] = "lost"
    elif h.get("state") == "connected":
        out["connection"] = "connected"
    elif ing["state"] == "RESTARTING":
        out["connection"] = "starting"
    if perf.get("quality") == "measured":
        out["analysis"] = "degraded" if any(f in flags for f in ANALYSIS_FLAGS) else "running"
    elif perf.get("reason") == "not_processing":
        out["analysis"] = "not_running"
    return out


def evaluate_camera(cid: str, view: dict, ingest: dict | None, now: float, ingest_stale_sec: float) -> dict:
    doc = view["doc"] if view["freshness"] == "fresh" else None
    sc = doc["cameras"].get(cid) if doc else None
    obs = view["age_sec"] or 0.0
    ing = ingest_state(ingest, now, ingest_stale_sec)
    out = {"state": "UNKNOWN", "reason": "no_data", "source": "inventory", "freshness": "missing",
           "signal_age_sec": None, "last_frame_age_sec": None, "data_age_sec": None, "restarts": None,
           "last_restart_age_sec": None, "breaker": None, "next_retry_in_sec": None}
    tech: dict = {"supervisor": None, "ingest": None}
    if ing is not None:
        tech["ingest"] = {"age_sec": ing["age"], "state": ing["state"], "reason": ing["reason"],
                          "status": ingest.get("status") if isinstance(ingest.get("status"), str)
                          and CODE.match(ingest["status"]) else None,
                          "health_state": (ingest.get("health") or {}).get("state"),
                          "flags": list((ingest.get("health") or {}).get("flags") or [])[:16],
                          "proc_fps": ingest.get("proc_fps") if isinstance(ingest.get("proc_fps"), (int, float))
                          and not isinstance(ingest.get("proc_fps"), bool) else None,
                          "frame_ms_p95": _pnum((ingest.get("health") or {}).get("frame_ms_p95")),
                          "inference_ms_p95": _pnum((ingest.get("health") or {}).get("inference_ms_p95")),
                          "outbox": ingest.get("outbox")}
    if sc is not None:
        state, reason = supervisor_camera_state(sc, doc["supervisor"]["state"])
        source = "supervisor"
        if state == "HEALTHY":
            if ing is None or ing["freshness"] != "fresh":
                state, reason = "DEGRADED", "dashboard_not_receiving"
            elif ing["state"] in ("DISCONNECTED", "DEGRADED"):      # yalnız kötüleştirir
                state, reason, source = ing["state"], ing["reason"], "supervisor+ingest"
        fresh_ing = ing if ing is not None and ing["freshness"] == "fresh" else None
        out.update(state=state, reason=reason, source=source, freshness="fresh",
                   signal_age_sec=_min(_add(sc["heartbeat_age_sec"], obs), fresh_ing and fresh_ing["age"]),
                   last_frame_age_sec=_min(_add(sc["last_frame_age_sec"], obs), fresh_ing and fresh_ing["frame_age"]),
                   data_age_sec=round(obs, 1), restarts=sc["restarts"],
                   last_restart_age_sec=_add(sc["last_restart_age_sec"], obs), breaker=sc["breaker"],
                   next_retry_in_sec=_left(sc["next_start_in_sec"], obs))
        tech["supervisor"] = {k: sc[k] for k in ("health", "state", "reason", "severity", "flags", "reconnects",
                                                 "memory_blocked", "last_exit", "delivery")}
    elif ing is not None:
        state, reason = ing["state"], ing["reason"]
        if state == "HEALTHY" and view["freshness"] != "disabled":
            state, reason = "DEGRADED", "supervisor_unavailable"
        out.update(state=state, reason=reason, source="ingest", freshness=ing["freshness"],
                   signal_age_sec=ing["age"], last_frame_age_sec=ing["frame_age"], data_age_sec=ing["age"])
    elif cid in view.get("camera_ids", ()):
        # Yalnız (artık güncel olmayan) supervisor verisinden bilinen kamera: durumu KULLANILMAZ, yalnız bilgi yok.
        out.update(reason="no_recent_data", source="supervisor", freshness=view["freshness"],
                   data_age_sec=view["age_sec"])
    out["performance"] = performance(ingest, ing)
    out["frame_freshness"] = frame_freshness(ingest, ing)
    out["evidence"] = evidence(ingest, ing, out["performance"], out["frame_freshness"])
    out["technical"] = tech
    return out


def _iso_ago(now_wall: float, age):
    if age is None:
        return None
    return datetime.fromtimestamp(now_wall - age, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def supervisor_block(view: dict, now_wall: float, technical: bool) -> dict:
    state, reason = supervisor_state(view)
    out = {"state": state, "reason": reason, "freshness": view["freshness"], "updated_age_sec": view["age_sec"],
           "updated_at": _iso_ago(now_wall, view["age_sec"]), "detector_restarts": None,
           "last_restart_age_sec": None, "last_restart_at": None, "breaker": None, "next_retry_in_sec": None}
    doc = view["doc"]
    if doc is not None:
        obs = view["age_sec"] or 0.0
        s, det = doc["supervisor"], doc["detector"]
        age = _add(det["last_restart_age_sec"], obs)
        out.update(detector_restarts=det["restarts"], last_restart_age_sec=age,
                   last_restart_at=_iso_ago(now_wall, age), breaker=s["breaker"]["state"],
                   next_retry_in_sec=_left(s["next_start_in_sec"], obs))
    if technical:
        t = {"instance_id": view["instance_id"], "seq": view["seq"], "confirmed": view["confirmed"],
             "invalid_reason": view["invalid_reason"], "clock_skew_sec": view["skew_sec"],
             "stale_limit_sec": view["stale_limit_sec"], "last_known": view["last_known"] if doc is None else None,
             "feed": view["stats"]}
        if doc is not None:
            s, det = doc["supervisor"], doc["detector"]
            t.update(session_id=det["session_id"], supervisor_state=s["state"], supervisor_reason=s["reason"],
                     overall_health=s["health"], overall_reason=s["health_reason"], breaker=s["breaker"],
                     memory_gate=s["memory_gate"], last_critical=s["last_critical"], camera_restart=s["camera_restart"],
                     detector={k: det[k] for k in ("state", "uptime_sec", "starts", "restarts", "last_exit",
                                                   "main_loop")}, supervisor_uptime_sec=s["uptime_sec"])
        out["technical"] = t
    return out


def build(view: dict, cameras: list, *, now: float, now_wall: float, technical: bool,
          ingest_stale_sec: float) -> dict:
    """cameras: [{camera_id, name, last_seen_at, ingest, site?, managed?, disabled?}] (çağıran KAPSAMA GÖRE süzmüş
    olmalı). FAZ 06-C: yönetimden pasifleştirilmiş kamera güncel veri göndermiyorsa UNKNOWN/'disabled' (Pasif) olur —
    'Bağlantı yok' ile karışmaz, uyarı üretmez. Pasif istendiği hâlde hâlâ veri gönderiyorsa (henüz uygulanmadı) gerçek
    durumu gösterilir; desired_enabled=false ayrıca bildirilir."""
    rows = []
    for c in cameras:
        r = evaluate_camera(c["camera_id"], view, c.get("ingest"), now, ingest_stale_sec)
        if c.get("disabled") and r["freshness"] != "fresh":
            r.update(state="UNKNOWN", reason="disabled")
        row = {"camera_id": c["camera_id"], "name": c.get("name") or c["camera_id"],
               "last_seen_at": c.get("last_seen_at"), "site": c.get("site"), "managed": bool(c.get("managed")),
               "desired_enabled": not c.get("disabled"), **r,
               "signal_at": _iso_ago(now_wall, r["signal_age_sec"]),
               "last_frame_at": _iso_ago(now_wall, r["last_frame_age_sec"]),
               "last_restart_at": _iso_ago(now_wall, r["last_restart_age_sec"]),
               "data_at": _iso_ago(now_wall, r["data_age_sec"])}
        if not technical:
            row.pop("technical")
        rows.append(row)
    rows.sort(key=lambda r: (ORDER[r["state"]], str(r["name"]).lower(), r["camera_id"]))
    counts = {s: 0 for s in STATES}
    for r in rows:
        counts[r["state"]] += 1
    return {"generated_at": _iso_ago(now_wall, 0.0), "supervisor": supervisor_block(view, now_wall, technical),
            "cameras": rows, "counts": counts}


# ---------------------------------------------------------------- FAZ 06-B: durum geçmişi ve panel içi uyarılar
# Durum -> (önem, en az süre sn). Süre dolmadan kapanan kısa kesintiler uyarı üretmez (geçmişte görünür).
DEFAULT_RULES = {"FATAL": ("critical", 0.0), "DISCONNECTED": ("warning", 60.0), "UNKNOWN": ("warning", 60.0),
                 "RESTARTING": ("warning", 300.0), "DEGRADED": ("warning", 300.0)}
# Uyarı gerektirmeyen nedenler: bilinçli durdurma / bitmiş analiz / hiç veri gelmemiş envanter kaydı / başlatılıyor
# (uzarsa RESTARTING kuralı yine yakalar — 'starting' burada YOK). supervisor_unavailable kamera düzeyinde susturulur:
# aynı nedeni tek bir süreç gözetimi uyarısı taşır (uyarı yağmuru yok).
QUIET_REASONS = {"stopped", "analysis_ended", "no_data", "not_configured", "disabled"}
CAMERA_QUIET_REASONS = QUIET_REASONS | {"supervisor_unavailable"}
SUPERVISOR = "__supervisor__"


class HealthTracker:
    """Kullanıcıdan bağımsız, arka planda (app._track_loop) beslenen durum makinesi. Yalnız bellekte ve SINIRLI:
    varlık başına son `history_per_entity` geçiş, en çok `max_entities` varlık, toplam `alerts_max` uyarı kaydı.
    Dashboard yeniden başlayınca sıfırlanır (tracking_since). DB'ye yazmaz.

    Uyarı = bir durum epizodu: kural süresi dolunca açılır, varlık başka BİLİNEN bir duruma geçince çözülür. Bilgi
    kaybı (UNKNOWN'a geçiş) çözüm sayılmaz: açık uyarı sürer (ör. 'denemeler tükendi' ardından supervisor susarsa).
    Varlık başına en çok bir açık uyarı."""

    def __init__(self, rules=None, *, history_per_entity: int = 50, max_entities: int = 512, alerts_max: int = 200,
                 started_wall: float | None = None):
        self.rules = dict(DEFAULT_RULES if rules is None else rules)
        self.history_per_entity, self.max_entities = history_per_entity, max_entities
        self.ents: dict = {}
        self.alerts: deque = deque(maxlen=alerts_max)
        self.lock = threading.Lock()
        self.started_wall = time.time() if started_wall is None else started_wall
        self.stats = {"observations": 0, "last_observe_ms": None, "max_observe_ms": 0.0, "dropped_entities": 0,
                      "alerts_opened": 0}

    # ------------------------------------------------ besleme
    def observe(self, report: dict, now: float, now_wall: float) -> None:
        t0 = time.perf_counter()
        sup = report["supervisor"]
        sup_alerting = sup["freshness"] != "disabled" and sup["state"] != "HEALTHY"
        with self.lock:
            if sup["freshness"] != "disabled":
                self._update(SUPERVISOR, "Dedektör süreç gözetimi", sup["state"], sup["reason"], False, QUIET_REASONS,
                             now, now_wall)
            for r in report["cameras"]:
                tech = (r.get("technical") or {}).get("supervisor") or {}
                # süreç düzeyindeki sorunu (dedektör çalışmıyor / supervisor bilgisi yok) supervisor uyarısı taşır
                covered = sup_alerting and (tech.get("state") == "detector_not_running"
                                            or (r["source"] == "supervisor" and r["freshness"] != "fresh"))
                covered = covered or r.get("desired_enabled") is False   # FAZ 06-C: pasif kamera uyarı üretmez
                self._update(r["camera_id"], r["name"], r["state"], r["reason"], covered, CAMERA_QUIET_REASONS,
                             now, now_wall)
            st = self.stats
            st["observations"] += 1
            st["last_observe_ms"] = round((time.perf_counter() - t0) * 1e3, 3)
            st["max_observe_ms"] = max(st["max_observe_ms"], st["last_observe_ms"])

    def _update(self, key, name, state, reason, covered, quiet, now, now_wall) -> None:
        e = self.ents.get(key)
        if e is None:
            if key != SUPERVISOR and len(self.ents) - (SUPERVISOR in self.ents) >= self.max_entities:
                self.stats["dropped_entities"] += 1                  # sınır yalnız kameralar için
                return
            e = self.ents[key] = {"state": state, "reason": reason, "since": now, "since_wall": now_wall,
                                  "name": name, "alert": None, "history": deque(maxlen=self.history_per_entity)}
            e["history"].append({"at": _iso_ago(now_wall, 0.0), "state": state, "reason": reason, "prev_state": None,
                                 "prev_duration_sec": None})
        elif e["state"] != state:
            e["history"].append({"at": _iso_ago(now_wall, 0.0), "state": state, "reason": reason,
                                 "prev_state": e["state"], "prev_duration_sec": round(now - e["since"], 1)})
            a = e["alert"]
            if a is not None and state != "UNKNOWN" and state != a["state"]:
                a.update(resolved_at=now_wall, resolved_state=state)          # kanıtlı yeni durum: çözüldü
                e["alert"] = None
            e.update(state=state, reason=reason, since=now, since_wall=now_wall)
        else:
            e["reason"] = reason                                              # neden değişimi geçmiş kaydı açmaz
        e["name"] = name
        if e["alert"] is not None:
            return
        rule = self.rules.get(state)
        if rule is None or covered or reason in quiet or now - e["since"] < rule[1]:
            return
        a = {"id": secrets.token_hex(8), "camera_id": None if key == SUPERVISOR else key,
             "scope": "supervisor" if key == SUPERVISOR else "camera", "severity": rule[0], "state": state,
             "reason": reason, "started_wall": e["since_wall"], "raised_wall": now_wall, "resolved_at": None,
             "resolved_state": None}
        e["alert"] = a
        self.alerts.append(a)
        self.stats["alerts_opened"] += 1

    # ------------------------------------------------ okuma (kapsam çağırandan)
    def _alert_out(self, a, now_wall) -> dict:
        e = self.ents.get(a["camera_id"] or SUPERVISOR) or {}
        end = a["resolved_at"] or now_wall
        return {"id": a["id"], "scope": a["scope"], "camera_id": a["camera_id"], "name": e.get("name"),
                "severity": a["severity"], "state": a["state"], "reason": a["reason"],
                "current_state": e.get("state") if a["resolved_at"] is None else None,
                "started_at": _iso_ago(a["started_wall"], 0.0), "raised_at": _iso_ago(a["raised_wall"], 0.0),
                "resolved_at": _iso_ago(a["resolved_at"], 0.0) if a["resolved_at"] else None,
                "resolved_state": a["resolved_state"], "duration_sec": round(max(0.0, end - a["started_wall"]), 1)}

    def alerts_view(self, camera_ok, now_wall: float, recent_sec: float = 86400.0, recent_max: int = 50) -> dict:
        def visible(a):
            return a["camera_id"] is None or camera_ok(a["camera_id"])
        with self.lock:
            # açık uyarılar varlıklardan (sınırlı kayıt listesinden taşsalar bile kaybolmaz)
            open_ = [self._alert_out(e["alert"], now_wall) for e in self.ents.values()
                     if e["alert"] is not None and visible(e["alert"])]
            vis = [a for a in self.alerts if visible(a)]
            recent = [self._alert_out(a, now_wall) for a in reversed(vis)
                      if a["resolved_at"] is not None and now_wall - a["resolved_at"] <= recent_sec][:recent_max]
        open_.sort(key=lambda a: (a["severity"] != "critical", a["started_at"]))
        return {"open": open_, "recent": recent, "tracking_since": _iso_ago(self.started_wall, 0.0),
                "counts": {"open": len(open_), "critical": sum(a["severity"] == "critical" for a in open_)}}

    def open_alert(self, key, now_wall: float | None = None) -> dict | None:
        now_wall = time.time() if now_wall is None else now_wall
        with self.lock:
            a = (self.ents.get(key) or {}).get("alert")
            return None if a is None else {"id": a["id"], "severity": a["severity"], "state": a["state"],
                                           "reason": a["reason"], "raised_at": _iso_ago(a["raised_wall"], 0.0),
                                           "started_at": _iso_ago(a["started_wall"], 0.0),
                                           "duration_sec": round(max(0.0, now_wall - a["started_wall"]), 1)}

    def history(self, key) -> list:
        with self.lock:
            e = self.ents.get(key)
            return list(reversed(e["history"])) if e else []

    def stats_view(self) -> dict:
        with self.lock:
            return {**self.stats, "entities": len(self.ents), "cameras": len(self.ents) - (SUPERVISOR in self.ents),
                    "history_entries": sum(len(e["history"]) for e in self.ents.values()),
                    "alerts_stored": len(self.alerts),
                    "alerts_open": sum(e["alert"] is not None for e in self.ents.values())}
