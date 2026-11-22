"""Dedektör ana süreç döngüsü ve kamera bazlı kurtarma (FAZ 05-B). torch/cv2/requests içermez: gerçek
detector.main() ve test dublörü (tests/fake_detector.py) AYNI kodu çalıştırır.

FAZ 05 davranışı (değişmedi):
  - Doğrudan çalıştırma (supervisor yok): biten kamera loglanır, diğerleri sürer; Ctrl+C kontrollü kapanış.
  - Supervisor altında: ~1 sn'de bir manifest (ana döngü kalp atışı), durdurma isteği dosyası (Ctrl+C ile aynı yol),
    fatal nedenli (model yok, outbox bozuk/kilitli, kamera kullanımda) kamera çıkışında diğerleri sürer.
  - Kamera kurtarma KAPALIYKEN (PPE_CAMERA_RESTART != 1): crash/resource sınıfı kamera çıkışında fail-fast (diğer
    kameralar kontrollü durdurulur, kod 7/6, supervisor tüm dedektörü yeniden başlatır).

FAZ 05-B kamera bazlı kurtarma (supervisor PPE_CAMERA_RESTART=1 verdiğinde):
  - Çöken (crash/resource) kamera işçisi YALNIZ kendisi, üstel geri çekilmeyle yeniden başlatılır; diğer kameralar
    durdurulmaz. Her kameranın kendi devre kesicisi vardır (runstate.RestartPolicy): pencere içinde çok çökme ->
    cooldown -> tek deneme -> en fazla N açılma -> kamera 'failed' (restart_storm; sonsuz döngü yok, diğerleri sürer).
  - Bellek kapısı: kamera yeniden başlatmadan önce kullanılabilir RAM >= CAMERA_RECOVERY_MIN_AVAILABLE_MB; değilse
    'waiting_memory' (bekler, kapı kaldırılmaz). Bellek sınıfı çıkışta en az resource_backoff_min_sec beklenir.
  - Sistemik hata: kısa pencerede >= systemic_failures FARKLI kamera çökerse (sürücü/GPU/bellek gibi ortak neden
    olasılığı) eski fail-fast yoluna yükseltilir: tüm dedektör temiz yeniden başlatılır (supervisor politikası).
  - Kamera bağlantı kesintisi işçi içinde yönetilir (yeniden bağlanma döngüsü); süreç çıkmadığı için burada
    'çökme' sayılmaz. Donma (hang) tespiti supervisor'dadır ve tüm dedektörü yeniden başlatır (değişmedi).
  - Fatal kodlar (2/3/4/5/8) ve normal bitiş (0) yeniden başlatılmaz.
  - Yeni işçi yeni PID'dir; supervisor eski işçinin sağlık verisini PID eşleşmesiyle reddeder.
  - Outbox: ölen işçinin SQLite özel kilidi ve kamera kilidi OS tarafından bırakılır; yeni işçi aynı outbox'ı açar ve
    bekleyen olayları AYNI kimliklerle gönderir (teslim/idempotency sözleşmesi değişmedi)."""
import os
import random
import time
from dataclasses import dataclass, fields

import runstate

MiB = 1024 * 1024
RESTARTABLE = ("backoff", "circuit_open", "waiting_memory")


def camera_restart_enabled() -> bool:
    return runstate.supervised() and os.getenv("PPE_CAMERA_RESTART") == "1"


@dataclass
class RecoveryConfig:
    """Kamera başına politika. Ortam: CAMERA_RECOVERY_<ALAN> (ör. CAMERA_RECOVERY_BREAKER_FAILURES=3).
    Varsayılan gerekçeleri: model yükleme kamera başına 10–60 sn (sıcak döngü yok); 3 çökme / 10 dk sağlıklı bir
    kamerada olmaz; cooldown 15 dk; 2 açılmadan sonra 'failed' (kamera başına en fazla 5 başlatma / ~30 dk);
    tek kamera başlangıç tepe belleği ~1,2–1,6 GB (FAZ 02-B) -> kapı 1500 MB."""
    backoff_base_sec: float = 10.0
    backoff_max_sec: float = 120.0
    backoff_factor: float = 2.0
    backoff_jitter: float = 0.2
    stable_sec: float = 600.0
    breaker_failures: int = 3
    breaker_window_sec: float = 600.0
    breaker_cooldown_sec: float = 900.0
    breaker_max_trips: int = 2
    resource_backoff_min_sec: float = 60.0
    min_available_mb: float = 1500.0
    memory_recheck_sec: float = 30.0
    systemic_failures: int = 2          # 0 = sistemik yükseltme kapalı
    systemic_window_sec: float = 120.0

    @classmethod
    def from_env(cls, environ=None) -> "RecoveryConfig":
        environ = os.environ if environ is None else environ
        c = cls()
        for f in fields(cls):
            v = environ.get(f"CAMERA_RECOVERY_{f.name.upper()}")
            if v is not None and v.strip():
                setattr(c, f.name, type(getattr(c, f.name))(v))
        return c


class CameraRecovery:
    """Saf karar mantığı (saat dışarıdan verilir). Kamera durumları: running | backoff | circuit_open |
    waiting_memory | failed | ended | escalated."""

    def __init__(self, cfg: RecoveryConfig | None = None, *, mem_probe=None, rng=None):
        self.cfg = cfg or RecoveryConfig()
        self.mem_probe = mem_probe
        self.rng = rng or random.Random()
        self.cams: dict = {}
        self.recent: list = []                    # (zaman, kamera, sınıf) — sistemik tespit
        self.events: list = []                    # (kamera, olay, ayrıntı) — çağıran loglar

    @classmethod
    def from_env(cls, mem_probe=None) -> "CameraRecovery":
        return cls(RecoveryConfig.from_env(), mem_probe=mem_probe)

    def track(self, cid: str, now: float) -> None:
        self.cams.setdefault(cid, {"state": "running", "restarts": 0, "started": now, "reason": None,
                                   "last_exit": None, "next_at": None, "memory": None,
                                   "policy": runstate.RestartPolicy(self.cfg, self.rng)})

    def on_exit(self, cid: str, code, now: float) -> dict:
        """Döner: {"action": restart|open|failed|ended|escalate, "delay", "reason", "code"}."""
        self.track(cid, now)
        r = self.cams[cid]
        cls, why = runstate.classify_exit(code)
        r["last_exit"] = {"code": code, "class": cls, "reason": why, "at": runstate._iso(time.time()),
                          "uptime_sec": round(now - r["started"], 1)}
        if cls == "ok":
            r.update(state="ended", reason=why, next_at=None)
            return {"action": "ended", "reason": why}
        if cls == "fatal":
            r.update(state="failed", reason=why, next_at=None)
            return {"action": "failed", "reason": why}
        c = self.cfg
        self.recent = [x for x in self.recent if now - x[0] <= c.systemic_window_sec] + [(now, cid, cls)]
        distinct = {x[1] for x in self.recent}
        if c.systemic_failures > 0 and len(distinct) >= c.systemic_failures:
            code_out = runstate.EXIT_RESOURCE if any(x[2] == "resource" for x in self.recent) \
                else runstate.EXIT_WORKER_FAILED
            reason = f"systemic:{len(distinct)}_cameras"
            r.update(state="escalated", reason=reason, next_at=None)
            return {"action": "escalate", "reason": reason, "code": code_out}
        d = r["policy"].on_failure(now, cls, now - r["started"], why)
        if d.action == "fatal":
            r.update(state="failed", reason=d.reason, next_at=None)
            return {"action": "failed", "reason": d.reason}
        if d.action == "open":
            r.update(state="circuit_open", reason=why, next_at=now + d.delay)
            return {"action": "open", "delay": d.delay, "reason": why}
        r.update(state="backoff", reason=why, next_at=now + d.delay)
        return {"action": "restart", "delay": d.delay, "reason": why}

    def due(self, now: float) -> list:
        """Şimdi yeniden başlatılacak kameralar (bellek kapısından geçenler)."""
        out = []
        need = self.cfg.min_available_mb * MiB
        for cid, r in self.cams.items():
            if r["state"] not in RESTARTABLE or r["next_at"] is None or now < r["next_at"]:
                continue
            avail = self.mem_probe() if (need > 0 and self.mem_probe is not None) else None
            if need > 0 and avail is not None and avail < need:
                first = r["state"] != "waiting_memory"
                r.update(state="waiting_memory", next_at=now + self.cfg.memory_recheck_sec,
                         memory={"available_mb": round(avail / MiB), "required_mb": round(need / MiB),
                                 "checked_at": runstate._iso(time.time())})
                if first:
                    self.events.append((cid, "memory_wait", r["memory"]))
                continue
            out.append(cid)
        return out

    def on_spawn(self, cid: str, now: float) -> None:
        r = self.cams[cid]
        r.update(state="running", started=now, next_at=None, memory=None)
        r["restarts"] += 1

    def pending(self) -> bool:
        return any(r["state"] in RESTARTABLE for r in self.cams.values())

    def info(self, cid: str, now: float) -> dict:
        r = self.cams.get(cid)
        if r is None:
            return {}
        p = r["policy"]
        breaker = "open" if r["state"] == "circuit_open" else "half_open" if p.half_open else "closed"
        return {"state": r["state"], "reason": r["reason"], "restarts": r["restarts"], "last_exit": r["last_exit"],
                "next_start_in_sec": round(max(0.0, r["next_at"] - now), 1) if r["next_at"] is not None else None,
                "memory_blocked": r["state"] == "waiting_memory", "memory": r["memory"],
                "breaker": {"state": breaker, **p.snapshot()}}


# ---------------------------------------------------------------- ana döngü
def _write_state(state, procs, files, phase, recovery=None, now=None):
    if state is None:
        return
    workers = {}
    for cid, p in procs.items():
        alive = p.is_alive()
        workers[cid] = {"pid": p.pid, "alive": alive, "exitcode": None if alive else p.exitcode,
                        **files.get(cid, {}), **(recovery.info(cid, now) if recovery is not None else {})}
    state.write(workers, phase, camera_restart=recovery is not None)


def _shutdown(procs, stop, timeout):
    stop.set()
    deadline = time.time() + timeout
    for p in procs.values():
        p.join(max(0.0, deadline - time.time()))


def _close(p):
    close = getattr(p, "close", None)                   # multiprocessing.Process: tanıtıcıyı bırak (sızıntı yok)
    if close is not None:
        try:
            close()
        except (ValueError, OSError):
            pass


def watch(procs: dict, stop, state=None, supervised=False, *, files=None, sleep=time.sleep, clock=time.monotonic,
          tick=1.0, drain_timeout=10.0, shutdown_timeout=20.0, respawn=None, recovery=None, log=None) -> int:
    """Döner: süreç çıkış kodu (runstate.EXIT_*; kullanıcı/supervisor durdurması 0). respawn(cid) -> yeni süreç
    (yalnız recovery verildiğinde kullanılır)."""
    log = log or (lambda m: print(m, flush=True))
    files = files or {}
    if respawn is None:
        recovery = None
    reported, failfast, requested = {}, None, False
    stop_path = runstate.stop_file()
    if recovery is not None:
        for cid in procs:
            recovery.track(cid, clock())
    try:
        while True:
            now = clock()
            for cid, p in procs.items():
                if not p.is_alive() and cid not in reported:
                    reported[cid] = p.exitcode
                    log(f"[{cid}] süreç sona erdi (çıkış kodu {p.exitcode})")
                    cls, why = runstate.classify_exit(p.exitcode)
                    if failfast is not None or requested:
                        continue
                    if recovery is not None:
                        d = recovery.on_exit(cid, p.exitcode, now)
                        if d["action"] == "escalate":
                            failfast = d["code"]
                            log(f"[{cid}] supervisor modu: kısa sürede birden fazla kamera süreci çöktü "
                                f"({d['reason']}); diğer kameralar kontrollü durdurulup dedektör yeniden başlatılacak")
                        elif d["action"] == "restart":
                            log(f"[{cid}] kamera süreci beklenmedik biçimde kapandı ({why}); YALNIZ bu kamera "
                                f"{d['delay']:.1f} sn sonra yeniden başlatılacak (diğer kameralar etkilenmez)")
                        elif d["action"] == "open":
                            log(f"[{cid}] KRİTİK: kamera süreci kısa sürede tekrar tekrar çöktü; bu kamera için "
                                f"yeniden başlatma {d['delay']:.0f} sn askıya alındı (kamera devre kesicisi)")
                        elif d["action"] == "failed" and d["reason"] == "restart_storm":
                            log(f"[{cid}] KRİTİK: kamera otomatik olarak yeniden başlatılmayacak (restart_storm); "
                                f"diğer kameralar çalışmaya devam ediyor. Operatör müdahalesi gerekli.")
                    elif supervised and cls in ("crash", "resource"):
                        failfast = runstate.EXIT_RESOURCE if cls == "resource" else runstate.EXIT_WORKER_FAILED
                        log(f"[{cid}] supervisor modu: kamera süreci beklenmedik biçimde kapandı ({why}); diğer "
                            f"kameralar kontrollü durdurulup dedektör yeniden başlatılacak")
            if runstate.stop_requested(stop_path):
                requested = True
                log(f"Durdurma isteği alındı (supervisor); bekleyen olaylar en fazla {drain_timeout:.0f} sn "
                    f"gönderilmeye çalışılır")
            if requested or failfast is not None:
                _write_state(state, procs, files, "stopping", recovery, now)
                _shutdown(procs, stop, shutdown_timeout)
                break
            if recovery is not None:
                for cid, ev, detail in recovery.events:
                    if ev == "memory_wait":
                        log(f"[{cid}] UYARI: kullanılabilir bellek {detail['available_mb']} MB < "
                            f"{detail['required_mb']} MB; kamera yeniden başlatılmıyor, daha sonra denenecek")
                recovery.events.clear()
                for cid in recovery.due(now):
                    old = procs[cid]
                    try:
                        procs[cid] = respawn(cid)
                    except Exception as exc:          # noqa: BLE001 — başlatılamadı: başarısızlık olarak sayılır
                        log(f"[{cid}] kamera süreci başlatılamadı ({type(exc).__name__})")
                        recovery.cams[cid]["started"] = now
                        d = recovery.on_exit(cid, None, now)       # politika (geri çekilme/devre) aynen uygulanır
                        if d["action"] == "escalate":
                            failfast = d["code"]
                        continue
                    reported.pop(cid, None)
                    recovery.on_spawn(cid, now)
                    _close(old)
                    log(f"[{cid}] kamera süreci yeniden başlatıldı (PID {procs[cid].pid}, yeniden başlatma "
                        f"{recovery.cams[cid]['restarts']})")
            if not any(p.is_alive() for p in procs.values()) and not (recovery is not None and recovery.pending()):
                break
            _write_state(state, procs, files, "running", recovery, now)
            sleep(tick)
    except KeyboardInterrupt:
        requested = True
        log(f"Durduruluyor… (bekleyen olaylar en fazla {drain_timeout:.0f} sn gönderilmeye çalışılır)")
        _write_state(state, procs, files, "stopping", recovery, clock())
        _shutdown(procs, stop, shutdown_timeout)
    finally:
        for cid, p in procs.items():
            if p.is_alive():
                log(f"[{cid}] süreç zamanında kapanmadı; zorla sonlandırılıyor (bellekteki olaylar kaybolabilir)")
                p.terminate()
    for cid, p in procs.items():
        if cid not in reported:
            if p.exitcode is None:
                p.join(5)
            reported[cid] = p.exitcode
    _write_state(state, procs, files, "exited", recovery, clock())
    return runstate.EXIT_OK if requested else runstate.aggregate_exit(reported, failfast)
