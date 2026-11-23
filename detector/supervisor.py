"""PPE dedektör süreç gözetimi (FAZ 05). Kurulum gerektirmez: standart kütüphane + ctypes (psutil yalnız ölçüm).

    python supervisor.py run [--python <venv python>] [ayarlar] [-- dedektör argümanları]
    python supervisor.py status [--json]
    python supervisor.py stop [--timeout 120]

Ne yapar:
  - Dedektörü (detector.py) doğru venv yorumlayıcısıyla, kabuk kullanmadan başlatır; Windows'ta Job Object'e alır
    (sahiplik kanıtı; sonlandırma yalnız job üzerinden, PID ile ASLA). Bkz. procutil.py.
  - Beklenmedik çıkışı sınıflandırır (runstate.classify_exit): crash/resource -> üstel geri çekilmeyle yeniden başlat;
    fatal (yapılandırma, model yok, outbox bozuk, ikinci örnek) -> yeniden başlatmaz, görünür 'fatal' durumunda bekler.
  - Devre kesici: kısa sürede çok çökme -> bekleme (cooldown), ardından tek deneme; o da çökerse yeniden açılır;
    en fazla N açılmadan sonra 'fatal'. Sağlıklı geçen süre (stable_sec) sayaçları sıfırlar.
  - Uygulama sağlığı süreç canlılığından AYRI değerlendirilir: ana döngü manifest'i, kamera health.json'ları,
    outbox status.json'ları (yalnız bu oturuma ait olanlar). Kamera bağlantı kaybı, olay olmaması veya hareketsizlik
    dedektör arızası SAYILMAZ; yalnız ana döngünün veya bir kamera hattının donması yeniden başlatma tetikler.
  - Kullanıcı durdurması (stop komutu, Ctrl+C) kontrollü kapanıştır (dedektör run'ları 'interrupted' bitirir, outbox
    boşaltılır); yeniden başlatma tetiklemez.
  - Aynı çalışma klasöründe ikinci supervisor reddedilir (OS dosya kilidi).
  - FAZ 05-B: kamera bazlı kurtarma (camera_restart, varsayılan açık -> PPE_CAMERA_RESTART=1): çöken kamera işçisini
    dedektörün kendisi yeniden başlatır (camwatch.py); supervisor bunu manifest'ten 'restarting' olarak görür ve tüm
    dedektörü yeniden başlatmaz. Yeni işçinin PID'i değişince önceki işçinin sağlık/teslim gözlemleri taşınmaz.
    Durumlar ayrıca normalize sağlık etiketiyle raporlanır: healthy, degraded, disconnected, restarting, fatal,
    unknown (+ starting, stopped).
  - Durum: <run>/supervisor.status.json, olay geçmişi: <run>/supervisor.events.jsonl, dedektör çıktısı:
    <run>/detector.log. Hiçbirine ortam değişkeni, argüman, kamera adresi veya token yazılmaz. Supervisor detector/.env
    dosyasını OKUMAZ (dedektör kendi sürecinde okur; eski davranış).
  - FAZ 06-A dashboard sağlık dışa aktarımı: <export_dir>/supervisor.health.json (varsayılan <run>/export; şema
    'ppe.supervisor-health/1', bkz. health_export). Durumla aynı anda yazılır; yalnız beyaz listedeki etiketler,
    sabit sözlük kodları, sayılar ve YAŞLAR (sn) — PID, dosya yolu, olay geçmişi, kaynak adresi, token YOK. Dashboard
    bu klasörü salt okunur bağlar (docker-compose.observability.yml). Örnek kimliği (instance_id) her supervisor
    başlangıcında rastgele, seq her yazımda +1: dashboard tazeliği seq'in ilerlediğini KENDİ saatiyle gözleyerek ölçer.
    Dışa aktarım hatası gözetimi asla etkilemez (sayılır, yutulur); supervisor ağ/token kullanmaz.

Üretimde otomatik başlatma (Görev Zamanlayıcı / Windows hizmeti) bu fazda KURULMAZ; bkz.
docs/productization/PHASE_05_SUPERVISOR_REPORT.md §10."""
import argparse
import calendar
import json
import re
import os
import secrets
import signal
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field, fields
from pathlib import Path

import procutil
import runstate

HERE = Path(__file__).resolve().parent
MiB = 1024 * 1024


# ---------------------------------------------------------------- yapılandırma
@dataclass
class Config:
    detector_dir: Path = HERE
    python: Path | None = None           # varsayılan: <detector_dir>/.venv/Scripts/python.exe (POSIX: bin/python)
    entry: Path | None = None            # varsayılan: <detector_dir>/detector.py
    args: list = field(default_factory=list)
    run_dir: Path | None = None          # varsayılan: <detector_dir>/run (Git dışı)
    export_dir: Path | None = None       # FAZ 06-A: varsayılan <run_dir>/export (dashboard'a salt okunur bağlanır)
    # ---- ayarlanabilir eşikler (CLI --adı-tireli veya ortam SUPERVISOR_<ADI>) ----
    poll_sec: float = 1.0
    status_every_sec: float = 2.0
    graceful_timeout_sec: float = 45.0   # dedektör kapanışı: DRAIN 10 + SEND 5 + 5 sn join + pay
    backoff_base_sec: float = 5.0
    backoff_max_sec: float = 300.0
    backoff_factor: float = 2.0
    backoff_jitter: float = 0.2
    stable_sec: float = 600.0            # bu kadar sağlıklı çalışan oturum sonrası sayaçlar sıfırlanır
    breaker_failures: int = 5            # pencere içinde bu kadar başarısızlık -> devre açılır
    breaker_window_sec: float = 900.0
    breaker_cooldown_sec: float = 1800.0
    breaker_max_trips: int = 3           # daha fazla açılma -> fatal (operatör gerekir)
    resource_backoff_min_sec: float = 60.0
    min_available_mb: float = 2048.0     # başlatmadan önce kullanılabilir RAM (0 = kapalı)
    memory_recheck_sec: float = 30.0
    startup_grace_sec: float = 180.0     # bu süre dolmadan sağlık eksikliği hata sayılmaz (model yükleme)
    manifest_stale_sec: float = 60.0     # ana döngü bu kadar ilerlemezse: yanıt vermiyor
    health_stale_sec: float = 90.0       # kamera sağlık dosyası bu kadar güncellenmezse: yanıt vermiyor
    hang_sec: float = 300.0              # kaynak bağlı ama bu kadar süredir kare işlenmiyor: hat dondu
    restart_on_hang: bool = True
    camera_restart: bool = True          # FAZ 05-B: çöken kamera işçisi yalnız kendisi yeniden başlatılır
    camera_down_critical_sec: float = 600.0
    fatal_reminder_sec: float = 600.0
    log_max_bytes: int = 20 * MiB
    log_keep: int = 3
    history_max: int = 50
    export_health: bool = True           # FAZ 06-A: dashboard sağlık dışa aktarımı (0 = kapalı)

    def resolve(self) -> "Config":
        self.detector_dir = Path(self.detector_dir).resolve()
        if self.python is None:
            sub = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
            self.python = self.detector_dir / ".venv" / sub[0] / sub[1]
        self.python = Path(self.python)
        self.entry = Path(self.entry) if self.entry else self.detector_dir / "detector.py"
        self.run_dir = Path(self.run_dir) if self.run_dir else self.detector_dir / "run"
        self.export_dir = Path(self.export_dir) if self.export_dir else self.run_dir / "export"
        return self


TUNABLE = [f for f in fields(Config)
           if f.name not in ("detector_dir", "python", "entry", "args", "run_dir", "export_dir")]


def _parse_bool(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on", "evet")


def config_from_env(cfg: Config, environ=None) -> Config:
    environ = os.environ if environ is None else environ
    for f in TUNABLE:
        v = environ.get(f"SUPERVISOR_{f.name.upper()}")
        if v is not None and v.strip():
            setattr(cfg, f.name, _parse_bool(v) if f.type in (bool, "bool") else type(getattr(cfg, f.name))(v))
    return cfg


# ---------------------------------------------------------------- yeniden başlatma politikası
# FAZ 05-B: saf politika runstate'e taşındı (kamera başına kurtarma da aynı sınıfı kullanır); burada yeniden dışa
# aktarılır (mevcut çağıranlar ve testler supervisor.RestartPolicy / supervisor.Decision kullanır).
Decision = runstate.Decision
RestartPolicy = runstate.RestartPolicy


# ---------------------------------------------------------------- sağlık
OK, INFO, DEGRADED, CRITICAL = "ok", "info", "degraded", "critical"
# FAZ 07-A.1: stale_frames (eski kare atıldı / sonuç yaşı sınırı aştı), frames_dropped (yük nedeniyle kare atılıyor)
# yalnız LIVE_FRAME_POLICY=fresh kaynaklarda üretilir; bağlı kamera bu durumda HEALTHY gösterilmez.
SIGNAL_FLAGS = ("no_signal", "frozen", "lagging", "stalled", "stale_frames", "frames_dropped")

# FAZ 05-B normalize sağlık etiketleri (operatör/dashboard için; ayrıntılı 'state' + 'severity' korunur).
HEALTHY, H_DEGRADED, DISCONNECTED, RESTARTING, FATAL, UNKNOWN = \
    "healthy", "degraded", "disconnected", "restarting", "fatal", "unknown"
STARTING, STOPPED = "starting", "stopped"
HEALTH_LABELS = (HEALTHY, H_DEGRADED, DISCONNECTED, RESTARTING, FATAL, UNKNOWN, STARTING, STOPPED)


def camera_health(cam: dict, restart_on_hang: bool = True) -> str:
    """Kamera ayrıntılı durumu -> etiket. Kural: doğrulanamayan asla 'healthy' değildir; bağlantı kaybı 'disconnected'
    (arıza değil); otomatik kurtarma yolda ise 'restarting'; otomatik kurtarma yoksa 'fatal'."""
    st = cam.get("state")
    if st == "ok":
        return HEALTHY if cam.get("severity") == OK else H_DEGRADED
    if st == "stalled":
        return H_DEGRADED
    if st == "camera_unavailable":
        return DISCONNECTED
    if st in ("starting", "waiting_first_frame"):
        return STARTING
    if st in ("restarting", "dead"):
        return RESTARTING
    if st in ("hung", "unresponsive"):
        return RESTARTING if restart_on_hang else H_DEGRADED
    if st == "failed":
        return FATAL
    if st in ("ended", "stopped"):
        return STOPPED
    return UNKNOWN                                       # no_health, unknown_state, ...


def overall_health(sup_state: str, ev: dict | None, restart_on_hang: bool = True) -> tuple[str, str | None]:
    """(etiket, neden): supervisor + dedektör + kameraların toplamı. 'healthy' yalnız her kamera doğrulanmış
    sağlıklıysa; supervisor fatal -> fatal; geri çekilme/devre/bellek bekleme/yeniden başlatma -> restarting."""
    if sup_state == "fatal":
        return FATAL, "supervisor_fatal"
    if sup_state in ("backoff", "circuit_open", "waiting_memory", "restarting"):
        return RESTARTING, sup_state
    if sup_state in ("stopping", "stopped", "completed"):
        return STOPPED, sup_state
    if not ev:
        return (STARTING, None) if sup_state in ("starting", "running") else (UNKNOWN, sup_state)
    ml = (ev.get("main_loop") or {}).get("state")
    if ml == "unresponsive":
        return (RESTARTING if restart_on_hang else H_DEGRADED), "main_loop_unresponsive"
    if ml == "starting":
        return STARTING, None
    if ml in ("unknown", None):
        return UNKNOWN, "run_state_missing"
    labels = [c.get("health") for c in (ev.get("cameras") or {}).values()]
    if not labels:
        return UNKNOWN, "no_cameras"
    if all(x == HEALTHY for x in labels):
        return HEALTHY, None
    if all(x == STARTING for x in labels):
        return STARTING, None
    if all(x == DISCONNECTED for x in labels):
        return DISCONNECTED, "all_cameras_disconnected"
    if all(x == FATAL for x in labels):
        return FATAL, "all_cameras_failed"
    bad = sorted({x for x in labels if x != HEALTHY})
    return H_DEGRADED, "cameras:" + ",".join(bad)


class HealthMonitor:
    """Tek dedektör oturumunun uygulama ve kamera sağlığı.

    Oturum bağlama (eski oturum durumu yeni oturuma taşınmaz): manifest yalnız bu başlatmanın rastgele oturum kimliği
    ile VE yazan süreç bizim job'umuzun/süreç grubumuzun üyesiyse; kamera health.json yalnız manifest'teki o kameranın
    süreç PID'i ile; outbox status.json yalnız oturum başladıktan sonra değişmişse kabul edilir. Tazelik, dosyanın
    DEĞİŞTİĞİNİN supervisor'ın monotonic saatiyle gözlenmesidir (dosyadaki zaman damgasına güvenilmez).
    Not: Windows'ta venv python.exe bir başlatıcıdır; asıl yorumlayıcı onun ALT sürecidir. Bu yüzden manifest'teki
    dedektör PID'i Popen PID'iyle değil, job üyeliğiyle doğrulanır."""

    def __init__(self, cfg: Config, session: str, started_mono: float, started_wall: float, state_file: Path,
                 member_check=None):
        self.cfg, self.session = cfg, session
        self.started_mono, self.started_wall, self.state_file = started_mono, started_wall, state_file
        self.member_check = member_check or (lambda pid: True)
        self.verified_pid = None
        self.manifest, self.manifest_seq, self.manifest_change = None, None, None
        self.cams: dict = {}

    def rearm(self, now: float) -> None:
        """Sistem uykusu/askıya alma sonrası: tüm gözlem saatleri şimdiye çekilir (uykudaki süre 'donma' sayılmaz)."""
        if self.manifest_change is not None:
            self.manifest_change = now
        for c in self.cams.values():
            for k in ("changed", "status_changed"):
                if c.get(k) is not None:
                    c[k] = now

    def poll(self, now: float, wall: float) -> None:
        m = runstate.read_json(self.state_file)
        if m and m.get("session") == self.session and m.get("detector_pid") != self.verified_pid:
            if isinstance(m.get("detector_pid"), int) and self.member_check(m["detector_pid"]):
                self.verified_pid = m["detector_pid"]          # oturum başına bir kez doğrulanır
            else:
                m = None
        if m and m.get("session") == self.session and m.get("detector_pid") == self.verified_pid:
            if m.get("seq") != self.manifest_seq:
                self.manifest_seq, self.manifest_change = m.get("seq"), now
            self.manifest = m
        workers = (self.manifest or {}).get("workers") or {}
        for cid, w in workers.items():
            c = self.cams.setdefault(cid, {"pid": None, "since": now, "since_wall": wall, "incarnations": 0})
            if w.get("pid") != c["pid"]:
                # FAZ 05-B: yeni işçi (kamera bazlı yeniden başlatma) = yeni PID. Önceki işçinin sağlık/teslim
                # gözlemleri TAŞINMAZ; kamera başlangıç toleransı bu andan itibaren yeniden işler.
                c.update(pid=w.get("pid"), since=now, since_wall=wall, incarnations=c["incarnations"] + 1,
                         stamp=None, changed=None, doc=None, status_stamp=None, status_changed=None, status=None,
                         events_sent=None, heartbeat_at=None)
                c.setdefault("last_event_at", None)
            hp = Path(w["health_file"]) if w.get("health_file") else None
            st = runstate.file_stamp(hp)
            if st is not None and st != c["stamp"]:
                doc = runstate.read_json(hp)
                if doc is not None and w.get("pid") is not None and doc.get("pid") == w.get("pid"):
                    c["stamp"], c["changed"], c["doc"], c["heartbeat_at"] = st, now, doc, wall
            sp = Path(w["status_file"]) if w.get("status_file") else None
            st = runstate.file_stamp(sp)
            floor = max(self.started_wall, c["since_wall"] if c["incarnations"] > 1 else 0.0)
            if st is not None and st != c["status_stamp"] and st[0] / 1e9 >= floor - 1:
                doc = runstate.read_json(sp)
                if doc is not None and doc.get("camera_id") == cid:
                    c["status_stamp"], c["status_changed"], c["status"] = st, now, doc
                    sent = doc.get("events_sent")
                    if sent is not None and c["events_sent"] is not None and sent > c["events_sent"]:
                        c["last_event_at"] = wall
                    c["events_sent"] = sent

    # ------------------------------------------------ değerlendirme
    def evaluate(self, now: float, wall: float) -> dict:
        cfg = self.cfg
        uptime = now - self.started_mono
        grace = uptime < cfg.startup_grace_sec
        critical, degraded, action = [], [], None
        if self.manifest is None:
            main_state = "starting" if grace else "unknown"
            if not grace:
                degraded.append("run_state_missing")      # doğrulanamayan durum asla 'ok' sayılmaz
            main_age = None
        else:
            main_age = round(now - self.manifest_change, 1)
            if self.manifest.get("phase") == "stopping":
                main_state = "stopping"
            elif main_age >= cfg.manifest_stale_sec:
                main_state = "unresponsive"
                critical.append("main_loop_unresponsive")
                action = "main_loop_unresponsive"
            else:
                main_state = "running"
        cams, starting = {}, main_state == "starting"
        for cid, w in ((self.manifest or {}).get("workers") or {}).items():
            obs = self.cams.get(cid) or {}
            cam_grace = grace or (obs.get("incarnations", 0) > 1
                                  and now - obs.get("since", now) < cfg.startup_grace_sec)
            cam = self._camera(cid, w, now, wall, cam_grace)
            cam["health"] = camera_health(cam, cfg.restart_on_hang)
            cams[cid] = cam
            if cam["severity"] == CRITICAL:
                critical.append(f"{cid}:{cam['state']}")
            elif cam["severity"] == DEGRADED:
                degraded.append(f"{cid}:{cam['state']}")
            if cam["state"] in ("starting", "waiting_first_frame"):
                starting = True
            if cam.pop("_restart", False) and action is None:
                action = f"{cid}:{cam['state']}"
        if self.manifest is not None and not cams and not grace:
            degraded.append("no_cameras")
        state = CRITICAL if critical else DEGRADED if degraded else "starting" if starting else OK
        return {"state": state, "critical": critical, "degraded": degraded,
                "action": action if (action and cfg.restart_on_hang) else None, "detected": action,
                "main_loop": {"state": main_state, "last_progress_age_sec": main_age,
                              "last_heartbeat_at": (self.manifest or {}).get("updated_at")},
                "cameras": cams}

    def _camera(self, cid, w, now, wall, grace) -> dict:
        cfg = self.cfg
        c = self.cams.get(cid) or {}
        out = {"state": "unknown", "severity": DEGRADED, "reason": None, "pid": w.get("pid"),
               "last_frame_age_sec": None, "last_inference_at": None,
               "last_heartbeat_at": runstate._iso(c["heartbeat_at"]) if c.get("heartbeat_at") else None,
               "last_heartbeat_age_sec": round(now - c["changed"], 1) if c.get("changed") is not None else None,
               "flags": [], "reconnects": None, "delivery": self._delivery(c),
               "last_event_delivered_at": c.get("last_event_at")}
        if "restarts" in w:                              # FAZ 05-B: kamera bazlı kurtarma bilgisi (manifest'ten)
            out["recovery"] = {k: w.get(k) for k in ("state", "restarts", "last_exit", "next_start_in_sec",
                                                     "breaker", "memory_blocked", "memory")}
        if out["delivery"]["state"] not in ("ok", "unknown"):
            out["flags"].append("delivery_" + out["delivery"]["state"])
        rec = w.get("state") if "restarts" in w else None
        if not w.get("alive") and rec in ("backoff", "waiting_memory", "circuit_open"):
            # işçi öldü ama dedektör yalnız bu kamerayı yeniden başlatacak: dedektör arızası değil, tüm dedektör
            # yeniden başlatılmaz (_restart yok). Devre açıkken kamera uzun süre çalışmaz -> kritik.
            out.update(state="restarting", reason=rec if rec != "backoff" else (w.get("reason") or "backoff"),
                       severity=CRITICAL if rec == "circuit_open" else DEGRADED)
            return out
        if not w.get("alive") and rec == "failed":
            out.update(state="failed", severity=CRITICAL, reason=w.get("reason"))
            return out
        if not w.get("alive"):
            cls, reason = runstate.classify_exit(w.get("exitcode"))
            out["reason"] = reason
            if cls == "ok":
                out.update(state="ended", severity=INFO)
            elif cls == "fatal":
                out.update(state="failed", severity=CRITICAL)
            else:
                out.update(state="dead", severity=CRITICAL)
            return out
        doc = c.get("doc")
        if doc is None:                                 # hiç sağlık verisi yok: doğrulanamaz -> 'ok' DEĞİL
            if grace:
                out.update(state="starting", severity=INFO)
            else:
                out.update(state="no_health", reason="health_file_missing")
            return out
        h_age = now - c["changed"]
        st, flags = doc.get("state"), [f for f in (doc.get("flags") or []) if f in SIGNAL_FLAGS]
        out["flags"] = flags + out["flags"]
        out["reconnects"] = (doc.get("counters") or {}).get("reconnect_attempts")
        if h_age >= cfg.health_stale_sec:
            out.update(state="unresponsive", severity=CRITICAL, reason=f"health_not_updated_{int(h_age)}s",
                       _restart=True)
            return out
        lfa = doc.get("last_frame_age_sec")
        lfa_now = None if lfa is None else round(lfa + h_age, 1)
        out["last_frame_age_sec"] = lfa_now
        if lfa_now is not None:
            out["last_inference_at"] = runstate._iso(wall - lfa_now)
        in_state = (doc.get("state_for_sec") or 0) + h_age
        if st == "connected":
            if lfa_now is None:
                if in_state >= cfg.hang_sec:
                    out.update(state="hung", severity=CRITICAL, reason="no_first_frame", _restart=True)
                else:
                    out.update(state="waiting_first_frame", severity=INFO)
            elif lfa_now >= cfg.hang_sec:
                out.update(state="hung", severity=CRITICAL, reason="no_frames_while_connected", _restart=True)
            elif "stalled" in flags:
                out.update(state="stalled", severity=DEGRADED)
            else:
                out.update(state="ok", severity=DEGRADED if (flags or out["flags"]) else OK)
        elif st in ("reconnecting", "disconnected"):     # bağlantı kaybı: kamera sorunu, dedektör arızası DEĞİL
            out.update(state="camera_unavailable", reason=st,
                       severity=CRITICAL if in_state >= cfg.camera_down_critical_sec else DEGRADED)
        elif st == "starting":
            if in_state >= cfg.hang_sec and not grace:
                out.update(state="hung", severity=CRITICAL, reason="stuck_starting", _restart=True)
            else:
                out.update(state="starting", severity=INFO)
        elif st in ("ended", "stopped"):
            out.update(state=st, severity=INFO)
        else:
            out.update(state="unknown", reason="unknown_state")
        return out

    @staticmethod
    def _delivery(c: dict) -> dict:
        s = c.get("status")
        if s is None:
            return {"state": "unknown"}
        warnings = [w for w in (s.get("warnings") or []) if isinstance(w, str)]
        state = s.get("state") if s.get("state") in ("ok", "backoff", "paused_auth", "paused_incompatible") \
            else "unknown"
        if state == "ok" and warnings:
            state = "warning"
        return {"state": state, "pending": s.get("pending_count"),
                "oldest_pending_age_sec": s.get("oldest_pending_age_sec"),
                "dead_letters": s.get("dead_letter_count"), "quarantine": s.get("quarantine_count"),
                "warnings": warnings}


# ---------------------------------------------------------------- FAZ 06-A: dashboard sağlık dışa aktarımı
EXPORT_SCHEMA = "ppe.supervisor-health/1"
EXPORT_FILE = "supervisor.health.json"
EXPORT_MAX_CAMERAS = 256
SUPERVISOR_STATES = ("starting", "running", "backoff", "circuit_open", "waiting_memory", "restarting", "fatal",
                     "stopping", "stopped", "completed")
_CODE_RE = re.compile(r"^[A-Za-z0-9_:,.\-]{1,80}$")       # sabit sözlük kodu (serbest metin değil)
_CAM_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")            # protocol.CAMERA_ID_RE / dashboard ile aynı


def _code(v):
    return v if isinstance(v, str) and _CODE_RE.match(v) else None


def _num(v, nd: int = 1):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 1e12:
        return None
    return round(float(v), nd)


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**12 else None


def _codes(v) -> list:
    return [x for x in v if _code(x)][:16] if isinstance(v, list) else []


def _age_of(iso, now_wall: float):
    """runstate._iso zamanını AYNI host saatine göre yaşa çevirir (dashboard ile saat farkı yaşı etkilemez)."""
    if not isinstance(iso, str):
        return None
    try:
        ts = calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None
    return round(max(0.0, now_wall - ts), 1)


def _exit_out(e, now_wall: float):
    if not isinstance(e, dict):
        return None
    return {"class": _code(e.get("class")), "reason": _code(e.get("reason")), "age_sec": _age_of(e.get("at"), now_wall),
            "forced": bool(e.get("forced"))}


def _process_label(sup_state: str, detector_running: bool) -> str:
    """Dedektör çalışmıyorken (veya henüz kamera değerlendirmesi yokken) son oturumun kameralarının etiketi."""
    if detector_running or sup_state == "starting":
        return STARTING
    if sup_state in ("backoff", "circuit_open", "waiting_memory", "restarting"):
        return RESTARTING
    if sup_state == "fatal":
        return FATAL
    if sup_state in ("stopping", "stopped", "completed"):
        return STOPPED
    return UNKNOWN


def health_export(st: dict, *, instance_id: str, seq: int, session, known_cameras=(), camera_restart_age=None,
                  uptime_sec=None, interval_sec: float = 2.0, now_wall: float | None = None) -> dict:
    """supervisor.status() -> dashboard sözleşmesi 'ppe.supervisor-health/1' (BEYAZ LİSTE). Zamanlar yaş (sn) olarak
    verilir; generated_at yalnız bilgi amaçlıdır (dashboard tazeliği kendi saatiyle ölçer). PID, dosya yolu, olay
    geçmişi, uygulama ayrıntı listeleri ve kaynak bilgisi bilinçli olarak YOKTUR."""
    now_wall = time.time() if now_wall is None else now_wall
    sup, det, app = st.get("supervisor") or {}, st.get("detector") or {}, st.get("application") or {}
    h = st.get("health") or {}
    pol = sup.get("policy") or {}
    running = det.get("state") == "running"
    sup_state = sup.get("state") if sup.get("state") in SUPERVISOR_STATES else "unknown"
    restart_age = camera_restart_age or {}
    cams: dict = {}
    for cid, c in (st.get("cameras") or {}).items():
        if len(cams) >= EXPORT_MAX_CAMERAS or not isinstance(cid, str) or not _CAM_RE.match(cid):
            continue
        rc, d = c.get("recovery") or {}, c.get("delivery") or {}
        cams[cid] = {
            "health": c.get("health") if c.get("health") in HEALTH_LABELS else UNKNOWN,
            "state": _code(c.get("state")), "reason": _code(c.get("reason")),
            "severity": c.get("severity") if c.get("severity") in (OK, INFO, DEGRADED, CRITICAL) else None,
            "flags": _codes(c.get("flags")),
            "heartbeat_age_sec": _num(c.get("last_heartbeat_age_sec")),
            "last_frame_age_sec": _num(c.get("last_frame_age_sec")),
            "reconnects": _int(c.get("reconnects")),
            "restarts": _int(rc.get("restarts")),
            "last_restart_age_sec": _num(restart_age.get(cid)),
            "last_exit": _exit_out(rc.get("last_exit"), now_wall),
            "breaker": _code((rc.get("breaker") or {}).get("state")),
            "next_start_in_sec": _num(rc.get("next_start_in_sec")),
            "memory_blocked": bool(rc.get("memory_blocked")),
            "delivery": {"state": _code(d.get("state")), "pending": _int(d.get("pending")),
                         "oldest_pending_age_sec": _num(d.get("oldest_pending_age_sec")),
                         "dead_letters": _int(d.get("dead_letters")), "quarantine": _int(d.get("quarantine")),
                         "warnings": _codes(d.get("warnings"))}}
    if not cams:
        # Dedektör yok / henüz değerlendirme yok: son oturumun kameraları süreç durumundan türetilir. Böylece
        # "yeniden başlatma bekleniyor" veya "denemeler tükendi" dashboard'da kamera bazında da görünür. Kamera
        # verisi (kare yaşı, kalp atışı) TAŞINMAZ: eski oturumun değerleri yeni duruma karışmaz.
        label = _process_label(sup_state, running)
        for cid in list(known_cameras)[:EXPORT_MAX_CAMERAS]:
            if isinstance(cid, str) and _CAM_RE.match(cid):
                cams[cid] = {"health": label, "state": "starting" if label == STARTING else "detector_not_running",
                             "reason": None if label == STARTING else _code(sup.get("reason")) or sup_state,
                             "severity": INFO if label in (STARTING, STOPPED) else CRITICAL if label == FATAL
                             else DEGRADED, "flags": [], "heartbeat_age_sec": None, "last_frame_age_sec": None,
                             "reconnects": None, "restarts": None,
                             "last_restart_age_sec": _num(restart_age.get(cid)), "last_exit": None, "breaker": None,
                             "next_start_in_sec": _num(sup.get("next_start_in_sec")), "memory_blocked":
                             sup_state == "waiting_memory", "delivery": None}
    mg, lc, ml = h.get("memory_gate"), st.get("last_critical"), app.get("main_loop") or {}
    return {
        "schema": EXPORT_SCHEMA, "instance_id": instance_id, "seq": seq, "generated_at": runstate._iso(now_wall),
        "interval_sec": _num(interval_sec, 2),
        "supervisor": {
            "state": sup_state, "reason": _code(sup.get("reason")),
            "health": h.get("overall") if h.get("overall") in HEALTH_LABELS else UNKNOWN,
            "health_reason": _code(h.get("reason")), "uptime_sec": _num(uptime_sec),
            "breaker": {"state": "open" if sup_state == "circuit_open" else "half_open" if pol.get("half_open")
                        else "closed", "trips": _int(pol.get("trips")),
                        "consecutive_failures": _int(pol.get("consecutive_failures"))},
            "next_start_in_sec": _num(sup.get("next_start_in_sec")),
            "memory_gate": ({"blocked": bool(mg.get("blocked")), "available_mb": _int(mg.get("available_mb")),
                             "required_mb": _int(mg.get("required_mb"))} if isinstance(mg, dict) else None),
            "last_critical": ({"reason": _code(lc.get("reason")), "age_sec": _age_of(lc.get("at"), now_wall)}
                              if isinstance(lc, dict) else None),
            "camera_restart": bool(h.get("camera_restart"))},
        "detector": {
            "session_id": session if isinstance(session, str) and re.fullmatch(r"[0-9a-f]{8,64}", session) else None,
            "state": det.get("state") if det.get("state") in ("running", "not_running", "stopped") else "unknown",
            "uptime_sec": _num(det.get("uptime_sec")), "starts": _int(det.get("starts")),
            "restarts": _int(det.get("restarts")),
            "last_restart_age_sec": _age_of(det.get("last_restart_at"), now_wall),
            "last_exit": _exit_out(det.get("last_exit"), now_wall),
            "main_loop": {"state": _code(ml.get("state")), "heartbeat_age_sec": _num(ml.get("last_progress_age_sec"))}},
        "cameras": cams,
    }


# ---------------------------------------------------------------- supervisor
class Supervisor:
    def __init__(self, cfg: Config, *, mem_probe=procutil.available_memory_bytes, out=None, rng=None):
        self.cfg = cfg.resolve()
        rd = self.cfg.run_dir
        self.paths = {"lock": rd / "supervisor.lock", "status": rd / "supervisor.status.json",
                      "events": rd / "supervisor.events.jsonl", "stop": rd / "supervisor.stop",
                      "det_stop": rd / "detector.stop", "det_state": rd / "detector.state.json",
                      "det_log": rd / "detector.log"}
        self.mem_probe, self._out = mem_probe, out or (lambda s: print(s, flush=True))
        self.policy = RestartPolicy(self.cfg, rng)
        self.lock = runstate.InstanceLock(self.paths["lock"])
        self.state, self.reason = "starting", None
        self.child, self.health, self.session = None, None, None
        self.starts = self.restarts = 0
        self.last_exit = self.last_restart_at = self.last_critical = None
        self.next_start = 0.0
        self.history: deque = deque(maxlen=self.cfg.history_max)
        self.last_eval: dict = {}
        self.memory_gate: dict | None = None     # son başlatma öncesi bellek kapısı kararı (FAZ 05-B görünürlük)
        self._stop = threading.Event()
        self._requested = None             # bu supervisor'ın istediği kapanışın nedeni (user_stop | hang:...)
        self._forced = False
        self._stable_marked = False
        self._last_reminder = 0.0
        self._res = {"supervisor_rss_mb": None, "detector_tree_rss_mb": None, "detector_processes": None,
                     "available_mb": None}
        self._res_at = -1e9
        self.started_at = runstate._iso(time.time())
        # FAZ 06-A dışa aktarım: örnek kimliği her başlatmada yeni; seq yalnız artar (dashboard tekrar/eski dosya reddi)
        self.instance_id = secrets.token_hex(8)
        self._started_mono = time.monotonic()
        self.export_path = self.cfg.export_dir / EXPORT_FILE if self.cfg.export_health else None
        self.export_seq = 0
        self.export_stats = {"written": 0, "failed": 0}
        self.known_cameras: list = []

    # ------------------------------------------------ dış arayüz
    def request_stop(self) -> None:
        self._stop.set()

    def run(self) -> int:
        rd = self.cfg.run_dir
        created = not rd.exists()
        rd.mkdir(parents=True, exist_ok=True)
        if created:                                      # durum/log: yalnız kullanıcı (+SYSTEM, Administrators)
            procutil.restrict_dir(rd)                    # başarısızlık engelleyici değil (outbox ile aynı kural)
        if not self.lock.acquire():
            self._out(f"HATA: {rd} için başka bir supervisor zaten çalışıyor; ikinci örnek başlatılmadı.")
            return runstate.EXIT_CONFLICT
        try:
            self._install_signals()
            self._prepare_export(inherits_acl=created)
            for k in ("stop", "det_stop"):              # önceki oturumdan kalan durdurma isteği yeni oturumu durdurmasın
                _unlink(self.paths[k])
            _rotate(self.paths["events"], self.cfg.log_max_bytes, self.cfg.log_keep)
            self._event("supervisor_start", pid=os.getpid(), args_count=len(self.cfg.args),
                        restart_on_hang=self.cfg.restart_on_hang)
            problem = self._preflight()
            if problem:
                self._fatal(problem)
                self._write_status()
                return runstate.EXIT_CONFIG
            return self._loop()
        finally:
            if self.child is not None:                   # beklenmedik istisna: ağaç sahipsiz kalmasın
                self.child.terminate_tree()
                self.child.close()
                self.child = None
            self._write_status()
            self.lock.release()

    # ------------------------------------------------ döngü
    def _loop(self) -> int:
        cfg = self.cfg
        last, last_status = time.monotonic(), -1e9
        while True:
            now = time.monotonic()
            gap, last = now - last, now
            if gap > max(30.0, 10 * cfg.poll_sec) and self.health is not None:
                self.health.rearm(now)                   # uyku/askı: geçen süre donma sayılmaz
                self._event("clock_gap", gap_sec=round(gap, 1))
            if self._stop.is_set() or self.paths["stop"].exists():
                self._shutdown()
                return 0
            if self.child is not None:
                code = self.child.poll()
                if code is not None:
                    self._on_exit(code)
                else:
                    self._check_health(now)
            elif self.state == "completed":
                self._write_status()
                return 0
            elif self.state == "fatal":
                if now - self._last_reminder >= cfg.fatal_reminder_sec:
                    self._last_reminder = now
                    self._out(f"KRİTİK: dedektör çalışmıyor ({self.reason}); otomatik yeniden başlatma kapalı. "
                              f"Sorunu giderip 'python supervisor.py stop' ve yeniden 'run' ile başlatın.")
            elif now >= self.next_start:
                self._try_start(now)
            if now - last_status >= cfg.status_every_sec:
                self._write_status()
                last_status = now
            self._stop.wait(cfg.poll_sec)

    def _preflight(self) -> str | None:
        c = self.cfg
        if not c.python.is_file():
            return "python_not_found"
        if not c.entry.is_file():
            return "entry_not_found"
        return None

    def _try_start(self, now: float) -> None:
        avail = self.mem_probe()
        need = self.cfg.min_available_mb * MiB
        blocked = need > 0 and avail is not None and avail < need
        self.memory_gate = {"blocked": blocked, "enabled": need > 0,
                            "available_mb": round(avail / MiB) if avail is not None else None,
                            "required_mb": round(need / MiB), "checked_at": runstate._iso(time.time()),
                            "blocked_since": (self.memory_gate or {}).get("blocked_since") or runstate._iso(time.time())
                            if blocked else None}
        if blocked:
            first = self.state != "waiting_memory"
            self.state, self.reason = "waiting_memory", "insufficient_memory"
            self.next_start = now + self.cfg.memory_recheck_sec
            if first:
                self._event("memory_wait", available_mb=round(avail / MiB), required_mb=round(need / MiB))
                self._out(f"UYARI: kullanılabilir bellek {avail / MiB:.0f} MB < {need / MiB:.0f} MB; dedektör "
                          f"başlatılmıyor, {self.cfg.memory_recheck_sec:.0f} sn sonra yeniden denenecek.")
            return
        self._start_child(memory_gate="unavailable" if (need > 0 and avail is None) else "ok")

    def _start_child(self, memory_gate: str) -> None:
        c = self.cfg
        self.session = secrets.token_hex(8)
        _unlink(self.paths["det_stop"])
        _rotate(self.paths["det_log"], c.log_max_bytes, c.log_keep)
        env = dict(os.environ)
        env.update(PPE_SUPERVISOR_SESSION=self.session, PPE_RUN_STATE_FILE=str(self.paths["det_state"]),
                   PPE_STOP_FILE=str(self.paths["det_stop"]), PYTHONUNBUFFERED="1",
                   PPE_CAMERA_RESTART="1" if c.camera_restart else "0")
        if os.name == "nt":
            env["PPE_SUPERVISOR_JOB"] = "1"
        argv = [str(c.python), str(c.entry), *[str(a) for a in c.args]]
        try:
            child = procutil.start_child(argv, cwd=str(c.detector_dir), env=env, log_path=self.paths["det_log"])
        except (OSError, procutil.ProcError) as exc:
            self._event("spawn_failed", error=type(exc).__name__)
            self._fatal("spawn_failed")
            return
        self.child, self.starts = child, self.starts + 1
        if self.starts > 1:
            self.restarts += 1
            self.last_restart_at = runstate._iso(time.time())
        self.health = HealthMonitor(c, self.session, child.started_mono, child.started_wall, self.paths["det_state"],
                                    member_check=lambda pid, ch=child: pid in ch.members())
        self._requested, self._forced, self._stable_marked = None, False, False
        self.state, self.reason = "running", None
        self.last_eval = {}
        self._event("detector_start", pid=child.pid, attempt=self.starts, restarts=self.restarts,
                    memory_gate=memory_gate)
        self._out(f"Dedektör başlatıldı (PID {child.pid}, deneme {self.starts}).")

    def _check_health(self, now: float) -> None:
        uptime = now - self.child.started_mono
        if uptime >= self.cfg.stable_sec and not self._stable_marked:
            self._stable_marked = True
            if self.policy.consecutive or self.policy.trips:
                self._event("stable", uptime_sec=round(uptime))
            self.policy.mark_stable()
        self.health.poll(now, time.time())
        ev = self.health.evaluate(now, time.time())
        prev = self.last_eval.get("state")
        self.last_eval = ev
        if ev["state"] == CRITICAL and prev != CRITICAL:
            self._critical(",".join(ev["critical"])[:200])
        elif ev["state"] != prev and prev is not None:
            self._event("health", state=ev["state"], reasons=(ev["critical"] + ev["degraded"])[:10])
        if ev["action"]:
            self._event("hang_detected", reason=ev["action"])
            self._out(f"KRİTİK: dedektör yanıt vermiyor ({ev['action']}); kontrollü yeniden başlatılıyor.")
            self._requested = f"hang:{ev['action']}"
            self.state, self.reason = "restarting", self._requested
            self._write_status()                          # kapanış beklemesi boyunca durum görünür kalsın
            code = self._stop_child(reason=self._requested)
            self._on_exit(code)

    def _stop_child(self, reason: str) -> int | None:
        """Kontrollü kapanış (Ctrl+C yolu ile aynı) -> süre dolarsa job/süreç grubu sonlandırılır."""
        try:
            self.paths["det_stop"].write_text(json.dumps({"reason": reason.split(":")[0],
                                                          "at": runstate._iso(time.time())}), encoding="utf-8")
        except OSError:
            pass
        code = self.child.wait(self.cfg.graceful_timeout_sec)
        if code is None:
            self._forced = True
            self._event("forced_stop", after_sec=self.cfg.graceful_timeout_sec)
            self._out(f"UYARI: dedektör {self.cfg.graceful_timeout_sec:.0f} sn içinde kapanmadı; süreç ağacı "
                      f"sonlandırıldı (outbox'a yazılmış olaylar korunur).")
            self.child.terminate_tree()
            code = self.child.poll()
        return code

    def _on_exit(self, code) -> None:
        now = time.monotonic()
        child = self.child
        uptime = round(now - child.started_mono, 1)
        leftovers = child.terminate_tree(wait=10.0)     # yetim kalan kamera süreçleri (ör. ana süreç öldürüldü)
        child.close()
        if self._requested:
            kind, reason = "hang", self._requested
        else:
            kind, reason = runstate.classify_exit(code)
        self.last_exit = {"code": code, "class": kind, "reason": reason, "at": runstate._iso(time.time()),
                          "uptime_sec": uptime, "forced": self._forced, "leftover_processes": leftovers}
        self._event("detector_exit", **self.last_exit)
        self._out(f"Dedektör kapandı: kod {code}, sınıf {kind} ({reason}), çalışma süresi {uptime} sn"
                  + (f", {leftovers} artık süreç sonlandırıldı" if leftovers else "") + ".")
        self.child, self.health = None, None
        if kind == "ok":
            self.state, self.reason = "completed", reason
            self._event("completed")
            return
        d = self.policy.on_failure(now, kind, uptime, reason)
        if d.action == "fatal":
            self._fatal(d.reason)
        elif d.action == "open":
            self.state, self.reason, self.next_start = "circuit_open", d.reason, now + d.delay
            self._critical(f"circuit_open:{d.reason}")
            self._event("circuit_open", cooldown_sec=d.delay, **self.policy.snapshot())
            self._out(f"KRİTİK: kısa sürede çok fazla çökme; yeniden başlatma {d.delay:.0f} sn askıya alındı "
                      f"(devre kesici, açılma {self.policy.trips}/{self.cfg.breaker_max_trips}).")
        else:
            self.state, self.reason, self.next_start = "backoff", d.reason, now + d.delay
            self._event("restart_scheduled", delay_sec=d.delay, **self.policy.snapshot())
            self._out(f"Dedektör {d.delay:.1f} sn sonra yeniden başlatılacak.")

    def _shutdown(self) -> None:
        self.state = "stopping"
        self._event("stop_requested")
        self._write_status()
        if self.child is not None:
            self._requested = "user_stop"
            code = self._stop_child(reason="user_stop")
            leftovers = self.child.terminate_tree()
            self.child.close()
            self.last_exit = {"code": code, "class": "stopped", "reason": "user_stop",
                              "at": runstate._iso(time.time()),
                              "uptime_sec": round(time.monotonic() - self.child.started_mono, 1),
                              "forced": self._forced, "leftover_processes": leftovers}
            self._event("detector_exit", **self.last_exit)
            self.child, self.health = None, None
        self.state, self.reason = "stopped", "user_stop"
        _unlink(self.paths["stop"])
        self._event("supervisor_stop")
        self._out("Supervisor durduruldu (kullanıcı isteği).")

    def _fatal(self, reason: str) -> None:
        self.state, self.reason = "fatal", reason
        self._critical(f"fatal:{reason}")
        self._event("fatal", reason=reason)
        self._last_reminder = time.monotonic()
        self._out(f"KRİTİK: dedektör otomatik olarak yeniden başlatılmayacak ({reason}). Operatör müdahalesi gerekli.")

    def _critical(self, reason: str) -> None:
        self.last_critical = {"at": runstate._iso(time.time()), "reason": reason}

    # ------------------------------------------------ gözlemlenebilirlik
    def _event(self, event: str, **detail) -> None:
        rec = {"at": runstate._iso(time.time()), "event": event, **detail}
        self.history.append(rec)
        try:
            with open(self.paths["events"], "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _resources(self) -> dict:
        now = time.monotonic()
        if now - self._res_at >= max(10.0, self.cfg.status_every_sec):
            self._res_at = now
            members = self.child.members() if self.child is not None else []
            rss = procutil.rss_bytes(members) if members else None
            own = procutil.self_rss_bytes()
            avail = self.mem_probe()
            self._res = {"supervisor_rss_mb": round(own / MiB, 1) if own is not None else None,
                         "detector_tree_rss_mb": round(rss / MiB, 1) if rss is not None else None,
                         "detector_processes": len(members) if self.child is not None else 0,
                         "available_mb": round(avail / MiB) if avail is not None else None}
        return self._res

    def status(self) -> dict:
        now = time.monotonic()
        ch = self.child
        ev = self.last_eval or {}
        det_state = "running" if ch is not None else ("stopped" if self.state in ("stopped", "stopping")
                                                      else "not_running")
        app = ev.get("state") if ch is not None else (CRITICAL if self.state in ("fatal", "circuit_open",
                                                                                  "waiting_memory") else
                                                      INFO if self.state in ("stopped", "completed") else DEGRADED)
        label, why = overall_health(self.state, ev if ch is not None else None, self.cfg.restart_on_hang)
        cams_ev = ev.get("cameras", {}) if ch is not None else {}
        return {
            "schema": 2, "updated_at": runstate._iso(time.time()),
            "health": {"overall": label, "reason": why,
                       "cameras": {cid: c.get("health") for cid, c in cams_ev.items()},
                       "memory_gate": self.memory_gate, "camera_restart": self.cfg.camera_restart},
            "supervisor": {"pid": os.getpid(), "state": self.state, "reason": self.reason,
                           "started_at": self.started_at,
                           "next_start_in_sec": round(max(0.0, self.next_start - now), 1)
                           if ch is None and self.state in ("backoff", "circuit_open", "waiting_memory") else None,
                           "policy": self.policy.snapshot(), "restart_on_hang": self.cfg.restart_on_hang},
            "detector": {"state": det_state, "pid": ch.pid if ch else None,
                         "started_at": runstate._iso(ch.started_wall) if ch else None,
                         "uptime_sec": round(now - ch.started_mono, 1) if ch else None,
                         "starts": self.starts, "restarts": self.restarts, "last_restart_at": self.last_restart_at,
                         "last_exit": self.last_exit},
            "application": {"state": app, "critical": ev.get("critical", []), "degraded": ev.get("degraded", []),
                            "main_loop": ev.get("main_loop")},
            "cameras": cams_ev,
            "resources": self._resources(),
            "last_critical": self.last_critical,
            "export": {"enabled": self.export_path is not None, "seq": self.export_seq, **self.export_stats},
            "history": list(self.history),
        }

    def _write_status(self) -> None:
        try:
            s = self.status()
            runstate.write_json_atomic(self.paths["status"], s)
        except Exception:                                # noqa: BLE001 — durum yazımı gözetimi durdurmasın
            return
        self._export(s)

    # ------------------------------------------------ FAZ 06-A dışa aktarım
    def _prepare_export(self, inherits_acl: bool) -> None:
        """Dışa aktarım klasörü yalnız kullanıcıya (+SYSTEM, Administrators) açık olmalı. Yeni oluşturulursa kısıtlanır;
        varsayılan konum yeni oluşturulmuş run klasörünün içindeyse izinleri ondan devralır (ek icacls yok). Klasör
        ZATEN VARSA ama boşsa veya yalnız bu dosyayı içeriyorsa da kısıtlanır: Docker Desktop (Windows) bind mount
        kaynağını compose'taki create_host_path: false'a rağmen boş ve devralınmış izinlerle oluşturabiliyor (ölçüldü).
        Başka dosyalar içeren mevcut bir klasörün izinlerine dokunulmaz. Hata engelleyici değil."""
        if self.export_path is None:
            return
        d = self.export_path.parent
        try:
            created = not d.exists()
            d.mkdir(parents=True, exist_ok=True)
            ours = {EXPORT_FILE, EXPORT_FILE + ".tmp"}
            pre_made = not created and all(p.name in ours for p in d.iterdir())
            if (created and not (inherits_acl and d.parent == self.cfg.run_dir)) or pre_made:
                procutil.restrict_dir(d)
        except OSError as exc:
            self._event("export_unavailable", error=type(exc).__name__)

    def _camera_restart_ages(self) -> dict:
        """Kamera başına son (yeniden) başlatmadan beri geçen süre — yalnız gerçekten yeniden başlatma olduysa
        (kamera bazlı kurtarma veya tüm dedektörün yeniden başlatılması). Supervisor'ın monotonic saatiyle."""
        hm = self.health
        if hm is None:
            return {}
        now = time.monotonic()
        return {cid: round(now - c["since"], 1) for cid, c in hm.cams.items()
                if c.get("incarnations", 0) > 1 or self.restarts > 0}

    def _export(self, s: dict) -> None:
        if self.export_path is None:
            return
        ok = False
        try:
            if s.get("cameras"):
                self.known_cameras = list(s["cameras"])[:EXPORT_MAX_CAMERAS]
            self.export_seq += 1
            doc = health_export(s, instance_id=self.instance_id, seq=self.export_seq, session=self.session,
                                known_cameras=self.known_cameras, camera_restart_age=self._camera_restart_ages(),
                                uptime_sec=time.monotonic() - self._started_mono,
                                interval_sec=self.cfg.status_every_sec)
            ok = runstate.write_json_atomic(self.export_path, doc)
        except Exception:                                # noqa: BLE001 — dışa aktarım gözetimi asla durdurmaz
            ok = False
        self.export_stats["written" if ok else "failed"] += 1

    def _install_signals(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        handler = lambda *_: self._stop.set()           # noqa: E731
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, name):
                try:
                    signal.signal(getattr(signal, name), handler)
                except (OSError, ValueError):
                    pass


# ---------------------------------------------------------------- yardımcılar
def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _rotate(path: Path, max_bytes: int, keep: int) -> None:
    """Yalnız supervisor'ın kendi log dosyaları (detector.log, supervisor.events.jsonl). Başka dosya silinmez."""
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return
        for i in range(keep - 1, 0, -1):
            src = Path(f"{path}.{i}")
            if src.exists():
                os.replace(src, Path(f"{path}.{i + 1}"))
        os.replace(path, Path(f"{path}.1"))
    except OSError:
        pass


def _fmt_status(s: dict, alive: bool) -> str:
    sup, det, app = s["supervisor"], s["detector"], s["application"]
    h = s.get("health") or {}
    pol = sup.get("policy") or {}
    breaker = "açık" if sup["state"] == "circuit_open" else "yarı açık" if pol.get("half_open") else "kapalı"
    lines = [f"Sağlık     : {(h.get('overall') or '?').upper()}" + (f" ({h['reason']})" if h.get("reason") else "")
             + ("" if alive else "  [supervisor çalışmıyor: bilinmiyor]"),
             f"Supervisor : {sup['state']}" + (f" ({sup['reason']})" if sup.get("reason") else "")
             + ("" if alive else "  [ÇALIŞMIYOR — bu dosya son bilinen durumdur]") + f"  güncelleme {s['updated_at']}",
             f"Devre      : {breaker}  açılma {pol.get('trips')}  ardışık hata {pol.get('consecutive_failures')}"
             + (f"  sonraki deneme {sup['next_start_in_sec']} sn" if sup.get("next_start_in_sec") is not None else ""),
             f"Dedektör   : {det['state']}  PID {det['pid']}  çalışma {det['uptime_sec']} sn  yeniden başlatma "
             f"{det['restarts']}  son {det['last_restart_at']}"]
    mg = h.get("memory_gate") or {}
    if mg.get("blocked"):
        lines.append(f"Bellek     : BAŞLATMA ENGELLENDİ — kullanılabilir {mg.get('available_mb')} MB < "
                     f"{mg.get('required_mb')} MB ({mg.get('blocked_since')}'den beri)")
    if det.get("last_exit"):
        e = det["last_exit"]
        lines.append(f"Son kapanış: kod {e['code']} sınıf {e['class']} ({e['reason']}) {e['at']}"
                     + (" [zorla]" if e.get("forced") else ""))
    ml = app.get("main_loop") or {}
    lines.append(f"Uygulama   : {app['state']}  ana döngü {ml.get('state')} (son kalp atışı "
                 f"{ml.get('last_heartbeat_at')})")
    for r in app.get("critical", []):
        lines.append(f"  KRİTİK  {r}")
    for r in app.get("degraded", []):
        lines.append(f"  uyarı   {r}")
    for cid, c in (s.get("cameras") or {}).items():
        d = c.get("delivery") or {}
        rc = c.get("recovery") or {}
        lines.append(f"  [{cid}] {c['state']} ({c['severity']}) [{c.get('health')}] son kare "
                     f"{c.get('last_frame_age_sec')} sn önce, kalp atışı {c.get('last_heartbeat_age_sec')} sn önce, "
                     f"yeniden bağlanma {c.get('reconnects')}, teslim {d.get('state')} bekleyen {d.get('pending')}"
                     + (f" bayraklar {','.join(c['flags'])}" if c.get("flags") else ""))
        if rc:
            le = rc.get("last_exit") or {}
            lines.append(f"      kamera yeniden başlatma {rc.get('restarts')}, devre "
                         f"{(rc.get('breaker') or {}).get('state')}"
                         + (f", son kapanış kod {le.get('code')} {le.get('class')} ({le.get('reason')}) {le.get('at')}"
                            if le else "")
                         + (f", sonraki deneme {rc['next_start_in_sec']} sn" if rc.get("next_start_in_sec") is not None
                            else "")
                         + (" [BELLEK BEKLENİYOR]" if rc.get("memory_blocked") else ""))
    if s.get("last_critical"):
        lines.append(f"Son kritik : {s['last_critical']['reason']} @ {s['last_critical']['at']}")
    r = s.get("resources") or {}
    lines.append(f"Kaynak     : supervisor {r.get('supervisor_rss_mb')} MB, dedektör ağacı "
                 f"{r.get('detector_tree_rss_mb')} MB / {r.get('detector_processes')} süreç, kullanılabilir RAM "
                 f"{r.get('available_mb')} MB")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python supervisor.py", description="PPE dedektör süreç gözetimi (FAZ 05)")
    ap.add_argument("--run-dir", default=os.getenv("SUPERVISOR_RUN_DIR"),
                    help="durum/log klasörü (varsayılan detector/run)")
    ap.add_argument("--export-dir", default=os.getenv("SUPERVISOR_EXPORT_DIR"),
                    help="dashboard sağlık dışa aktarım klasörü (varsayılan <run-dir>/export; FAZ 06-A)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="dedektörü gözetim altında çalıştır (ön planda)")
    r.add_argument("--python", default=os.getenv("SUPERVISOR_PYTHON"), help="dedektör venv yorumlayıcısı")
    r.add_argument("--entry", default=None, help=argparse.SUPPRESS)              # yalnız testler (sahte dedektör)
    for f in TUNABLE:
        opt = "--" + f.name.replace("_", "-")
        if f.type in (bool, "bool"):
            r.add_argument(opt, type=_parse_bool, default=None, metavar="0|1")
        else:
            r.add_argument(opt, type=type(f.default), default=None)
    r.add_argument("detector_args", nargs=argparse.REMAINDER, help="-- sonrası dedektöre aynen geçer (loglanmaz)")
    s = sub.add_parser("status", help="son durumu göster")
    s.add_argument("--json", action="store_true")
    t = sub.add_parser("stop", help="çalışan supervisor'ı ve dedektörü kontrollü durdur")
    t.add_argument("--timeout", type=float, default=120.0)
    a = ap.parse_args(argv)

    base = Config(run_dir=a.run_dir).resolve()
    lock = runstate.InstanceLock(base.run_dir / "supervisor.lock")
    status_path = base.run_dir / "supervisor.status.json"
    if a.cmd == "status":
        s = runstate.read_json(status_path, retries=10)
        alive = lock.held_by_other()
        if s is None:
            print("Durum dosyası yok: supervisor bu klasörde hiç çalışmamış." if not alive else
                  "Supervisor çalışıyor ama henüz durum yazmadı.")
            return 0 if alive else 1
        print(json.dumps({**s, "supervisor_alive": alive}, ensure_ascii=False, indent=1) if a.json
              else _fmt_status(s, alive))
        return 0
    if a.cmd == "stop":
        if not lock.held_by_other():
            print("Supervisor çalışmıyor; durdurulacak bir şey yok.")
            return 0
        (base.run_dir / "supervisor.stop").write_text(runstate._iso(time.time()), encoding="utf-8")
        print("Durdurma isteği gönderildi; dedektör kontrollü kapanıyor…", flush=True)
        end = time.monotonic() + a.timeout
        while time.monotonic() < end:
            if not lock.held_by_other():
                s = runstate.read_json(status_path, retries=10) or {}
                print("Durduruldu.", (s.get("detector") or {}).get("last_exit") or "")
                return 0
            time.sleep(0.5)
        print(f"HATA: supervisor {a.timeout:.0f} sn içinde durmadı.")
        return 1

    cfg = config_from_env(Config(run_dir=a.run_dir, python=a.python, entry=a.entry, export_dir=a.export_dir))
    for f in TUNABLE:
        v = getattr(a, f.name)
        if v is not None:
            setattr(cfg, f.name, v)
    extra = list(a.detector_args or [])
    if extra and extra[0] == "--":
        extra = extra[1:]
    cfg.args = extra
    return Supervisor(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
